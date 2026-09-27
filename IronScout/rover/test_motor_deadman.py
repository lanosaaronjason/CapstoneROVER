"""
test_motor_deadman.py — Automated tests for the IronScout motor deadman
========================================================================
Runs on any machine (no Raspberry Pi needed). A fake RPi.GPIO module is
injected before rover_hardware is imported, so the tests check the actual
pin and PWM outputs the L298N would receive, not just Python variables.

Run from the rover/ folder:
    python3 -m unittest test_motor_deadman -v
"""

import sys
import threading
import time
import types
import unittest

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Fake RPi.GPIO — records every pin write and PWM duty cycle
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class _FakePWM:
    def __init__(self, pin, freq):
        self.pin, self.duty = pin, 0.0
    def start(self, duty):          self.duty = duty
    def ChangeDutyCycle(self, duty): self.duty = duty
    def stop(self):                  self.duty = 0.0

fake_gpio = types.ModuleType("RPi.GPIO")
fake_gpio.BCM, fake_gpio.OUT, fake_gpio.IN = "BCM", "OUT", "IN"
fake_gpio.HIGH, fake_gpio.LOW = 1, 0
fake_gpio.pins = {}
fake_gpio.setmode = lambda mode: None
fake_gpio.setwarnings = lambda flag: None
fake_gpio.setup = lambda pin, mode: fake_gpio.pins.setdefault(pin, 0)
fake_gpio.output = lambda pin, val: fake_gpio.pins.__setitem__(pin, int(bool(val)))
fake_gpio.input = lambda pin: 0
fake_gpio.cleanup = lambda: None
fake_gpio.PWM = _FakePWM

fake_rpi = types.ModuleType("RPi")
fake_rpi.GPIO = fake_gpio
sys.modules["RPi"] = fake_rpi
sys.modules["RPi.GPIO"] = fake_gpio

import rover_config as cfg      # noqa: E402  (must import after the fake)
import rover_hardware as hw     # noqa: E402

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Helpers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Expected (IN1, IN2, IN3, IN4) for each command, derived from the existing
# execute_command(): set_motors(lf, rf, lb, rb) writes IN1=lf, IN2=lb,
# IN3=rf, IN4=rb. These pin the current behaviour as a regression baseline.
EXPECTED_DIRECTION = {
    'FORWARD':        (1, 0, 1, 0), 'FORWARD_LEFT':   (1, 0, 1, 0),
    'FORWARD_RIGHT':  (1, 0, 1, 0), 'BACKWARD':       (0, 1, 0, 1),
    'BACKWARD_LEFT':  (0, 1, 0, 1), 'BACKWARD_RIGHT': (0, 1, 0, 1),
    'LEFT':           (1, 0, 0, 1), 'RIGHT':          (0, 1, 1, 0),
    'STOP':           (0, 0, 0, 0),
}

def direction_pins():
    p = fake_gpio.pins
    return (p[cfg.IN1], p[cfg.IN2], p[cfg.IN3], p[cfg.IN4])

def duties():
    return (hw._pwm_a.duty, hw._pwm_b.duty)

def is_physically_stopped():
    return direction_pins() == (0, 0, 0, 0) and duties() == (0, 0)

TIMEOUT = cfg.COMMAND_TIMEOUT
# Worst case: timeout + one watchdog tick + scheduling slack
TRIP_WAIT = TIMEOUT + cfg.WATCHDOG_INTERVAL + 0.15


class MotorDeadmanTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cfg.running = True
        hw.setup_gpio()
        cls.watchdog = threading.Thread(target=hw.motor_watchdog_thread,
                                        daemon=True)
        cls.watchdog.start()

    def setUp(self):
        hw.execute_command('STOP', speed=0)
        self.assertTrue(is_physically_stopped())

    # ── Basic motor behaviour (regression) ──────────────────────────────────

    def test_forward_drives_motors(self):
        hw.execute_command('FORWARD', speed=80)
        self.assertEqual(direction_pins(), EXPECTED_DIRECTION['FORWARD'])
        self.assertEqual(duties(), (80, 80))

    def test_every_command_sets_expected_direction_pins(self):
        for cmd, expected in EXPECTED_DIRECTION.items():
            hw.execute_command(cmd, speed=60)
            self.assertEqual(direction_pins(), expected, cmd)

    def test_unknown_command_is_treated_as_stop(self):
        hw.execute_command('FORWARD', speed=80)
        hw.execute_command('FLY_AWAY', speed=100)
        self.assertEqual(cfg.current_command, 'STOP')
        self.assertTrue(is_physically_stopped())

    # ── Deadman ─────────────────────────────────────────────────────────────

    def test_deadman_stops_motors_when_commands_stop(self):
        hw.execute_command('FORWARD', speed=100)
        time.sleep(TRIP_WAIT)
        self.assertEqual(cfg.current_command, 'STOP')
        self.assertTrue(is_physically_stopped())

    def test_deadman_does_not_trip_before_timeout(self):
        hw.execute_command('BACKWARD', speed=70)
        time.sleep(TIMEOUT * 0.6)
        self.assertEqual(cfg.current_command, 'BACKWARD')
        self.assertFalse(is_physically_stopped())

    def test_heartbeat_keeps_rover_driving(self):
        """Simulates the browser's 80 ms re-send for 2 s: must never stutter."""
        end = time.monotonic() + 2.0
        while time.monotonic() < end:
            hw.execute_command('FORWARD', speed=90)
            time.sleep(0.08)
            self.assertEqual(cfg.current_command, 'FORWARD',
                             "deadman tripped during a healthy heartbeat")

    def test_trip_time_is_bounded(self):
        """Stop must happen no earlier than the timeout and within one tick after."""
        hw.execute_command('FORWARD', speed=100)
        t0 = time.monotonic()
        while cfg.current_command != 'STOP' and time.monotonic() - t0 < 3:
            time.sleep(0.005)
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, TIMEOUT)
        self.assertLess(elapsed, TRIP_WAIT)

    def test_idle_stop_never_needs_refresh(self):
        time.sleep(TRIP_WAIT)
        self.assertEqual(cfg.current_command, 'STOP')
        self.assertTrue(is_physically_stopped())

    def test_watchdog_survives_a_hardware_exception(self):
        """A GPIO error during a trip must not kill the watchdog thread."""
        real_set_motors = hw.set_motors
        calls = {'n': 0}
        def flaky_set_motors(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] == 2:          # 1st call = FORWARD, 2nd = watchdog STOP
                raise RuntimeError("simulated GPIO fault")
            return real_set_motors(*args, **kwargs)
        hw.set_motors = flaky_set_motors
        try:
            hw.execute_command('FORWARD', speed=100)
            time.sleep(TRIP_WAIT + cfg.WATCHDOG_INTERVAL * 2)
            self.assertTrue(self.watchdog.is_alive(), "watchdog thread died")
            self.assertGreaterEqual(calls['n'], 3, "watchdog never retried")
            # Check the PINS, not just the variable: a failed STOP must not
            # be reported as STOP, or the watchdog would stop retrying.
            self.assertTrue(is_physically_stopped(),
                            "motors still driving after a failed STOP")
            self.assertEqual(cfg.current_command, 'STOP')
        finally:
            hw.set_motors = real_set_motors
            hw.execute_command('STOP', speed=0)

    # ── Thread safety ───────────────────────────────────────────────────────

    def test_concurrent_commands_never_leave_inconsistent_pins(self):
        """Hammer STOP and FORWARD from two threads (like the obstacle stop
        racing an operator command). After every burst the pins must match
        the recorded command exactly."""
        stop_flag = threading.Event()
        def spam(cmd):
            while not stop_flag.is_set():
                hw.execute_command(cmd, speed=100 if cmd != 'STOP' else 0)
        workers = [threading.Thread(target=spam, args=(c,))
                   for c in ('FORWARD', 'STOP', 'LEFT')]
        for w in workers: w.start()
        try:
            for _ in range(300):
                with hw._motor_lock:     # snapshot while no write is in progress
                    cmd = cfg.current_command
                    self.assertEqual(direction_pins(), EXPECTED_DIRECTION[cmd],
                                     f"pins inconsistent with '{cmd}'")
                time.sleep(0.001)
        finally:
            stop_flag.set()
            for w in workers: w.join()


class NetworkDisconnectTests(unittest.TestCase):

    def test_socket_disconnect_stops_motors_immediately(self):
        import rover_network as net
        hw.execute_command('FORWARD', speed=100)
        net.disconnect()                 # the @sio.event handler
        self.assertEqual(cfg.current_command, 'STOP')
        self.assertTrue(is_physically_stopped())


if __name__ == '__main__':
    unittest.main(verbosity=2)