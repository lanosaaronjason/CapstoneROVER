"""
rover_config.py — IronScout Rover Configuration
=================================================
Single source of truth for:
  - Runtime configuration and thresholds
  - GPIO pin assignments and I2C device addresses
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
# Motor driver — Hiwonder 4-Channel Encoder Motor Module v1.4 (I2C)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Replaces the L298N GPIO driver used by the previous wheeled chassis. The
# board sits on the same I2C bus as the MPU6050 (0x68) — each smbus2 call
# is one kernel-level atomic transfer, so the two devices interleave safely.
#
# Board revision note: this project uses v1.4. The reversed SDA/SCL
# silkscreen is a v1.2 defect and does NOT apply — wire the labels as
# printed. On v1.4 a healthy PWR LED flickers rather than sitting steady.

MOTOR_I2C_BUS  = 1
MOTOR_I2C_ADDR = 0x34

# Register map, from Hiwonder's 4-Channel Encoder Motor Driver manual.
MOTOR_REG_BATTERY           = 0x00  # 2 bytes LE, millivolts
MOTOR_REG_TYPE              = 0x14  # 1 byte
MOTOR_REG_ENCODER_POLARITY  = 0x15  # 1 byte, 0 or 1
MOTOR_REG_FIXED_PWM         = 0x1F  # 4 signed bytes, -100..100 (open loop)
MOTOR_REG_FIXED_SPEED       = 0x33  # 4 signed bytes, pulses/10ms (closed loop)
MOTOR_REG_ENCODER_TOTAL     = 0x3C  # 16 bytes, four int32 LE

# Motor type the board uses to interpret its encoder input.
MOTOR_TYPE_WITHOUT_ENCODER = 0
MOTOR_TYPE_TT              = 1
MOTOR_TYPE_N20             = 2
MOTOR_TYPE_JGB             = 3

# This chassis ships JGB3865-520R45-12V motors (45:1 reduction, 150 rpm).
# Type 3 is the only JGB option the board offers, but its built-in
# assumption is a different reduction ratio, so the board's own notion of
# "pulses per revolution" does not match these motors. That affects nothing
# in open-loop mode and only affects the speed SCALE in closed-loop mode —
# it is why ENCODER_PULSES_PER_REV below has to be measured rather than
# taken from any datasheet.
MOTOR_TYPE = MOTOR_TYPE_JGB

# 0 or 1. Only used in closed-loop mode. Hiwonder's manual: if the motor
# runs at full speed or refuses to move in closed loop, flip this.
MOTOR_ENCODER_POLARITY = 0

# 'pwm'   — open loop, register 0x1F. No speed regulation, but works
#           regardless of encoder wiring. The safe bring-up default.
# 'speed' — closed loop, register 0x33. Holds speed under load, but a
#           wrong MOTOR_ENCODER_POLARITY causes a runaway. Switch to this
#           only after rover_motor_test.py confirms the encoders count
#           cleanly in both directions.
MOTOR_CONTROL_MODE = 'speed'

# Which board channel each track is plugged into. M1 = 0, M2 = 1.
MOTOR_CHANNEL_LEFT  = 1
MOTOR_CHANNEL_RIGHT = 0

# The two motors face opposite directions on a differential chassis, so one
# side must be driven negative to move the rover forward. Which side that
# is depends on how the motors were wired — VERIFY with rover_motor_test.py
# before the first drive and flip whichever is wrong. Getting this wrong
# makes the rover spin in place instead of driving forward.
MOTOR_INVERT_LEFT  = False
MOTOR_INVERT_RIGHT = False

# Swap left and right if the tracks respond to the wrong controls. Also
# verified by the bench test; the previous chassis's LEFT/RIGHT mapping was
# compensated in the L298N wiring, which no longer exists.
MOTOR_SWAP_SIDES = True

# Output ceilings. MOTOR_MAX_PWM is the board's own -100..100 duty range.
# MOTOR_MAX_PULSES is the closed-loop setpoint ceiling; Hiwonder documents
# the usable range as roughly +/-50 pulses per 10 ms depending on the motor.
MOTOR_MAX_PWM    = 100
MOTOR_MAX_PULSES = 50

# Cap applied to the operator's 0-100 speed before it reaches the board.
# Holding this below 100 keeps current inside what the thin Hiwonder power
# cable is comfortable with, and a tracked rover loses very little useful
# capability at the top of its range. Raise once current draw is measured.
MOTOR_SPEED_CEILING = 85

# Encoder pulses per wheel revolution. UNMEASURED — the board's assumed
# ratio for motor type 3 does not match these 45:1 motors, and no Hiwonder
# document states the figure for JGB3865-520R45. Measure it with
# rover_motor_test.py (turn a wheel 10 revolutions by hand, read register
# 0x3C, divide) before anything computes distance or true speed.
ENCODER_PULSES_PER_REV = None
WHEEL_DIAMETER_MM      = None   # measure the track drive sprocket

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Battery monitoring — 3S1P Li-ion via the motor driver's ADC
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Register 0x00 on the motor board reports the pack voltage it is running
# from, so no INA219 or separate ADC is needed. Voltage is a rough fuel
# gauge, not a precise one: a Li-ion discharge curve is nearly flat across
# the middle of its range, so the derived percentage is approximate. The
# percentage is smoothed and load-compensated below to keep it from jumping
# every time the motors draw current.

BATTERY_CELLS = 3

# Per-cell voltage to state-of-charge, in millivolts. Typical NMC 18650 /
# 21700 resting curve. Linear interpolation between points.
BATTERY_CURVE_MV = [
    (4200, 100.0),
    (4000,  85.0),
    (3850,  70.0),
    (3700,  50.0),
    (3600,  30.0),
    (3500,  20.0),
    (3400,  10.0),
    (3200,   0.0),
]

# Rolling window over which readings are averaged. At BATTERY_INTERVAL
# below this is about a minute of history — long enough to ride out the
# sag from a pivot turn without lagging a real discharge.
BATTERY_SAMPLE_COUNT = 12
BATTERY_INTERVAL     = 5.0    # seconds between ADC reads

# Added back to the measured voltage while the motors are commanded, to
# compensate for sag under load. Rough: it is the pack's internal
# resistance times the motor current, neither of which is measured here.
# Set from observation — park the rover, note the voltage, then drive and
# note it again; the difference is roughly this value.
BATTERY_LOAD_OFFSET_MV = 300

# Percentage at or below which the dashboard reading is flagged as an
# alert. Keep comfortably above the BMS cutoff so there is time to drive
# the rover home rather than carry it.
BATTERY_WARN_PCT = 20.0

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# GPIO pin assignments (BCM numbering)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# The motor driver no longer uses GPIO — see the I2C section above. These
# are the remaining directly-wired peripherals.

# HC-SR04 ultrasonic
US_TRIG = 5     # physical pin 29
US_ECHO = 6     # physical pin 31

# MPU6050 I2C address (shares bus 1 with the motor driver at 0x34)
MPU_ADDR = 0x68

# Pan/tilt servo PWM pins. Signal only — servo POWER comes from the 5 V
# buck converter, not from the Pi's 5 V pins: two stalling servos can pull
# over an amp and brown the Pi out mid-mission.
SERVO_PAN_PIN  = 12   # physical pin 32
SERVO_TILT_PIN = 13   # physical pin 33

# Servo pulse width at 0° and 180° (µs). If a servo buzzes at its far
# ends it is pushing on its end stop: narrow this (e.g. 600–2400).
SERVO_MIN_US = 500
SERVO_MAX_US = 2500

# How fast the camera may turn (degrees per second). servo_thread eases
# toward the target at this rate instead of jumping 1.5° per joystick
# step. Kept a little above the joystick's own rate (1.5° per 80 ms =
# ~19°/s) so the camera keeps up without lagging behind the stick.
SERVO_SPEED_DPS = 25

# Software-PWM fallback only (hardware PWM not enabled): cut the signal once
# the camera has been still this long. RPi.GPIO pulses wobble, so a held
# signal makes the servo twitch in place — but cutting it after every
# step, as the old code did, made it stutter while moving.
SERVO_RELEASE_S = 0.5

# Flashlight (on/off from the Monitor page). Not wired yet: None means
# "not available" — the rover logs that once and the button says so.
# Drive the LED through a logic-level MOSFET/transistor or a relay module;
# a GPIO pin gives a few mA and cannot power a flashlight directly.
# Free pins: avoid 2/3 (I2C), 5/6 (ultrasonic), 12/13 (servos).
FLASHLIGHT_PIN = None          # BCM number, e.g. 26 (physical pin 37)
# Most MOSFET boards switch on with HIGH. Many relay modules switch on with
# LOW: set False for those, or "off" would light it.
FLASHLIGHT_ACTIVE_HIGH = True

# WiFi interface to monitor for signal strength
WIFI_INTERFACE = os.getenv("WIFI_INTERFACE", "wlan0")

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Shared mutable state — written and read across threads
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

running          = True    # set to False on shutdown to stop all threads
current_command  = "STOP"  # last executed movement command
obstacle_blocked = False   # True while an obstacle is within OBSTACLE_DIST
network_blocked  = False   # True while the rover is near the edge of Wi-Fi range

# Battery state. Both are populated by sensor_thread once the motor driver
# is reporting. battery_level stays at its placeholder and is not emitted
# while BATTERY_MONITORED is False — a fixed "100%" sitting on the
# dashboard for an entire mission is indistinguishable from a genuinely
# healthy pack, which is worse than showing nothing.
#
# BATTERY_MONITORED is now set at runtime by rover_hardware.setup_motors():
# True when the motor driver answers on I2C (its register 0x00 is the
# voltage source), False when it does not. It is no longer a hardcoded
# flag, so a rover running without the driver board still degrades to
# "not reported" rather than showing fabricated data.
battery_level     = 100.0   # percent, meaningless until BATTERY_MONITORED
battery_voltage   = None    # volts, None until first successful read
BATTERY_MONITORED = False

flashlight_on    = False   # last state written to FLASHLIGHT_PIN
servo_pan        = 90      # current pan angle (degrees)
servo_tilt_angle = 90      # current tilt angle (degrees)
obstacle_logged  = False   # de-bounce flag for obstacle alerts
roll_logged      = False   # de-bounce flag for roll tilt alerts
pitch_logged     = False   # de-bounce flag for pitch tilt alerts
battery_logged   = False   # de-bounce flag for low-battery alerts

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