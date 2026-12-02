"""
app.py — IronScout Flask Application Entry Point
=================================================
Run this file to start the laptop server:
  python3 app.py

Only `python app.py` works. The camera reader, YOLO, discovery threads and
the active-mission resync are started in the __main__ block at the bottom.
`flask run` or gunicorn would import this module without them: pages load,
but there's no video, no detection, the rover is never found, and every
motion command is dropped (no active mission is known).

Project structure:
  app.py              ← you are here (entry point)
  server/             ← laptop backend modules
    camera.py         ← MJPEG connection, frame buffers
    discovery.py      ← UDP broadcast listener
    recorder.py       ← per-mission MP4 recording
    yolo.py           ← YOLOv11n person detection
    web_routes.py     ← all HTTP routes
    socket_handlers.py← all Socket.IO events
  rover/              ← copy entire folder to Raspberry Pi
    rover_controller.py  ← Pi entry point
    rover_config.py
    rover_hardware.py
    rover_camera.py
    rover_network.py
  templates/          ← Flask HTML templates (Jinja2)
  static/             ← CSS, JS assets
  database/           ← SQLite DB (auto-created)
  rover_recordings/   ← MP4 recordings + detection JPEGs (auto-created)

INSTALL (laptop):
  pip install -r requirements.txt
  (see requirements.txt for what's installed and why — YOLO inference
  runs on the laptop, not the Pi, so ultralytics belongs in this file)
"""

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Path setup — add server/ to sys.path so its modules are importable
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

import sys
import os

# Log output must never crash a thread. When stdout is a file or pipe on
# Windows (e.g. `python app.py > log.txt`), Python encodes it as cp1252,
# which has no '→' — and the camera, discovery and recorder threads all
# print one, so each raised UnicodeEncodeError and died. UTF-8 with
# errors='replace' can encode anything; a real console is unaffected.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, ValueError):
        pass  # replaced or detached stream (some IDEs) — leave it alone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SERVER_DIR = os.path.join(BASE_DIR, 'server')
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Imports
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

from flask import Flask, request, jsonify, redirect, url_for, session
from flask_socketio import SocketIO
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
import sqlite3, hashlib, datetime, glob, json, threading, secrets
from urllib.parse import urlparse

# Server modules (from server/)
import camera
import discovery
import yolo
import recorder

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Flask app + SocketIO
# template_folder and static_folder point to the new subdirectories
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, 'templates'),
    static_folder=os.path.join(BASE_DIR, 'static'),
)
def _load_or_create_secret_key():
    """Load a persistent random Flask session-signing key from a local
    file, generating one on first run.

    The old hardcoded string in source meant anyone who ever saw this
    file — a copy of the repo, a screen share, a public commit — could
    forge a session cookie for ANY operator, Admin included, without ever
    logging in (Flask session cookies are only signed, not encrypted;
    knowing the key is all it takes). Generating one per-deployment and
    keeping it out of source fixes that.

    Stored on disk (not regenerated every start) so a server restart
    doesn't force every operator to log back in — see the mission-state
    resync in this same file for why restarts are already expected to
    happen without disrupting an active mission.
    """
    key_path = os.path.join(BASE_DIR, '.flask_secret_key')
    if os.path.exists(key_path):
        with open(key_path, 'r') as f:
            existing = f.read().strip()
        if existing:
            return existing
    key = secrets.token_hex(32)
    with open(key_path, 'w') as f:
        f.write(key)
    try:
        os.chmod(key_path, 0o600)  # owner read/write only, where supported
    except Exception:
        pass  # e.g. unsupported on some filesystems — not fatal
    print(f"[APP] Generated a new session secret key at {key_path} "
          f"(keep this file out of version control).")
    return key


app.secret_key = _load_or_create_secret_key()

# Session cookie hardening.
#  SameSite=Lax: the browser won't attach the login cookie to a POST coming
#    from another website. Without it, Firefox (which has no Lax default)
#    let any page an operator opened end the active mission with a plain
#    <form> POST to /api/missions/<id>/end.
#  Lifetime: sessions are made permanent at login (web_routes.login) and
#    refreshed on every request, so this acts as an idle timeout — 12 h
#    without any page load signs the browser out. It used to be "until the
#    browser fully closes", which on a shared laptop could be days.
app.config.update(
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_HTTPONLY=True,
    PERMANENT_SESSION_LIFETIME=datetime.timedelta(hours=12),
)


