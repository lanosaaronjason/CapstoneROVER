"""
test_motor_deadman.py — Automated tests for the IronScout motor deadman
========================================================================
Runs on any machine (no Raspberry Pi needed). Fake RPi.GPIO and smbus2
modules are injected before rover_hardware is imported, so the tests check
the actual I2C register writes the Hiwonder board would receive, not just
Python variables.

Rewritten for the tracked chassis. The previous version asserted on L298N
direction pins (IN1-IN4) and two PWM duty cycles; the new board takes one
signed value per channel over I2C instead, so the assertions moved with it.
Everything these tests are actually about — the deadman, thread safety,
fault retry — is unchanged, which is the point: the migration swapped the
driver, not the safety behaviour.

Run from the rover/ folder:
    python3 -m unittest test_motor_deadman -v
"""

import sys
import threading
import time
import types
import unittest

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Fake RPi.GPIO — servos and ultrasonic only; motors no longer use GPIO
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class _FakePWM:
    def __init__(self, pin, freq):
        self.pin, self.duty = pin, 0.0
    def start(self, duty):           self.duty = duty
    def ChangeDutyCycle(self, duty): self.duty = duty
    def stop(self):                  self.duty = 0.0

fake_gpio = types.ModuleType("RPi.GPIO")
fake_gpio.BCM, fake_gpio.OUT, fake_gpio.IN = "BCM", "OUT", "IN"
fake_gpio.HIGH, fake_gpio.LOW = 1, 0
fake_gpio.pins = {}
fake_gpio.setmode = lambda mode: None
fake_gpio.setwarnings = lambda flag: None
# initial= is what real RPi.GPIO accepts to set an output's level at setup.
fake_gpio.setup = lambda pin, mode, initial=0: fake_gpio.pins.__setitem__(pin, int(bool(initial)))
fake_gpio.output = lambda pin, val: fake_gpio.pins.__setitem__(pin, int(bool(val)))
fake_gpio.input = lambda pin: 0
fake_gpio.cleanup = lambda: None
fake_gpio.PWM = _FakePWM

fake_rpi = types.ModuleType("RPi")
fake_rpi.GPIO = fake_gpio
sys.modules["RPi"] = fake_rpi
sys.modules["RPi.GPIO"] = fake_gpio

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Fake smbus2 — records every register write the motor driver makes
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class _FakeSMBus:
    """Minimal i2c-dev stand-in. Stores the last block written per
    (address, register) so tests can read back exactly what the board
    would have received."""

    def __init__(self, bus_num):
        self.bus_num = bus_num
        self.blocks = {}      # (addr, reg) -> list[int]
        self.bytes = {}       # (addr, reg) -> int
        self.closed = False
        self.fail_next_write = False   # set by tests to simulate a bus fault
        fake_smbus.last_bus = self

    def write_i2c_block_data(self, addr, reg, data):
        if self.fail_next_write:
            self.fail_next_write = False
            raise OSError(121, "simulated I2C NACK")
        self.blocks[(addr, reg)] = list(data)

    def read_i2c_block_data(self, addr, reg, length):
        return list(self.blocks.get((addr, reg), [0] * length))[:length]

    def write_byte_data(self, addr, reg, value):
        self.bytes[(addr, reg)] = value

    def read_byte_data(self, addr, reg):
        return self.bytes.get((addr, reg), 0)

    def close(self):
        self.closed = True


fake_smbus = types.ModuleType("smbus2")
fake_smbus.SMBus = _FakeSMBus
fake_smbus.last_bus = None
sys.modules["smbus2"] = fake_smbus

import rover_config as cfg            # noqa: E402  (must import after fakes)
import rover_motor_driver as motordrv # noqa: E402
import rover_hardware as hw           # noqa: E402

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Helpers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _to_signed(byte):
    return byte - 256 if byte > 127 else byte


