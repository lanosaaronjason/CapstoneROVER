"""
rover_hardware.py — IronScout Hardware Abstraction Layer
=========================================================
Handles all physical hardware on the Raspberry Pi:
  - Hiwonder 4-ch encoder motor driver (I2C 0x34, tracked chassis)
  - HC-SR04 ultrasonic  (obstacle detection)
  - MPU6050 gyroscope   (tilt monitoring via I2C)
  - Pan/tilt servos     (camera aim via PWM)
  - Motor deadman       (auto-stop when motion commands stop arriving)
  - Pack voltage        (read from the motor driver's own ADC)

All functions degrade gracefully when hardware is unavailable —
they log a warning and return safe defaults instead of crashing.

MOTOR DRIVER MIGRATION
----------------------
The suspension tracked chassis replaced the wheeled rover's L298N, so the
motor path is now I2C register writes instead of GPIO pin writes. The
public contract is unchanged on purpose:

    set_motors(lf, rf, lb, rb)   — direction, as before
    set_speed(left_pct, right_pct) — magnitude 0-100, as before
    execute_command(cmd, speed, curve) — unchanged

Everything above this layer (the deadman, the obstacle stop, the Wi-Fi
range lock, rover_network.on_command) calls through those three and did
not need to change. What differs underneath: the L298N took direction and
magnitude on separate pins, while the Hiwonder board takes one signed
value per channel. So both setters now write into shared state and flush
a combined signed output — each still takes effect on its own, matching
the old behaviour where either call alone moved the hardware.
"""

import collections
import math
import os
import threading
import time

import rover_config as cfg
import rover_motor_driver as motordrv

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Hardware availability flags
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

try:
    import RPi.GPIO as GPIO
    GPIO_AVAILABLE = True
except ImportError:
    GPIO_AVAILABLE = False
    print("[WARN] RPi.GPIO not available — servos and ultrasonic disabled.")

try:
    import smbus2
    I2C_AVAILABLE = True
except ImportError:
    I2C_AVAILABLE = False
    print("[WARN] smbus2 not available — MPU6050 tilt disabled.")

# The motor driver instance, set by setup_motors(). None until then, so
# every motor call is a no-op on a machine with no board attached.
_motor_driver = None

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Motor safety state
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# execute_command() is called from several threads (socket handler, sensor
# thread, watchdog, shutdown). The lock makes each command's direction and
# magnitude writes atomic so a STOP can never interleave with a motion
# command. RLock so the watchdog can hold it while calling execute_command().
_motor_lock = threading.RLock()

# Monotonic time of the last accepted motion command. Read by the watchdog.
_last_motion_ts = 0.0

# Current commanded direction and magnitude, combined into one signed value
# per side by _apply_motors(). Direction is -1 / 0 / +1 per side; magnitude
# is the operator's 0-100 speed percentage.
_motor_direction = (0, 0)      # (left, right)
_motor_magnitude = (0.0, 0.0)  # (left_pct, right_pct)

MOTION_COMMANDS = frozenset({
    'FORWARD', 'FORWARD_LEFT', 'FORWARD_RIGHT',
    'BACKWARD', 'BACKWARD_LEFT', 'BACKWARD_RIGHT',
    'LEFT', 'RIGHT',
})

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Initialisation
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def setup_motors(driver=None):
    """Open the Hiwonder motor driver over I2C.

    Returns the driver instance, which is usable (as a no-op) even when the
    board did not answer — callers never have to None-check it.

    Also decides cfg.BATTERY_MONITORED: the board's register 0x00 is the
    only voltage source on this rover, so battery telemetry is reported
    exactly when the board is present. A rover running without it shows
    "not reported" rather than a fabricated 100%.

    driver — inject a pre-built driver (used by the tests). When given, it
             is adopted as-is and not reconnected.
    """
    global _motor_driver
    _motor_driver = driver if driver is not None else motordrv.open_driver()
    cfg.BATTERY_MONITORED = bool(getattr(_motor_driver, 'available', False))
    if not cfg.BATTERY_MONITORED:
        print("[WARN] No motor driver — battery telemetry will not be sent.")
    return _motor_driver


