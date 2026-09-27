"""
rover_hardware.py — IronScout Hardware Abstraction Layer
=========================================================
Handles all physical hardware on the Raspberry Pi:
  - L298N motor driver  (GPIO PWM)
  - HC-SR04 ultrasonic  (obstacle detection)
  - MPU6050 gyroscope   (tilt monitoring via I2C)
  - Pan/tilt servos     (camera aim via PWM)
  - Motor deadman       (auto-stop when motion commands stop arriving)

All functions degrade gracefully when hardware is unavailable —
they log a warning and return safe defaults instead of crashing.
"""

import time
import math
import threading
import rover_config as cfg

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Hardware availability flags
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

try:
    import RPi.GPIO as GPIO
    GPIO_AVAILABLE = True
except ImportError:
    GPIO_AVAILABLE = False
    print("[WARN] RPi.GPIO not available — motors and servos disabled.")

try:
    import smbus2
    I2C_AVAILABLE = True
except ImportError:
    I2C_AVAILABLE = False
    print("[WARN] smbus2 not available — MPU6050 tilt disabled.")

# Internal PWM handles — set by setup_gpio(), used by set_speed()
_pwm_a = None
_pwm_b = None

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Motor safety state
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# execute_command() is called from several threads (socket handler, sensor
# thread, watchdog, shutdown). The lock makes each command's 6 pin writes
# atomic so a STOP can never interleave with a motion command.
# RLock so the watchdog can hold it while calling execute_command().
_motor_lock = threading.RLock()

# Monotonic time of the last accepted motion command. Read by the watchdog.
_last_motion_ts = 0.0

MOTION_COMMANDS = frozenset({
    'FORWARD', 'FORWARD_LEFT', 'FORWARD_RIGHT',
    'BACKWARD', 'BACKWARD_LEFT', 'BACKWARD_RIGHT',
    'LEFT', 'RIGHT',
})

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# GPIO initialisation
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def setup_gpio():
    """Initialise all GPIO pins and return (pwm_a, pwm_b, pwm_pan, pwm_tilt).
    Returns (None, None, None, None) when GPIO is unavailable."""
    global _pwm_a, _pwm_b
    if not GPIO_AVAILABLE:
        return None, None, None, None

    GPIO.setmode(GPIO.BCM)
    GPIO.setwarnings(False)

    # Motor direction pins
    for pin in [cfg.IN1, cfg.IN2, cfg.IN3, cfg.IN4, cfg.ENA, cfg.ENB]:
        GPIO.setup(pin, GPIO.OUT)

    # Ultrasonic pins
    GPIO.setup(cfg.US_TRIG, GPIO.OUT)
    GPIO.setup(cfg.US_ECHO, GPIO.IN)

    # Motor PWM at 1kHz
    _pwm_a = GPIO.PWM(cfg.ENA, 1000)
    _pwm_b = GPIO.PWM(cfg.ENB, 1000)
    _pwm_a.start(0)
    _pwm_b.start(0)

    # Servo PWM at 50Hz
    GPIO.setup(cfg.SERVO_PAN_PIN,  GPIO.OUT)
    GPIO.setup(cfg.SERVO_TILT_PIN, GPIO.OUT)
    pwm_pan  = GPIO.PWM(cfg.SERVO_PAN_PIN,  50)
    pwm_tilt = GPIO.PWM(cfg.SERVO_TILT_PIN, 50)
    pwm_pan.start(0)
    pwm_tilt.start(0)

    print("[OK] GPIO initialized.")
    return _pwm_a, _pwm_b, pwm_pan, pwm_tilt

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Motor control
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def set_motors(lf, rf, lb=False, rb=False):
    """Set motor direction pins directly.
    lf/rf = left-forward / right-forward
    lb/rb = left-backward / right-backward"""
    if not GPIO_AVAILABLE:
        return
    GPIO.output(cfg.IN1, GPIO.HIGH if lf else GPIO.LOW)
    GPIO.output(cfg.IN2, GPIO.HIGH if lb else GPIO.LOW)
    GPIO.output(cfg.IN3, GPIO.HIGH if rf else GPIO.LOW)
    GPIO.output(cfg.IN4, GPIO.HIGH if rb else GPIO.LOW)

