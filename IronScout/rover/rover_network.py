"""
rover_network.py — IronScout Network and Communication Layer
=============================================================
Responsibilities:
  - UDP broadcast discovery (Pi finds laptop IP automatically)
  - WebSocket client connection to Flask server
  - Telemetry and network status emission
  - Round-trip latency measurement (primary signal strength metric)
  - WiFi context reading (secondary metric, supplemental label only)
  - Mission polling (fetch_active_mission, _wait_for_next_mission)
"""

import time
import socket
import threading
import requests
import socketio as sio_client

import rover_config as cfg
from rover_hardware import execute_command

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# WebSocket client
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

sio = sio_client.Client(
    reconnection=True,
    reconnection_attempts=0,
    reconnection_delay=2,
    logger=False,
    engineio_logger=False
)

@sio.event
def connect():
    print("[WS] Connected to server.")
    sio.emit('join_rover', {'mission_id': cfg.MISSION_ID})

@sio.event
def disconnect():
    # Fast path only: fires on a clean close (e.g. server stopped). A silent
    # WiFi drop can take much longer to detect; motor_watchdog_thread covers that.
    execute_command("STOP", speed=0)
    print("[WS] Disconnected — motors stopped, will reconnect.")

@sio.on('mission_ended')
def on_mission_ended(data):
    if data.get('mission_id') == cfg.MISSION_ID:
        print("[WS] Mission ended. Waiting for next mission...")
        execute_command("STOP", speed=0)
        cfg.MISSION_ID = None
        threading.Thread(target=_wait_for_next_mission, daemon=True).start()

@sio.on('rover_command')
def on_command(data):
    cmd   = data.get('command', 'STOP')
    speed = int(data.get('speed', 80))
    curve = float(data.get('curve', 1.0))
    if cfg.obstacle_blocked and cmd in ('FORWARD', 'FORWARD_LEFT', 'FORWARD_RIGHT'):
        execute_command('STOP', speed=0)
        return
    execute_command(cmd, speed=speed, curve=curve)

@sio.on('servo_update')
def on_servo(data):
    cfg.servo_pan        = data.get('pan',  cfg.servo_pan)
    cfg.servo_tilt_angle = data.get('tilt', cfg.servo_tilt_angle)

@sio.on('camera_command')
def on_camera_command(data):
    cmd  = data.get('command', 'CAM_STOP').upper()
    step = 1.5
    if   cmd == 'CAM_LEFT':  cfg.servo_pan        = min(180, cfg.servo_pan        + step)
    elif cmd == 'CAM_RIGHT': cfg.servo_pan        = max(0,   cfg.servo_pan        - step)
    elif cmd == 'CAM_UP':    cfg.servo_tilt_angle = max(0,   cfg.servo_tilt_angle - step)
    elif cmd == 'CAM_DOWN':  cfg.servo_tilt_angle = min(180, cfg.servo_tilt_angle + step)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Telemetry emission
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def emit_telemetry(sensor_type, value, alert=False):
    """Emit a sensor reading to the Flask server via WebSocket."""
    if sio.connected:
        sio.emit('telemetry', {
            'mission_id':  cfg.MISSION_ID,
            'sensor_type': sensor_type,
            'value':       value,
            'alert':       alert,
        })

def emit_network_status(data):
    """Emit network health payload to the Flask server via WebSocket."""
    if sio.connected:
        payload = dict(data)
        payload['mission_id'] = cfg.MISSION_ID
        sio.emit('network_status', payload)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Network health measurement
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _get_own_ip():
    """Return the Pi's primary non-loopback IP via a dummy UDP socket.
    Works on any network topology — no external packets are actually sent."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'

def _interface_operstate():
    """Return /sys operstate for WIFI_INTERFACE ('up', 'down', etc.)
    Returns None if the interface doesn't exist."""
    try:
        with open(f'/sys/class/net/{cfg.WIFI_INTERFACE}/operstate', 'r') as f:
            return f.read().strip().lower()
    except FileNotFoundError:
        return None
    except Exception:
        return 'unknown'

