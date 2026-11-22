"""
test_thread_recovery.py — The rover's background threads must recover
======================================================================
Runs on any machine (no Raspberry Pi needed), with the same fake RPi.GPIO
and smbus2 as test_motor_deadman.py.

Covers three ways the rover used to need a restart:
  - one failed I2C STOP ended the sensor or network thread for good;
  - a laptop found on a new address was never reconnected to;
  - a motor board that did not answer at boot was never tried again.

Run from the rover/ folder:
    python3 -m unittest test_thread_recovery -v
"""

import threading
import unittest
from unittest import mock

# Importing the range-limit tests' helper installs the fake hardware first.
from test_range_limit import run_network_thread
import rover_config as cfg          # noqa: E402
import rover_hardware as hw         # noqa: E402
import rover_motor_driver as motordrv   # noqa: E402
import rover_network as net         # noqa: E402


def setUpModule():
    cfg.running = True
    hw.setup_motors()
    hw.setup_gpio()


def _failing_stop_once():
    """An execute_command stand-in whose first call fails like a NACKed
    I2C write (FAULT recorded, error raised); later calls are the real one."""
    real = hw.execute_command
    calls = {'n': 0}

    def fake(cmd, speed=80, curve=1.0):
        calls['n'] += 1
        if calls['n'] == 1:
            cfg.current_command = 'FAULT'
            raise OSError(121, "simulated I2C NACK")
        return real(cmd, speed=speed, curve=curve)

    return fake


class SensorThreadRecoveryTests(unittest.TestCase):

    def setUp(self):
        cfg.running = True
        cfg.obstacle_logged = False
        hw.execute_command('STOP', speed=0)
        self.addCleanup(setattr, cfg, 'running', True)
        self.addCleanup(setattr, cfg, 'obstacle_blocked', False)
        self.addCleanup(setattr, cfg, 'obstacle_logged', False)
        self.addCleanup(hw.execute_command, 'STOP', 0)

    def test_sensor_thread_survives_a_failed_stop(self):
        sent = []

        def emit(sensor_type, value, alert=False):
            sent.append((sensor_type, alert))
            cfg.running = False          # one reading delivered: test over

        hw.execute_command('FORWARD', speed=50)
        cfg.mission_ready.set()
        with mock.patch.object(hw, 'read_ultrasonic', lambda: 5.0), \
             mock.patch.object(hw, 'execute_command', _failing_stop_once()), \
             mock.patch.object(cfg, 'BATTERY_MONITORED', False), \
             mock.patch.object(cfg, 'TELE_INTERVAL', 0):
            t = threading.Thread(target=hw.sensor_thread, args=(None, emit),
                                 daemon=True)
            t.start()
            t.join(timeout=10)

        self.assertFalse(t.is_alive())
        # The thread came back after the failed STOP and reported the obstacle.
        self.assertEqual(sent, [('Ultrasonic', True)])


class NetworkThreadRecoveryTests(unittest.TestCase):

    def setUp(self):
        cfg.network_blocked = False
        hw.execute_command('STOP', speed=0)
        self.addCleanup(setattr, cfg, 'network_blocked', False)
        self.addCleanup(hw.execute_command, 'STOP', 0)

    def test_range_lock_releases_after_a_failed_stop(self):
        hw.execute_command('FORWARD', speed=50)
        with mock.patch.object(net, 'execute_command', _failing_stop_once()):
            states = run_network_thread([(1, None), (1, None),
                                         (5, None), (5, None)])
        # Locked on the second weak reading (where the STOP failed), then
        # released by two good ones — the thread used to die at the lock.
        self.assertEqual(states, [False, True, True, False])


class ServerAddressChangeTests(unittest.TestCase):

    def _beacon(self, ip, nonce):
        sig = net._beacon_signature('SERVER', ip, '5000', nonce)
        return f"{cfg.SERVER_BEACON}:{ip}:5000:{sig}".encode()

    def test_new_server_address_reaches_the_socket_client(self):
        was_set = cfg.server_discovered.is_set()
        self.addCleanup(setattr, cfg, 'SERVER_URL', cfg.SERVER_URL)
        self.addCleanup(setattr, net.sio, 'connection_url',
                        getattr(net.sio, 'connection_url', None))
        if not was_set:
            self.addCleanup(cfg.server_discovered.clear)

        with mock.patch.object(cfg, 'ROVER_AUTH_TOKEN', 'test-token'):
            self.assertTrue(net._handle_server_beacon(
                self._beacon('10.0.0.5', 'n1'), ['n1']))
            self.assertEqual(net.sio.connection_url, 'http://10.0.0.5:5000')

            self.assertTrue(net._handle_server_beacon(
                self._beacon('10.0.0.9', 'n2'), ['n2']))

        self.assertEqual(cfg.SERVER_URL, 'http://10.0.0.9:5000')
        # The address the Socket.IO client uses for its reconnect attempts.
        self.assertEqual(net.sio.connection_url, 'http://10.0.0.9:5000')


class MotorBoardRetryTests(unittest.TestCase):

    def setUp(self):
        cfg.running = True
        self.addCleanup(hw.setup_motors)     # put a connected driver back

    def _run(self, driver):
        sent = []
        with mock.patch.object(hw, 'MOTOR_RETRY_S', 0.01):
            t = threading.Thread(
                target=hw.motor_reconnect_thread,
                args=(lambda sensor, value, alert=False: sent.append((sensor, value)),),
                daemon=True)
            t.start()
            t.join(timeout=10)
        self.assertFalse(t.is_alive())
        return sent

    def test_missing_board_is_retried_until_it_answers(self):
        driver = motordrv.HiwonderMotorDriver()      # never connected
        hw.setup_motors(driver=driver)
        self.assertFalse(cfg.BATTERY_MONITORED)

        real_bus = motordrv.smbus2.SMBus
        attempts = {'n': 0}

        def flaky_bus(bus_num):
            attempts['n'] += 1
            if attempts['n'] == 1:
                raise OSError(121, "board not answering")
            return real_bus(bus_num)

        with mock.patch.object(motordrv.smbus2, 'SMBus', flaky_bus):
            sent = self._run(driver)

        self.assertEqual(sent, [('MotorDriver', 0), ('MotorDriver', 1)])
        self.assertTrue(driver.available)
        self.assertTrue(cfg.BATTERY_MONITORED)
        self.assertEqual(driver.last_outputs, (0, 0, 0, 0))   # starts stopped

    def test_a_board_that_answered_at_boot_is_left_alone(self):
        driver = hw.setup_motors()
        self.assertTrue(driver.available)
        self.assertEqual(self._run(driver), [])


if __name__ == "__main__":
    unittest.main()
