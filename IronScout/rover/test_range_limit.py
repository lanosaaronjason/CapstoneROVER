"""
test_range_limit.py — Automated tests for the IronScout Wi-Fi range limit
==========================================================================
Runs on any machine (no Raspberry Pi needed). Uses the same fake RPi.GPIO
and fake smbus2 as test_motor_deadman.py, so the tests check the real
motor outputs the Hiwonder board would receive.

Near the edge of Wi-Fi range (1 of 5 bars, or Wi-Fi quality <= 20%) the
rover must refuse to drive forward, while reverse and turns still work.

Updated for the tracked chassis: the assertions moved from L298N direction
pins to signed I2C channel outputs. The range-limit logic itself is
untouched by the driver migration, which these tests confirm.

Run from the rover/ folder:
    python3 -m unittest test_range_limit -v
"""

import threading
import unittest
from unittest import mock

# Importing the deadman tests installs the fake RPi.GPIO and smbus2 before
# rover_hardware is imported, and gives us its output helpers.
from test_motor_deadman import (is_physically_stopped, motor_outputs,
                                expected_outputs)
import rover_config as cfg          # noqa: E402
import rover_hardware as hw         # noqa: E402
import rover_network as net         # noqa: E402

# Latency (ms) that maps to each bar count in rover_network._LATENCY_BARS.
LATENCY_FOR_BARS = {5: 30, 4: 80, 3: 150, 2: 300, 1: 600}


def setUpModule():
    cfg.running = True
    hw.setup_motors()
    hw.setup_gpio()


def run_network_thread(readings):
    """Run network_thread over scripted (bars, quality_pct) readings.

    Returns cfg.network_blocked as it stood after each reading."""
    states = []
    calls = {'i': 0}

    def fake_latency():
        i = calls['i']
        if i > 0:
            states.append(cfg.network_blocked)   # result of reading i-1
        if i >= len(readings):
            cfg.running = False
            return LATENCY_FOR_BARS[readings[-1][0]]
        calls['i'] += 1
        return LATENCY_FOR_BARS[readings[i][0]]

    def fake_wifi():
        quality = readings[calls['i'] - 1][1]
        return None if quality is None else {'quality_pct': quality, 'signal_dbm': -60.0}

    cfg.running = True
    cfg.mission_ready.set()
    with mock.patch.object(net, 'measure_link_latency', fake_latency), \
         mock.patch.object(net, 'read_wifi_context', fake_wifi), \
         mock.patch.object(net, 'emit_network_status', lambda payload: None), \
         mock.patch.object(cfg, 'NETWORK_INTERVAL', 0):
        t = threading.Thread(target=net.network_thread, daemon=True)
        t.start()
        t.join(timeout=10)
    cfg.running = True
    return states


class RangeLimitStateTests(unittest.TestCase):

    def test_classifies_readings(self):
        s = net._range_limit_state
        self.assertEqual(s(1, None), 'limit')    # 1 bar ≈ 80% of range used
        self.assertEqual(s(0, None), 'limit')    # almost / fully disconnected
        self.assertEqual(s(5, 15.0), 'limit')    # Wi-Fi quality <= 20%
        self.assertEqual(s(3, 50.0), 'clear')
        self.assertEqual(s(5, None), 'clear')
        self.assertIsNone(s(2, 50.0))            # in between: keep current state
        self.assertIsNone(s(5, 25.0))


class RangeLimitThreadTests(unittest.TestCase):

    def setUp(self):
        cfg.network_blocked = False
        hw.execute_command('STOP', speed=0)

    def test_locks_after_two_weak_readings_and_unlocks_after_recovery(self):
        states = run_network_thread([
            (5, None), (1, None),     # one weak reading: not yet confirmed
            (1, None),                # confirmed -> lock
            (2, None), (2, None),     # in between -> stays locked
            (3, None),                # first good reading: not yet confirmed
            (4, None),                # confirmed -> unlock
        ])
        self.assertEqual(states, [False, False, True, True, True, True, False])

    def test_low_wifi_quality_locks_even_with_good_latency(self):
        states = run_network_thread([(5, 18.0), (5, 18.0)])
        self.assertEqual(states, [False, True])

    def test_single_slow_ping_does_not_lock(self):
        states = run_network_thread([(5, None), (1, None), (5, None), (1, None)])
        self.assertEqual(states, [False, False, False, False])

    def test_lock_stops_a_rover_that_is_driving_forward(self):
        hw.execute_command('FORWARD', speed=80)
        self.assertFalse(is_physically_stopped())
        run_network_thread([(1, None), (1, None)])
        self.assertTrue(cfg.network_blocked)
        self.assertTrue(is_physically_stopped())


class RangeLimitCommandTests(unittest.TestCase):

    def setUp(self):
        cfg.network_blocked = True
        cfg.obstacle_blocked = False
        hw.execute_command('STOP', speed=0)

    def tearDown(self):
        cfg.network_blocked = False
        hw.execute_command('STOP', speed=0)

    def test_forward_commands_are_refused(self):
        for cmd in net.FORWARD_COMMANDS:
            net.on_command({'command': cmd, 'speed': 80})
            self.assertTrue(is_physically_stopped(), cmd)

    def test_reverse_and_turns_still_work(self):
        for cmd in ('BACKWARD', 'BACKWARD_LEFT', 'BACKWARD_RIGHT', 'LEFT', 'RIGHT'):
            net.on_command({'command': cmd, 'speed': 80})
            self.assertEqual(motor_outputs(), expected_outputs(cmd, 80), cmd)

    def test_forward_works_again_once_unlocked(self):
        cfg.network_blocked = False
        net.on_command({'command': 'FORWARD', 'speed': 80})
        self.assertEqual(motor_outputs(), expected_outputs('FORWARD', 80))


if __name__ == '__main__':
    unittest.main()