@app.before_request
def _reject_cross_site_writes():
    """Refuse state-changing requests sent from another website.

    Browsers put an Origin header on every POST/DELETE (fetch, forms). If it
    names a different host than this server, the request came from someone
    else's page — a cross-site request forgery. Second layer behind
    SameSite, for browsers that ignore it. Requests with no Origin at all
    (curl, the rover) are left alone: they carry no browser login to abuse.
    """
    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        origin = request.headers.get('Origin')
        # 'null' is what a sandboxed iframe or a file:// page sends.
        if origin and (origin == 'null' or urlparse(origin).netloc != request.host):
            return jsonify({'error': 'Cross-site request refused'}), 403


@app.after_request
def _security_headers(resp):
    """Stop other sites framing these pages (a framed Monitor page could be
    used to trick an operator into clicking End Mission or the controls),
    and stop browsers guessing content types."""
    resp.headers.setdefault('X-Frame-Options', 'DENY')
    resp.headers.setdefault('Content-Security-Policy', "frame-ancestors 'none'")
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('Referrer-Policy', 'same-origin')
    return resp

# cors_allowed_origins intentionally omitted (was "*"): engineio then falls
# back to same-origin only, checked against the request's own Host header.
# This also means it adapts automatically to whatever IP the laptop has on
# a given field deployment (hotspot vs router), instead of a hardcoded origin.
socketio = SocketIO(app)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Paths
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

RECORDINGS_DIR = os.path.join(BASE_DIR, "rover_recordings")
DETECTIONS_DIR = os.path.join(RECORDINGS_DIR, "detections")
os.makedirs(DETECTIONS_DIR, exist_ok=True)
os.makedirs(RECORDINGS_DIR, exist_ok=True)

DB_PATH      = os.path.join(BASE_DIR, 'database', 'ironscout.db')
ROVER_ROOM   = 'rover_room'
BROWSER_ROOM = 'browser_room'

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Rover stream configuration
# Override via environment variable when the network changes:
#   export ROVER_STREAM_URL="http://<rover-ip>:8000/stream.mjpg"
# The discovery listener prepends the auto-discovered URL at runtime.
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

ROVER_STREAM_URL = os.getenv("ROVER_STREAM_URL", "http://10.205.71.10:8000/stream.mjpg")

ROVER_STREAM_CANDIDATES = list(dict.fromkeys(filter(None, [
    ROVER_STREAM_URL,
    "http://10.205.71.10:8000/stream.mjpg",   # phone hotspot — Pi fixed IP
    "http://192.168.68.52:8000/stream.mjpg",  # router fallback
])))

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Shared state
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

servo_state        = {'pan': 90, 'tilt': 90}
_active_mission_id = None   # set when a mission starts, cleared when it ends

# Low-light enhancement (server/low_light.py) for YOLO and the live view.
# One server-wide setting, so every open Monitor page shows the same state
# and a reload keeps it. In memory: a server restart turns it off again,
# which is the unchanged-picture default.
low_light_enabled = False

# Flashlight as last reported by the rover (rover_hardware.set_flashlight).
# 'available' stays False until a rover with a configured pin says so.
flashlight_state = {'available': False, 'on': False}

# Shared secret the rover must present when connecting over Socket.IO.
# Must match ROVER_AUTH_TOKEN in rover_config.py exactly.
ROVER_TOKEN_PATH = os.path.join(BASE_DIR, 'rover', '.rover_token')

def _load_or_create_rover_token():
    """Return the rover's shared secret, generating one on first run.

    The old fixed default ('ironscout-rover-2026') was in the source, so
    anyone who had seen the code could connect as the rover and write fake
    telemetry. The generated token is saved INSIDE rover/ on purpose:
    that whole folder is what gets copied to the Pi, and rover_config.py
    reads the same file, so the token travels with the code. The
    IRONSCOUT_ROVER_TOKEN environment variable still overrides it on both
    machines.
    """
    env_token = os.getenv("IRONSCOUT_ROVER_TOKEN")
    if env_token:
        return env_token
    if os.path.exists(ROVER_TOKEN_PATH):
        with open(ROVER_TOKEN_PATH, 'r') as f:
            existing = f.read().strip()
        if existing:
            return existing
    token = secrets.token_hex(24)
    with open(ROVER_TOKEN_PATH, 'w') as f:
        f.write(token)
    try:
        os.chmod(ROVER_TOKEN_PATH, 0o600)
    except Exception:
        pass
    print(f"[AUTH] Generated a new rover token at {ROVER_TOKEN_PATH}.\n"
          f"[AUTH] Copy it to the Pi once (same place: IronScout/rover/.rover_token),\n"
          f"[AUTH] e.g.  scp \"{ROVER_TOKEN_PATH}\" pi@<pi-ip>:~/IronScout/rover/\n"
          f"[AUTH] Until then the rover's connection will be refused.")
    return token

