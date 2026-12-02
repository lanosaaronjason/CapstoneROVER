"""Route registration for the IronScout Flask app."""

import datetime
import glob
import hmac
import os
import re
import secrets
import threading
import time

import cv2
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
    import yolo
    import list_params
    import low_light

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
    RECORDINGS_DIR = main.RECORDINGS_DIR
    DETECTIONS_DIR = main.DETECTIONS_DIR

    @app.route('/')
    def index():
        return redirect_fn(url_for_fn('login'))

    # Failed-login throttle, per client IP. The server listens on every
    # interface, so without this anyone on the same WiFi can try passwords
    # as fast as the server answers. In-memory on purpose: a restart
    # clearing it is harmless, and it needs no schema change.
    LOGIN_MAX_FAILURES = 5
    LOGIN_WINDOW_S     = 300   # failures older than this are forgotten
    _login_failures    = {}    # ip -> [monotonic timestamps of failures]
    _login_lock        = threading.Lock()

    def _recent_failures(ip, now):
        """Prune and return this IP's failures inside the window. Caller
        must hold _login_lock."""
        recent = [t for t in _login_failures.get(ip, []) if now - t < LOGIN_WINDOW_S]
        if recent:
            _login_failures[ip] = recent
        else:
            _login_failures.pop(ip, None)
        return recent

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if request_fn.method == 'POST':
            ip = request_fn.remote_addr or 'unknown'
            now = time.monotonic()
            with _login_lock:
                recent = _recent_failures(ip, now)
                if len(recent) >= LOGIN_MAX_FAILURES:
                    wait_min = max(1, int((LOGIN_WINDOW_S - (now - recent[0])) // 60) + 1)
                    return render_template_fn(
                        'login.html',
                        error=f'Too many failed attempts. Try again in {wait_min} minute(s).'
                    ), 429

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
                with _login_lock:
                    _login_failures.pop(ip, None)
                session_obj['operator_id'] = op['Operator_ID']
                session_obj['name'] = op['Name']
                session_obj['role'] = op['Role']
                # Tags this browser's login so logout can close exactly its
                # live Socket.IO connections (see disconnect_operator_sockets).
                session_obj['login_id'] = secrets.token_hex(8)
                # Permanent = uses PERMANENT_SESSION_LIFETIME (app.py), which
                # is refreshed on each request: an idle timeout.
                session_obj.permanent = True
                return redirect_fn(url_for_fn('dashboard'))
            conn.close()
            with _login_lock:
                _login_failures.setdefault(ip, []).append(now)
            return render_template_fn('login.html', error='Invalid credentials.')
        return render_template_fn('login.html')

    @app.route('/logout', methods=['GET', 'POST'])
    def logout():
        # Only a POST (the sidebar's logout form) signs out. A GET could be
        # triggered by any other website, e.g. <img src=".../logout">.
        if request_fn.method != 'POST':
            return redirect_fn(url_for_fn('dashboard'))
        login_id = session_obj.get('login_id')
        session_obj.clear()
        # An open Monitor page in this browser would otherwise keep a live,
        # still-authorised connection and keep driving after logout.
        if login_id:
            main.disconnect_operator_sockets(login_id=login_id)
        return redirect_fn(url_for_fn('login'))

    BATTERY_FRESH_S = 300   # a battery reading older than this is not "live"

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
        last_battery = conn.execute(
            "SELECT Value, Timestamp FROM SensorData WHERE SensorType='Battery' "
            "ORDER BY Timestamp DESC LIMIT 1"
        ).fetchone()
        conn.close()
        # Show a battery level only if one was actually reported recently.
        # Rovers.BatteryLevel is just the last value ever stored — today that
        # is an old 100.0 placeholder from before the rover stopped sending
        # fake battery telemetry, and the dashboard drew it as a full, live
        # bar. Deciding from fresh readings also means a battery sensor
        # added later shows up here with no further change.
        battery = None
        if last_battery:
            seen = main._parse_db_datetime(last_battery['Timestamp'])
            if seen and (datetime.datetime.now() - seen).total_seconds() <= BATTERY_FRESH_S:
                try:
                    battery = {'level': max(0.0, min(100.0, float(last_battery['Value']))),
                               'at': last_battery['Timestamp']}
                except (TypeError, ValueError):
                    battery = None
        # What yolo.py actually loaded, instead of a model name typed into the
        # template — that said "Person Detection" whatever best.pt held, and
        # the file is being swapped for the body-part model.
        yolo_mod = main.yolo
        model = {
            'available': yolo_mod.YOLO_AVAILABLE,
            'file': os.path.basename(yolo_mod.MODEL_PATH),
            'mode': yolo_mod.MODEL_MODE,
            'classes': ', '.join(str(n) for n in yolo_mod.MODEL_NAMES.values()),
        }
        return render_template_fn(
            'dashboard.html',
            model=model,
            today=datetime.date.today().isoformat(),
            total_missions=total_missions,
            total_detections=total_detections,
            total_alerts=total_alerts,
            recent_missions=recent_missions,
            recent_alerts=recent_alerts,
            rover=rover,
            battery=battery,
            active_missions=get_active_missions_count(),
            operator_name=session_obj.get('name'),
            operator_role=session_obj.get('role')
        )

    @app.context_processor
    def _inject_active_mission():
        """active_mission_id for every page: the header badge links to the
        live Monitor, and the Missions page swaps "New Mission" for a link to
        it (the server refuses a second mission anyway, but only after the
        operator had filled in the form)."""
        if 'operator_id' not in session_obj:
            return {}
        conn = get_db()
        row = conn.execute(
            "SELECT Mission_ID FROM Missions WHERE Status='Active' "
            "ORDER BY StartTime DESC LIMIT 1").fetchone()
        conn.close()
        return {'active_mission_id': row[0] if row else None}

    # ── Mission lists (Missions + Reports pages) ─────────────────────────────
    # Both pages used to load every mission into one ever-growing page. They
    # now take search/filter/sort/page from the query string and load only
    # one page of rows, so the page stays the same length however many
    # missions there are, and Back / reload keep the current search.
    MISSIONS_PER_PAGE = 20
    REPORTS_PER_PAGE  = 12        # report cards: 2, 3 or 4 per row all divide 12
    MISSION_STATUSES  = ('Active', 'Completed')

    # Same rule as the report's own detection list (mission_report), so a
    # card's count matches the report it opens.
    DETECTION_COUNT_SQL = ("(SELECT COUNT(*) FROM VideoFeed v WHERE v.Mission_ID=m.Mission_ID "
                           "AND v.DetectedObject IS NOT NULL)")

    def _mission_list(args, per_page, only_status=None, with_counts=False):
        """One page of missions matching the request's filters.

        Returns (rows, f): f holds the cleaned filter values for the form,
        the paging numbers, `args` — the active filters only, for building
        page links that keep them — and `errors`, the messages for any
        invalid parameter (list_params.py). With errors no rows are loaded
        and the caller answers 400."""
        v, errors = list_params.parse_list_args(
            args, per_page,
            statuses=MISSION_STATUSES if only_status is None else (),
            allow_found=with_counts)
        q, status, sort, found = v['q'], v['status'], v['sort'], v['found']
        date_from, date_to = v['from'], v['to']
        page, per_page = v['page'], v['per_page']

        where, params = [], []
        if only_status:
            where.append("m.Status = ?")
            params.append(only_status)
        if status:
            where.append("m.Status = ?")
            params.append(status)
        if q:
            # Location or rover name contains the text. % and _ are escaped
            # so they match literally instead of acting as wildcards.
            like = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
            cond = "(m.Location LIKE ? ESCAPE '\\' OR r.Name LIKE ? ESCAPE '\\'"
            params += [like, like]
            # ...or it is a mission number as shown on screen: M-012, m12, #12, 12.
            m_id = re.fullmatch(r'(?:m-?|#)?0*(\d{1,9})', q, re.IGNORECASE)
            if m_id:
                cond += " OR m.Mission_ID = ?"
                params.append(int(m_id.group(1)))
            where.append(cond + ")")
        if date_from:
            where.append("m.StartTime >= ?")
            params.append(date_from)
        if date_to:
            # Inclusive of the whole "to" day: StartTime is 'YYYY-MM-DD HH:MM:SS'.
            next_day = datetime.date.fromisoformat(date_to) + datetime.timedelta(days=1)
            where.append("m.StartTime < ?")
            params.append(next_day.isoformat())

        if found:
            where.append(DETECTION_COUNT_SQL + (" > 0" if found == 'yes' else " = 0"))

        sql_from = (" FROM Missions m LEFT JOIN Rovers r ON m.Rover_ID=r.Rover_ID"
                    + (" WHERE " + " AND ".join(where) if where else ""))
        order = "ASC" if sort == 'oldest' else "DESC"
        # Report cards show what each mission found and how long it ran. Both
        # are computed for this page's rows only (idx_video_mission_time).
        extra_cols = ((", " + DETECTION_COUNT_SQL + " AS DetectionCount"
                       ", (SELECT COUNT(*) FROM VideoFeed v WHERE v.Mission_ID=m.Mission_ID"
                       " AND v.DetectedObject IS NOT NULL AND v.Category='person') AS PersonCount"
                       ", CAST(ROUND((julianday(m.EndTime) - julianday(m.StartTime)) * 86400) AS INTEGER) AS DurationS")
                      if with_counts else "")
        if errors:
            rows, total, pages, page = [], 0, 1, 1
        else:
            conn = get_db()
            total = conn.execute("SELECT COUNT(*)" + sql_from, params).fetchone()[0]
            pages = max(1, -(-total // per_page))
            page = min(page, pages)           # e.g. a bookmarked page 9 after deletions
            rows = conn.execute(
                "SELECT m.*, r.Name as RoverName" + extra_cols + sql_from
                + f" ORDER BY m.StartTime {order}, m.Mission_ID {order} LIMIT ? OFFSET ?",
                params + [per_page, (page - 1) * per_page]
            ).fetchall()
            conn.close()

        active_args = {k: v for k, v in
                       (('q', q), ('status', status), ('from', date_from),
                        ('to', date_to), ('found', found), ('sort', 'oldest' if sort == 'oldest' else ''),
                        # A chosen page size stays in the page links.
                        ('per_page', per_page if (args.get('per_page') or '').strip() else ''))
                       if v}
        f = {
            'q': q, 'status': status, 'from': date_from, 'to': date_to, 'sort': sort, 'found': found,
            'page': page, 'pages': pages, 'total': total, 'per_page': per_page,
            'first': (page - 1) * per_page + 1 if total else 0,
            'last': min(page * per_page, total),
            'filtered': bool(errors) or any(k in active_args for k in ('q', 'status', 'from', 'to', 'found')),
            'args': active_args,
            'errors': errors,
        }
        return rows, f

    @app.route('/missions')
    @login_required
    def missions():
        missions_list, f = _mission_list(request_fn.args, MISSIONS_PER_PAGE)
        conn = get_db()
        rovers = conn.execute("SELECT * FROM Rovers").fetchall()
        conn.close()
        return render_template_fn(
            'missions.html',
            missions=missions_list,
            f=f,
            statuses=MISSION_STATUSES,
            rovers=rovers,
            active_missions=get_active_missions_count(),
            operator_name=session_obj.get('name'),
            operator_role=session_obj.get('role')
        ), 400 if f['errors'] else 200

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
        # Only an Active mission gets the live control page. A completed
        # one used to open with working joysticks that still drove the rover.
        if not mission or mission['Status'] != 'Active':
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
        completed, f = _mission_list(request_fn.args, REPORTS_PER_PAGE, only_status='Completed', with_counts=True)
        return render_template_fn(
            'reports.html',
            missions=completed,
            f=f,
            active_missions=get_active_missions_count(),
            operator_name=session_obj.get('name'),
            operator_role=session_obj.get('role')
        ), 400 if f['errors'] else 200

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

    MAX_LOCATION_LEN = 200      # the column is VARCHAR(255); 200 is plenty
    _create_mission_lock = threading.Lock()

    @app.route('/api/missions', methods=['POST'])
    @login_required
    def create_mission():
        # Bad input gets a clear 400. A number for location, a list for
        # rover_id or a non-JSON body used to crash the route with a 500.
        data = request_fn.get_json(silent=True) or {}
        location = data.get('location', '')
        rover_id = data.get('rover_id', 1)
        if not isinstance(location, str) or not location.strip():
            return jsonify_fn({'error': 'Location required'}), 400
        location = location.strip()
        if len(location) > MAX_LOCATION_LEN:
            return jsonify_fn({'error': f'Location must be at most {MAX_LOCATION_LEN} characters'}), 400
        if isinstance(rover_id, bool) or not isinstance(rover_id, int):
            return jsonify_fn({'error': 'Invalid rover_id'}), 400
        # Check-then-insert must be one step: two requests at the same moment
        # (a double click) could both see "no active mission" and both start.
        with _create_mission_lock:
            return _create_mission_locked(location, rover_id)

    def _create_mission_locked(location, rover_id):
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
        main.release_control()      # a new mission starts with nobody driving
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
        # Only an Active mission can be ended. Ending one that is already
        # Completed used to fall through to the in-memory reset below and
        # stop the CURRENT mission's recording and detection logging. The
        # status check is part of the UPDATE itself, so two simultaneous
        # requests can't both pass it.
        cur = conn.execute(
            "UPDATE Missions SET Status='Completed', EndTime=? "
            "WHERE Mission_ID=? AND Status='Active'",
            (now, mission_id)
        )
        if cur.rowcount == 0:
            conn.close()
            return jsonify_fn({'error': 'Mission is not active'}), 409
        conn.execute("UPDATE Rovers SET Status='Idle' WHERE Rover_ID=?", (mission['Rover_ID'],))
        conn.commit()
        conn.close()
        # The recorder and detection logging belong to the mission this
        # process is running. A leftover Active row from before a restart
        # (see app.py's _resync_active_mission_on_startup) must not stop them.
        is_current = main._active_mission_id == mission_id
        if is_current:
            main._active_mission_id = None
            main.release_control()
            main.flashlight_off('mission ended')
        # Emitted before stop_recorder(), which can block for up to 5 s
        # finalising the file — the rover stops its motors on this event.
        main.socketio.emit('mission_ended', {'mission_id': mission_id})
        if is_current:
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
        # Collect this mission's files BEFORE the rows go: the detection
        # photo names live in VideoFeed. Deleting only the rows used to
        # leave every MP4 and JPEG on disk for good (rover_recordings grew
        # to several GB of footage no page could reach any more).
        photo_names = [r['VideoPath'] for r in conn.execute(
            "SELECT VideoPath FROM VideoFeed WHERE Mission_ID=? AND VideoPath IS NOT NULL",
            (mission_id,))]
        conn.execute("DELETE FROM SensorData WHERE Mission_ID=?", (mission_id,))
        conn.execute("DELETE FROM VideoFeed WHERE Mission_ID=?", (mission_id,))
        conn.execute("DELETE FROM Missions WHERE Mission_ID=?", (mission_id,))
        conn.commit()
        conn.close()

        # basename() keeps every path inside the two recordings folders even
        # if a stored name were ever malformed. The trailing "_" in each
        # pattern stops mission 1 from matching mission 12's files.
        files = set(glob.glob(os.path.join(RECORDINGS_DIR, f'mission_{mission_id}_*.mp4')))
        files |= set(glob.glob(os.path.join(RECORDINGS_DIR, f'mission_{mission_id}_*.json')))
        files |= set(glob.glob(os.path.join(DETECTIONS_DIR, f'detection_{mission_id}_*.jpg')))
        files |= {os.path.join(DETECTIONS_DIR, os.path.basename(n)) for n in photo_names}
        removed, freed, failed = 0, 0, []
        for path in files:
            if not os.path.isfile(path):
                continue
            try:
                size = os.path.getsize(path)
                os.remove(path)
                removed += 1
                freed += size
            except OSError as e:     # e.g. the video is open in a player
                failed.append(os.path.basename(path))
                print(f"[DELETE] Could not remove {path}: {e}")
        print(f"[DELETE] Mission {mission_id}: removed {removed} file(s), "
              f"{freed / 1e6:.1f} MB freed")
        return jsonify_fn({'success': True, 'files_removed': removed,
                           'bytes_freed': freed, 'files_failed': failed})

    @app.route('/api/ping')
    def api_ping():
        """Lightweight latency target used by the rover's network_thread.
        No auth, no DB — must stay as fast as possible."""
        return jsonify_fn({'ok': True})

    @app.route('/api/active_mission')
    def get_active_mission():
        # Used by the rover, which has no login session, so it can't sit
        # behind @login_required. It used to need nothing at all, which let
        # anyone on the network read the active mission's location. The
        # rover now sends its shared token; a logged-in operator also passes.
        token = request_fn.headers.get('X-Rover-Token', '')
        # Bytes, not str: compare_digest raises on non-ASCII str input.
        if not (hmac.compare_digest(token.encode(), main.ROVER_AUTH_TOKEN.encode())
                or 'operator_id' in session_obj):
            return jsonify_fn({'error': 'Rover token or login required'}), 401
        conn = get_db()
        mission = conn.execute(
            "SELECT Mission_ID, Location FROM Missions WHERE Status='Active' "
            "ORDER BY StartTime DESC LIMIT 1"
        ).fetchone()
        conn.close()
        if mission:
            return jsonify_fn({'found': True, 'mission_id': mission['Mission_ID'], 'location': mission['Location']})
        return jsonify_fn({'found': False, 'mission_id': None})

    def _video_clock(meta):
        """Return a function mapping a wall-clock datetime to seconds into the
        recording, built from the sidecar's timeline checkpoints, or None for
        recordings made before checkpoints existed.

        The recorder can fall behind and skip frames when the CPU is busy, so
        the file covers more real time than its length (measured 3.5-5.6%
        short). "Seconds since the first frame" then put every marker late —
        ~9 s by the end of a 4-minute mission. Between two checkpoints the
        frame count is interpolated, which lands on the right frame however
        many were skipped. A negative result means before the recording."""
        if not meta or len(meta.get('timeline') or []) < 2:
            return None
        fps = float(meta.get('fps') or 15.0)
        points = [(main._parse_db_datetime(t), n) for n, t in meta['timeline']]
        points = [(t, n) for t, n in points if t is not None]
        if len(points) < 2:
            return None

        def clock(when):
            t0, n0 = points[0]
            if when <= t0:
                return (when - t0).total_seconds()
            for (ta, na), (tb, nb) in zip(points, points[1:]):
                if when <= tb:
                    span = (tb - ta).total_seconds()
                    frac = (when - ta).total_seconds() / span if span > 0 else 0.0
                    return (na + frac * (nb - na)) / fps
            # Past the last checkpoint (a recording still in progress, or cut
            # short by a crash): assume real time from there.
            tl, nl = points[-1]
            return nl / fps + (when - tl).total_seconds()
        return clock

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
        # Alerts only: both report pages display nothing else, and sending
        # every reading made one report response tens of thousands of rows.
        sensors = conn.execute(
            "SELECT * FROM SensorData WHERE Mission_ID=? AND AlertFlag='Yes' ORDER BY Timestamp",
            (mission_id,)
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
        video_clock = _video_clock(recording_meta)

        media_detections = []
        for detection in detections:
            row = dict(detection)
            row['image_url'] = (
                url_for_fn('detection_image_file', filename=row['VideoPath'])
                if row.get('VideoPath') else None
            )
            detection_time = main._parse_db_datetime(row.get('Timestamp'))
            if detection_time and video_clock:
                raw_offset = video_clock(detection_time)
            elif timeline_origin and detection_time:
                raw_offset = (detection_time - timeline_origin).total_seconds()
            else:
                raw_offset = None
            if raw_offset is not None:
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

    VALID_ROLES = ('Operator', 'Admin')

    def _password_problem(pw):
        """Return why a new password is unacceptable, or None if it's fine.
        Shared by account creation and password reset so the rule is the
        same everywhere an Admin sets a password."""
        if not isinstance(pw, str) or len(pw) < 8:
            return 'Password must be at least 8 characters'
        if pw in main.KNOWN_DEFAULT_PASSWORDS:
            return 'That is a known default password — choose another'
        return None

    @app.route('/api/admin/operators', methods=['POST'])
    @login_required
    @admin_required
    def create_operator():
        data = request_fn.get_json(silent=True) or {}
        name = str(data.get('name', '')).strip()
        pw = data.get('password', '')
        role = data.get('role', 'Operator')
        if not name or not pw:
            return jsonify_fn({'error': 'Name and password required'}), 400
        if role not in VALID_ROLES:
            return jsonify_fn({'error': f'Role must be one of: {", ".join(VALID_ROLES)}'}), 400
        problem = _password_problem(pw)
        if problem:
            return jsonify_fn({'error': problem}), 400
        conn = get_db()
        # Login looks accounts up by name, so a second account with the same
        # name could never log in. Case-insensitive so "admin" can't sit
        # beside "Admin" either.
        if conn.execute("SELECT 1 FROM Operators WHERE lower(Name)=lower(?)", (name,)).fetchone():
            conn.close()
            return jsonify_fn({'error': f'An operator named "{name}" already exists'}), 409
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
        main.disconnect_operator_sockets(operator_id=op_id)
        return jsonify_fn({'success': True})

    @app.route('/api/admin/operators/<int:op_id>/password', methods=['POST'])
    @login_required
    @admin_required
    def reset_operator_password(op_id):
        """Set a new password for any operator, the Admin's own included.
        This is the only way to move an account off a known default
        password (see app.py's _warn_default_passwords)."""
        data = request_fn.get_json(silent=True) or {}
        problem = _password_problem(data.get('password', ''))
        if problem:
            return jsonify_fn({'error': problem}), 400
        pw = data['password']
        conn = get_db()
        cur = conn.execute("UPDATE Operators SET Password_hash=? WHERE Operator_ID=?",
                           (hash_password(pw), op_id))
        conn.commit()
        conn.close()
        if cur.rowcount == 0:
            return jsonify_fn({'error': 'Not found'}), 404
        return jsonify_fn({'success': True})

    # (A /video_feed route used to live here: a raw proxy of the rover's
    # MJPEG stream that no page used. Each viewer would have opened its own
    # second connection to the Pi. Every page uses /annotated_feed below,
    # which shares the server's single camera connection.)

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

    # YOLO boxes older than this are not drawn. YOLO refreshes them every
    # ~0.7 s on this laptop's CPU; anything older belongs to a stopped or
    # stalled YOLO thread and would mark a person who has since moved.
    DETECTION_MAX_AGE_S = 1.5

    # Low-light result for the newest frame, shared by every viewer: the
    # darkness check and the enhancement run once per rover frame, not once
    # per open page. Filled by whichever viewer thread gets there first —
    # never by the camera thread, which only decodes, so turning this on
    # cannot slow the frame buffer that YOLO and the recorder read.
    _enhanced = {'seq': None, 'frame': None, 'jpeg': None}
    _enhanced_lock = threading.Lock()

    def _enhanced_for(seq, frame):
        """(frame, jpeg) brightened for this frame, or (None, None) when the
        frame is bright enough to send as it is."""
        with _enhanced_lock:
            if _enhanced['seq'] != seq:
                out, changed = low_light.maybe_enhance(frame)
                jpeg = (cv2.imencode('.jpg', out, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes()
                        if changed else None)
                _enhanced.update(seq=seq, frame=out if changed else None, jpeg=jpeg)
            return _enhanced['frame'], _enhanced['jpeg']

    @app.route('/annotated_feed')
    @login_required
    def annotated_feed():
        """MJPEG stream to browser: every live frame at full rate, with the
        latest YOLO boxes drawn on top. Falls back to a placeholder so the
        connection stays alive and the browser always shows something.

        The video never waits for YOLO. It used to show YOLO's own annotated
        frame, so the picture only moved as fast as inference ran — under
        2 fps, each frame ~0.6 s late, whenever the CPU was busy.

        Each new rover frame is sent once, as it arrives. With no boxes to
        draw it is the rover's own JPEG, passed through untouched; only a
        frame that needs boxes is decoded and re-encoded. Re-encoding every
        frame for every viewer, plus a fixed 33 ms sleep after that work,
        capped the feed at ~12 fps on this laptop.

        With low-light enhancement on, a dark frame is sent brightened (the
        same picture YOLO gets); a bright one still passes through."""
        def generate():
            last_seq = None
            while True:
                with cam.latest_frame_lock:
                    seq, raw_jpeg, frame = cam.frame_seq, cam.latest_jpeg, cam.latest_frame

                if raw_jpeg is None:
                    last_seq = None
                    yield (b'--frame\r\nContent-Type: image/jpeg\r\n\r\n'
                           + _get_placeholder() + b'\r\n')
                    time.sleep(0.2)          # placeholder only keeps the connection alive
                    continue
                if seq == last_seq:
                    time.sleep(0.005)        # no new frame from the rover yet
                    continue
                last_seq = seq

                enh_frame = enh_jpeg = None
                if main.low_light_enabled:
                    enh_frame, enh_jpeg = _enhanced_for(seq, frame)

                with cam.detections_lock:
                    fresh = time.monotonic() - cam.detections_at <= DETECTION_MAX_AGE_S
                    boxes = list(cam.detections) if fresh else []
                if boxes:
                    img = (enh_frame if enh_frame is not None else frame).copy()
                    yolo.draw_detections(img, boxes)
                    payload = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes()
                else:
                    payload = enh_jpeg or raw_jpeg

                yield (b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + payload + b'\r\n')

        return response_cls(generate(), mimetype='multipart/x-mixed-replace; boundary=frame')