def setup_gpio():
    """Initialise the remaining GPIO peripherals (ultrasonic + servos).

    Returns (pwm_pan, pwm_tilt), or (None, None) when GPIO is unavailable.

    The motor PWM channels this used to return are gone: the tracked
    chassis's driver is an I2C device, set up by setup_motors() instead.
    """
    if not GPIO_AVAILABLE:
        setup_flashlight()      # only to log, once, why it is unavailable
        return None, None

    GPIO.setmode(GPIO.BCM)
    GPIO.setwarnings(False)

    # Ultrasonic pins
    GPIO.setup(cfg.US_TRIG, GPIO.OUT)
    GPIO.setup(cfg.US_ECHO, GPIO.IN)

    pan, tilt = _open_servos()
    setup_flashlight()

    print("[OK] GPIO initialized.")
    return pan, tilt

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Flashlight
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# One GPIO output (cfg.FLASHLIGHT_PIN). Not wired yet, so everything here
# must cope with no pin: the rover logs it once and reports "not
# available", and nothing raises. set_flashlight(False) is called from the
# deadman and the disconnect handlers, which must carry on regardless.

_flashlight_ready    = False
_flashlight_warned   = False
_flashlight_listener = None     # rover_network reports changes to the server
# Pins other parts of the rover already use (BCM) are added in
# setup_flashlight(); I2C is fixed.
_FLASHLIGHT_TAKEN = {2: 'I2C SDA', 3: 'I2C SCL'}


def _flashlight_unavailable(reason):
    global _flashlight_warned
    if not _flashlight_warned:
        _flashlight_warned = True
        print(f"[WARN] Flashlight not available: {reason}.")


def _flashlight_level(on):
    lit = on if cfg.FLASHLIGHT_ACTIVE_HIGH else not on
    return GPIO.HIGH if lit else GPIO.LOW


def setup_flashlight():
    """Configure the flashlight pin with the light off. Returns True if the
    flashlight can be used."""
    global _flashlight_ready
    _flashlight_ready = False
    cfg.flashlight_on = False
    pin = cfg.FLASHLIGHT_PIN
    if pin is None:
        _flashlight_unavailable("FLASHLIGHT_PIN is not set in rover_config.py")
        return False
    if not GPIO_AVAILABLE:
        _flashlight_unavailable("RPi.GPIO is not installed")
        return False
    taken = dict(_FLASHLIGHT_TAKEN)
    taken.update({cfg.US_TRIG: 'ultrasonic TRIG', cfg.US_ECHO: 'ultrasonic ECHO',
                  cfg.SERVO_PAN_PIN: 'pan servo', cfg.SERVO_TILT_PIN: 'tilt servo'})
    if pin in taken:
        _flashlight_unavailable(f"FLASHLIGHT_PIN {pin} is already the {taken[pin]} pin")
        return False
    try:
        # initial= sets the level as the pin becomes an output, so an
        # active-low relay never clicks on for a moment at boot.
        GPIO.setup(pin, GPIO.OUT, initial=_flashlight_level(False))
    except Exception as e:
        _flashlight_unavailable(f"could not set up GPIO {pin} ({e})")
        return False
    _flashlight_ready = True
    print(f"[OK] Flashlight on GPIO {pin} "
          f"(on = {'HIGH' if cfg.FLASHLIGHT_ACTIVE_HIGH else 'LOW'}).")
    return True


def flashlight_available():
    return _flashlight_ready


def set_flashlight_listener(fn):
    """fn() is called (in its own thread) after the light changes state."""
    global _flashlight_listener
    _flashlight_listener = fn


def set_flashlight(on):
    """Switch the flashlight. Returns the state it is in afterwards.
    Never raises and never waits on the network: the server is told from
    a separate thread, because a caller may be the deadman."""
    on = bool(on)
    if not _flashlight_ready:
        if on:
            _flashlight_unavailable("FLASHLIGHT_PIN is not set in rover_config.py")
        return False
    try:
        GPIO.output(cfg.FLASHLIGHT_PIN, _flashlight_level(on))
    except Exception as e:
        print(f"[WARN] Flashlight switch failed: {e}")
        return cfg.flashlight_on
    changed = cfg.flashlight_on != on
    cfg.flashlight_on = on
    if changed:
        print(f"[OK] Flashlight {'on' if on else 'off'}.")
        listener = _flashlight_listener
        if listener is not None:
            try:
                threading.Thread(target=listener, name="flashlight-report",
                                 daemon=True).start()
            except Exception as e:
                print(f"[WARN] Could not report flashlight change: {e}")
    return on

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Motor control
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _control_mode():
    """Active control mode, preferring the driver's own setting."""
    if _motor_driver is not None:
        return getattr(_motor_driver, 'control_mode', cfg.MOTOR_CONTROL_MODE)
    return cfg.MOTOR_CONTROL_MODE