ROVER_AUTH_TOKEN = _load_or_create_rover_token()

# Per-connection role, set once at Socket.IO handshake and read by every
# handler in socket_handlers.py. Keyed by request.sid (Flask-SocketIO's
# per-connection session id) rather than by room membership, so a socket
# can't grant itself rover/operator privileges just by joining a room.
# 'operator' — a browser with a valid logged-in Flask session
# 'rover'    — presented ROVER_AUTH_TOKEN at connect time
socket_roles = {}

# Operator sockets only: sid -> (operator_id, login_id). A socket's role is
# decided once at connect, so without this a Monitor page left open kept
# driving after its browser logged out or its account was deleted. login_id
# is a random tag set per login (see web_routes.login) so logging out in one
# browser closes that browser's pages, not the same account's on a phone.
socket_operators = {}

def get_active_mission_id():
    """Callable passed to yolo.py so it can read the current mission ID."""
    return _active_mission_id

def get_low_light_enabled():
    """Callable passed to yolo.py so it reads the live setting each pass."""
    return low_light_enabled

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Database helpers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def get_db():
    """Open and return a SQLite connection with Row factory enabled.
    Foreign key enforcement is OFF by default per SQLite connection (a
    SQLite quirk, unlike most databases) — re-enabled here every time so
    it's never accidentally skipped by a connection opened elsewhere."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Telemetry hot-path connection
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# get_db() above deliberately stays a fresh-connection-per-call pattern —
# that's the right, simple model for every normal route/handler. It does
# NOT scale to telemetry, which arrives up to ~30x/sec from the rover's
# sensor loop for the entire duration of a mission: measured, opening and
# closing a connection per insert cost ~4-5x more than reusing a single
# connection (with WAL mode already enabled above). So telemetry gets its
# own persistent connection instead.
#
# sqlite3 connections are not safe for unsynchronized use across threads.
# telemetry_db_lock guards ALL access — both this function's own lazy
# creation and every caller's full get+execute+commit sequence (see
# socket_handlers.py's on_telemetry, the only caller). It's an RLock so a
# caller already holding it can call get_telemetry_db() without
# deadlocking itself.
telemetry_db_lock = threading.RLock()
_telemetry_conn    = None

def get_telemetry_db():
    """Return the single persistent connection used for telemetry writes.
    Callers MUST hold telemetry_db_lock for their entire operation on the
    returned connection — this function only guards its own creation."""
    global _telemetry_conn
    with telemetry_db_lock:
        if _telemetry_conn is None:
            _telemetry_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            _telemetry_conn.row_factory = sqlite3.Row
            _telemetry_conn.execute("PRAGMA foreign_keys = ON")
        return _telemetry_conn

def hash_password(pw):
    """Hash a password for storage. Uses Werkzeug's salted, adaptive
    hashing (scrypt) — not the old unsalted SHA-256 this replaced, where
    identical passwords always produced identical hashes, meaning anyone
    who ever got read access to the database (a copied .db file, a
    backup, a leaked snapshot) could crack every password at once with a
    plain lookup table instead of having to attack each one individually."""
    return generate_password_hash(pw)


def verify_password(conn, operator_row, pw):
    """Verify a submitted password against an operator's stored hash.

    Transparently upgrades accounts still on the old unsalted-SHA-256
    scheme (from before this fix — including the seeded Admin account)
    to the new one on their next successful login. No forced password
    reset, no disruption: the old hash still verifies correctly right up
    until the moment it's replaced.
    """
    stored = operator_row['Password_hash']
    if check_password_hash(stored, pw):
        return True
    if stored == hashlib.sha256(pw.encode()).hexdigest():
        conn.execute("UPDATE Operators SET Password_hash=? WHERE Operator_ID=?",
                     (hash_password(pw), operator_row['Operator_ID']))
        conn.commit()
        print(f"[AUTH] Upgraded password hash for operator "
              f"'{operator_row['Name']}' to the new scheme.")
        return True
    return False

def get_active_missions_count():
    conn = get_db()
    n    = conn.execute("SELECT COUNT(*) FROM Missions WHERE Status='Active'").fetchone()[0]
    conn.close()
    return n

def _parse_db_datetime(value):
    """Parse a datetime string from SQLite into a Python datetime object."""
    if not value:
        return None
    text = str(value)
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.datetime.strptime(text, '%Y-%m-%d %H:%M:%S')
        except ValueError:
            return None

def _find_mission_recording(mission_id):
    """Return the most recent MP4 recording file for a mission, or None."""
    pattern = os.path.join(RECORDINGS_DIR, f'mission_{mission_id}_*.mp4')
    matches = glob.glob(pattern)
    if not matches:
        return None
    return max(matches, key=os.path.getmtime)

def init_db():
    """Create all tables and seed default admin operator + rover if absent."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = get_db()
    # Sticky at the database-file level (unlike PRAGMA foreign_keys, which
    # is per-connection and must be set every time) — setting this once
    # here means every future connection to this file uses WAL from now
    # on, including get_db() calls elsewhere and get_telemetry_db() below,
    # with no further code needed. WAL commits are substantially cheaper
    # than the default rollback-journal mode's full fsync per commit —
    # measured ~4x faster for the small, frequent writes telemetry does.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS Operators (
            Operator_ID   INTEGER PRIMARY KEY AUTOINCREMENT,
            Name          VARCHAR(100) NOT NULL,
            Password_hash VARCHAR(255) NOT NULL,
            Role          VARCHAR(50)  NOT NULL DEFAULT 'Operator'
        );
        CREATE TABLE IF NOT EXISTS Rovers (
            Rover_ID     INTEGER PRIMARY KEY AUTOINCREMENT,
            Name         VARCHAR(100) NOT NULL DEFAULT 'IronScout-01',
            Status       VARCHAR(50)  NOT NULL DEFAULT 'Idle',
            BatteryLevel FLOAT DEFAULT 100.0
        );
        CREATE TABLE IF NOT EXISTS Missions (
            Mission_ID  INTEGER PRIMARY KEY AUTOINCREMENT,
            Rover_ID    INTEGER,
            Operator_ID INTEGER,
            Location    VARCHAR(255),
            StartTime   DATETIME,
            EndTime     DATETIME,
            Status      VARCHAR(50) NOT NULL DEFAULT 'Active',
            FOREIGN KEY (Rover_ID)    REFERENCES Rovers(Rover_ID),
            FOREIGN KEY (Operator_ID) REFERENCES Operators(Operator_ID)
        );
        CREATE TABLE IF NOT EXISTS SensorData (
            Reading_ID  INTEGER PRIMARY KEY AUTOINCREMENT,
            Mission_ID  INTEGER,
            SensorType  VARCHAR(50),
            Value       VARCHAR(100),
            Timestamp   DATETIME,
            AlertFlag   VARCHAR(3) DEFAULT 'No',
            FOREIGN KEY (Mission_ID) REFERENCES Missions(Mission_ID)
        );
        CREATE TABLE IF NOT EXISTS VideoFeed (
            Frame_ID        INTEGER PRIMARY KEY AUTOINCREMENT,
            Mission_ID      INTEGER,
            Timestamp       DATETIME,
            DetectedObject  VARCHAR(255),
            ConfidenceScore FLOAT,
            VideoPath       VARCHAR(500),
            Category        VARCHAR(50) DEFAULT 'person',
            FOREIGN KEY (Mission_ID) REFERENCES Missions(Mission_ID)
        );

        -- Every report, dashboard and log query filters by mission or by
        -- alert flag; without these each one read the whole table, which
        -- gets slower with every mission recorded. IF NOT EXISTS adds them
        -- to existing databases on the next start, with no data change.
        CREATE INDEX IF NOT EXISTS idx_sensor_mission_time ON SensorData(Mission_ID, Timestamp);
        CREATE INDEX IF NOT EXISTS idx_sensor_alert_time   ON SensorData(AlertFlag, Timestamp);
        CREATE INDEX IF NOT EXISTS idx_sensor_type_time    ON SensorData(SensorType, Timestamp);
        CREATE INDEX IF NOT EXISTS idx_video_mission_time  ON VideoFeed(Mission_ID, Timestamp);
        CREATE INDEX IF NOT EXISTS idx_missions_status     ON Missions(Status, StartTime);
    """)
    if not conn.execute("SELECT 1 FROM Operators").fetchone():
        # Random first-run password instead of a fixed 'admin123': a fixed
        # default is the same on every install, so anyone on the network
        # who knows it can log in as Admin. Printed once, here only.
        initial_pw = secrets.token_urlsafe(9)
        conn.execute(
            "INSERT INTO Operators (Name, Password_hash, Role) VALUES (?,?,?)",
            ('Admin', hash_password(initial_pw), 'Admin')
        )
        print(f"[DB] Created Admin account. Initial password: {initial_pw}  "
              f"(change it in User Management after logging in)")
    if not conn.execute("SELECT 1 FROM Rovers").fetchone():
        conn.execute("INSERT INTO Rovers (Name, Status) VALUES ('IronScout-01', 'Idle')")
    conn.commit()
    conn.close()
    print("[DB] Database ready.")

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Auth decorators
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _is_api_request():
    """True for the JSON endpoints the page scripts call with fetch().
    Those must get a JSON error back, not a redirect: fetch() follows the
    redirect, receives the login page's HTML, and res.json() then throws —
    so every button failed silently once the session had expired."""
    return request.path.startswith('/api/')

def operator_exists(operator_id):
    """True if the account behind a session still exists. A deleted
    account's session cookie used to keep working until that browser
    logged out, since only the cookie's presence was checked."""
    conn = get_db()
    row = conn.execute("SELECT 1 FROM Operators WHERE Operator_ID=?", (operator_id,)).fetchone()
    conn.close()
    return row is not None

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'operator_id' in session and not operator_exists(session['operator_id']):
            session.clear()     # account was deleted — end this session
        if 'operator_id' not in session:
            if _is_api_request():
                return jsonify({'error': 'Your session has expired. '
                                         'Reload the page and log in again.'}), 401
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get('role') != 'Admin':
            if _is_api_request():
                return jsonify({'error': 'Only an Admin can do this.'}), 403
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Register routes and socket handlers (from server/)
# sys.modules[__name__] is THIS module, resolved correctly no matter how
# app.py was invoked (direct run, `flask run`, gunicorn, or imported by a
# test) — unlike the `import __main__` trick this replaced, which only
# ever found the right thing under `python app.py` specifically.
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

