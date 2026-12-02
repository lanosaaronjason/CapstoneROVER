"""Socket.IO event registration for the IronScout Flask app.

Authentication model
---------------------
Every other transport in this app is already gated by a login (see
web_routes.py's @login_required), but Socket.IO events are a separate
channel and previously had no check at all — any device on the network
could emit 'control_command' and drive the rover, or emit fake 'telemetry'
and write bogus rows into SensorData.

Two kinds of connections use this socket, and each proves itself
differently:
  - operator : a browser with a logged-in Flask session (session cookie,
               same as the HTTP routes — no new login system needed).
  - rover    : the physical rover, which has no human operator session to
               reuse, so it presents a shared token instead (see
               ROVER_AUTH_TOKEN in app.py / rover_config.py).

Role is decided once, at the Socket.IO handshake ('connect'), and stored
server-side keyed by request.sid. Every event handler below re-checks that
stored role before doing anything — an unauthenticated connection is
rejected outright at handshake time (so it never reaches a handler at
all), and an authenticated-but-wrong-role connection (e.g. a browser
trying to send 'telemetry') is silently ignored.
"""

from flask import request, session
from flask_socketio import join_room
import hmac
import re
import sqlite3
import threading
import time


def register_socket_handlers(main):
    """Wire up all Socket.IO event handlers onto the Flask-SocketIO instance.

    main : the app.py module object, passed explicitly by the caller
           (app.py itself does `register_socket_handlers(sys.modules[__name__])`)
           rather than this function guessing via `import __main__` — see
           the matching docstring in web_routes.py's register_routes()
           for the full reasoning; same fix, same file pair.
    """
    socketio         = main.socketio
    ROVER_AUTH_TOKEN = main.ROVER_AUTH_TOKEN
    socket_roles     = main.socket_roles   # sid -> 'operator' | 'rover'
    socket_operators = main.socket_operators  # sid -> (operator_id, login_id)

    def _role():
        return socket_roles.get(request.sid)

    def disconnect_operator_sockets(operator_id=None, login_id=None):
        """Close live operator connections — called by the HTTP routes on
        logout (one browser's login_id) and on account deletion (every
        connection of that operator_id). A socket's role is fixed at
        connect, so this is the only way an open Monitor page loses it.
        The page's own 'disconnect' handler then releases its controls."""
        for sid, (op, login) in list(socket_operators.items()):
            if (login_id is not None and login == login_id) or \
               (operator_id is not None and op == operator_id):
                socketio.server.disconnect(sid, namespace='/')

    main.disconnect_operator_sockets = disconnect_operator_sockets

    # ─────────────────────────────────────────────────────────────────────
    # Driving control — one device drives at a time
    # ─────────────────────────────────────────────────────────────────────
    # Without this, every open Monitor page (laptop + phone) could drive at
    # once and the rover got both pages' commands interleaved. Rules:
    #   - the first page to send a motion command while nobody has control
    #     takes it automatically;
    #   - any page on the active mission can take control in one tap — the
    #     rover is stopped first, so the previous driver's last command
    #     can't keep it rolling;
    #   - commands from a page without control are dropped, STOP included,
    #     so a viewer releasing its joystick can't keep halting the driver.
    #     "Take control" is the one-tap way for any page to stop the rover;
    #   - control is released (and the rover stopped) when the driving page
    #     disconnects, and cleared when a mission starts or ends.
    #   - E-STOP (any page, any time) stops the rover, revokes control and
    #     LATCHES: nobody can take control automatically afterwards, or the
    #     driver's joystick — still sending every 80 ms — would restart the
    #     rover at once. Someone must tap "Take control" deliberately.
    control      = {'sid': None, 'label': None, 'estop': False, 'estop_by': None}
    control_lock = threading.Lock()
    socket_labels = {}          # sid -> "Name (phone|computer)" for display
    _last_denied  = {}          # sid -> monotonic time of last denial notice

    def _control_payload():
        return {'holder_sid': control['sid'], 'holder': control['label'],
                'estop': control['estop'], 'estop_by': control['estop_by']}

    def _broadcast_control():
        socketio.emit('control_status', _control_payload(), to=main.BROWSER_ROOM)

    def _stop_rover():
        socketio.emit('rover_command', {'command': 'STOP', 'speed': 0, 'curve': 1.0},
                      to=main.ROVER_ROOM)

    def _may_send(is_stop):
        """Return True if this socket may send this command now, taking
        control automatically for a motion command when nobody has it."""
        sid = request.sid
        claimed = False
        with control_lock:
            holder = control['sid']
            if holder == sid:
                return True
            if holder is None:
                if is_stop:
                    return True
                if control['estop']:
                    # Latched by E-STOP: no automatic take-over (see above).
                    now = time.monotonic()
                    if now - _last_denied.get(sid, 0) > 1.0:
                        _last_denied[sid] = now
                        socketio.emit('control_denied', {'holder': None, 'estop': True}, to=sid)
                    return False
                control['sid'], control['label'] = sid, socket_labels.get(sid, 'Operator')
                claimed = True
        if claimed:
            _broadcast_control()
            return True
        if not is_stop:
            # Tell this page once a second at most that someone else drives
            # (motion commands arrive every 80 ms while a control is held).
            now = time.monotonic()
            if now - _last_denied.get(sid, 0) > 1.0:
                _last_denied[sid] = now
                socketio.emit('control_denied', {'holder': control['label']}, to=sid)
        return False

    def release_control():
        """Clear driving control — called when a mission starts or ends."""
        with control_lock:
            had = control['sid'] is not None or control['estop']
            control.update(sid=None, label=None, estop=False, estop_by=None)
        if had:
            _broadcast_control()

    main.release_control = release_control

    # ─────────────────────────────────────────────────────────────────────
    # Flashlight and low-light enhancement
    # ─────────────────────────────────────────────────────────────────────
    # The flashlight is switched on the rover; the server only relays, and
    # shows every page what the rover last reported (main.flashlight_state).
    # It goes off on E-STOP, when the driving page disconnects and when the
    # mission ends. The rover also switches it off by itself on a deadman
    # trip, a lost server link and mission end, so it never depends on this
    # server alone.

    def _broadcast_flashlight(to=None):
        socketio.emit('flashlight_status', dict(main.flashlight_state),
                      to=to or main.BROWSER_ROOM)

    def flashlight_off(reason):
        """Tell the rover to switch the light off. Sent even when the last
        report said off: a report can be lost, an extra OFF costs nothing."""
        socketio.emit('flashlight', {'on': False}, to=main.ROVER_ROOM)
        if main.flashlight_state.get('on'):
            print(f"[SAFETY] Flashlight off ({reason}).")

    main.flashlight_off = flashlight_off

    def _low_light_payload():
        return {'enabled': bool(main.low_light_enabled)}

    @socketio.on('set_low_light')
    def on_set_low_light(data=None):
        """Any logged-in operator: it changes the picture, not the rover."""
        if _role() != 'operator' or not isinstance(data, dict):
            return
        enabled = data.get('enabled') is True
        changed = main.low_light_enabled != enabled
        main.low_light_enabled = enabled
        if changed:
            print(f"[YOLO] Low-light enhancement {'ON' if enabled else 'OFF'} "
                  f"(by {socket_labels.get(request.sid, 'Operator')}).")
        socketio.emit('low_light_status', _low_light_payload(), to=main.BROWSER_ROOM)

    @socketio.on('set_flashlight')
    def on_set_flashlight(data=None):
        """Only the operator who has driving control may switch it."""
        if _role() != 'operator' or not isinstance(data, dict):
            return
        on = data.get('on') is True
        with control_lock:
            is_driver = control['sid'] == request.sid
        if not is_driver:
            socketio.emit('control_denied', {'holder': control['label'],
                                             'estop': control['estop'],
                                             'action': 'flashlight'}, to=request.sid)
            return
        if on and not _for_active_mission(data):
            return
        if on and not main.flashlight_state.get('available'):
            _broadcast_flashlight(to=request.sid)     # button shows "not available"
            return
        socketio.emit('flashlight', {'on': on}, to=main.ROVER_ROOM)
        # The pages update when the rover reports the new state back
        # (flashlight_state below), so a button never shows a light that
        # did not actually switch.

    @socketio.on('flashlight_state')
    def on_flashlight_state(data=None):
        if _role() != 'rover' or not isinstance(data, dict):
            return
        main.flashlight_state = {'available': data.get('available') is True,
                                 'on': data.get('on') is True}
        _broadcast_flashlight()

    @socketio.on('take_control')
    def on_take_control(data=None):
        if _role() != 'operator' or not _for_active_mission(data or {}):
            return
        with control_lock:
            control.update(sid=request.sid, label=socket_labels.get(request.sid, 'Operator'),
                           estop=False, estop_by=None)   # a deliberate tap clears E-STOP
        _stop_rover()           # never hand over a rover that is still moving
        _broadcast_control()

    @socketio.on('emergency_stop')
    def on_emergency_stop(data=None):
        """Stop the rover from ANY operator page — no mission or control
        check, because an emergency stop must never be refused."""
        if _role() != 'operator':
            return
        by = socket_labels.get(request.sid, 'Operator')
        _stop_rover()
        socketio.emit('camera_command', {'command': 'CAM_STOP'}, to=main.ROVER_ROOM)
        flashlight_off('E-STOP')
        with control_lock:
            control.update(sid=None, label=None, estop=True, estop_by=by)
        _broadcast_control()
        print(f"[SAFETY] E-STOP pressed by {by}.")

    @socketio.on('release_control')
    def on_release_control(data=None):
        if _role() != 'operator':
            return
        with control_lock:
            if control['sid'] != request.sid:
                return
            control['sid'], control['label'] = None, None
        _stop_rover()
        _broadcast_control()

    # ─────────────────────────────────────────────────────────────────────
    # Connect / disconnect
    # ─────────────────────────────────────────────────────────────────────

    @socketio.on('connect')
    def on_connect(auth):
        """auth is whatever dict the client passed to .connect(auth=...).
        The rover sends {'token': ...}; a browser sends nothing, and
        authenticates via its existing Flask session cookie instead."""
        token = auth.get('token') if isinstance(auth, dict) else None
        # compare_digest takes the same time however many leading characters
        # match, so the token can't be recovered by timing guesses.
        # Bytes, not str: compare_digest raises on non-ASCII str input.
        if isinstance(token, str) and hmac.compare_digest(token.encode(), ROVER_AUTH_TOKEN.encode()):
            socket_roles[request.sid] = 'rover'
            return

        op_id = session.get('operator_id')
        if op_id and main.operator_exists(op_id):
            socket_roles[request.sid] = 'operator'
            socket_operators[request.sid] = (op_id, session.get('login_id'))
            # Shown to other pages as "who has control" — the device type
            # tells laptop and phone apart when it's the same account.
            device = 'phone' if 'Mobi' in request.headers.get('User-Agent', '') else 'computer'
            socket_labels[request.sid] = f"{session.get('name', 'Operator')} ({device})"
            return

        if token is not None:
            # Almost always the Pi still has no copy (or an old copy) of
            # rover/.rover_token — say so instead of a generic rejection.
            print(f"[WS] Rejected rover connection ({request.sid}): wrong token. "
                  f"Copy {main.ROVER_TOKEN_PATH} to the Pi's IronScout/rover/ folder.")
        else:
            print(f"[WS] Rejected unauthenticated connection ({request.sid}).")
        return False  # refuses the handshake — no events will be delivered

    @socketio.on('disconnect')
    def on_disconnect():
        role = socket_roles.pop(request.sid, None)
        socket_operators.pop(request.sid, None)
        socket_labels.pop(request.sid, None)
        _last_denied.pop(request.sid, None)
        # The driving page went away (tab closed, logout, link lost): stop
        # the rover now rather than waiting out its deadman, and free control.
        with control_lock:
            was_driver = control['sid'] == request.sid
            if was_driver:
                control['sid'], control['label'] = None, None
        if was_driver:
            _stop_rover()
            flashlight_off('driving page disconnected')
            _broadcast_control()
        # Only the rover's own disconnect should tell browsers it went
        # offline — a browser tab closing is not a rover outage. Nor is an
        # old rover socket timing out after the rover already reconnected
        # on a new one: that used to show ROVER OFFLINE on a live rover.
        if role == 'rover' and 'rover' not in socket_roles.values():
            socketio.emit('rover_status', {'online': False}, to=main.BROWSER_ROOM)
            # No rover, no flashlight (it switches itself off on a lost link).
            main.flashlight_state = {'available': False, 'on': False}
            _broadcast_flashlight()

    # ─────────────────────────────────────────────────────────────────────
    # Room membership
    # ─────────────────────────────────────────────────────────────────────

    @socketio.on('join_browser')
    def on_join_browser(data=None):
        if _role() != 'operator':
            return
        join_room(main.BROWSER_ROOM)
        # rover_status is otherwise only sent when the rover connects or
        # drops, so a page opened while it was already connected never
        # learned it was online. Tell just this browser the current state.
        socketio.emit('rover_status', {'online': 'rover' in socket_roles.values()},
                      to=request.sid)
        socketio.emit('control_status', _control_payload(), to=request.sid)
        socketio.emit('low_light_status', _low_light_payload(), to=request.sid)
        _broadcast_flashlight(to=request.sid)
        # Acknowledgement for the joining browser only — without `to` this
        # was broadcast to every client, the rover included.
        socketio.emit('joined', {'room': main.BROWSER_ROOM}, to=request.sid)

    @socketio.on('join_rover')
    def on_join_rover(data=None):
        if _role() != 'rover':
            return
        join_room(main.ROVER_ROOM)
        socketio.emit('rover_status', {'online': True}, to=main.BROWSER_ROOM)
        print("[WS] Rover connected.")

    # ─────────────────────────────────────────────────────────────────────
    # Operator → rover commands
    # ─────────────────────────────────────────────────────────────────────

    def _for_active_mission(data):
        """True if a command came from the Monitor page of the mission that
        is running now. A page left open after its mission ended (or opened
        for an old one) still has working controls, so its commands must
        not reach the rover."""
        active = main._active_mission_id
        return active is not None and str(data.get('mission_id')) == str(active)

    def _num(value, default, lo, hi, cast):
        """Parse and clamp a number from a client payload; malformed input
        used to raise inside the handler (e.g. speed='fast')."""
        try:
            return max(lo, min(hi, cast(value)))
        except (TypeError, ValueError):
            return default

    @socketio.on('control_command')
    def on_control_command(data):
        if _role() != 'operator' or not isinstance(data, dict):
            return
        cmd = str(data.get('command') or 'STOP').upper()
        speed = _num(data.get('speed', 80), 80, 0, 100, int)
        curve = _num(data.get('curve', 1.0), 1.0, 0.0, 1.0, float)
        allowed = {
            'FORWARD', 'BACKWARD', 'LEFT', 'RIGHT', 'STOP',
            'FORWARD_LEFT', 'FORWARD_RIGHT',
            'BACKWARD_LEFT', 'BACKWARD_RIGHT'
        }
        if cmd not in allowed:
            return
        # A stale page can still send STOP; only motion needs the active mission.
        if cmd != 'STOP' and not _for_active_mission(data):
            return
        # One driver at a time — see "Driving control" above.
        if not _may_send(cmd == 'STOP'):
            return
        payload = {'command': cmd, 'speed': speed, 'curve': curve}
        socketio.emit('rover_command', payload, to=main.ROVER_ROOM)
        socketio.emit('rover_command', payload, to=main.BROWSER_ROOM)

    @socketio.on('servo_command')
    def on_servo_command(data):
        if _role() != 'operator' or not isinstance(data, dict):
            return
        # Same rule as camera_command: no page sends this today, but it
        # moves the camera, so a stale page must not be able to use it.
        if not _for_active_mission(data) or not _may_send(False):
            return
        pan = _num(data.get('pan', 90), 90, 0, 180, int)
        tilt = _num(data.get('tilt', 90), 90, 0, 180, int)
        main.servo_state['pan'] = pan
        main.servo_state['tilt'] = tilt
        socketio.emit('servo_update', {'pan': pan, 'tilt': tilt}, to=main.ROVER_ROOM)
        socketio.emit('servo_update', {'pan': pan, 'tilt': tilt}, to=main.BROWSER_ROOM)

    @socketio.on('camera_command')
    def on_camera_command(data):
        if _role() != 'operator' or not isinstance(data, dict):
            return
        cmd = str(data.get('command') or 'CAM_STOP').upper()
        if cmd not in {'CAM_UP', 'CAM_DOWN', 'CAM_LEFT', 'CAM_RIGHT', 'CAM_STOP'}:
            return
        if cmd != 'CAM_STOP' and not _for_active_mission(data):
            return
        if not _may_send(cmd == 'CAM_STOP'):
            return
        socketio.emit('camera_command', {'command': cmd}, to=main.ROVER_ROOM)
        socketio.emit('camera_command', {'command': cmd}, to=main.BROWSER_ROOM)

    # ─────────────────────────────────────────────────────────────────────
    # Rover → operator telemetry
    # ─────────────────────────────────────────────────────────────────────

    @socketio.on('network_status')
    def on_network_status(data):
        if _role() != 'rover' or not isinstance(data, dict):
            return
        socketio.emit('network_status', data, to=main.BROWSER_ROOM)

    _stale_telemetry_warned = set()      # old mission IDs already logged once
    _SENSOR_TYPE_RE = re.compile(r'[A-Za-z0-9_]{1,32}')
    TELEMETRY_STORE_INTERVAL_S = 1.0     # DB keeps ≤1 non-alert reading/s/sensor
    _last_stored = {}                    # sensor_type -> monotonic time stored

    @socketio.on('telemetry')
    def on_telemetry(data):
        if _role() != 'rover' or not isinstance(data, dict):
            return
        mission_id = data.get('mission_id')
        sensor_type = data.get('sensor_type')
        value = data.get('value', '')
        alert = data.get('alert', False)
        if not mission_id or not sensor_type:
            return
        # Only the running mission. A rover that missed "mission ended"
        # (e.g. across a WiFi drop) kept tagging readings with the old ID,
        # and they were filed into that finished mission's report.
        if str(mission_id) != str(main._active_mission_id):
            if mission_id not in _stale_telemetry_warned:
                _stale_telemetry_warned.add(mission_id)
                print(f"[WS] Ignoring telemetry for mission {mission_id} — "
                      f"active mission is {main._active_mission_id}.")
            return
        # Matches the column sizes (SensorType VARCHAR(50), Value
        # VARCHAR(100)); anything else is not a reading this app produces.
        if not isinstance(sensor_type, str) or not _SENSOR_TYPE_RE.fullmatch(sensor_type):
            return
        if len(str(value)) > 100:
            return
        now = main.datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        alert_flag = 'Yes' if alert else 'No'

        # Telemetry fires up to ~30x/sec from the rover's sensor loop — this
        # uses main.get_telemetry_db(), a dedicated PERSISTENT connection,
        # instead of main.get_db()'s usual fresh-connection-per-call
        # pattern (measured ~4-5x slower at this rate; see app.py). The
        # lock is required: sqlite3 connections aren't safe for concurrent
        # multi-thread use without external synchronization.
        #
        # Stored at most once per second per sensor; alerts always. Every
        # reading still goes to the browsers live below. Storing all ~30/s
        # added 56,000–100,000 rows per mission-hour that no page ever reads
        # back (reports only list alerts), and slowed every query over time.
        t = time.monotonic()
        store = bool(alert) or t - _last_stored.get(sensor_type, 0.0) >= TELEMETRY_STORE_INTERVAL_S
        if store:
            _last_stored[sensor_type] = t
            with main.telemetry_db_lock:
                conn = main.get_telemetry_db()
                try:
                    conn.execute(
                        "INSERT INTO SensorData (Mission_ID, SensorType, Value, Timestamp, AlertFlag) VALUES (?,?,?,?,?)",
                        (mission_id, sensor_type, str(value), now, alert_flag)
                    )
                except sqlite3.IntegrityError:
                    # Mission_ID now has FK enforcement (see app.py's get_db()).
                    # This legitimately happens on a race between a mission
                    # ending and one last telemetry packet already in flight
                    # from the rover — drop it. Must ROLLBACK, not close(): this
                    # connection is reused for the rest of the process, closing
                    # it here would break every telemetry write from now on.
                    print(f"[WS] Dropped telemetry for missing/ended mission {mission_id}")
                    conn.rollback()
                    return

                if sensor_type == 'Battery':
                    try:
                        conn.execute("UPDATE Rovers SET BatteryLevel=? WHERE Rover_ID=1", (float(value),))
                    except Exception:
                        pass
                conn.commit()

        socketio.emit('sensor_update', {
            'sensor_type': sensor_type,
            'value': str(value),
            'alert': alert_flag,
            'timestamp': now,
            'mission_id': mission_id
        }, to=main.BROWSER_ROOM)