def _scale_output(signed_pct):
    """Map a signed 0-100 percentage to the board's output units.

    The operator's speed percentage is capped at cfg.MOTOR_SPEED_CEILING
    before scaling, which keeps current inside what the chassis's supplied
    power cable is comfortable carrying.
    """
    ceiling = max(0.0, min(100.0, float(cfg.MOTOR_SPEED_CEILING)))
    pct = max(-ceiling, min(ceiling, float(signed_pct)))
    if _control_mode() == 'speed':
        return pct / 100.0 * cfg.MOTOR_MAX_PULSES
    return pct


def _apply_motors():
    """Combine direction and magnitude and write them to the board.

    Caller must hold _motor_lock. Raises whatever the driver raises so
    execute_command() can mark the command FAULT and let the watchdog
    retry — a silently swallowed STOP would leave the rover driving.
    """
    if _motor_driver is None:
        return

    ldir, rdir = _motor_direction
    lmag, rmag = _motor_magnitude
    left, right = ldir * lmag, rdir * rmag

    # Chassis-specific corrections. Each is verified by rover_motor_test.py
    # on the bench; the old L298N wiring used to absorb these.
    if cfg.MOTOR_SWAP_SIDES:
        left, right = right, left
    if cfg.MOTOR_INVERT_LEFT:
        left = -left
    if cfg.MOTOR_INVERT_RIGHT:
        right = -right

    _motor_driver.set_outputs(_scale_output(left), _scale_output(right))


def set_motors(lf, rf, lb=False, rb=False):
    """Set motor direction. Same contract as the L298N version.

    lf/rf = left-forward / right-forward
    lb/rb = left-backward / right-backward

    Takes effect immediately at the current magnitude, so a STOP's
    direction clear stops the rover without waiting for set_speed().
    """
    global _motor_direction
    with _motor_lock:
        left  = 1 if lf else (-1 if lb else 0)
        right = 1 if rf else (-1 if rb else 0)
        _motor_direction = (left, right)
        _apply_motors()


def set_speed(left_pct, right_pct):
    """Set motor magnitude. Accepts 0–100 percent, as before."""
    global _motor_magnitude
    with _motor_lock:
        _motor_magnitude = (max(0.0, min(100.0, float(left_pct))),
                            max(0.0, min(100.0, float(right_pct))))
        _apply_motors()


