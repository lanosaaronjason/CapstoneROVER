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
import sqlite3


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

    def _role():
        return socket_roles.get(request.sid)

    # ─────────────────────────────────────────────────────────────────────
    # Connect / disconnect
    # ─────────────────────────────────────────────────────────────────────

    @socketio.on('connect')
    def on_connect(auth):
        """auth is whatever dict the client passed to .connect(auth=...).
        The rover sends {'token': ...}; a browser sends nothing, and
        authenticates via its existing Flask session cookie instead."""
        if isinstance(auth, dict) and auth.get('token') == ROVER_AUTH_TOKEN:
            socket_roles[request.sid] = 'rover'
            return

        if session.get('operator_id'):
            socket_roles[request.sid] = 'operator'
            return

        print(f"[WS] Rejected unauthenticated connection ({request.sid}).")
        return False  # refuses the handshake — no events will be delivered

    @socketio.on('disconnect')
    def on_disconnect():
        role = socket_roles.pop(request.sid, None)
        # Only the rover's own disconnect should tell browsers it went
        # offline — a browser tab closing is not a rover outage.
        if role == 'rover':
            socketio.emit('rover_status', {'online': False}, to=main.BROWSER_ROOM)

    # ─────────────────────────────────────────────────────────────────────
    # Room membership
    # ─────────────────────────────────────────────────────────────────────

    @socketio.on('join_browser')
    def on_join_browser(data=None):
        if _role() != 'operator':
            return
        join_room(main.BROWSER_ROOM)
        socketio.emit('joined', {'room': main.BROWSER_ROOM})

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

    @socketio.on('control_command')
    def on_control_command(data):
        if _role() != 'operator':
            return
        cmd = data.get('command', 'STOP').upper()
        speed = int(data.get('speed', 80))
        curve = float(data.get('curve', 1.0))
        allowed = {
            'FORWARD', 'BACKWARD', 'LEFT', 'RIGHT', 'STOP',
            'FORWARD_LEFT', 'FORWARD_RIGHT',
            'BACKWARD_LEFT', 'BACKWARD_RIGHT'
        }
        if cmd not in allowed:
            return
        payload = {'command': cmd, 'speed': speed, 'curve': curve}
        socketio.emit('rover_command', payload, to=main.ROVER_ROOM)
        socketio.emit('rover_command', payload, to=main.BROWSER_ROOM)

    @socketio.on('servo_command')
    def on_servo_command(data):
        if _role() != 'operator':
            return
        pan = max(0, min(180, int(data.get('pan', 90))))
        tilt = max(0, min(180, int(data.get('tilt', 90))))
        main.servo_state['pan'] = pan
        main.servo_state['tilt'] = tilt
        socketio.emit('servo_update', {'pan': pan, 'tilt': tilt}, to=main.ROVER_ROOM)
        socketio.emit('servo_update', {'pan': pan, 'tilt': tilt}, to=main.BROWSER_ROOM)

    @socketio.on('camera_command')
    def on_camera_command(data):
        if _role() != 'operator':
            return
        cmd = data.get('command', 'CAM_STOP').upper()
        if cmd not in {'CAM_UP', 'CAM_DOWN', 'CAM_LEFT', 'CAM_RIGHT', 'CAM_STOP'}:
            return
        socketio.emit('camera_command', {'command': cmd}, to=main.ROVER_ROOM)
        socketio.emit('camera_command', {'command': cmd}, to=main.BROWSER_ROOM)

    # ─────────────────────────────────────────────────────────────────────
    # Rover → operator telemetry
    # ─────────────────────────────────────────────────────────────────────

    @socketio.on('network_status')
    def on_network_status(data):
        if _role() != 'rover':
            return
        socketio.emit('network_status', data, to=main.BROWSER_ROOM)

    @socketio.on('telemetry')
    def on_telemetry(data):
        if _role() != 'rover':
            return
        mission_id = data.get('mission_id')
        sensor_type = data.get('sensor_type')
        value = data.get('value', '')
        alert = data.get('alert', False)
        if not mission_id or not sensor_type:
            return
        now = main.datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        alert_flag = 'Yes' if alert else 'No'

        # Telemetry fires up to ~30x/sec from the rover's sensor loop — this
        # uses main.get_telemetry_db(), a dedicated PERSISTENT connection,
        # instead of main.get_db()'s usual fresh-connection-per-call
        # pattern (measured ~4-5x slower at this rate; see app.py). The
        # lock is required: sqlite3 connections aren't safe for concurrent
        # multi-thread use without external synchronization.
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