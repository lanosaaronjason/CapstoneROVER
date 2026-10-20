"""
rover_config.py — IronScout Rover Configuration
=================================================
Single source of truth for:
  - Runtime configuration and thresholds
  - GPIO pin assignments
  - Shared mutable state accessed across threads
  - Threading synchronization events

All other rover modules import from here.
DO NOT import from other rover_*.py files here — this module has no dependencies.
"""

import os
import threading

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Server connection
# SERVER_URL is populated automatically by discovery_thread at runtime.
# Override via environment variable to skip discovery:
#   export IRONSCOUT_SERVER="http://192.168.x.x:5000"
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

SERVER_URL = os.getenv("IRONSCOUT_SERVER", "")  # set by discovery at runtime
MISSION_ID = None                                # set by fetch_active_mission()

# Shared secret the rover presents when connecting to the Flask server's
# Socket.IO endpoint, so the server can tell the real rover apart from an
# unauthenticated client claiming to be one (see socket_handlers.py).
# Must match ROVER_AUTH_TOKEN in app.py exactly. The laptop generates it on
# first run into rover/.rover_token — the file beside this one — so copying
# the rover/ folder to the Pi brings the token along. IRONSCOUT_ROVER_TOKEN
# overrides the file on either machine.
ROVER_TOKEN_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.rover_token')

def _load_rover_token():
    env_token = os.getenv("IRONSCOUT_ROVER_TOKEN")
    if env_token:
        return env_token
    try:
        with open(ROVER_TOKEN_PATH, 'r') as f:
            token = f.read().strip()
        if token:
            return token
    except OSError:
        pass
    # No built-in fallback: a default token would be public knowledge. The
    # server refuses an empty token, so the rover simply can't connect yet.
    print(f"[AUTH] No rover token found at {ROVER_TOKEN_PATH}.\n"
          f"[AUTH] Copy IronScout/rover/.rover_token from the laptop (it is "
          f"created when the server first starts), or set IRONSCOUT_ROVER_TOKEN.")
    return ""

ROVER_AUTH_TOKEN = _load_rover_token()

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Tunable thresholds
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

TELE_INTERVAL    = 0.1    # seconds between sensor readings
OBSTACLE_DIST    = 10     # cm — distance that triggers obstacle alert
TILT_LIMIT       = 30     # degrees — tilt angle that triggers tilt alert
NETWORK_INTERVAL = 1.0    # seconds between network health checks

# Wi-Fi range limit
# Forward motion is locked once the rover has used about 80% of its Wi-Fi
# range (about 20% of the signal left) so it cannot drive out of reach.
# Reverse and turning stay allowed so the operator can drive back into range.
# Lock when the link is down to RANGE_LIMIT_BARS of 5 latency bars, or the
# Wi-Fi quality is at or below RANGE_LIMIT_QUALITY_PCT. Unlock only once the
# link is back above RANGE_RELEASE_BARS and RANGE_RELEASE_QUALITY_PCT. The
# gap between the two stops the lock flickering at the edge of range.
RANGE_LIMIT_BARS          = 1     # 1 of 5 bars ≈ 20% signal left
RANGE_LIMIT_QUALITY_PCT   = 20.0  # % Wi-Fi link quality
RANGE_RELEASE_BARS        = 3
RANGE_RELEASE_QUALITY_PCT = 30.0

# Fallback delay for websocket_thread's own outer retry loop. This is a
# rare-path safety net, not the primary reconnection mechanism — that's
# sio.connect(..., retry=True), which reuses python-socketio's own
# exponential-backoff reconnection logic (2s, 4s, capped at 5s + jitter,
# retrying forever since reconnection_attempts=0). This constant only
# matters if connect() still raises despite retry=True (e.g. an explicit
# abort, or a malformed URL) — see rover_network.py's websocket_thread().
WS_RECONNECT_FALLBACK_DELAY = 3
MJPEG_PORT       = 8000   # port the rover MJPEG server listens on

# Motor deadman (command watchdog)
# The browser re-sends the active motion command every 80 ms while the
# operator holds a control. If no motion command arrives within
# COMMAND_TIMEOUT, the watchdog stops the motors. STOP never expires.
# Raise toward 0.7-1.0 s only if normal driving stutters on a good link;
# a higher value means the rover coasts farther after a link loss.
COMMAND_TIMEOUT   = 0.5   # seconds without a motion command before auto-stop
WATCHDOG_INTERVAL = 0.05  # seconds between watchdog checks

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Discovery protocol — must match app.py
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

DISCOVERY_PORT  = 5005
DISCOVERY_BCAST = '255.255.255.255'
ROVER_BEACON    = 'IRONSCOUT_ROVER'
SERVER_BEACON   = 'IRONSCOUT_SERVER'

# Beacon cadence. LISTEN_WINDOW is how long each cycle waits for the server
# reply before re-broadcasting; INTERVAL is the idle gap between cycles.
# Worst-case time to discover the laptop is roughly INTERVAL + LISTEN_WINDOW,
# so keep both small enough that a laptop restart is picked up in seconds.
DISCOVERY_LISTEN_WINDOW = 1.0   # seconds spent draining replies per cycle
DISCOVERY_INTERVAL      = 2.0   # seconds between broadcasts

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# GPIO pin assignments (BCM numbering)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# L298N motor driver
IN1, IN2 = 17, 27   # left motor direction
IN3, IN4 = 22, 23   # right motor direction
ENA      = 18       # left motor PWM speed
ENB      = 24       # right motor PWM speed

# HC-SR04 ultrasonic
US_TRIG = 5
US_ECHO = 6

# MPU6050 I2C address
MPU_ADDR = 0x68

# Pan/tilt servo PWM pins
SERVO_PAN_PIN  = 12
SERVO_TILT_PIN = 13

# WiFi interface to monitor for signal strength
WIFI_INTERFACE = os.getenv("WIFI_INTERFACE", "wlan0")

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Shared mutable state — written and read across threads
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

running          = True    # set to False on shutdown to stop all threads
current_command  = "STOP"  # last executed movement command
obstacle_blocked = False   # True while an obstacle is within OBSTACLE_DIST
network_blocked  = False   # True while the rover is near the edge of Wi-Fi range
battery_level    = 100.0   # placeholder value — meaningless while BATTERY_MONITORED is False
# No ADC/voltage-sensing hardware is wired up on this rover yet (see the
# docs' own note that this needs hardware — INA219 or similar). Rather
# than silently sending this fixed 100.0 as if it were live telemetry —
# which would sit on the dashboard looking like a real, unchanging full
# charge for an entire mission — sensor_thread skips emitting Battery
# telemetry entirely while this is False. Flip to True once real
# hardware and a real reading are wired in here.
BATTERY_MONITORED = False
servo_pan        = 90      # current pan angle (degrees)
servo_tilt_angle = 90      # current tilt angle (degrees)
obstacle_logged  = False   # de-bounce flag for obstacle alerts
roll_logged      = False   # de-bounce flag for roll tilt alerts
pitch_logged     = False   # de-bounce flag for pitch tilt alerts

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Threading synchronization events
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Fired by discovery_thread when SERVER_URL is confirmed.
# websocket_thread blocks on this so it never connects with an empty SERVER_URL.
server_discovered = threading.Event()

# Fired by fetch_active_mission() when MISSION_ID is confirmed.
# sensor_thread and network_thread block on this so telemetry packets
# never carry a None mission_id and get silently dropped server-side.
mission_ready = threading.Event()