def execute_command(cmd, speed=80, curve=1.0):
    """Execute a movement command. Thread-safe.
    speed : 0–100 overall speed percentage
    curve : 0.0–1.0 multiplier for inner wheel during diagonal movement

    Any unrecognised command is treated as STOP. Every motion command
    refreshes the deadman timestamp; the watchdog stops the motors if
    motion is not refreshed within cfg.COMMAND_TIMEOUT.

    The command-to-direction table below is unchanged from the L298N
    build, deliberately: this migration swaps the driver, not the control
    semantics. If a track turns the wrong way on the new chassis, correct
    it with cfg.MOTOR_INVERT_* / MOTOR_SWAP_SIDES rather than editing
    these rows, so the mapping stays the one the tests pin.

    One exception: the four diagonal rows give their `slow` side to the
    second set_speed() argument. With this rover's calibration (rover_config:
    channels 1/0 and MOTOR_SWAP_SIDES) the first argument reaches the
    physical RIGHT track — the pivot rows already work that way — so the
    diagonals used to slow the wrong track: FORWARD_LEFT curved right.
    No config change could fix that without also reversing the pivots.
    """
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
            elif cmd == 'FORWARD_LEFT':    set_motors(True,  True);              set_speed(full, slow)
            elif cmd == 'FORWARD_RIGHT':   set_motors(True,  True);              set_speed(slow, full)
            elif cmd == 'BACKWARD':        set_motors(False, False, True, True); set_speed(full, full)
            elif cmd == 'BACKWARD_LEFT':   set_motors(False, False, True, True); set_speed(full, slow)
            elif cmd == 'BACKWARD_RIGHT':  set_motors(False, False, True, True); set_speed(slow, full)
            elif cmd == 'LEFT':            set_motors(True,  False, False, True); set_speed(full, full)
            elif cmd == 'RIGHT':           set_motors(False, True,  True, False); set_speed(full, full)
            else:                          set_motors(False, False);              set_speed(0, 0)
        except Exception:
            # The I2C write may not have landed. Never record STOP here:
            # the watchdog treats anything other than STOP as unsafe and
            # keeps retrying.
            cfg.current_command = 'FAULT'
            raise

        # Record state only once the board actually matches it.
        cfg.current_command = cmd

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Motor deadman — command watchdog
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Primary fail-safe for link loss. It runs on the Pi, so it still works when
# WiFi, the laptop server, or the browser has failed. The socket 'disconnect'
# event is not enough on its own: Engine.IO can take tens of seconds to
# declare a dead link.
#
# It also covers a failure mode specific to the new driver: an I2C write
# that does not reach the board leaves the motors running whatever they
# were last told. A missed STOP is retried every WATCHDOG_INTERVAL until
# one succeeds.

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
                # After the STOP, outside the motor lock. set_flashlight
                # never raises or waits on the network, so it cannot delay
                # or end this loop.
                set_flashlight(False)
        except Exception as e:
            print(f"[SAFETY] Watchdog error (still running): {e}")
        time.sleep(cfg.WATCHDOG_INTERVAL)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Motor board retry
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# A board that did not answer at boot (pack switched on after the Pi, a
# loose I2C lead) used to stay disabled until the program was restarted:
# every motor command became a silent no-op and the operator's screen
# showed nothing wrong.

MOTOR_RETRY_S = 10.0


def motor_reconnect_thread(emit_telemetry_fn):
    """Keep trying to open the motor board until it answers, then exit.

    While it is missing, 'MotorDriver' = 0 is sent with every attempt so
    the Monitor page can say why the rover will not move; 1 once it is
    back. connect() zeroes every channel on success, so the motors start
    stopped — the deadman and the command path are unchanged."""
    driver = _motor_driver
    if (driver is None or getattr(driver, 'available', False)
            or not motordrv.SMBUS_AVAILABLE):
        return
    while cfg.running:
        time.sleep(MOTOR_RETRY_S)
        try:
            if driver.connect():
                cfg.BATTERY_MONITORED = True
                emit_telemetry_fn("MotorDriver", 1)
                return
            emit_telemetry_fn("MotorDriver", 0)
        except Exception as e:
            print(f"[WARN] Motor driver retry error: {e}")

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Encoder odometry
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def read_encoder_counts():
    """Accumulated encoder pulses as (left, right), or (None, None).

    Raw counts only. Converting these to distance needs
    cfg.ENCODER_PULSES_PER_REV and cfg.WHEEL_DIAMETER_MM, both of which
    are unmeasured for these motors — see encoder_distance_mm().
    """
    if _motor_driver is None:
        return None, None
    counts = _motor_driver.read_encoders()
    if counts is None:
        return None, None
    return counts[cfg.MOTOR_CHANNEL_LEFT], counts[cfg.MOTOR_CHANNEL_RIGHT]


def encoder_distance_mm(pulses):
    """Convert a pulse count to millimetres travelled, or None.

    Returns None until both calibration constants are measured. Returning
    a confidently wrong distance would be worse than returning nothing —
    the board's assumed gear ratio for motor type 3 does not match these
    45:1 motors, so no published figure can be substituted here.
    """
    if (cfg.ENCODER_PULSES_PER_REV in (None, 0)
            or cfg.WHEEL_DIAMETER_MM in (None, 0)
            or pulses is None):
        return None
    revolutions = pulses / float(cfg.ENCODER_PULSES_PER_REV)
    return revolutions * math.pi * float(cfg.WHEEL_DIAMETER_MM)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Battery — pack voltage from the motor driver's ADC
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

