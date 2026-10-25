"""
rover_motor_driver.py — Hiwonder 4-Channel Encoder Motor Driver (I2C)
======================================================================
Hardware abstraction for the Hiwonder "Encoder Motor Module" v1.4 used by
the suspension tracked chassis. Replaces the GPIO/L298N motor path.

This module owns ONE responsibility: turning signed per-channel output
values into I2C register writes, and reading the board's telemetry back.
It holds no movement logic, no command names and no speed policy — those
stay in rover_hardware.execute_command() where they already live.

Board interface (from Hiwonder's 4-Channel Encoder Motor Driver manual):

    addr 0x34, I2C bus 1, 400 kHz

    reg 0x00  battery voltage      2 bytes, little-endian, millivolts
    reg 0x14  motor type           1 byte  (0 none, 1 TT, 2 N20, 3 JGB)
    reg 0x15  encoder polarity     1 byte  (0 or 1)
    reg 0x1F  fixed PWM            4 signed bytes, -100..100, open loop
    reg 0x33  fixed speed          4 signed bytes, pulses/10 ms, closed loop
    reg 0x3C  encoder totals       16 bytes, four little-endian int32

Two control modes, selected by cfg.MOTOR_CONTROL_MODE:

  'pwm'    Open loop (reg 0x1F). Duty cycle straight through, no speed
           regulation. Works regardless of encoder wiring, so this is the
           safe default for bring-up and the mode to use until the
           encoders have been verified on the bench.

  'speed'  Closed loop (reg 0x33). The board regulates to a pulse rate
           using encoder feedback, so the rover holds speed up a slope.
           Requires MOTOR_ENCODER_POLARITY to be correct — Hiwonder's
           manual warns that a wrong value makes the motor run at full
           speed or refuse to move, which is why this is not the default.

Degradation: every public method returns safely (or raises a single,
catchable OSError) when smbus2 is missing or the board does not ACK.
A write that fails raises so rover_hardware can mark the command FAULT
and let the motor watchdog retry — silently swallowing a failed STOP
would leave the rover driving with nothing to correct it.
"""

import struct
import threading
import time

import rover_config as cfg

try:
    import smbus2
    SMBUS_AVAILABLE = True
except ImportError:
    SMBUS_AVAILABLE = False
    print("[WARN] smbus2 not available — motor driver disabled.")


# Number of motor channels the board exposes. Writes to the PWM and speed
# registers are always 4 bytes wide even when only two motors are fitted;
# the unused channels are held at 0.
CHANNEL_COUNT = 4

# One retry on a failed transfer. I2C on a vibrating chassis drops the odd
# transaction; a single immediate retry clears nearly all of them without
# masking a genuinely dead bus (which fails both attempts and raises).
_I2C_RETRIES = 1
_I2C_RETRY_DELAY = 0.002


