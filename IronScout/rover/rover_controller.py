#!/usr/bin/env python3
"""
rover_controller.py — IronScout Rover Entry Point
==================================================
This is the ONLY file you need to run on the Raspberry Pi:
  python3 rover_controller.py

Module responsibilities:
  rover_config.py       — constants, pin map, shared state, threading events
  rover_motor_driver.py — Hiwonder 4-ch encoder motor board over I2C
  rover_hardware.py     — motors, ultrasonic, MPU6050, servos, deadman, battery
  rover_camera.py       — picamera2 capture, HUD overlay, MJPEG TCP server
  rover_network.py      — discovery, WebSocket client, telemetry, link latency

WIRING (suspension tracked chassis):
  Motor driver (Hiwonder 4-ch encoder module v1.4, I2C 0x34):
      SCL → GPIO3 (pin 5)   SDA → GPIO2 (pin 3)   GND → pin 6
      The IIC port's 5V pin is INPUT ONLY — leave it disconnected.
      Board power: 3-pin port (− + NC) from the 11.1V pack, via the
      fuse/switch chain. Left track → M1, right track → M2.
  MPU6050: SDA→GPIO2  SCL→GPIO3  (shares I2C-1 with the motor board)
  HC-SR04: TRIG→GPIO5 (pin 29)   ECHO→GPIO6 (pin 31)
  Servo Pan  → GPIO12 (pin 32, signal only — power from the 5V buck)
  Servo Tilt → GPIO13 (pin 33, signal only — power from the 5V buck)
  Camera     → CSI ribbon

FIRST RUN ON NEW HARDWARE:
  Before running this, bring the chassis up on the bench:
      python3 rover_motor_test.py
  It verifies the board answers on I2C, checks which way each track
  turns, and measures the encoder constant. Running the full stack
  first means finding a reversed track while the rover is driving.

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

    # Initialise hardware. Motors first: setup_motors() also decides
    # whether battery telemetry can be reported, which sensor_thread
    # checks on its first pass.
    motors = hw.setup_motors()
    pwm_pan, pwm_tilt = hw.setup_gpio()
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
            target=hw.motor_reconnect_thread,
            args=(net.emit_telemetry,),
            name="motor_reconnect",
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
        # Stop the motors before anything else is torn down. execute_command
        # is wrapped because an I2C failure here must not skip the driver
        # close() below, which zeroes the channels as a second attempt.
        try:
            hw.execute_command("STOP", speed=0)
        except Exception as e:
            print(f"[WARN] STOP failed on shutdown ({e}) — closing driver anyway.")
        if motors is not None:
            motors.close()
        hw.set_flashlight(False)
        if GPIO_AVAILABLE:
            for pwm in [pwm_pan, pwm_tilt]:
                if pwm:
                    pwm.stop()
            GPIO.cleanup()
        print("[OK] Done.")


if __name__ == "__main__":
    main()