_battery_samples = collections.deque(maxlen=cfg.BATTERY_SAMPLE_COUNT)


def _pack_mv_to_percent(pack_mv):
    """Interpolate a 3S pack voltage onto the cell discharge curve.

    Accurate to roughly +/-10%. A Li-ion curve is almost flat between 70%
    and 30%, so voltage cannot resolve the middle of the range finely —
    coulomb counting would, but that needs a current sensor this rover
    does not carry. The number is good enough to decide when to drive
    home, which is the only decision it informs.
    """
    cell_mv = pack_mv / float(cfg.BATTERY_CELLS)
    curve = cfg.BATTERY_CURVE_MV

    if cell_mv >= curve[0][0]:
        return 100.0
    if cell_mv <= curve[-1][0]:
        return 0.0

    for (hi_mv, hi_pct), (lo_mv, lo_pct) in zip(curve, curve[1:]):
        if lo_mv <= cell_mv <= hi_mv:
            span = hi_mv - lo_mv
            if span == 0:
                return lo_pct
            ratio = (cell_mv - lo_mv) / float(span)
            return lo_pct + ratio * (hi_pct - lo_pct)
    return 0.0


def read_battery():
    """Sample the pack and return (volts, percent), or (None, None).

    Two corrections are applied before the curve lookup:

    Load compensation — the pack sags while the motors draw current, so a
    raw reading taken mid-turn reads several percent low and the dashboard
    number jumps every time the operator moves. cfg.BATTERY_LOAD_OFFSET_MV
    is added back whenever a motion command is active.

    Smoothing — readings are averaged over cfg.BATTERY_SAMPLE_COUNT
    samples so the percentage moves gradually instead of stepping.
    """
    if _motor_driver is None:
        return None, None
    raw_mv = _motor_driver.read_battery_mv()
    if raw_mv is None or raw_mv <= 0:
        return None, None

    compensated = raw_mv
    if cfg.current_command in MOTION_COMMANDS:
        compensated += cfg.BATTERY_LOAD_OFFSET_MV

    _battery_samples.append(compensated)
    smoothed_mv = sum(_battery_samples) / float(len(_battery_samples))

    return round(raw_mv / 1000.0, 2), round(_pack_mv_to_percent(smoothed_mv), 1)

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
    """Initialise MPU6050 over I2C. Returns smbus2.SMBus or None.

    Shares bus 1 with the motor driver at 0x34. No cross-device lock is
    needed: each smbus2 call is a single transfer and the kernel's i2c-dev
    layer holds the adapter lock for its duration, so a motor write cannot
    land inside a tilt read.
    """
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
    Z up), matching the existing roll formula's convention. The tracked
    chassis moves the IMU to a new plate, so re-check on hardware which
    axis is actually which — the atan2 math is standard either way."""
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

# Why the camera used to jitter on missions: RPi.GPIO software PWM times
# its pulses from a Python thread, so they wobble whenever the Pi is busy
# (camera, motors, Wi-Fi), and set_servo() cut the signal 0.1 s after every
# 1.5° joystick step — the servo started and stopped ~10 times a second and
# went loose in between. Now the Pi's hardware PWM (pulses generated by the
# chip itself, steady under any load) drives the servos with the signal held
# on, and servo_thread eases toward the target. RPi.GPIO remains only as a
# fallback when hardware PWM is not enabled.
#
# Not pigpio: it is not packaged on current Raspberry Pi OS and never
# supported the Pi 5. The kernel's PWM driver needs no extra package, only
# this line in /boot/firmware/config.txt (then reboot):
#     dtoverlay=pwm-2chan,pin=12,func=4,pin2=13,func2=4

SERVO_TICK = 0.02   # 50 Hz — one update per servo frame
SERVO_PERIOD_NS = 20_000_000

PWM_SYSFS = '/sys/class/pwm'
# GPIO12/13 are channels 0/1 of the first PWM controller on every Pi from
# the 3 to the 5. Matched by controller name, not chip number: the number
# moves between models and kernels (Pi 5 was pwmchip2, now pwmchip0), and
# the Pi 5's fan has its own PWM controller (1f0009c000) that must not be
# grabbed by mistake.
_PWM_CHANNEL = {12: 0, 13: 1}
_PWM_CONTROLLERS = ('1f00098000.pwm',   # Pi 5 (RP1 PWM0)
                    '20c000.pwm')       # Pi 3 / Pi 4 (PWM0)

def _angle_to_us(angle):
    """Convert servo angle (0–180°) to pulse width in µs."""
    return cfg.SERVO_MIN_US + (cfg.SERVO_MAX_US - cfg.SERVO_MIN_US) * angle / 180.0


def _sysfs_write(path, value, retry_s=0.0):
    """Write one sysfs value. retry_s covers the moment just after export,
    when the new channel's files exist but udev has not yet given the gpio
    group write access to them."""
    deadline = time.monotonic() + retry_s
    while True:
        try:
            with open(path, 'w') as f:
                f.write(str(value))
            return
        except (PermissionError, FileNotFoundError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _find_pwm_chip():
    """Return the sysfs path of the PWM chip that drives GPIO12/13."""
    fix = ("hardware PWM not enabled — add "
           "'dtoverlay=pwm-2chan,pin=12,func=4,pin2=13,func2=4' to "
           "/boot/firmware/config.txt and reboot")
    try:
        names = sorted(os.listdir(PWM_SYSFS))
    except OSError:
        raise RuntimeError(fix)
    for name in names:
        path = os.path.join(PWM_SYSFS, name)
        if any(c in os.path.realpath(path) for c in _PWM_CONTROLLERS):
            return path
    raise RuntimeError(fix)


class _HardwarePwmServo:
    """Pulses generated by the Pi's PWM hardware: steady however busy the
    Pi is, so the signal stays on and the servo holds its position firmly."""
    holds = True

    def __init__(self, chip, pin):
        channel = _PWM_CHANNEL[pin]
        self.dir = os.path.join(chip, f'pwm{channel}')
        if not os.path.isdir(self.dir):
            _sysfs_write(os.path.join(chip, 'export'), channel)
        # duty_cycle first: the kernel rejects a period shorter than the
        # current duty, which a channel left over from a previous run may have.
        _sysfs_write(self._file('duty_cycle'), 0, retry_s=2.0)
        _sysfs_write(self._file('period'), SERVO_PERIOD_NS)
        _sysfs_write(self._file('enable'), 1)

    def _file(self, name):
        return os.path.join(self.dir, name)

    def write(self, angle):
        _sysfs_write(self._file('duty_cycle'), int(round(_angle_to_us(angle) * 1000)))

    def release(self):
        _sysfs_write(self._file('duty_cycle'), 0)

    def stop(self):
        self.release()
        _sysfs_write(self._file('enable'), 0)


class _SoftServo:
    """RPi.GPIO software PWM fallback. Pulses wobble under load, so
    servo_thread releases it once the camera is still (holds = False)."""
    holds = False

    def __init__(self, pin):
        GPIO.setup(pin, GPIO.OUT)
        self.pwm = GPIO.PWM(pin, 50)
        self.pwm.start(0)

    def write(self, angle):
        self.pwm.ChangeDutyCycle(_angle_to_us(angle) / 20000.0 * 100.0)  # 20 ms frame

    def release(self):
        self.pwm.ChangeDutyCycle(0)

    def stop(self):
        self.pwm.stop()


def _open_servos():
    """Return (pan, tilt) servos: hardware PWM if enabled, otherwise
    RPi.GPIO software PWM.

    In hardware mode the servo pins are never passed to GPIO.setup():
    that would switch them from PWM back to plain outputs until reboot."""
    try:
        chip = _find_pwm_chip()
        servos = (_HardwarePwmServo(chip, cfg.SERVO_PAN_PIN),
                  _HardwarePwmServo(chip, cfg.SERVO_TILT_PIN))
        print("[OK] Servos on hardware PWM (smooth).")
        return servos
    except Exception as e:
        print(f"[WARN] Servos on software PWM, expect jitter: {e}")
    return _SoftServo(cfg.SERVO_PAN_PIN), _SoftServo(cfg.SERVO_TILT_PIN)


class _ServoAxis:
    """One servo's eased output. update() is called every SERVO_TICK."""

    def __init__(self, servo):
        self.servo = servo
        self.pos = None          # last angle written; None = unknown (boot)
        self.moved_at = 0.0
        self.released = True

    def update(self, target, max_step, now):
        if self.servo is None:
            return
        target = max(0.0, min(180.0, float(target)))
        if self.pos is None or abs(target - self.pos) <= max_step:
            # Land exactly on the target: stepping by float increments
            # could leave a tiny remainder that keeps "moving" forever,
            # and the software fallback would then never release.
            new = target
        else:
            new = self.pos + (max_step if target > self.pos else -max_step)

        if new != self.pos:
            self.servo.write(new)
            self.pos = new
            self.moved_at = now
            self.released = False
        elif (not self.servo.holds and not self.released
              and now - self.moved_at >= cfg.SERVO_RELEASE_S):
            self.servo.release()
            self.released = True


