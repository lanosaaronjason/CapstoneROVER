#!/usr/bin/env python3
"""
rover_controller.py — IronScout Rover Entry Point
==================================================
This is the ONLY file you need to run on the Raspberry Pi:
  python3 rover_controller.py

Module responsibilities:
  rover_config.py   — constants, pin map, shared state, threading events
  rover_hardware.py — motors, ultrasonic, MPU6050, servos, motor deadman
  rover_camera.py   — picamera2 capture, HUD overlay, MJPEG TCP server
  rover_network.py  — discovery, WebSocket client, telemetry, link latency

WIRING:
  L298N:  IN1→GPIO17  IN2→GPIO27  IN3→GPIO22  IN4→GPIO23
          ENA→GPIO18(PWM)         ENB→GPIO24(PWM)
  HC-SR04: TRIG→GPIO5  ECHO→GPIO6
  MPU6050: SDA→GPIO2   SCL→GPIO3  (I2C-1)
  Servo Pan  → GPIO12 (PWM0)
  Servo Tilt → GPIO13 (PWM1)
  Camera     → CSI ribbon

INSTALL (on Pi):
  pip install -r requirements-rover.txt --break-system-packages
  (see requirements-rover.txt — picamera2/RPi.GPIO may already be
  present on Pi OS; ultralytics is NOT needed here, YOLO runs on the
  laptop server, see requirements.txt there)
"""

import time
import threading

import rover_config   as cfg
import rover_hardware as hw
import rover_camera   as cam
import rover_network  as net

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Hardware availability flag (from rover_hardware)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

try:
    import RPi.GPIO as GPIO
    GPIO_AVAILABLE = True
except ImportError:
    GPIO_AVAILABLE = False

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Main
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def main():
    print("=" * 50)
    print("  IronScout Rover Controller")
    print("=" * 50)

    # Initialise GPIO and I2C hardware
    pwm_a, pwm_b, pwm_pan, pwm_tilt = hw.setup_gpio()
    bus = hw.setup_mpu()

    # Start all threads — order matters:
    # 1. motor_watchdog_thread first, so the deadman is armed before any
    #    command can arrive
    # 2. discovery_thread must start before websocket_thread
    # 3. sensor_thread and network_thread will block on mission_ready internally
    threads = [
        threading.Thread(
            target=hw.motor_watchdog_thread,
            name="motor_watchdog",
            daemon=True
        ),
        threading.Thread(
            target=net.discovery_thread,
            name="discovery",
            daemon=True
        ),
        threading.Thread(
            target=cam.mjpeg_server_thread,
            name="mjpeg_server",
            daemon=True
        ),
        threading.Thread(
            target=cam.camera_thread,
            name="camera",
            daemon=True
        ),
        threading.Thread(
            target=hw.sensor_thread,
            args=(bus, net.emit_telemetry),
            name="sensors",
            daemon=True
        ),
        threading.Thread(
            target=net.network_thread,
            name="network",
            daemon=True
        ),
        threading.Thread(
            target=hw.servo_thread,
            args=(pwm_pan, pwm_tilt),
            name="servos",
            daemon=True
        ),
        threading.Thread(
            target=net.websocket_thread,
            name="websocket",
            daemon=True
        ),
    ]

    for t in threads:
        t.start()
        time.sleep(0.2)

    print("\n[OK] Rover online — awaiting server discovery")
    print("[  ] Ctrl+C to stop.\n")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[INFO] Shutting down...")
        cfg.running = False
        hw.execute_command("STOP", speed=0)
        if GPIO_AVAILABLE:
            for pwm in [pwm_a, pwm_b, pwm_pan, pwm_tilt]:
                if pwm:
                    pwm.stop()
            GPIO.cleanup()
        print("[OK] Done.")


if __name__ == "__main__":
    main()