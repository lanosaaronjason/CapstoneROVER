"""
test_servo.py — Automated tests for the pan/tilt camera servo smoothing
=========================================================================
Runs on any machine (no Raspberry Pi needed). Uses the same fake RPi.GPIO
and fake smbus2 as test_motor_deadman.py.

The camera used to jitter on missions because every 1.5° joystick step
sent pulses for 0.1 s and then cut the signal, so the servo started and
stopped ~10 times a second and went loose between steps. These tests pin
the replacement: ease toward the target, keep the signal on, and (on
software PWM only) release it once the camera has been still a while.

Run from the rover/ folder:
    python3 -m unittest test_servo -v
"""

import os
import tempfile
import unittest

# Importing the deadman tests installs the fake RPi.GPIO and smbus2 before
# rover_hardware is imported.
import test_motor_deadman  # noqa: F401
import rover_config as cfg          # noqa: E402
import rover_hardware as hw         # noqa: E402


class _RecordingServo:
    """Stands in for _HardwarePwmServo / _SoftServo and records every call."""
    def __init__(self, holds):
        self.holds = holds
        self.writes = []
        self.releases = 0

    def write(self, angle):
        self.writes.append(angle)

    def release(self):
        self.releases += 1


class ServoAxisTests(unittest.TestCase):

    def test_first_update_goes_straight_to_target(self):
        # The real position is unknown at boot, so there is nothing to ease from.
        servo = _RecordingServo(holds=True)
        axis = hw._ServoAxis(servo)
        axis.update(90, max_step=0.5, now=0.0)
        self.assertEqual(servo.writes, [90.0])

    def test_eases_toward_target_and_lands_exactly(self):
        servo = _RecordingServo(holds=True)
        axis = hw._ServoAxis(servo)
        axis.update(90, max_step=0.5, now=0.0)
        for i in range(1, 10):
            axis.update(91.5, max_step=0.5, now=i * 0.02)
        self.assertEqual(servo.writes, [90.0, 90.5, 91.0, 91.5])

    def test_no_writes_while_target_unchanged(self):
        # Re-sending the same pulse width is pointless and, on software PWM,
        # restarts the pulse train — one source of the old twitching.
        servo = _RecordingServo(holds=True)
        axis = hw._ServoAxis(servo)
        axis.update(45, max_step=0.5, now=0.0)
        for i in range(1, 50):
            axis.update(45, max_step=0.5, now=i * 0.02)
        self.assertEqual(servo.writes, [45.0])

    def test_hardware_timed_servo_holds_signal(self):
        servo = _RecordingServo(holds=True)
        axis = hw._ServoAxis(servo)
        for i in range(500):                       # 10 s still
            axis.update(90, max_step=0.5, now=i * 0.02)
        self.assertEqual(servo.releases, 0)

    def test_software_servo_not_released_while_moving(self):
        # The old bug: the signal was cut 0.1 s after every step.
        servo = _RecordingServo(holds=False)
        axis = hw._ServoAxis(servo)
        target = 90.0
        for i in range(100):                       # 2 s of joystick held
            if i % 4 == 0:                         # +1.5° every 80 ms
                target += 1.5
            axis.update(target, max_step=0.5, now=i * 0.02)
        self.assertEqual(servo.releases, 0)

    def test_software_servo_released_once_after_going_still(self):
        servo = _RecordingServo(holds=False)
        axis = hw._ServoAxis(servo)
        axis.update(90, max_step=0.5, now=0.0)
        t = 0.0
        while t < cfg.SERVO_RELEASE_S + 1.0:
            t += 0.02
            axis.update(90, max_step=0.5, now=t)
        self.assertEqual(servo.releases, 1)

    def test_software_servo_reengages_after_release(self):
        servo = _RecordingServo(holds=False)
        axis = hw._ServoAxis(servo)
        axis.update(90, max_step=0.5, now=0.0)
        axis.update(90, max_step=0.5, now=cfg.SERVO_RELEASE_S + 0.1)
        self.assertEqual(servo.releases, 1)
        axis.update(92, max_step=0.5, now=cfg.SERVO_RELEASE_S + 0.2)
        self.assertEqual(servo.writes[-1], 90.5)

    def test_target_clamped_to_servo_range(self):
        servo = _RecordingServo(holds=True)
        axis = hw._ServoAxis(servo)
        axis.update(250, max_step=0.5, now=0.0)
        self.assertEqual(servo.writes, [180.0])

    def test_missing_servo_is_a_no_op(self):
        hw._ServoAxis(None).update(90, max_step=0.5, now=0.0)

    def test_setup_gpio_falls_back_to_software_pwm(self):
        # No hardware PWM on a test machine: setup must still return working servos.
        pan, tilt = hw.setup_gpio()
        self.assertIsInstance(pan, hw._SoftServo)
        self.assertIsInstance(tilt, hw._SoftServo)
        pan.write(90)
        self.assertAlmostEqual(pan.pwm.duty, 7.5)   # 1500 µs of a 20 ms frame


class HardwarePwmServoTests(unittest.TestCase):
    """Drive the sysfs servo against a fake /sys/class/pwm tree."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # The chip is found by its controller's name in its real path, as on
        # a Pi 4 (/sys/devices/platform/soc/fe20c000.pwm/pwm/pwmchip0).
        self.sysfs = os.path.join(self.tmp.name, "fe20c000.pwm")
        self.chip = os.path.join(self.sysfs, "pwmchip0")
        for ch in (0, 1):   # as if export had already created the channels
            os.makedirs(os.path.join(self.chip, f"pwm{ch}"))
        self._orig = hw.PWM_SYSFS
        hw.PWM_SYSFS = self.sysfs

    def tearDown(self):
        hw.PWM_SYSFS = self._orig
        self.tmp.cleanup()

    def read(self, ch, name):
        with open(os.path.join(self.chip, f"pwm{ch}", name)) as f:
            return f.read()

    def test_finds_the_chip_for_gpio12_13(self):
        self.assertEqual(hw._find_pwm_chip(), self.chip)

    def test_no_chip_raises_with_the_fix(self):
        hw.PWM_SYSFS = os.path.join(self.tmp.name, "missing")
        with self.assertRaises(RuntimeError) as ctx:
            hw._find_pwm_chip()
        self.assertIn("dtoverlay=pwm-2chan", str(ctx.exception))

    def test_starts_at_50hz_with_no_pulses(self):
        hw._HardwarePwmServo(self.chip, 13)
        self.assertEqual(self.read(1, "period"), "20000000")   # 20 ms in ns
        self.assertEqual(self.read(1, "duty_cycle"), "0")
        self.assertEqual(self.read(1, "enable"), "1")

    def test_write_sets_pulse_width_in_ns(self):
        servo = hw._HardwarePwmServo(self.chip, 12)
        servo.write(90)
        self.assertEqual(self.read(0, "duty_cycle"), "1500000")
        servo.write(0)
        self.assertEqual(self.read(0, "duty_cycle"), str(cfg.SERVO_MIN_US * 1000))

    def test_stop_disables_output(self):
        servo = hw._HardwarePwmServo(self.chip, 12)
        servo.write(90)
        servo.stop()
        self.assertEqual(self.read(0, "duty_cycle"), "0")
        self.assertEqual(self.read(0, "enable"), "0")

    def test_hardware_servo_holds(self):
        self.assertTrue(hw._HardwarePwmServo.holds)


if __name__ == "__main__":
    unittest.main(verbosity=2)