def servo_thread(pan, tilt):
    """Ease pan and tilt toward cfg.servo_pan / cfg.servo_tilt_angle.

    Both axes update every tick, so neither waits on the other (the old
    loop slept 0.1 s per servo move, holding tilt up behind pan)."""
    max_step = cfg.SERVO_SPEED_DPS * SERVO_TICK
    pan_axis, tilt_axis = _ServoAxis(pan), _ServoAxis(tilt)
    while cfg.running:
        now = time.monotonic()
        pan_axis.update(cfg.servo_pan, max_step, now)
        tilt_axis.update(cfg.servo_tilt_angle, max_step, now)
        time.sleep(SERVO_TICK)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Sensor thread — reads all sensors and emits telemetry
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def sensor_thread(bus, emit_telemetry_fn):
    """Run the sensor loop, and restart it if it raises.

    A failed I2C STOP (execute_command re-raises it) used to end this
    thread for good: cfg.obstacle_blocked kept its last value — forward
    stayed locked until the Pi was restarted — and telemetry stopped.
    The STOP itself is not lost: execute_command has already marked the
    command FAULT, so the motor watchdog keeps retrying it."""
    while True:
        try:
            _sensor_loop(bus, emit_telemetry_fn)
            return
        except Exception as e:
            if not cfg.running:
                return
            print(f"[SAFETY] Sensor thread error (restarting): {e}")
            time.sleep(0.5)