from web_routes import register_routes
from socket_handlers import register_socket_handlers

register_routes(sys.modules[__name__])
register_socket_handlers(sys.modules[__name__])

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Entry point
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _resync_active_mission_on_startup():
    """Recover in-memory mission state after a server restart.

    _active_mission_id is a plain process-memory variable — a crash or
    redeploy wipes it back to None even though the database still shows
    a mission as Active. Left unfixed, YOLO detection logging silently
    stops (the bounding box still draws live on the monitor, so nothing
    LOOKS wrong — only the database write and recording are skipped) and
    the video recorder never restarts. Re-deriving both from the database
    on startup, instead of trusting memory as the source of truth, fixes
    both at once.

    NOTE: recording resumes into a NEW file (the old writer died with the
    old process). The report page already picks the most recent file per
    mission, so earlier footage stays on disk but won't surface there —
    stitching multiple segments together is a separate, bigger piece of
    work this does not attempt.
    """
    global _active_mission_id
    conn = get_db()
    rows = conn.execute(
        "SELECT Mission_ID, Location FROM Missions WHERE Status='Active' "
        "ORDER BY StartTime DESC"
    ).fetchall()
    conn.close()

    if not rows:
        return

    if len(rows) > 1:
        # Pre-existing data from before this fix (or before the
        # create_mission guard below existed) — recover the most recent
        # one and flag the rest for manual cleanup rather than guessing.
        print(f"[APP] WARNING: {len(rows)} missions marked Active — "
              f"resuming only the most recent (Mission_ID={rows[0]['Mission_ID']}). "
              f"Check the others manually: "
              f"{[r['Mission_ID'] for r in rows[1:]]}")

    mission_id = rows[0]['Mission_ID']
    _active_mission_id = mission_id
    print(f"[APP] Resumed active mission {mission_id} ({rows[0]['Location']}) after restart.")
    recorder.start_recorder(mission_id, RECORDINGS_DIR, camera)


