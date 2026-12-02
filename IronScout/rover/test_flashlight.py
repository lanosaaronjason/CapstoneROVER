"""
test_flashlight.py — flashlight driver and its automatic switch-offs
====================================================================
Runs on any machine: reuses the fake RPi.GPIO / smbus2 from
test_motor_deadman, so the pin levels checked here are what the real GPIO
would have been told.

Run from the rover/ folder:
    python -m pytest test_flashlight.py -v
"""

import contextlib
import io
import threading
import time
import unittest
from unittest import mock

# Must come first: installs the fake hardware modules and gives the helpers.
# setUpModule brings the fake motor board up when this file runs on its own.
from test_motor_deadman import TRIP_WAIT, fake_gpio, is_physically_stopped, setUpModule  # noqa: F401
import rover_config as cfg          # noqa: E402
import rover_hardware as hw         # noqa: E402
import rover_network as net         # noqa: E402

PIN = 26


class _FlashlightCase(unittest.TestCase):
    def setUp(self):
        self._saved = (cfg.FLASHLIGHT_PIN, cfg.FLASHLIGHT_ACTIVE_HIGH)
        hw._flashlight_warned = False
        hw.set_flashlight_listener(None)

    def tearDown(self):
        cfg.FLASHLIGHT_PIN, cfg.FLASHLIGHT_ACTIVE_HIGH = self._saved
        hw.set_flashlight_listener(net.emit_flashlight_state)
        hw.setup_flashlight()

    def configure(self, pin=PIN, active_high=True):
        cfg.FLASHLIGHT_PIN, cfg.FLASHLIGHT_ACTIVE_HIGH = pin, active_high
        fake_gpio.pins.pop(pin, None)
        return hw.setup_flashlight()


class NotWired(_FlashlightCase):
    def test_no_pin_means_not_available_and_logged_once(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertFalse(self.configure(pin=None))
            for _ in range(5):
                self.assertFalse(hw.set_flashlight(True))
            hw.set_flashlight(False)
        self.assertFalse(hw.flashlight_available())
        self.assertFalse(cfg.flashlight_on)
        self.assertEqual(out.getvalue().count('Flashlight not available'), 1, out.getvalue())
        self.assertIn('FLASHLIGHT_PIN is not set', out.getvalue())

    def test_pin_already_used_is_refused(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertFalse(self.configure(pin=cfg.US_TRIG))
        self.assertIn('ultrasonic TRIG', out.getvalue())
        self.assertFalse(hw.set_flashlight(True))

    def test_off_never_raises_when_unavailable(self):
        self.configure(pin=None)
        self.assertFalse(hw.set_flashlight(False))


class Wired(_FlashlightCase):
    def test_starts_off_active_high(self):
        self.assertTrue(self.configure())
        self.assertEqual(fake_gpio.pins[PIN], 0)
        self.assertTrue(hw.flashlight_available())

    def test_on_off_active_high(self):
        self.configure()
        self.assertTrue(hw.set_flashlight(True))
        self.assertEqual((fake_gpio.pins[PIN], cfg.flashlight_on), (1, True))
        self.assertFalse(hw.set_flashlight(False))
        self.assertEqual((fake_gpio.pins[PIN], cfg.flashlight_on), (0, False))

    def test_active_low_relay(self):
        self.configure(active_high=False)
        self.assertEqual(fake_gpio.pins[PIN], 1, "off must be HIGH for an active-low relay")
        hw.set_flashlight(True)
        self.assertEqual(fake_gpio.pins[PIN], 0)

    def test_gpio_error_is_contained(self):
        self.configure()
        with mock.patch.object(fake_gpio, 'output', side_effect=RuntimeError('bus')), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(hw.set_flashlight(True))     # stays in its old state
        self.assertFalse(cfg.flashlight_on)

    def test_listener_runs_on_change_only(self):
        self.configure()
        calls = []
        done = threading.Event()
        hw.set_flashlight_listener(lambda: (calls.append(cfg.flashlight_on), done.set()))
        hw.set_flashlight(True)
        self.assertTrue(done.wait(1))
        done.clear()
        hw.set_flashlight(True)            # no change: no report
        self.assertFalse(done.wait(0.2))
        self.assertEqual(calls, [True])

    def test_slow_listener_does_not_block_the_caller(self):
        self.configure()
        hw.set_flashlight_listener(lambda: time.sleep(2))
        t0 = time.monotonic()
        hw.set_flashlight(True)
        self.assertLess(time.monotonic() - t0, 0.2)


class AutomaticOff(_FlashlightCase):
    """The light goes off when the deadman trips, the server link drops,
    or the mission ends."""

    @classmethod
    def setUpClass(cls):
        cfg.running = True
        threading.Thread(target=hw.motor_watchdog_thread, daemon=True).start()

    def setUp(self):
        super().setUp()
        hw.execute_command('STOP', speed=0)
        self.configure()
        hw.set_flashlight(True)
        self.assertTrue(cfg.flashlight_on)

    def test_deadman_trip_stops_motors_then_light(self):
        hw.execute_command('FORWARD', speed=60)
        time.sleep(TRIP_WAIT)
        self.assertTrue(is_physically_stopped())
        self.assertFalse(cfg.flashlight_on)
        self.assertEqual(fake_gpio.pins[PIN], 0)

    def test_deadman_still_stops_if_flashlight_fails(self):
        hw.execute_command('FORWARD', speed=60)
        with mock.patch.object(fake_gpio, 'output', side_effect=RuntimeError('bus')), \
             contextlib.redirect_stdout(io.StringIO()):
            time.sleep(TRIP_WAIT)
        self.assertTrue(is_physically_stopped())

    def test_server_disconnect(self):
        with contextlib.redirect_stdout(io.StringIO()):
            net.disconnect()
        self.assertFalse(cfg.flashlight_on)

    def test_mission_ended(self):
        cfg.MISSION_ID = 7
        with mock.patch.object(net.threading, 'Thread'), \
             contextlib.redirect_stdout(io.StringIO()):
            net.on_mission_ended({'mission_id': 7})
        self.assertFalse(cfg.flashlight_on)
        self.assertIsNone(cfg.MISSION_ID)

    def test_other_missions_end_does_not_switch_off(self):
        cfg.MISSION_ID = 7
        net.on_mission_ended({'mission_id': 6})
        self.assertTrue(cfg.flashlight_on)
        cfg.MISSION_ID = None


class ServerEvents(_FlashlightCase):
    def test_flashlight_event_switches(self):
        self.configure()
        net.on_flashlight({'on': True})
        self.assertTrue(cfg.flashlight_on)
        net.on_flashlight({'on': False})
        self.assertFalse(cfg.flashlight_on)

    def test_malformed_event_means_off(self):
        self.configure()
        hw.set_flashlight(True)
        net.on_flashlight('on')
        self.assertFalse(cfg.flashlight_on)

    def test_unavailable_reply_tells_the_server(self):
        self.configure(pin=None)
        sent = []
        with mock.patch.object(net.sio, 'emit', lambda ev, data: sent.append((ev, data))), \
             mock.patch.object(net.sio, 'connected', True), \
             contextlib.redirect_stdout(io.StringIO()):
            net.on_flashlight({'on': True})
        self.assertEqual(sent, [('flashlight_state', {'available': False, 'on': False})])


if __name__ == '__main__':
    unittest.main()