def motor_outputs():
    """The signed (left, right) values last written to the board.

    Reads them back out of the fake bus rather than out of the driver's
    cache, so a test failing here means the bytes on the wire are wrong,
    not merely that a Python attribute is."""
    register = (cfg.MOTOR_REG_FIXED_SPEED
                if cfg.MOTOR_CONTROL_MODE == 'speed'
                else cfg.MOTOR_REG_FIXED_PWM)
    block = fake_smbus.last_bus.blocks.get((cfg.MOTOR_I2C_ADDR, register))
    if block is None:
        return (None, None)
    return (_to_signed(block[cfg.MOTOR_CHANNEL_LEFT]),
            _to_signed(block[cfg.MOTOR_CHANNEL_RIGHT]))


def is_physically_stopped():
    return motor_outputs() == (0, 0)


# Expected signed board outputs per command, for the rover's calibration
# asserted in setUpModule below (measured on the rover, Nov 2026). With it,
# motor_outputs() reads (left track, right track) — the left track is on
# M2 — and + is forward on both, so these signs are what each track does
# on the ground.
#
# (left_sign, right_sign) — magnitude is the capped speed percentage.
EXPECTED_SIGNS = {
    'FORWARD':        ( 1,  1),
    'FORWARD_LEFT':   ( 1,  1),
    'FORWARD_RIGHT':  ( 1,  1),
    'BACKWARD':       (-1, -1),
    'BACKWARD_LEFT':  (-1, -1),
    'BACKWARD_RIGHT': (-1, -1),
    'LEFT':           (-1,  1),   # pivot left: left track back, right forward
    'RIGHT':          ( 1, -1),
    'STOP':           ( 0,  0),
}


def _board_units(pct):
    """Speed percentage -> the value written to the board in this mode."""
    if cfg.MOTOR_CONTROL_MODE == 'speed':
        return pct / 100.0 * cfg.MOTOR_MAX_PULSES
    return pct


def expected_outputs(cmd, speed, curve=1.0):
    """Board outputs this command should produce at this speed. On a
    diagonal the inner track (the side the rover curves toward) is slower."""
    lsign, rsign = EXPECTED_SIGNS[cmd]
    capped = min(float(speed), float(cfg.MOTOR_SPEED_CEILING))
    inner = min(float(speed) * curve, float(cfg.MOTOR_SPEED_CEILING))
    left_mag = right_mag = capped
    if cmd in ('FORWARD_LEFT', 'BACKWARD_LEFT'):
        left_mag = inner
    elif cmd in ('FORWARD_RIGHT', 'BACKWARD_RIGHT'):
        right_mag = inner
    return (round(lsign * _board_units(left_mag)), round(rsign * _board_units(right_mag)))


TIMEOUT = cfg.COMMAND_TIMEOUT
# Worst case: timeout + one watchdog tick + scheduling slack
TRIP_WAIT = TIMEOUT + cfg.WATCHDOG_INTERVAL + 0.15


def setUpModule():
    """Bring the hardware layer up once for every class in this module.

    This lives at module scope, not in one class's setUpClass, because
    unittest runs classes in alphabetical order: BatteryTests sorts before
    MotorDeadmanTests, so per-class setup left the battery and encoder
    tests talking to a driver that did not exist yet.

    EXPECTED_SIGNS is written for the rover's measured calibration. If that
    changes, the expected board outputs change with it — fail loudly here
    rather than reporting a confusing mismatch on every assertion.
    """
    calibration = (cfg.MOTOR_CHANNEL_LEFT, cfg.MOTOR_CHANNEL_RIGHT, cfg.MOTOR_SWAP_SIDES,
                   cfg.MOTOR_INVERT_LEFT, cfg.MOTOR_INVERT_RIGHT)
    assert calibration == (1, 0, True, False, False), \
        f"EXPECTED_SIGNS assumes the rover's calibration (1, 0, True, False, False), got {calibration}"

    cfg.running = True
    hw.setup_motors()
    hw.setup_gpio()


class MotorDeadmanTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cfg.running = True
        cls.watchdog = threading.Thread(target=hw.motor_watchdog_thread,
                                        daemon=True)
        cls.watchdog.start()

    def setUp(self):
        hw.execute_command('STOP', speed=0)
        self.assertTrue(is_physically_stopped())

    # ── Driver configuration ────────────────────────────────────────────────

    def test_board_is_configured_on_connect(self):
        """Motor type and encoder polarity must reach the board, or closed
        loop silently misbehaves later."""
        blocks = fake_smbus.last_bus.blocks
        self.assertEqual(blocks[(cfg.MOTOR_I2C_ADDR, cfg.MOTOR_REG_TYPE)],
                         [cfg.MOTOR_TYPE])
        self.assertEqual(
            blocks[(cfg.MOTOR_I2C_ADDR, cfg.MOTOR_REG_ENCODER_POLARITY)],
            [cfg.MOTOR_ENCODER_POLARITY])

    def test_commands_write_the_register_for_the_control_mode(self):
        """'speed' (closed loop, the rover's mode) writes 0x33; 'pwm' 0x1F."""
        hw.execute_command('FORWARD', speed=50)
        register = (cfg.MOTOR_REG_FIXED_SPEED if cfg.MOTOR_CONTROL_MODE == 'speed'
                    else cfg.MOTOR_REG_FIXED_PWM)
        self.assertIn((cfg.MOTOR_I2C_ADDR, register), fake_smbus.last_bus.blocks)

    def test_unused_channels_stay_at_zero(self):
        """Only two motors are fitted; channels 3 and 4 must never be driven."""
        hw.execute_command('FORWARD', speed=80)
        register = (cfg.MOTOR_REG_FIXED_SPEED if cfg.MOTOR_CONTROL_MODE == 'speed'
                    else cfg.MOTOR_REG_FIXED_PWM)
        block = fake_smbus.last_bus.blocks[(cfg.MOTOR_I2C_ADDR, register)]
        self.assertEqual(len(block), 4)
        used = {cfg.MOTOR_CHANNEL_LEFT, cfg.MOTOR_CHANNEL_RIGHT}
        for i in range(4):
            if i not in used:
                self.assertEqual(block[i], 0, f"channel {i} was driven")

    # ── Basic motor behaviour (regression) ──────────────────────────────────

    def test_forward_drives_motors(self):
        hw.execute_command('FORWARD', speed=80)
        self.assertEqual(motor_outputs(), expected_outputs('FORWARD', 80))

    def test_every_command_sets_expected_outputs(self):
        for cmd in EXPECTED_SIGNS:
            hw.execute_command(cmd, speed=60)
            self.assertEqual(motor_outputs(), expected_outputs(cmd, 60), cmd)

    def test_tracks_counter_rotate_on_a_pivot_turn(self):
        """LEFT spins the rover left: left track backward, right forward.
        RIGHT is the mirror image."""
        hw.execute_command('LEFT', speed=50)
        left, right = motor_outputs()
        self.assertLess(left, 0)
        self.assertGreater(right, 0)
        self.assertEqual(-left, right)
        hw.execute_command('RIGHT', speed=50)
        left, right = motor_outputs()
        self.assertGreater(left, 0)
        self.assertLess(right, 0)

    def test_diagonals_curve_toward_the_side_pushed(self):
        """Forward-left slows the LEFT track, so the rover curves left
        (it used to slow the right track and curve right). Same rule
        reversing, and mirrored for the right-hand diagonals."""
        for cmd, slower in (('FORWARD_LEFT', 'left'), ('FORWARD_RIGHT', 'right'),
                            ('BACKWARD_LEFT', 'left'), ('BACKWARD_RIGHT', 'right')):
            hw.execute_command(cmd, speed=100, curve=0.4)
            left, right = motor_outputs()
            forward = cmd.startswith('FORWARD')
            self.assertEqual(left > 0, forward, cmd)      # both tracks the same way
            self.assertEqual(right > 0, forward, cmd)
            if slower == 'left':
                self.assertLess(abs(left), abs(right), cmd)
            else:
                self.assertLess(abs(right), abs(left), cmd)

    def test_speed_ceiling_is_enforced(self):
        """A full-throttle command must not exceed the configured cap."""
        hw.execute_command('FORWARD', speed=100)
        left, right = motor_outputs()
        self.assertLessEqual(abs(left), cfg.MOTOR_SPEED_CEILING)
        self.assertLessEqual(abs(right), cfg.MOTOR_SPEED_CEILING)

    def test_output_never_exceeds_a_signed_byte(self):
        """A miscalculated setpoint must clamp, not wrap into full reverse."""
        hw.set_motors(True, True)
        hw.set_speed(10_000, 10_000)
        left, right = motor_outputs()
        self.assertLessEqual(abs(left), 127)
        self.assertLessEqual(abs(right), 127)

    def test_curve_slows_the_inner_track(self):
        hw.execute_command('FORWARD_LEFT', speed=80, curve=0.5)
        left, right = motor_outputs()
        self.assertLess(abs(left), abs(right))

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
        """A driver error during a trip must not kill the watchdog thread."""
        real_set_motors = hw.set_motors
        calls = {'n': 0}
        def flaky_set_motors(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] == 2:          # 1st call = FORWARD, 2nd = watchdog STOP
                raise RuntimeError("simulated I2C fault")
            return real_set_motors(*args, **kwargs)
        hw.set_motors = flaky_set_motors
        try:
            hw.execute_command('FORWARD', speed=100)
            time.sleep(TRIP_WAIT + cfg.WATCHDOG_INTERVAL * 2)
            self.assertTrue(self.watchdog.is_alive(), "watchdog thread died")
            self.assertGreaterEqual(calls['n'], 3, "watchdog never retried")
            # Check the BOARD, not just the variable: a failed STOP must not
            # be reported as STOP, or the watchdog would stop retrying.
            self.assertTrue(is_physically_stopped(),
                            "motors still driving after a failed STOP")
            self.assertEqual(cfg.current_command, 'STOP')
        finally:
            hw.set_motors = real_set_motors
            hw.execute_command('STOP', speed=0)

    def test_a_nacked_write_is_retried_by_the_driver(self):
        """One dropped I2C transaction must not drop the command. Vibration
        on a tracked chassis makes this a routine event, not a rare one."""
        fake_smbus.last_bus.fail_next_write = True
        hw.execute_command('FORWARD', speed=60)
        self.assertEqual(motor_outputs(), expected_outputs('FORWARD', 60))
        self.assertEqual(cfg.current_command, 'FORWARD')

    # ── Thread safety ───────────────────────────────────────────────────────

    def test_concurrent_commands_never_leave_inconsistent_outputs(self):
        """Hammer STOP and FORWARD from two threads (like the obstacle stop
        racing an operator command). After every burst the board outputs
        must match the recorded command exactly."""
        stop_flag = threading.Event()
        speeds = {'FORWARD': 100, 'LEFT': 100, 'STOP': 0}
        def spam(cmd):
            while not stop_flag.is_set():
                hw.execute_command(cmd, speed=speeds[cmd])
        workers = [threading.Thread(target=spam, args=(c,))
                   for c in ('FORWARD', 'STOP', 'LEFT')]
        for w in workers: w.start()
        try:
            for _ in range(300):
                with hw._motor_lock:     # snapshot while no write is in progress
                    cmd = cfg.current_command
                    self.assertEqual(motor_outputs(),
                                     expected_outputs(cmd, speeds[cmd]),
                                     f"outputs inconsistent with '{cmd}'")
                time.sleep(0.001)
        finally:
            stop_flag.set()
            for w in workers: w.join()