def read_wifi_context():
    """Read secondary WiFi quality and signal level from /proc/net/wireless.
    Used as a supplemental label — NOT the primary health metric.
    Returns None when unavailable (AP mode, offline, etc.)."""
    try:
        with open('/proc/net/wireless', 'r', encoding='utf-8') as f:
            lines = f.readlines()[2:]
        for line in lines:
            if f'{cfg.WIFI_INTERFACE}:' not in line:
                continue
            parts = line.split()
            if len(parts) < 4:
                continue
            quality    = float(parts[2].rstrip('.'))
            signal_dbm = float(parts[3].rstrip('.'))
            quality_pct = max(0.0, min(100.0, (quality / 70.0) * 100.0))
            return {
                'quality_pct': round(quality_pct, 1),
                'signal_dbm':  round(signal_dbm, 1),
            }
    except Exception:
        return None

def measure_link_latency():
    """Measure round-trip latency (ms) from the Pi to the laptop server.
    This is the PRIMARY network health metric — reflects actual control-link
    quality regardless of which network topology is in use.
    Returns ms as float, or None on timeout / connection error."""
    try:
        t0  = time.monotonic()
        r   = requests.get(f"{cfg.SERVER_URL}/api/ping", timeout=1.0)
        rtt = (time.monotonic() - t0) * 1000.0
        return round(rtt, 1) if r.status_code == 200 else None
    except Exception:
        return None

# Latency → bar count thresholds (ms)
_LATENCY_BARS = [
    (50,  5),   # < 50ms   → excellent
    (100, 4),   # < 100ms  → good
    (200, 3),   # < 200ms  → acceptable
    (400, 2),   # < 400ms  → warning
    (800, 1),   # < 800ms  → critical
]

def _latency_to_bars(latency_ms):
    """Convert round-trip latency to a 0–5 bar count."""
    if latency_ms is None:
        return 0
    for threshold, bars in _LATENCY_BARS:
        if latency_ms < threshold:
            return bars
    return 1  # >= 800ms but still responding

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Network health thread
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def network_thread():
    """Monitor Pi→laptop control link via round-trip latency.
    Blocks until mission_ready fires so emissions always carry a valid mission_id.
    Uses a spike filter — severity must be confirmed across 2 consecutive
    readings before escalating to avoid false alarms."""
    CONFIRM_COUNT    = 2
    last_emit        = 0.0
    last_payload     = None
    pending_severity = 'good'
    confirm_streak   = 0

    print("[OK] Network thread started — waiting for mission...")
    cfg.mission_ready.wait()
    print(f"[OK] Network thread active for mission {cfg.MISSION_ID}.")

    while cfg.running:
        now = time.time()
        if now - last_emit < cfg.NETWORK_INTERVAL:
            time.sleep(0.1)
            continue

        # Primary: round-trip latency to laptop
        latency_ms = measure_link_latency()
        bars       = _latency_to_bars(latency_ms)
        warning    = bars == 2
        critical   = bars <= 1

        raw_severity = 'critical' if critical else 'warning' if warning else 'good'

        # Spike filter
        if raw_severity == pending_severity:
            confirm_streak += 1
        else:
            pending_severity = raw_severity
            confirm_streak   = 1

        confirmed = raw_severity if confirm_streak >= CONFIRM_COUNT else 'good'

        # Secondary: WiFi context for the UI label
        wifi = read_wifi_context()

        # Determine mode for browser label
        if latency_ms is not None:
            mode = 'connected'
        else:
            state = _interface_operstate()
            mode  = 'ap' if state == 'up' else ('missing' if state is None else 'offline')

        payload = {
            'interface':   cfg.WIFI_INTERFACE,
            'mode':        mode,
            'latency_ms':  latency_ms,
            'quality_pct': wifi['quality_pct'] if wifi else None,
            'signal_dbm':  wifi['signal_dbm']  if wifi else None,
            'bars':        bars,
            'warning':     confirmed == 'warning',
            'critical':    confirmed == 'critical',
        }

        if payload != last_payload:
            emit_network_status(payload)
            last_payload = payload
        last_emit = now

        time.sleep(0.2)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Auto-discovery thread
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _handle_server_beacon(data):
    """Parse one received datagram and adopt it if it is a valid server beacon.

    Returns True when cfg.SERVER_URL now holds a usable server address.
    Rejects loopback addresses: a laptop with no default route (rover hotspot
    with no internet) can otherwise advertise 127.0.0.1, which would leave the
    rover pointing its WebSocket and mission polling at itself.
    """
    msg = data.decode('utf-8', errors='ignore').strip()
    if not msg.startswith(cfg.SERVER_BEACON + ':'):
        return False

    parts = msg.split(':')
    if len(parts) != 3:
        return False

    server_ip, server_port = parts[1], parts[2]
    if server_ip.startswith('127.') or not server_port.isdigit():
        print(f"[DISCOVERY] Ignoring unusable server beacon: {msg}")
        return False

    discovered = f"http://{server_ip}:{server_port}"
    if discovered != cfg.SERVER_URL:
        cfg.SERVER_URL = discovered
        print(f"[DISCOVERY] Server found → {cfg.SERVER_URL}")
    cfg.server_discovered.set()
    return True