def _sensor_loop(bus, emit_telemetry_fn):
    """Read ultrasonic, tilt (roll + pitch), and battery sensors in a loop.
    Blocks until mission_ready event fires so telemetry always
    carries a valid mission_id.

    emit_telemetry_fn — callable from rover_network.emit_telemetry
    """
    print("[OK] Sensor thread started — waiting for mission...")
    cfg.mission_ready.wait()
    print(f"[OK] Sensor thread active for mission {cfg.MISSION_ID}.")

    last_battery_read = 0.0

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
        # Read from the motor driver's ADC (register 0x00) rather than the
        # INA219 the old docs called for — the driver board already measures
        # the rail it runs from, so no extra hardware is needed.
        #
        # Rate-limited: the pack discharges over hours, so sampling it at
        # the sensor loop's 10 Hz would waste I2C bandwidth that the motor
        # commands share, for no extra resolution.
        #
        # Still skipped entirely while BATTERY_MONITORED is False (no
        # driver board present) — see the note in rover_config: a constant
        # fabricated reading is worse than an honest blank.
        if cfg.BATTERY_MONITORED and time.monotonic() - last_battery_read >= cfg.BATTERY_INTERVAL:
            last_battery_read = time.monotonic()
            volts, percent = read_battery()
            if percent is not None:
                cfg.battery_voltage = volts
                cfg.battery_level   = percent
                is_low = percent <= cfg.BATTERY_WARN_PCT
                if is_low and not cfg.battery_logged:
                    print(f"[ROVER] LOW BATTERY: {percent:.0f}% ({volts:.2f}V)")
                    cfg.battery_logged = True
                elif not is_low:
                    cfg.battery_logged = False
                # 'Battery' is a percentage by contract — the server writes
                # it straight into Rovers.BatteryLevel as a float. Voltage
                # goes out under its own sensor type so the honest number
                # is recorded alongside the estimated one.
                emit_telemetry_fn("Battery", percent, alert=is_low)
                emit_telemetry_fn("BatteryVoltage", volts, alert=is_low)

        time.sleep(cfg.TELE_INTERVAL)