class BatteryTests(unittest.TestCase):
    """The pack reading comes from the motor board's own ADC (register
    0x00), so it only exists on this chassis — there was nothing to test
    before."""

    def setUp(self):
        hw._battery_samples.clear()
        hw.execute_command('STOP', speed=0)

    def _set_pack_mv(self, mv):
        fake_smbus.last_bus.blocks[(cfg.MOTOR_I2C_ADDR, cfg.MOTOR_REG_BATTERY)] = \
            [mv & 0xFF, (mv >> 8) & 0xFF]

    def test_full_pack_reads_near_100(self):
        self._set_pack_mv(12600)
        volts, percent = hw.read_battery()
        self.assertAlmostEqual(volts, 12.6, places=2)
        self.assertEqual(percent, 100.0)

    def test_empty_pack_reads_zero(self):
        self._set_pack_mv(9600)
        _, percent = hw.read_battery()
        self.assertEqual(percent, 0.0)

    def test_nominal_pack_is_mid_range(self):
        self._set_pack_mv(11100)       # 3.70 V/cell -> 50% on the curve
        _, percent = hw.read_battery()
        self.assertAlmostEqual(percent, 50.0, delta=1.0)

    def test_percentage_decreases_monotonically(self):
        last = 101.0
        for mv in (12600, 12000, 11550, 11100, 10800, 10500, 10200, 9600):
            hw._battery_samples.clear()
            self._set_pack_mv(mv)
            _, percent = hw.read_battery()
            self.assertLessEqual(percent, last, f"{mv} mV rose above {last}")
            last = percent

    def test_smoothing_damps_a_single_dip(self):
        self._set_pack_mv(12600)
        for _ in range(cfg.BATTERY_SAMPLE_COUNT):
            hw.read_battery()
        self._set_pack_mv(10500)       # one deep sag
        _, dipped = hw.read_battery()
        self._set_pack_mv(12600)
        _, recovered = hw.read_battery()
        self.assertGreater(dipped, 50.0,
                           "one sag dragged the reading down unsmoothed")
        self.assertGreaterEqual(recovered, dipped)

    def test_load_compensation_only_applies_while_driving(self):
        self._set_pack_mv(11100)
        hw._battery_samples.clear()
        _, parked = hw.read_battery()
        hw.execute_command('FORWARD', speed=60)
        hw._battery_samples.clear()
        _, driving = hw.read_battery()
        hw.execute_command('STOP', speed=0)
        self.assertGreater(driving, parked,
                           "sag compensation did not apply under load")

    def test_failed_read_returns_none_rather_than_a_guess(self):
        fake_smbus.last_bus.blocks.pop(
            (cfg.MOTOR_I2C_ADDR, cfg.MOTOR_REG_BATTERY), None)
        volts, percent = hw.read_battery()
        self.assertIsNone(volts)
        self.assertIsNone(percent)