def _check_websocket_support():
    """Warn loudly if the server can only serve long-polling.

    Flask-SocketIO runs in 'threading' async mode here, and in that mode
    WebSocket upgrades require the simple-websocket package. Without it the
    server still starts, still serves every HTTP route, and browsers still
    work (they begin on polling) — but a client that asks for WebSocket
    only is refused. That is a silent, one-sided failure: video and mission
    polling look healthy while no telemetry or detection ever arrives.
    Checked at startup so it shows up in the console, not in a debugging
    session three weeks later.
    """
    try:
        import simple_websocket  # noqa: F401
    except ImportError:
        print("[APP] WARNING: simple-websocket is not installed — this server "
              "can only serve long-polling. Telemetry from a WebSocket-only "
              "client will never arrive. Fix with: pip install simple-websocket")
        return False
    print("[APP] WebSocket transport available.")
    return True


KNOWN_DEFAULT_PASSWORDS = ('admin123', 'operator123', 'lanos123')


def _warn_default_passwords():
    """Warn loudly about accounts still using a password that has shipped
    with this project (the old seed values in app.py and init_db.py).
    Those are public knowledge to anyone who has seen the code, so any
    account still on one is effectively unprotected. Checked at startup
    rather than forced at login so nobody gets locked out mid-mission."""
    conn = get_db()
    rows = conn.execute("SELECT Name, Password_hash FROM Operators").fetchall()
    conn.close()
    weak = [r['Name'] for r in rows
            if any(check_password_hash(r['Password_hash'], pw)
                   or r['Password_hash'] == hashlib.sha256(pw.encode()).hexdigest()
                   for pw in KNOWN_DEFAULT_PASSWORDS)]
    if weak:
        print(f"[AUTH] WARNING: these accounts still use a known default "
              f"password: {', '.join(weak)}. Anyone on the network can log in "
              f"as them — reset them in User Management.")


