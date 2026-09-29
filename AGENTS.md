# RoverProject — IronScout

Autonomous rover capstone. Raspberry Pi rover (Python, GPIO) streams video/telemetry to a laptop Flask server that runs YOLO detection and a web dashboard. They find each other by UDP broadcast (port 5005) and talk over Socket.IO.

## Commands
- Laptop server deps: `pip install -r IronScout/requirements.txt`
- Run laptop server: `cd IronScout && python3 app.py` (auto-creates `database/` and `rover_recordings/`)
- Rover deps (on the Pi): `pip install -r IronScout/rover/requirements-rover.txt --break-system-packages`
- Run rover (on the Pi): `python3 IronScout/rover/rover_controller.py` (the only Pi entry point)
- Run tests (no Pi needed, fakes RPi.GPIO): `cd IronScout/rover && python3 -m unittest test_motor_deadman -v`
- Train model: `python3 IronScout/tools/train.py` (dataset prep: `coco_to_parts.py`, `split_dataset.py`)

## Structure
- `IronScout/app.py` — laptop server entry point; `server/` holds camera, discovery, yolo, recorder, routes, socket handlers
- `IronScout/rover/` — Pi code; copy the whole folder to the Pi. `rover_config.py` holds all pins and thresholds
- `IronScout/templates/`, `static/` — web dashboard (Jinja2, JS, CSS)
- `IronScout/tools/` — YOLO dataset/training scripts; `LABELING_RULES.md`
- `IronScout/best.pt` — trained YOLO11 weights (ultralytics 8.4.56)

## Hardware (BCM pins, see `rover_config.py`)
- Raspberry Pi + CSI camera (picamera2, MJPEG on port 8000)
- L298N: IN1=17, IN2=27, IN3=22, IN4=23, ENA=18, ENB=24
- HC-SR04: TRIG=5, ECHO=6 · MPU6050 on I2C 0x68 · Pan/tilt servos: 12/13

## Rules
- Never commit datasets, build output, or dependency folders
- Check `git status` before every `git add .`
- Motor commands go through `execute_command()` and must refresh the deadman (see `rover-conventions` skill)
