"""Socket.IO: low-light toggle and flashlight relay (server side), using
Flask-SocketIO's test clients on a temp database."""

import unittest

import app_harness as h

main = h.main
received = h.received


def _start_mission():
    conn = main.get_db()
    conn.execute("UPDATE Missions SET Status='Completed' WHERE Status='Active'")
    cur = conn.execute(
        "INSERT INTO Missions (Rover_ID, Operator_ID, Location, StartTime, Status) "
        "VALUES (1, ?, 'Test site', '2026-11-30 10:00:00', 'Active')", (h.operator_id(),))
    conn.commit()
    conn.close()
    main._active_mission_id = cur.lastrowid
    main.release_control()
    return cur.lastrowid


class LowLight(unittest.TestCase):
    def setUp(self):
        main.low_light_enabled = False
        self.a = h.operator_socket('A')
        self.b = h.operator_socket('B')
        for s in (self.a, self.b):
            s.emit('join_browser', {})
            s.get_received()

    def tearDown(self):
        for s in (self.a, self.b):
            s.disconnect()
        main.low_light_enabled = False

    def test_toggle_reaches_every_page(self):
        self.a.emit('set_low_light', {'enabled': True})
        self.assertTrue(main.low_light_enabled)
        self.assertEqual(received(self.a, 'low_light_status'), [{'enabled': True}])
        self.assertEqual(received(self.b, 'low_light_status'), [{'enabled': True}])
        self.b.emit('set_low_light', {'enabled': False})
        self.assertFalse(main.low_light_enabled)
        self.assertEqual(received(self.a, 'low_light_status'), [{'enabled': False}])

    def test_new_or_reloaded_page_gets_current_state(self):
        self.a.emit('set_low_light', {'enabled': True})
        c = h.operator_socket('C')
        c.emit('join_browser', {})
        self.assertEqual(received(c, 'low_light_status'), [{'enabled': True}])
        c.disconnect()

    def test_only_true_switches_on(self):
        for junk in ({'enabled': 'yes'}, {'enabled': 1}, 'on', None):
            self.a.emit('set_low_light', junk)
            self.assertFalse(main.low_light_enabled, junk)

    def test_rover_cannot_toggle(self):
        r = h.rover_socket()
        r.emit('set_low_light', {'enabled': True})
        self.assertFalse(main.low_light_enabled)
        r.disconnect()


class Flashlight(unittest.TestCase):
    def setUp(self):
        self.mid = _start_mission()
        self.rover = h.rover_socket()
        self.rover.emit('join_rover', {})
        self.rover.emit('flashlight_state', {'available': True, 'on': False})
        self.driver = h.operator_socket('Driver')
        self.viewer = h.operator_socket('Viewer')
        for s in (self.driver, self.viewer):
            s.emit('join_browser', {})
        self.driver.emit('take_control', {'mission_id': self.mid})
        for s in (self.rover, self.driver, self.viewer):
            s.get_received()

    def tearDown(self):
        for s in (self.rover, self.driver, self.viewer):
            if s.is_connected():
                s.disconnect()
        main._active_mission_id = None
        main.release_control()
        main.flashlight_state = {'available': False, 'on': False}

    def to_rover(self):
        return received(self.rover, 'flashlight')

    def test_driver_can_switch(self):
        self.driver.emit('set_flashlight', {'on': True, 'mission_id': self.mid})
        self.assertEqual(self.to_rover(), [{'on': True}])
        # Pages follow what the rover reports, not the request.
        self.rover.emit('flashlight_state', {'available': True, 'on': True})
        self.assertEqual(received(self.viewer, 'flashlight_status'), [{'available': True, 'on': True}])
        self.driver.emit('set_flashlight', {'on': False, 'mission_id': self.mid})
        self.assertEqual(self.to_rover(), [{'on': False}])

    def test_non_driver_is_refused(self):
        self.viewer.emit('set_flashlight', {'on': True, 'mission_id': self.mid})
        self.assertEqual(self.to_rover(), [])
        denied = received(self.viewer, 'control_denied')
        self.assertEqual(len(denied), 1)
        self.assertEqual(denied[0]['holder'], 'Driver (computer)')

    def test_nobody_driving_is_refused(self):
        self.driver.emit('release_control', {})
        self.rover.get_received()
        self.driver.emit('set_flashlight', {'on': True, 'mission_id': self.mid})
        self.assertEqual(self.to_rover(), [])

    def test_stale_page_cannot_switch_on(self):
        self.driver.emit('set_flashlight', {'on': True, 'mission_id': self.mid + 1000})
        self.assertEqual(self.to_rover(), [])

    def test_not_available_is_not_sent(self):
        self.rover.emit('flashlight_state', {'available': False, 'on': False})
        self.driver.get_received()
        self.driver.emit('set_flashlight', {'on': True, 'mission_id': self.mid})
        self.assertEqual(self.to_rover(), [])
        self.assertEqual(received(self.driver, 'flashlight_status'), [{'available': False, 'on': False}])

    def test_off_on_estop(self):
        self.viewer.emit('emergency_stop', {})          # any page may E-STOP
        self.assertIn({'on': False}, self.to_rover())

    def test_off_when_driver_disconnects(self):
        self.driver.disconnect()
        self.assertIn({'on': False}, self.to_rover())

    def test_viewer_disconnect_leaves_light_alone(self):
        self.viewer.disconnect()
        self.assertEqual(self.to_rover(), [])

    def test_off_when_mission_ends(self):
        r = h.logged_in_client().post(f'/api/missions/{self.mid}/end',
                                      headers={'Origin': 'http://localhost'})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertIn({'on': False}, self.to_rover())

    def test_page_gets_state_on_join_and_rover_loss(self):
        c = h.operator_socket('C')
        c.emit('join_browser', {})
        self.assertEqual(received(c, 'flashlight_status'), [{'available': True, 'on': False}])
        self.rover.disconnect()
        self.assertEqual(received(c, 'flashlight_status'), [{'available': False, 'on': False}])
        c.disconnect()

    def test_only_rover_reports_state(self):
        self.viewer.emit('flashlight_state', {'available': True, 'on': True})
        self.assertFalse(main.flashlight_state['on'])


if __name__ == '__main__':
    unittest.main()