def set_speed(left_pct, right_pct):
    """Set motor PWM duty cycle. Accepts 0–100 percent."""
    if not GPIO_AVAILABLE or _pwm_a is None:
        return
    _pwm_a.ChangeDutyCycle(max(0, min(100, left_pct)))
    _pwm_b.ChangeDutyCycle(max(0, min(100, right_pct)))

def execute_command(cmd, speed=80, curve=1.0):
    """Execute a movement command. Thread-safe.
    speed : 0–100 overall speed percentage
    curve : 0.0–1.0 multiplier for inner wheel during diagonal movement

    Any unrecognised command is treated as STOP. Every motion command
    refreshes the deadman timestamp; the watchdog stops the motors if
    motion is not refreshed within cfg.COMMAND_TIMEOUT."""
    global _last_motion_ts

    if cmd not in MOTION_COMMANDS:
        cmd = 'STOP'

    with _motor_lock:
        if cmd != 'STOP':
            _last_motion_ts = time.monotonic()

        full = speed
        slow = speed * curve

        try:
            if   cmd == 'FORWARD':         set_motors(True,  True);              set_speed(full, full)
            elif cmd == 'FORWARD_LEFT':    set_motors(True,  True);              set_speed(slow, full)
            elif cmd == 'FORWARD_RIGHT':   set_motors(True,  True);              set_speed(full, slow)
            elif cmd == 'BACKWARD':        set_motors(False, False, True, True); set_speed(full, full)
            elif cmd == 'BACKWARD_LEFT':   set_motors(False, False, True, True); set_speed(slow, full)
            elif cmd == 'BACKWARD_RIGHT':  set_motors(False, False, True, True); set_speed(full, slow)
            elif cmd == 'LEFT':            set_motors(True,  False, False, True); set_speed(full, full)
            elif cmd == 'RIGHT':           set_motors(False, True,  True, False); set_speed(full, full)
            else:                          set_motors(False, False);              set_speed(0, 0)
        except Exception:
            # Pins may be half-written. Never record STOP here: the watchdog
            # treats anything other than STOP as unsafe and keeps retrying.
            cfg.current_command = 'FAULT'
            raise

        # Record state only once the pins actually match it.
        cfg.current_command = cmd

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Motor deadman — command watchdog
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Primary fail-safe for link loss. It runs on the Pi, so it still works when
# WiFi, the laptop server, or the browser has failed. The socket 'disconnect'
# event is not enough on its own: Engine.IO can take tens of seconds to
# declare a dead link.

