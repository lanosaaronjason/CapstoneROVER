"""
yolo.py — IronScout YOLO Detection Pipeline
============================================
Runs YOLOv11n person detection on the live rover feed.
Reads raw frames from camera.latest_frame, annotates them with
green bounding boxes, and writes results to camera.annotated_frame.

Responsibilities:
  - Load best.pt model at startup
  - Run inference every YOLO_INTERVAL seconds
  - Draw bounding boxes with confidence labels
  - Save detection screenshots to rover_recordings/detections/
  - Write detection records to VideoFeed table
  - Emit detection_update Socket.IO event to browser

Detection is skipped when rover stream is not connected.
DB logging is skipped when no mission is active.
"""

import time
import datetime
import os
import threading
import sqlite3
import cv2

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# YOLO model
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Resolved from this file's location (IronScout/server/ -> IronScout/), not
# the current directory: a bare 'best.pt' only loaded when the server was
# started from inside IronScout/, and from anywhere else detection silently
# stayed off for the whole run.
MODEL_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'best.pt')

try:
    from ultralytics import YOLO
    model         = YOLO(MODEL_PATH)
    YOLO_AVAILABLE = True
    print("[YOLO] best.pt loaded — person detection active.")
except Exception as e:
    model         = None
    YOLO_AVAILABLE = False
    print(f"[YOLO] Unavailable ({MODEL_PATH}): {e}")

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Constants
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

PERSON_CLASS  = 0            # class ID for 'person' in best.pt
COLOR_PERSON  = (0, 220, 0)  # green bounding box
YOLO_CONF     = 0.4          # minimum confidence threshold
YOLO_INTERVAL = 0.1          # seconds between inference cycles
COOLDOWN      = 3.0          # seconds between DB writes for the same detection

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Thread control
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

_yolo_thread = None
_yolo_stop   = threading.Event()


def _save_detection_photo(frame, conf, active_mission_id, detections_dir):
    """Save annotated detection frame as JPEG. Returns filename only."""
    ts    = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    fname = f"detection_{active_mission_id}_{ts}.jpg"
    fpath = os.path.join(detections_dir, fname)
    cv2.imwrite(fpath, frame)
    return fname


def _log_detection(conf, fname, active_mission_id, get_db_fn, socketio, browser_room):
    """Write detection record to VideoFeed table and emit to browser."""
    now  = datetime.datetime.now().isoformat()
    conn = get_db_fn()
    try:
        conn.execute(
            "INSERT INTO VideoFeed "
            "(Mission_ID, Timestamp, DetectedObject, ConfidenceScore, VideoPath, Category) "
            "VALUES (?,?,?,?,?,?)",
            (active_mission_id, now, 'person', conf, fname, 'person')
        )
    except sqlite3.IntegrityError:
        # Mission_ID now has FK enforcement (see app.py's get_db()). Can
        # legitimately happen if the mission ended between this frame's
        # capture and this write — drop it rather than leak the connection.
        print(f"[YOLO] Dropped detection for missing/ended mission {active_mission_id}")
        conn.close()
        return
    conn.commit()
    conn.close()
    socketio.emit('detection_update', {
        'detected_object': 'person',
        'confidence':      conf,
        'timestamp':       now,
        'mission_id':      active_mission_id,
        'category':        'person',
    }, to=browser_room)
    print(f"[YOLO] Person detected — conf: {conf:.2f}")


def yolo_run(camera_module, get_active_mission_id_fn, get_db_fn,
             socketio, browser_room, detections_dir):
    """Main YOLO inference loop.

    Args:
        camera_module           : the camera module (camera.py) for frame access
        get_active_mission_id_fn: callable → current active mission ID or None
        get_db_fn               : callable → sqlite3 connection
        socketio                : Flask-SocketIO instance
        browser_room            : Socket.IO room name for browsers
        detections_dir          : path to save detection JPEGs
    """
    if not YOLO_AVAILABLE:
        print("[YOLO] Model not loaded — detection disabled.")
        return

    print(f"[YOLO] Person detection started. Confidence threshold: {YOLO_CONF}")
    last_logged = 0

    while not _yolo_stop.is_set():
        # Skip inference when rover stream is not live
        if not camera_module.stream_connected:
            time.sleep(YOLO_INTERVAL)
            continue

        with camera_module.latest_frame_lock:
            frame = (camera_module.latest_frame.copy()
                     if camera_module.latest_frame is not None else None)

        if frame is None:
            time.sleep(YOLO_INTERVAL)
            continue

        try:
            results   = model(frame, conf=YOLO_CONF, verbose=False, classes=[PERSON_CLASS])
            now       = time.time()
            annotated = frame.copy()

            for r in results:
                if r.boxes is None or len(r.boxes) == 0:
                    continue
                for box in r.boxes:
                    if int(box.cls[0]) != PERSON_CLASS:
                        continue
                    conf = float(box.conf[0])
                    x1, y1, x2, y2 = map(int, box.xyxy[0].cpu().numpy())

                    # Bounding box
                    cv2.rectangle(annotated, (x1, y1), (x2, y2), COLOR_PERSON, 2)

                    # Confidence label
                    tag = f"person {conf*100:.0f}%"
                    (tw, th), _ = cv2.getTextSize(tag, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
                    cv2.rectangle(annotated, (x1, y1 - th - 8),
                                  (x1 + tw + 6, y1), COLOR_PERSON, -1)
                    cv2.putText(annotated, tag, (x1 + 3, y1 - 4),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 1)

                    # Log to DB once per cooldown window
                    active_mission_id = get_active_mission_id_fn()
                    if active_mission_id and now - last_logged > COOLDOWN:
                        last_logged = now
                        fname = _save_detection_photo(annotated, conf,
                                                      active_mission_id, detections_dir)
                        _log_detection(conf, fname, active_mission_id,
                                       get_db_fn, socketio, browser_room)

            with camera_module.annotated_frame_lock:
                camera_module.annotated_frame = annotated

        except Exception as e:
            print(f"[YOLO] Inference error: {e}")
            with camera_module.annotated_frame_lock:
                camera_module.annotated_frame = frame

        time.sleep(YOLO_INTERVAL)


def start_yolo(camera_module, get_active_mission_id_fn, get_db_fn,
               socketio, browser_room, detections_dir):
    """Start the YOLO inference thread. No-op if already running."""
    global _yolo_thread
    if _yolo_thread and _yolo_thread.is_alive():
        return
    _yolo_stop.clear()
    _yolo_thread = threading.Thread(
        target=yolo_run,
        args=(camera_module, get_active_mission_id_fn, get_db_fn,
              socketio, browser_room, detections_dir),
        name="yolo",
        daemon=True
    )
    _yolo_thread.start()


def stop_yolo():
    """Signal the YOLO thread to stop."""
    _yolo_stop.set()