def discovery_thread():
    """Broadcast rover IP via UDP and wait for laptop to reply with its IP.

    Broadcast → "IRONSCOUT_ROVER:<pi-ip>:8000"
    Reply     ← "IRONSCOUT_SERVER:<laptop-ip>:5000"

    Fires server_discovered event when SERVER_URL is set so websocket_thread
    can unblock and connect. Keeps broadcasting after discovery to handle
    laptop restarts.

    One socket does both send and receive, bound to DISCOVERY_PORT. That is
    load-bearing, not tidiness: the laptop replies to the UDP source address
    of the beacon, so broadcasting from a second, unbound socket made every
    reply land on that socket's ephemeral port — where nothing ever called
    recvfrom() — while the bound listener waited on DISCOVERY_PORT forever.
    The laptop saw the rover; the rover never saw the laptop.
    """
    if cfg.SERVER_URL:
        print(f"[DISCOVERY] Manual SERVER_URL: {cfg.SERVER_URL}")
        cfg.server_discovered.set()
        return

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.bind(('', cfg.DISCOVERY_PORT))

    last_ip = None
    beacon  = None

    while cfg.running:
        # Rebuild the beacon whenever our own IP changes (hotspot reconnect,
        # DHCP lease change) so we never advertise a stale stream address.
        own_ip = _get_own_ip()
        if own_ip != last_ip:
            last_ip = own_ip
            beacon  = f"{cfg.ROVER_BEACON}:{own_ip}:{cfg.MJPEG_PORT}".encode()
            print(f"[DISCOVERY] Broadcasting rover at {own_ip}:{cfg.MJPEG_PORT} ...")

        try:
            sock.sendto(beacon, (cfg.DISCOVERY_BCAST, cfg.DISCOVERY_PORT))
        except OSError as e:
            # No route / interface down — keep looping, WiFi may come back.
            print(f"[DISCOVERY] Broadcast error: {e}")

        # Drain every datagram queued in this listen window rather than
        # reading exactly one. Our own broadcast loops back to us on most
        # kernels, so the server's reply is frequently the *second* packet.
        deadline = time.monotonic() + cfg.DISCOVERY_LISTEN_WINDOW
        while cfg.running:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                sock.settimeout(remaining)
                data, _addr = sock.recvfrom(256)
            except socket.timeout:
                break
            except OSError as e:
                print(f"[DISCOVERY] Recv error: {e}")
                break
            _handle_server_beacon(data)

        time.sleep(cfg.DISCOVERY_INTERVAL)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Mission detection
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def fetch_active_mission():
    """Poll /api/active_mission until a mission is found.
    Sets cfg.MISSION_ID and fires mission_ready event.
    Returns True on success, False if rover is shutting down."""
    print("[ROVER] Waiting for active mission...")
    while cfg.running:
        try:
            r = requests.get(f"{cfg.SERVER_URL}/api/active_mission", timeout=3)
            d = r.json()
            if d.get('found'):
                cfg.MISSION_ID = d['mission_id']
                print(f"[ROVER] Mission {cfg.MISSION_ID} — {d.get('location', '')}")
                cfg.mission_ready.set()
                return True
            print("[ROVER] No active mission yet. Retrying in 3s...")
        except Exception as e:
            print(f"[ROVER] Server unreachable ({e}). Retrying in 3s...")
        time.sleep(3)
    return False