class EncoderTests(unittest.TestCase):

    def test_distance_is_none_until_calibrated(self):
        """The board's assumed gear ratio does not match these motors, so
        reporting a distance before measurement would be fabricating one."""
        self.assertIsNone(cfg.ENCODER_PULSES_PER_REV,
                          "calibration constant was filled in without a note")
        self.assertIsNone(hw.encoder_distance_mm(1000))

    def test_distance_computes_once_calibrated(self):
        real_ppr, real_dia = cfg.ENCODER_PULSES_PER_REV, cfg.WHEEL_DIAMETER_MM
        cfg.ENCODER_PULSES_PER_REV, cfg.WHEEL_DIAMETER_MM = 1980, 60.0
        try:
            mm = hw.encoder_distance_mm(1980)      # exactly one revolution
            self.assertAlmostEqual(mm, 3.14159 * 60.0, delta=0.1)
        finally:
            cfg.ENCODER_PULSES_PER_REV, cfg.WHEEL_DIAMETER_MM = real_ppr, real_dia


class NetworkDisconnectTests(unittest.TestCase):

    def test_socket_disconnect_stops_motors_immediately(self):
        import rover_network as net
        hw.execute_command('FORWARD', speed=100)
        net.disconnect()                 # the @sio.event handler
        self.assertEqual(cfg.current_command, 'STOP')
        self.assertTrue(is_physically_stopped())


if __name__ == '__main__':
    unittest.main(verbosity=2)