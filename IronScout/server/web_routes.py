"""Route registration for the IronScout Flask app."""

import datetime
import os

import numpy as np
from flask import jsonify, redirect, render_template, request, Response, send_from_directory, session, url_for


def register_routes(main):
    """Wire up all HTTP routes onto the Flask app.

    main : the app.py module object, passed explicitly by the caller
           (app.py itself does `register_routes(sys.modules[__name__])`)
           rather than this function guessing via `import __main__`.
           `import __main__` only ever resolves to whatever the actual
           process entry point is — that's `app.py` when run directly
           (`python app.py`), but it's the Flask CLI, gunicorn, or a test
           runner's own script under `flask run`, gunicorn, or any test
           harness that imports this app as a module, silently breaking
           every `main.X` lookup below in those cases. An explicit
           parameter has no such assumption baked in — it works
           identically under every one of those invocation styles.
    """
    import recorder
    import camera as cam

    app = main.app
    login_required = main.login_required
    admin_required = main.admin_required
    get_db = main.get_db
    hash_password = main.hash_password
    get_active_missions_count = main.get_active_missions_count
    render_template_fn = render_template
    request_fn = request
    jsonify_fn = jsonify
    redirect_fn = redirect
    url_for_fn = url_for
    session_obj = session
    send_from_directory_fn = send_from_directory
    response_cls = Response
    req = main.req
    cv2 = main.cv2
    time = main.time
    RECORDINGS_DIR = main.RECORDINGS_DIR
    DETECTIONS_DIR = main.DETECTIONS_DIR
    ROVER_STREAM_URL = main.ROVER_STREAM_URL
    BROWSER_ROOM = main.BROWSER_ROOM
    ROVER_ROOM = main.ROVER_ROOM

    @app.route('/')
    def index():
        return redirect_fn(url_for_fn('login'))

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if request_fn.method == 'POST':
            name = request_fn.form.get('username', '').strip()
            pw = request_fn.form.get('password', '')
            conn = get_db()
            # Split into SELECT-by-name then verify (rather than the old
            # single WHERE Name=? AND Password_hash=? query) because
            # salted hashes of the same password differ every time it's
            # hashed — you can no longer look one up by an equality match
            # on a freshly-computed hash. main.verify_password() also
            # transparently upgrades any account still on the old
            # unsalted scheme once it succeeds.
            op = conn.execute("SELECT * FROM Operators WHERE Name=?", (name,)).fetchone()
            if op and main.verify_password(conn, op, pw):
                conn.close()
                session_obj['operator_id'] = op['Operator_ID']
                session_obj['name'] = op['Name']
                session_obj['role'] = op['Role']
                return redirect_fn(url_for_fn('dashboard'))
            conn.close()
            return render_template_fn('login.html', error='Invalid credentials.')
        return render_template_fn('login.html')

    @app.route('/logout')
    def logout():
        session_obj.clear()
        return redirect_fn(url_for_fn('login'))

    @app.route('/dashboard')
    @login_required
    def dashboard():
        conn = get_db()
        total_missions = conn.execute("SELECT COUNT(*) FROM Missions").fetchone()[0]
        total_detections = conn.execute("SELECT COUNT(*) FROM VideoFeed").fetchone()[0]
        total_alerts = conn.execute("SELECT COUNT(*) FROM SensorData WHERE AlertFlag='Yes'").fetchone()[0]
        recent_missions = conn.execute(
            "SELECT m.*, r.Name as RoverName FROM Missions m "
            "LEFT JOIN Rovers r ON m.Rover_ID=r.Rover_ID "
            "ORDER BY m.StartTime DESC LIMIT 5"
        ).fetchall()
        recent_alerts = conn.execute(
            "SELECT s.*, m.Location FROM SensorData s "
            "LEFT JOIN Missions m ON s.Mission_ID=m.Mission_ID "
            "WHERE s.AlertFlag='Yes' ORDER BY s.Timestamp DESC LIMIT 5"
        ).fetchall()
        rover = conn.execute("SELECT * FROM Rovers ORDER BY Rover_ID LIMIT 1").fetchone()
        conn.close()
        return render_template_fn(
            'dashboard.html',
            total_missions=total_missions,
            total_detections=total_detections,
            total_alerts=total_alerts,
            recent_missions=recent_missions,
            recent_alerts=recent_alerts,
            rover=rover,
            active_missions=get_active_missions_count(),
            operator_name=session_obj.get('name'),
            operator_role=session_obj.get('role')
        )

    @app.route('/missions')
    @login_required
    def missions():
        conn = get_db()
        missions_list = conn.execute(
            "SELECT m.*, r.Name as RoverName FROM Missions m "
            "LEFT JOIN Rovers r ON m.Rover_ID=r.Rover_ID "
            "ORDER BY m.StartTime DESC"
        ).fetchall()
        rovers = conn.execute("SELECT * FROM Rovers").fetchall()
        conn.close()
        return render_template_fn(
            'missions.html',
            missions=missions_list,
            rovers=rovers,
            active_missions=get_active_missions_count(),
            operator_name=session_obj.get('name'),
            operator_role=session_obj.get('role')
        )

    @app.route('/monitor/<int:mission_id>')
    @login_required
    def monitor(mission_id):
        conn = get_db()
        mission = conn.execute(
            "SELECT m.*, r.Name as RoverName FROM Missions m "
            "LEFT JOIN Rovers r ON m.Rover_ID=r.Rover_ID "
            "WHERE m.Mission_ID=?", (mission_id,)
        ).fetchone()
        conn.close()
        if not mission:
            return redirect_fn(url_for_fn('missions'))
        return render_template_fn(
            'monitor.html',
            mission=mission,
            active_missions=get_active_missions_count(),
            operator_name=session_obj.get('name'),
            operator_role=session_obj.get('role')
        )

    @app.route('/reports')
    @login_required
    def reports():
        conn = get_db()
        completed = conn.execute(
            "SELECT m.*, r.Name as RoverName FROM Missions m "
            "LEFT JOIN Rovers r ON m.Rover_ID=r.Rover_ID "
            "WHERE m.Status='Completed' ORDER BY m.EndTime DESC"
        ).fetchall()
        conn.close()
        return render_template_fn(
            'reports.html',
            missions=completed,
            active_missions=get_active_missions_count(),
            operator_name=session_obj.get('name'),
            operator_role=session_obj.get('role')
        )

    @app.route('/admin')
    @login_required
    @admin_required
    def admin():
        conn = get_db()
        operators = conn.execute("SELECT Operator_ID, Name, Role FROM Operators").fetchall()
        conn.close()
        return render_template_fn(
            'admin.html',
            operators=operators,
            active_missions=get_active_missions_count(),
            operator_name=session_obj.get('name'),
            operator_role=session_obj.get('role')
        )

    @app.route('/api/missions', methods=['POST'])
    @login_required
    def create_mission():
        data = request_fn.get_json()
        location = data.get('location', '').strip()
        rover_id = data.get('rover_id', 1)
        if not location:
            return jsonify_fn({'error': 'Location required'}), 400
        now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        conn = get_db()
        # Rover_ID now has FK enforcement (see app.py's get_db()); an invalid
        # id would otherwise raise a raw IntegrityError instead of the clean
        # JSON error every other validation failure in this route returns.
        if not conn.execute("SELECT 1 FROM Rovers WHERE Rover_ID=?", (rover_id,)).fetchone():
            conn.close()
            return jsonify_fn({'error': 'Invalid rover_id'}), 400
        # Reuses the same check main.get_active_missions_count() does
        # elsewhere: without this, a double-click (no client-side guard
        # existed either — see the disabled-button fix in missions.html)
        # spawns a second recorder thread and silently redirects all
        # future YOLO detection logging onto the newer mission's ID.
        if main.get_active_missions_count() > 0:
            conn.close()
            return jsonify_fn({'error': 'A mission is already active — end it before starting a new one'}), 409
        cursor = conn.execute(
            "INSERT INTO Missions (Rover_ID, Operator_ID, Location, StartTime, Status) VALUES (?,?,?,?,?)",
            (rover_id, session_obj['operator_id'], location, now, 'Active')
        )
        mission_id = cursor.lastrowid
        conn.execute("UPDATE Rovers SET Status='Active' WHERE Rover_ID=?", (rover_id,))
        conn.commit()
        conn.close()
        main._active_mission_id = mission_id
        main.socketio.emit('mission_started', {'mission_id': mission_id, 'location': location})
        recorder.start_recorder(mission_id, main.RECORDINGS_DIR, cam)
        return jsonify_fn({'success': True, 'mission_id': mission_id})

    @app.route('/api/missions/<int:mission_id>/end', methods=['POST'])
    @login_required
    def end_mission(mission_id):
        now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        conn = get_db()
        mission = conn.execute("SELECT * FROM Missions WHERE Mission_ID=?", (mission_id,)).fetchone()
        if not mission:
            conn.close()
            return jsonify_fn({'error': 'Not found'}), 404
        conn.execute(
            "UPDATE Missions SET Status='Completed', EndTime=? WHERE Mission_ID=?",
            (now, mission_id)
        )
        conn.execute("UPDATE Rovers SET Status='Idle' WHERE Rover_ID=?", (mission['Rover_ID'],))
        conn.commit()
        conn.close()
        main._active_mission_id = None
        main.socketio.emit('mission_ended', {'mission_id': mission_id})
        recorder.stop_recorder()
        return jsonify_fn({'success': True})

    @app.route('/api/missions/<int:mission_id>', methods=['DELETE'])
    @login_required
    @admin_required
    def delete_mission(mission_id):
        conn = get_db()
        mission = conn.execute("SELECT * FROM Missions WHERE Mission_ID=?", (mission_id,)).fetchone()
        if not mission:
            conn.close()
            return jsonify_fn({'error': 'Not found'}), 404
        if mission['Status'] == 'Active':
            conn.close()
            return jsonify_fn({'error': 'Cannot delete an active mission'}), 400
        conn.execute("DELETE FROM SensorData WHERE Mission_ID=?", (mission_id,))
        conn.execute("DELETE FROM VideoFeed WHERE Mission_ID=?", (mission_id,))
        conn.execute("DELETE FROM Missions WHERE Mission_ID=?", (mission_id,))
        conn.commit()
        conn.close()
        return jsonify_fn({'success': True})

    @app.route('/api/ping')
    def api_ping():
        """Lightweight latency target used by the rover's network_thread.
        No auth, no DB — must stay as fast as possible."""
        return jsonify_fn({'ok': True})

    @app.route('/api/active_mission')
    def get_active_mission():
        conn = get_db()
        mission = conn.execute(
            "SELECT Mission_ID, Location FROM Missions WHERE Status='Active' "
            "ORDER BY StartTime DESC LIMIT 1"
        ).fetchone()
        conn.close()
        if mission:
            return jsonify_fn({'found': True, 'mission_id': mission['Mission_ID'], 'location': mission['Location']})
        return jsonify_fn({'found': False, 'mission_id': None})

    @app.route('/api/missions/<int:mission_id>/report')
    @login_required
    def mission_report(mission_id):
        conn = get_db()
        mission = conn.execute(
            "SELECT m.*, r.Name as RoverName FROM Missions m "
            "LEFT JOIN Rovers r ON m.Rover_ID=r.Rover_ID "
            "WHERE m.Mission_ID=?", (mission_id,)
        ).fetchone()
        if not mission:
            conn.close()
            return jsonify_fn({'error': 'Not found'}), 404
        sensors = conn.execute(
            "SELECT * FROM SensorData WHERE Mission_ID=? ORDER BY Timestamp", (mission_id,)
        ).fetchall()
        detections = conn.execute(
            "SELECT * FROM VideoFeed WHERE Mission_ID=? AND DetectedObject IS NOT NULL ORDER BY Timestamp",
            (mission_id,)
        ).fetchall()
        conn.close()

        mission_start = main._parse_db_datetime(mission['StartTime'])
        mission_end = main._parse_db_datetime(mission['EndTime'])
        recording_path = main._find_mission_recording(mission_id)
        recording_meta = main._load_recording_metadata(recording_path)

        # Video time 0 is the recording's FIRST FRAME, not the mission's
        # StartTime. The two differ by however long the rover stream took to
        # come up, and differ wildly when a server restart mid-mission opened
        # a fresh file. Measuring offsets from StartTime was what put every
        # detection marker at the wrong point in the footage. Recordings made
        # before sidecars existed have no metadata, so StartTime stays as the
        # fallback — imperfect, but the same behaviour those files always had.
        timeline_origin = None
        if recording_meta:
            timeline_origin = main._parse_db_datetime(recording_meta.get('started_at'))
        if timeline_origin is None:
            timeline_origin = mission_start

        media_detections = []
        for detection in detections:
            row = dict(detection)
            row['image_url'] = (
                url_for_fn('detection_image_file', filename=row['VideoPath'])
                if row.get('VideoPath') else None
            )
            detection_time = main._parse_db_datetime(row.get('Timestamp'))
            if timeline_origin and detection_time:
                raw_offset = (detection_time - timeline_origin).total_seconds()
                # A negative offset means the detection happened before this
                # file started recording — it genuinely is not in this
                # footage. Clamp to 0 so the marker is still reachable, but
                # flag it so the UI can say so rather than implying a match.
                row['offset_seconds'] = max(0.0, raw_offset)
                row['offset_label'] = str(datetime.timedelta(seconds=int(max(0.0, raw_offset))))
                row['in_recording'] = raw_offset >= 0
            else:
                row['offset_seconds'] = None
                row['offset_label'] = '—'
                row['in_recording'] = False
            media_detections.append(row)

        return jsonify_fn({
            'mission': dict(mission),
            'mission_video_url': (
                url_for_fn('mission_recording_file', filename=os.path.basename(recording_path))
                if recording_path else None
            ),
            'recording_started_at': (
                timeline_origin.isoformat() if timeline_origin else None
            ),
            'recording_duration': (
                recording_meta.get('duration_s') if recording_meta else None
            ),
            'mission_duration_hint': (
                max(0.0, (mission_end - mission_start).total_seconds())
                if mission_start and mission_end else None
            ),
            'sensor_logs': [dict(s) for s in sensors],
            'detections': media_detections,
            'total_alerts': sum(1 for s in sensors if s['AlertFlag'] == 'Yes'),
            'total_detections': len(detections)
        })

    @app.route('/recordings/<path:filename>')
    @login_required
    def mission_recording_file(filename):
        return send_from_directory_fn(RECORDINGS_DIR, filename)

    @app.route('/detections/<path:filename>')
    @login_required
    def detection_image_file(filename):
        return send_from_directory_fn(DETECTIONS_DIR, filename)

    @app.route('/api/mission_logs/<int:mission_id>')
    @login_required
    def mission_logs(mission_id):
        conn = get_db()
        alerts = conn.execute(
            "SELECT SensorType, Value, Timestamp, AlertFlag FROM SensorData "
            "WHERE Mission_ID=? AND AlertFlag='Yes' ORDER BY Timestamp DESC LIMIT 50",
            (mission_id,)
        ).fetchall()
        detections = conn.execute(
            "SELECT DetectedObject, ConfidenceScore, Timestamp, VideoPath, Category "
            "FROM VideoFeed WHERE Mission_ID=? ORDER BY Timestamp DESC LIMIT 50",
            (mission_id,)
        ).fetchall()
        conn.close()
        return jsonify_fn({
            'alerts': [dict(a) for a in alerts],
            'detections': [dict(d) for d in detections]
        })

    @app.route('/api/admin/operators', methods=['POST'])
    @login_required
    @admin_required
    def create_operator():
        data = request_fn.get_json()
        name = data.get('name', '').strip()
        pw = data.get('password', '')
        role = data.get('role', 'Operator')
        if not name or not pw:
            return jsonify_fn({'error': 'Name and password required'}), 400
        conn = get_db()
        conn.execute(
            "INSERT INTO Operators (Name, Password_hash, Role) VALUES (?,?,?)",
            (name, hash_password(pw), role)
        )
        conn.commit()
        conn.close()
        return jsonify_fn({'success': True})

    @app.route('/api/admin/operators/<int:op_id>', methods=['DELETE'])
    @login_required
    @admin_required
    def delete_operator(op_id):
        if op_id == session_obj['operator_id']:
            return jsonify_fn({'error': 'Cannot delete yourself'}), 400
        conn = get_db()
        # Missions.Operator_ID now has FK enforcement (see app.py's get_db()),
        # so this would otherwise raise a raw IntegrityError for any operator
        # who has ever run a mission. Check explicitly for a clear 400 instead.
        has_missions = conn.execute(
            "SELECT 1 FROM Missions WHERE Operator_ID=? LIMIT 1", (op_id,)
        ).fetchone()
        if has_missions:
            conn.close()
            return jsonify_fn({'error': 'Cannot delete an operator with existing mission history'}), 400
        conn.execute("DELETE FROM Operators WHERE Operator_ID=?", (op_id,))
        conn.commit()
        conn.close()
        return jsonify_fn({'success': True})

    @app.route('/video_feed')
    @login_required
    def video_feed():
        def generate():
            while True:
                for url in main.ROVER_STREAM_CANDIDATES:
                    try:
                        r = req.get(url, stream=True, timeout=5)
                        print(f"[STREAM] Browser proxy connected to {url}")
                        for chunk in r.iter_content(chunk_size=4096):
                            yield chunk
                        break
                    except Exception as e:
                        print(f"[STREAM] Rover stream unavailable ({url}): {e}")
                else:
                    time.sleep(1)
        return response_cls(generate(), mimetype='multipart/x-mixed-replace; boundary=frame')

    # Pre-built placeholder JPEG — served when rover stream is not yet connected.
    # Keeps MJPEG boundaries flowing so the browser <img> stays connected.
    _placeholder_jpeg = None

    def _get_placeholder():
        """Lazily build and cache a 640x480 dark 'waiting' frame."""
        nonlocal _placeholder_jpeg
        if _placeholder_jpeg is not None:
            return _placeholder_jpeg
        canvas = np.zeros((480, 640, 3), dtype=np.uint8)
        canvas[:] = (18, 18, 18)
        msg   = "Waiting for rover stream..."
        font  = cv2.FONT_HERSHEY_SIMPLEX
        scale, thick = 0.65, 1
        (tw, th), _  = cv2.getTextSize(msg, font, scale, thick)
        cv2.putText(canvas, msg, ((640 - tw) // 2, (480 + th) // 2),
                    font, scale, (80, 80, 80), thick)
        _, jpeg = cv2.imencode('.jpg', canvas, [cv2.IMWRITE_JPEG_QUALITY, 70])
        _placeholder_jpeg = jpeg.tobytes()
        return _placeholder_jpeg

    @app.route('/annotated_feed')
    @login_required
    def annotated_feed():
        """MJPEG stream to browser — YOLO-annotated frames when available,
        falls back to raw frame, falls back to placeholder so the connection
        stays alive and the browser always shows something."""
        import camera as cam
        def generate():
            while True:
                with cam.annotated_frame_lock:
                    ann = cam.annotated_frame.copy() if cam.annotated_frame is not None else None
                with cam.latest_frame_lock:
                    raw = cam.latest_frame.copy() if cam.latest_frame is not None else None

                frame = ann if ann is not None else raw

                if frame is not None:
                    _, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
                    payload = jpeg.tobytes()
                else:
                    payload = _get_placeholder()

                yield (b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + payload + b'\r\n')
                time.sleep(0.033)  # ~30fps cap

        return response_cls(generate(), mimetype='multipart/x-mixed-replace; boundary=frame')