def _wait_for_next_mission():
    """Poll for a new mission after the current one ends.
    Reconnects WebSocket and fires mission_ready when found."""
    while cfg.running and cfg.MISSION_ID is None:
        try:
            r = requests.get(f"{cfg.SERVER_URL}/api/active_mission", timeout=3)
            d = r.json()
            if d.get('found'):
                cfg.MISSION_ID = d['mission_id']
                print(f"[ROVER] New mission → {cfg.MISSION_ID}")
                cfg.mission_ready.set()
                if not sio.connected:
                    # Same non-websocket-only policy as websocket_thread():
                    # let engineio negotiate rather than demanding an upgrade
                    # the server may not support.
                    sio.connect(cfg.SERVER_URL, transports=['polling', 'websocket'],
                                auth={'token': cfg.ROVER_AUTH_TOKEN}, retry=True)
                else:
                    sio.emit('join_rover', {'mission_id': cfg.MISSION_ID})
                return
        except Exception as e:
            print(f"[ROVER] Waiting for mission failed: {e}")
        time.sleep(3)

def websocket_thread():
    """Connect to the Flask server WebSocket after discovery and mission
    detection, and stay alive for the rest of the rover's uptime.

    Two layers of resilience against connection failure:
      - retry=True makes sio.connect() apply python-socketio's own
        exponential-backoff reconnection logic to the very FIRST connect
        attempt, not just to a drop after a connection already succeeded.
        sio_client's reconnection=True above only covers the latter on its
        own — that was the original bug here: any transient failure on
        attempt #1 (a slow server, a brief network hiccup right at the
        handshake) permanently ended this thread, with no way to recover
        short of physically power-cycling the Pi.
      - The outer while loop is a second safety net for the rarer case
        where connect() still raises despite retry=True (an explicitly
        aborted reconnect, or a malformed URL) — the thread never exits
        while cfg.running is True, whatever the actual failure was.
    """
    print("[WS] Waiting for server discovery...")
    if not cfg.server_discovered.wait(timeout=120):
        print("[WS] Discovery timeout — no server found. Exiting.")
        return
    if not fetch_active_mission():
        return

    # WebSocket first (lowest latency for control), but never websocket-only.
    # A server that cannot accept WebSocket upgrades — Flask-SocketIO in
    # threading mode without simple-websocket installed is the realistic
    # case — rejects a websocket-only handshake while still serving every
    # HTTP route normally. That failure mode is invisible from the operator
    # side: video and mission polling work, telemetry never arrives. Falling
    # back to polling keeps the rover reporting on a degraded link instead.
    transport_plan = [['websocket'], ['polling', 'websocket']]
    attempt = 0

    while cfg.running:
        transports = transport_plan[min(attempt, len(transport_plan) - 1)]
        print(f"[WS] Connecting to {cfg.SERVER_URL} via {'+'.join(transports)}...")
        try:
            sio.connect(cfg.SERVER_URL, transports=transports,
                        auth={'token': cfg.ROVER_AUTH_TOKEN}, retry=True)
            attempt = 0          # this transport works — prefer it again next time
            sio.wait()
            # sio.wait() only returns once the connection is over for good
            # (reconnection=True already retries ordinary drops
            # internally) — loop back and start a fresh connect attempt
            # rather than letting the thread end.
        except Exception as e:
            attempt += 1
            if attempt == 1:
                print("[WS] WebSocket handshake failed. The server may be "
                      "missing simple-websocket — falling back to polling.")
            print(f"[WS] Connection failed: {e}. "
                  f"Retrying in {cfg.WS_RECONNECT_FALLBACK_DELAY}s...")
            time.sleep(cfg.WS_RECONNECT_FALLBACK_DELAY)