def motor_watchdog_thread():
    """Stop the motors if the active motion command has not been refreshed
    within cfg.COMMAND_TIMEOUT. Never exits on error: a dead watchdog means
    no deadman, so every exception is logged and the loop continues."""
    print(f"[OK] Motor watchdog active — timeout {cfg.COMMAND_TIMEOUT:.2f}s")
    while cfg.running:
        try:
            tripped = None
            with _motor_lock:
                if cfg.current_command != 'STOP':
                    idle = time.monotonic() - _last_motion_ts
                    if idle > cfg.COMMAND_TIMEOUT:
                        tripped = (cfg.current_command, idle)
                        execute_command('STOP', speed=0)
            if tripped:
                print(f"[SAFETY] Deadman tripped — no command for "
                      f"{tripped[1]:.2f}s, stopped '{tripped[0]}'.")
        except Exception as e:
            print(f"[SAFETY] Watchdog error (still running): {e}")
        time.sleep(cfg.WATCHDOG_INTERVAL)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Ultrasonic sensor — HC-SR04
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def read_ultrasonic():
    """Measure distance in cm using HC-SR04 time-of-flight.
    Returns 999.0 on timeout or when GPIO is unavailable."""
    if not GPIO_AVAILABLE:
        return 999.0
    GPIO.output(cfg.US_TRIG, False)
    time.sleep(0.000002)
    GPIO.output(cfg.US_TRIG, True)
    time.sleep(0.00001)
    GPIO.output(cfg.US_TRIG, False)

    t0 = time.time()
    while GPIO.input(cfg.US_ECHO) == 0:
        if time.time() - t0 > 0.04:
            return 999.0
        time.sleep(0.0001)  # yield briefly instead of spinning a full CPU
                             # core at 100% for up to 40ms — the added
                             # ~0.1ms of measurement jitter this can add
                             # is negligible next to the sensor's own
                             # accuracy, and matters most in the worst
                             # case (a disconnected/faulty ECHO pin
                             # hitting the full 40ms timeout every single
                             # call, 10x/sec, entirely busy otherwise)
    t1 = time.time()
    while GPIO.input(cfg.US_ECHO) == 1:
        if time.time() - t1 > 0.04:
            return 999.0
        time.sleep(0.0001)
    t2 = time.time()
    return round((t2 - t1) * 17150, 2)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# IMU — MPU6050 tilt estimation
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def setup_mpu():
    """Initialise MPU6050 over I2C. Returns smbus2.SMBus or None."""
    if not I2C_AVAILABLE:
        return None
    try:
        bus = smbus2.SMBus(1)
        bus.write_byte_data(cfg.MPU_ADDR, 0x6B, 0)  # wake up
        print("[OK] MPU6050 initialized.")
        return bus
    except Exception as e:
        print(f"[WARN] MPU6050 not found ({e}). Tilt disabled.")
        return None

def read_tilt(bus):
    """Read roll AND pitch angles in degrees from MPU6050 accelerometer data.
    Uses atan2 on raw accelerometer axes (±2g range).
    Returns (roll, pitch) tuple, or (None, None) when the bus is
    unavailable or a read fails.

    Roll  = rotation around the forward axis — tipping side to side
            (e.g. one side dropping into a rut, a cross-slope).
    Pitch = rotation around the side axis — tipping nose up/down (e.g.
            climbing a ramp or ledge, or about to tip forward down one).
            Previously only roll was computed, so a rover pitching
            forward on a slope — arguably the more common tip-over risk
            for a ground vehicle that drives forward/backward — never
            triggered a tilt alert at all.

    Assumes the standard MPU6050 mounting convention (X forward, Y right,
    Z up), matching the existing roll formula's convention. If this
    chassis has it mounted differently, verify on hardware which axis is
    actually which — the atan2 math itself is standard either way."""
    if bus is None:
        return None, None
    try:
        def raw(reg):
            h = bus.read_byte_data(cfg.MPU_ADDR, reg)
            l = bus.read_byte_data(cfg.MPU_ADDR, reg + 1)
            v = (h << 8) | l
            return -((65535 - v) + 1) if v >= 0x8000 else v

        ax = raw(0x3B) / 16384.0
        ay = raw(0x3D) / 16384.0
        az = raw(0x3F) / 16384.0
        roll  = math.degrees(math.atan2(ay, math.sqrt(ax**2 + az**2)))
        pitch = math.degrees(math.atan2(-ax, math.sqrt(ay**2 + az**2)))
        return round(roll, 2), round(pitch, 2)
    except Exception:
        return None, None

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Servos — pan/tilt camera mount
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _angle_to_duty(angle):
    """Convert servo angle (0–180°) to PWM duty cycle (2.5–12.5%)."""
    return 2.5 + (angle / 180.0) * 10.0

def set_servo(pwm, angle):
    """Move servo to angle and disable PWM to prevent jitter."""
    if not GPIO_AVAILABLE or pwm is None:
        return
    pwm.ChangeDutyCycle(_angle_to_duty(max(0, min(180, angle))))
    time.sleep(0.1)
    pwm.ChangeDutyCycle(0)