class HiwonderMotorDriver:
    """Signed per-channel output for the Hiwonder 0x34 encoder motor board.

    Not safe to share across threads without the internal lock, which every
    public method takes. The lock protects the board's register state as a
    unit: without it a retry from one thread could land between another
    thread's two writes and leave the board running a half-updated command.
    """

    def __init__(self, bus_num=None, address=None, control_mode=None):
        self.bus_num = cfg.MOTOR_I2C_BUS if bus_num is None else bus_num
        self.address = cfg.MOTOR_I2C_ADDR if address is None else address
        self.control_mode = (cfg.MOTOR_CONTROL_MODE
                             if control_mode is None else control_mode)
        self._bus = None
        self._lock = threading.RLock()
        self._last_outputs = (0, 0, 0, 0)

    # ── Lifecycle ────────────────────────────────────────────────────────

    @property
    def available(self):
        """True once the board has been opened and configured."""
        return self._bus is not None

    def connect(self):
        """Open the bus and write motor type and encoder polarity.

        Returns True on success. Returns False (without raising) when the
        board is absent or smbus2 is missing, so the rover still boots and
        reports sensors with no motors — the same degradation policy the
        rest of rover_hardware follows.
        """
        if not SMBUS_AVAILABLE:
            return False
        with self._lock:
            try:
                self._bus = smbus2.SMBus(self.bus_num)
                # Order matters: the board latches motor type before it can
                # interpret encoder polarity meaningfully.
                self._write_block(cfg.MOTOR_REG_TYPE, [cfg.MOTOR_TYPE])
                time.sleep(0.005)
                self._write_block(cfg.MOTOR_REG_ENCODER_POLARITY,
                                  [cfg.MOTOR_ENCODER_POLARITY])
                time.sleep(0.005)
                # Never inherit a previous run's motion across a restart.
                self._write_outputs((0, 0, 0, 0))
            except Exception as e:
                print(f"[WARN] Motor driver not found at "
                      f"0x{self.address:02X} on bus {self.bus_num} ({e}). "
                      f"Motors disabled.")
                self._close_bus()
                return False
        print(f"[OK] Motor driver online — 0x{self.address:02X}, "
              f"{self.control_mode} mode, motor type {cfg.MOTOR_TYPE}.")
        return True

    def close(self):
        """Stop the motors and release the bus. Safe to call twice."""
        with self._lock:
            if self._bus is not None:
                try:
                    self._write_outputs((0, 0, 0, 0))
                except Exception:
                    pass        # shutting down anyway; nothing left to retry
            self._close_bus()

    def _close_bus(self):
        if self._bus is not None:
            try:
                self._bus.close()
            except Exception:
                pass
            self._bus = None

    # ── Raw transfers ────────────────────────────────────────────────────

    def _write_block(self, register, values):
        """Write a byte list to a register, with one retry.

        Raises OSError when both attempts fail. Callers above translate
        that into a FAULT state the watchdog keeps retrying.
        """
        if self._bus is None:
            return
        payload = [v & 0xFF for v in values]
        last_err = None
        for attempt in range(_I2C_RETRIES + 1):
            try:
                self._bus.write_i2c_block_data(self.address, register, payload)
                return
            except OSError as e:
                last_err = e
                if attempt < _I2C_RETRIES:
                    time.sleep(_I2C_RETRY_DELAY)
        raise last_err

    def _read_block(self, register, length):
        """Read a byte list from a register, with one retry.

        Returns None instead of raising: a failed telemetry read should
        degrade the reading, not interrupt driving.
        """
        if self._bus is None:
            return None
        for attempt in range(_I2C_RETRIES + 1):
            try:
                return self._bus.read_i2c_block_data(self.address, register,
                                                     length)
            except OSError:
                if attempt < _I2C_RETRIES:
                    time.sleep(_I2C_RETRY_DELAY)
        return None

    # ── Motor output ─────────────────────────────────────────────────────

    def _write_outputs(self, outputs):
        register = (cfg.MOTOR_REG_FIXED_SPEED if self.control_mode == 'speed'
                    else cfg.MOTOR_REG_FIXED_PWM)
        self._write_block(register, list(outputs))
        self._last_outputs = tuple(outputs)

    def set_outputs(self, left, right):
        """Drive the two track channels with signed output values.

        left / right — signed. In 'pwm' mode the range is -100..100 duty
        percent; in 'speed' mode it is pulses per 10 ms, bounded by
        cfg.MOTOR_MAX_PULSES. Positive is forward before the per-side
        inversion in rover_hardware is applied.

        Values are clamped to the signed-byte range the board accepts, so
        a miscalculated setpoint can never wrap around into full reverse.
        """
        limit = (cfg.MOTOR_MAX_PULSES if self.control_mode == 'speed'
                 else cfg.MOTOR_MAX_PWM)
        channels = [0] * CHANNEL_COUNT
        channels[cfg.MOTOR_CHANNEL_LEFT] = _clamp_signed(left, limit)
        channels[cfg.MOTOR_CHANNEL_RIGHT] = _clamp_signed(right, limit)
        with self._lock:
            self._write_outputs(tuple(channels))

    def stop(self):
        """Zero every channel. Used by the deadman and on shutdown."""
        with self._lock:
            self._write_outputs((0, 0, 0, 0))

    @property
    def last_outputs(self):
        """The last values written, for diagnostics and tests."""
        return self._last_outputs

    # ── Board telemetry ──────────────────────────────────────────────────

    def read_battery_mv(self):
        """Pack voltage in millivolts, or None if the read failed.

        This is the supply feeding the motor outputs, measured by the
        board's own ADC — the same rail the 3S pack sits on. Accuracy is
        not specified by Hiwonder, so treat it as approximate until it has
        been compared against a multimeter (see rover_motor_test.py).
        """
        data = self._read_block(cfg.MOTOR_REG_BATTERY, 2)
        if not data or len(data) < 2:
            return None
        return data[0] | (data[1] << 8)

    def read_encoders(self):
        """Accumulated pulse counts for all four channels, or None.

        Returns a 4-tuple of signed 32-bit counts. Pulses per wheel
        revolution is a property of this specific motor and has to be
        measured — see cfg.ENCODER_PULSES_PER_REV.
        """
        data = self._read_block(cfg.MOTOR_REG_ENCODER_TOTAL, 16)
        if not data or len(data) < 16:
            return None
        try:
            return struct.unpack('<4i', bytes(data[:16]))
        except struct.error:
            return None

    def reset_encoders(self):
        """Zero all four accumulated counts.

        The board clears them on a 16-byte zero write, not a single byte —
        writing one zero only clears the first channel.
        """
        with self._lock:
            self._write_block(cfg.MOTOR_REG_ENCODER_TOTAL, [0] * 16)


def _clamp_signed(value, limit):
    """Clamp to +/- limit and round to the nearest whole signed byte."""
    limit = max(0, min(127, int(limit)))
    try:
        v = int(round(float(value)))
    except (TypeError, ValueError):
        return 0
    return max(-limit, min(limit, v))


def open_driver():
    """Create and connect a driver. Returns the instance either way.

    The instance is returned even when connect() fails, so callers always
    have an object to talk to — its methods become no-ops rather than
    raising AttributeError on None. Check .available to tell the
    difference.
    """
    driver = HiwonderMotorDriver()
    driver.connect()
    return driver