def _load_recording_metadata(video_path):
    """Return the sidecar metadata dict for a recording, or None.

    recorder.py writes a JSON sidecar beside every MP4 holding the
    wall-clock instant of the file's FIRST frame. That instant — not the
    mission's StartTime — is what video time 0 corresponds to, because the
    rover stream usually takes a few seconds to come up, and because a
    server restart mid-mission begins a brand-new file. Reading it back
    here is what lets the report page line detection markers up with the
    footage.
    """
    if not video_path:
        return None
    meta_path = os.path.splitext(video_path)[0] + '.json'
    try:
        with open(meta_path, 'r', encoding='utf-8') as f:
            meta = json.load(f)
    except (OSError, ValueError):
        # Missing or corrupt sidecar: recordings made before this existed
        # have none. Callers fall back to the mission StartTime.
        return None
    return meta if isinstance(meta, dict) else None


if __name__ == '__main__':
    init_db()
    _warn_default_passwords()
    _check_websocket_support()
    _resync_active_mission_on_startup()

    # Discovery — finds rover IP automatically via UDP broadcast
    threading.Thread(
        target=discovery.discovery_listener_thread,
        args=(ROVER_STREAM_CANDIDATES, ROVER_AUTH_TOKEN),
        name="discovery",
        daemon=True
    ).start()

    # Camera reader — maintains MJPEG connection to rover
    threading.Thread(
        target=camera.camera_reader_thread,
        args=(ROVER_STREAM_CANDIDATES,),
        name="camera_reader",
        daemon=True
    ).start()

    # YOLO — person detection and annotation
    yolo.start_yolo(
        camera_module=camera,
        get_active_mission_id_fn=get_active_mission_id,
        get_db_fn=get_db,
        get_low_light_fn=get_low_light_enabled,
        socketio=socketio,
        browser_room=BROWSER_ROOM,
        detections_dir=DETECTIONS_DIR
    )

    print("[APP] IronScout server starting on http://0.0.0.0:5000")
    socketio.run(app, host='0.0.0.0', port=5000, debug=False, allow_unsafe_werkzeug=True)