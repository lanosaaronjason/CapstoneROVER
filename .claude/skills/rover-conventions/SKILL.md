---
name: rover-conventions
description: Hardware pin map, command protocol, and coding rules for the IronScout rover. Use when writing, reviewing, or debugging firmware, motor control, or sensor code.
---

## Hardware
- Microcontroller: Raspberry Pi (runs `IronScout/rover/rover_controller.py` directly via `python3`, not Arduino/microcontroller firmware)
- Motor driver: L298N — IN1=GPIO17, IN2=GPIO27 (left direction), IN3=GPIO22, IN4=GPIO23 (right direction), ENA=GPIO18 (left PWM, 1kHz), ENB=GPIO24 (right PWM, 1kHz)
- Ultrasonic sensor (HC-SR04): TRIG=GPIO5, ECHO=GPIO6
- MPU6050 (I2C-1, tilt/roll/pitch): SDA=GPIO2, SCL=GPIO3, addr=0x68
- Pan/tilt servos (50Hz PWM): Pan=GPIO12, Tilt=GPIO13
- Camera: CSI ribbon (picamera2), separate MJPEG TCP server on port `MJPEG_PORT` (8000)

All GPIO numbers are BCM numbering (`GPIO.setmode(GPIO.BCM)`), defined in `IronScout/rover/rover_config.py`. Hardware access degrades gracefully — if `RPi.GPIO`/`smbus2` aren't importable, functions log a warning and return safe defaults instead of crashing (lets the code run off-Pi for testing).

## Command protocol
Not a serial link — control runs over Socket.IO (WebSocket, falling back to polling) between the rover and a Flask laptop server, discovered via UDP broadcast (port 5005).
- Motion commands (`rover_command` event): `FORWARD | FORWARD_LEFT | FORWARD_RIGHT | BACKWARD | BACKWARD_LEFT | BACKWARD_RIGHT | LEFT | RIGHT | STOP` (unrecognized → treated as `STOP`), with `speed` (0-100) and `curve` (0.0-1.0 inner-wheel multiplier) params
- Camera commands (`camera_command` event): `CAM_LEFT | CAM_RIGHT | CAM_UP | CAM_DOWN`
- `servo_update` event sets absolute pan/tilt angles directly
- Auth: rover presents `ROVER_AUTH_TOKEN` on connect; must match the server's `ROVER_AUTH_TOKEN`

## Build / run commands
- Install deps on the Pi: `pip install -r IronScout/rover/requirements-rover.txt --break-system-packages` (picamera2/RPi.GPIO may need `sudo apt install -y python3-picamera2 libcap-dev` instead — see comments in that file)
- Run the rover: `python3 IronScout/rover/rover_controller.py` — the only entry point; it wires up GPIO/I2C then starts all threads (motor watchdog, discovery, camera/MJPEG, sensors, network, servos, websocket)
- Run motor deadman tests (no Pi hardware needed, fakes `RPi.GPIO`): from `IronScout/rover/`, run `python3 -m unittest test_motor_deadman -v`

## Coding rules
- Every motor command must refresh the deadman (`_last_motion_ts`); `motor_watchdog_thread` auto-stops if no motion command arrives within `cfg.COMMAND_TIMEOUT` (0.5s) — never bypass this for a new command path
- All pin writes for a single motor command must go through `execute_command()`, which holds `_motor_lock` (RLock) so a STOP can never interleave with a motion command's writes
- On any exception mid-command, record state as `'FAULT'`, never `'STOP'` — the watchdog only treats `STOP` as safe, so a false `STOP` would suppress a real re-stop attempt
- `rover_config.py` has no internal imports — it's the dependency root for all other `rover_*.py` modules; don't add imports from other rover modules into it
- Sensor/network/servo threads block on `cfg.mission_ready` before emitting telemetry, so packets never carry a `None` mission_id
- Don't emit fabricated telemetry for unwired hardware (see `BATTERY_MONITORED` gating battery telemetry) — omit the reading rather than send a fixed placeholder value