def servo_thread(pwm_pan, pwm_tilt):
    """Move servos only when angle changes to avoid unnecessary PWM pulses."""
    last_pan, last_tilt = 90, 90
    while cfg.running:
        if cfg.servo_pan != last_pan:
            set_servo(pwm_pan, cfg.servo_pan)
            last_pan = cfg.servo_pan
        if cfg.servo_tilt_angle != last_tilt:
            set_servo(pwm_tilt, cfg.servo_tilt_angle)
            last_tilt = cfg.servo_tilt_angle
        time.sleep(0.02)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Sensor thread — reads all sensors and emits telemetry
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def sensor_thread(bus, emit_telemetry_fn):
    """Read ultrasonic, tilt (roll + pitch), and battery sensors in a loop.
    Battery telemetry is only sent while cfg.BATTERY_MONITORED is True —
    see the note at that emit call for why.
    Blocks until mission_ready event fires so telemetry always
    carries a valid mission_id.

    emit_telemetry_fn — callable from rover_network.emit_telemetry
    """
    print("[OK] Sensor thread started — waiting for mission...")
    cfg.mission_ready.wait()
    print(f"[OK] Sensor thread active for mission {cfg.MISSION_ID}.")

    while cfg.running:
        # ── Ultrasonic ────────────────────────────────────────────────────────
        dist        = read_ultrasonic()
        is_obstacle = dist < cfg.OBSTACLE_DIST
        cfg.obstacle_blocked = is_obstacle

        if is_obstacle:
            if cfg.current_command in ('FORWARD', 'FORWARD_LEFT', 'FORWARD_RIGHT'):
                execute_command("STOP", speed=0)
            if not cfg.obstacle_logged:
                print(f"[ROVER] OBSTACLE: {dist:.1f}cm")
                emit_telemetry_fn("Ultrasonic", round(dist, 2), alert=True)
                cfg.obstacle_logged = True
        else:
            if cfg.obstacle_logged:
                cfg.obstacle_logged = False
            emit_telemetry_fn("Ultrasonic", round(dist, 2), alert=False)

        # ── MPU6050 Tilt (roll + pitch) ──────────────────────────────────────────
        roll, pitch = read_tilt(bus)
        if roll is not None:
            is_roll_tilt = abs(roll) > cfg.TILT_LIMIT
            if is_roll_tilt:
                if not cfg.roll_logged:
                    print(f"[ROVER] ROLL TILT: {roll:.1f}deg")
                    emit_telemetry_fn("Roll", roll, alert=True)
                    cfg.roll_logged = True
            else:
                if cfg.roll_logged:
                    cfg.roll_logged = False
                emit_telemetry_fn("Roll", roll, alert=False)
        else:
            cfg.roll_logged = False

        if pitch is not None:
            is_pitch_tilt = abs(pitch) > cfg.TILT_LIMIT
            if is_pitch_tilt:
                if not cfg.pitch_logged:
                    print(f"[ROVER] PITCH TILT: {pitch:.1f}deg")
                    emit_telemetry_fn("Pitch", pitch, alert=True)
                    cfg.pitch_logged = True
            else:
                if cfg.pitch_logged:
                    cfg.pitch_logged = False
                emit_telemetry_fn("Pitch", pitch, alert=False)
        else:
            cfg.pitch_logged = False

        # ── Battery ───────────────────────────────────────────────────────────
        # No real battery-sensing hardware is wired up yet (see
        # cfg.BATTERY_MONITORED). Sending the fixed placeholder value as
        # if it were live telemetry would show a constant, unchanging
        # "100%" for an entire mission, misleadingly indistinguishable
        # from a genuinely healthy battery — so it's simply not sent, and
        # the dashboard's existing "not yet reported" state is left to
        # speak for itself instead of showing fabricated data.
        if cfg.BATTERY_MONITORED:
            emit_telemetry_fn("Battery", round(cfg.battery_level, 1))

        time.sleep(cfg.TELE_INTERVAL)