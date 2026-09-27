"""
rover_camera.py — IronScout Camera and MJPEG Server
=====================================================
Responsibilities:
  - Capture frames from Pi Camera Module 3 via picamera2
  - Draw HUD overlay (timestamp, command, pan angle)
  - Serve raw MJPEG stream on TCP port 8000 to laptop and browser
  - Handle multiple concurrent MJPEG clients via per-client threads

Frame flow:
  picamera2 → camera_thread → latest_frame (shared buffer)
                                    ↓
                             mjpeg_server_thread → each _stream_client → network
"""

import time
import socket
import threading
import datetime
import cv2
import numpy as np

import rover_config as cfg

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Hardware availability
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

try:
    from picamera2 import Picamera2
    CAMERA_AVAILABLE = True
except ImportError:
    CAMERA_AVAILABLE = False
    print("[WARN] picamera2 not available — camera disabled.")

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Shared frame buffer — written by camera_thread, read by MJPEG clients
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

latest_frame = None
frame_lock   = threading.Lock()

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# HUD overlay
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def draw_hud(frame):
    """Draw a status bar at the top of each frame.
    Shows: system name, current time, last command, pan angle."""
    cv2.rectangle(frame, (0, 0), (640, 28), (0, 0, 0), -1)
    cv2.putText(frame, "IronScout",
                (6, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 200, 255), 1)
    info = (f"{datetime.datetime.now().strftime('%H:%M:%S')}  "
            f"CMD:{cfg.current_command}  Pan:{cfg.servo_pan}")
    cv2.putText(frame, info, (100, 18),
                cv2.FONT_HERSHEY_SIMPLEX, 0.38, (180, 180, 180), 1)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Camera capture thread
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def camera_thread():
    """Capture frames from Pi Camera Module 3 and write to latest_frame.
    Skips gracefully when camera hardware is unavailable."""
    global latest_frame

    if not CAMERA_AVAILABLE:
        print("[WARN] Camera unavailable — camera_thread exiting.")
        return

    cam = Picamera2()
    # format explicit rather than relying on create_preview_configuration()'s
    # default (which happens to also be "XBGR8888" — but relying on an
    # implicit default means a future picamera2 version changing it would
    # silently break the color conversion below with no visible error).
    config = cam.create_preview_configuration(main={"size": (640, 480), "format": "XBGR8888"})
    cam.configure(config)
    cam.set_controls({
        "AeEnable":     True,
        "AwbEnable":    True,
        "Brightness":   0.2,
        "Contrast":     1.3,
        "Sharpness":    1.5,
        "AnalogueGain": 4.0,
        "ExposureTime": 30000,
    })
    cam.start()
    time.sleep(1.5)  # allow AE + AWB to settle
    print(f"[OK] Camera ready. MJPEG stream on :{cfg.MJPEG_PORT}")

    while cfg.running:
        frame = cam.capture_array()
        # VERIFIED (not a guess): picamera2's own internal PIL-mode mapping
        # (picamera2/request.py, _get_pil_mode) maps "XBGR8888" -> "RGBX",
        # i.e. the real byte order in this array is R,G,B,then-an-unused-
        # padding-byte — despite what the format's NAME might suggest.
        # COLOR_RGBA2BGR expects exactly that R,G,B,A byte order as input
        # and produces correct B,G,R output, so this conversion is correct
        # for the "XBGR8888" format configured above. Confirmed against
        # the exact picamera2 version pinned in requirements-rover.txt.
        # This exact confusion (format NAMES vs actual byte order) is a
        # well-documented, still-open source of bugs in the picamera2
        # ecosystem (see raspberrypi/picamera2#848) — if a different
        # camera sensor or pipeline is ever used, verify colors on real
        # hardware before trusting this comment; see bench_test_camera_colors.py.
        frame = cv2.cvtColor(frame, cv2.COLOR_RGBA2BGR)
        frame = cv2.resize(frame, (640, 480))
        draw_hud(frame)

        _, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        with frame_lock:
            latest_frame = jpeg.tobytes()

        time.sleep(0.033)  # ~30fps

    try:
        cam.close()
    except Exception:
        pass
    print("[OK] Camera stopped.")

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# MJPEG TCP server
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _stream_client(conn):
    """Handle one MJPEG client connection.
    Reads the HTTP request then streams frames until the client disconnects."""
    try:
        conn.recv(1024)  # consume HTTP request headers
        conn.sendall(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: multipart/x-mixed-replace; boundary=frame\r\n"
            b"Cache-Control: no-cache\r\n\r\n"
        )
        while cfg.running:
            with frame_lock:
                f = latest_frame
            if f is None:
                time.sleep(0.05)  # wait for first frame from camera
                continue
            conn.sendall(
                b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + f + b"\r\n"
            )
            time.sleep(0.033)  # ~30fps
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass

def mjpeg_server_thread():
    """TCP server that accepts MJPEG clients and spawns a handler thread each.
    Listens on 0.0.0.0:MJPEG_PORT (default 8000)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(('0.0.0.0', cfg.MJPEG_PORT))
    srv.listen(10)
    print(f"[OK] MJPEG server listening on :{cfg.MJPEG_PORT}")

    while cfg.running:
        try:
            conn, addr = srv.accept()
            threading.Thread(
                target=_stream_client, args=(conn,), daemon=True
            ).start()
        except Exception:
            break