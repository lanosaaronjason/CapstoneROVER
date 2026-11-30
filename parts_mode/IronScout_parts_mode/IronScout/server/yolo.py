"""
yolo.py — IronScout YOLO Detection Pipeline
============================================
Runs YOLO11n detection on the live rover feed.
Reads raw frames from camera.latest_frame, annotates them, and writes
results to camera.annotated_frame.

Works with either model, decided at startup from the model's own class
names (see part_grouping.model_mode):

  * Person model (old best.pt, one class) — every box is a person.
  * Body-part model (tools/parts.yaml: animal, arm, foot, hand, head, leg,
    torso) — parts are grouped by part_grouping.py: two or more different
    part types close together are reported as a person, a lone part type
    is reported by its own name, animals are reported as "animal".

Swapping models is a file copy: put the new weights at IronScout/best.pt
and restart the server. No code change is needed.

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

import part_grouping as pg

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
    model          = YOLO(MODEL_PATH)
    MODEL_NAMES    = dict(model.names)
    MODEL_MODE, PERSON_IDS = pg.model_mode(MODEL_NAMES)
    YOLO_AVAILABLE = True
    print(f"[YOLO] best.pt loaded — {MODEL_MODE} model, classes: "
          f"{', '.join(str(n) for n in MODEL_NAMES.values())}")
except Exception as e:
    model          = None
    MODEL_NAMES    = {}
    MODEL_MODE, PERSON_IDS = 'person', [0]
    YOLO_AVAILABLE = False
    print(f"[YOLO] Unavailable ({MODEL_PATH}): {e}")

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Constants
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
YOLO_CONF       = 0.4        # minimum confidence, person model
# Body parts are small and often half hidden, so the parts model is less
# sure of each one. A missed victim costs far more than a false alarm the
# operator can dismiss, so the bar is lower for it.
YOLO_CONF_PARTS = 0.25
YOLO_INTERVAL   = 0.1        # seconds between inference cycles
COOLDOWN        = 3.0        # seconds between DB writes for the same label

# BGR colours by category
COLORS = {
    pg.CATEGORY_PERSON: (0, 220, 0),     # green
    pg.CATEGORY_ANIMAL: (0, 140, 255),   # orange
    pg.CATEGORY_PART:   (0, 215, 255),   # yellow
}
COLOR_OTHER = (255, 160, 0)
COLOR_PART_OUTLINE = (180, 180, 180)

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


def _log_detection(conf, fname, active_mission_id, get_db_fn, socketio, browser_room,
                   label='person', category='person'):
    """Write detection record to VideoFeed table and emit to browser."""
    now  = datetime.datetime.now().isoformat()
    conn = get_db_fn()
    try:
        conn.execute(
            "INSERT INTO VideoFeed "
            "(Mission_ID, Timestamp, DetectedObject, ConfidenceScore, VideoPath, Category) "
            "VALUES (?,?,?,?,?,?)",
            (active_mission_id, now, label, conf, fname, category)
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
        'detected_object': label,
        'confidence':      conf,
        'timestamp':       now,
        'mission_id':      active_mission_id,
        'category':        category,
    }, to=browser_room)
    print(f"[YOLO] {label} detected — conf: {conf:.2f}")


def _raw_detections(results):
    """Flatten ultralytics results into [(class_name, conf, (x1,y1,x2,y2))]."""
    dets = []
    for r in results:
        if r.boxes is None or len(r.boxes) == 0:
            continue
        for box in r.boxes:
            cls_id = int(box.cls[0])
            if MODEL_MODE == 'person' and cls_id not in PERSON_IDS:
                continue
            name = MODEL_NAMES.get(cls_id, str(cls_id))
            x1, y1, x2, y2 = map(int, box.xyxy[0].cpu().numpy())
            dets.append((name, float(box.conf[0]), (x1, y1, x2, y2)))
    return dets


def _draw_tag(img, text, x1, y1, color):
    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
    y_top = max(0, y1 - th - 8)
    cv2.rectangle(img, (x1, y_top), (x1 + tw + 6, y_top + th + 8), color, -1)
    cv2.putText(img, text, (x1 + 3, y_top + th + 4),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 1)


def _draw_groups(frame, groups):
    """Draw grouped detections. Returns the annotated copy."""
    annotated = frame.copy()
    for g in groups:
        color = COLORS.get(g['category'], COLOR_OTHER)
        x1, y1, x2, y2 = (int(v) for v in g['box'])
        # A person built from parts: thin outlines on the parts it was
        # made from, so the operator can see why it was called a person.
        if g['category'] == pg.CATEGORY_PERSON and g['parts']:
            for _, _, (px1, py1, px2, py2) in g['parts']:
                cv2.rectangle(annotated, (int(px1), int(py1)), (int(px2), int(py2)),
                              COLOR_PART_OUTLINE, 1)
        cv2.rectangle(annotated, (x1, y1), (x2, y2), color, 2)
        _draw_tag(annotated, f"{g['label']} {g['conf']*100:.0f}%", x1, y1, color)
    return annotated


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

    conf = YOLO_CONF_PARTS if MODEL_MODE == 'parts' else YOLO_CONF
    print(f"[YOLO] Detection started ({MODEL_MODE} mode). "
          f"Confidence threshold: {conf}")
    last_logged = {}     # label -> time.time() of last DB write

    infer_kwargs = {'conf': conf, 'verbose': False}
    if MODEL_MODE == 'person':
        infer_kwargs['classes'] = PERSON_IDS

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
            results   = model(frame, **infer_kwargs)
            now       = time.time()
            groups    = pg.group_detections(_raw_detections(results), MODEL_MODE)
            annotated = _draw_groups(frame, groups)

            # Log each label at most once per cooldown window. One photo is
            # shared by everything logged from the same frame.
            active_mission_id = get_active_mission_id_fn()
            if active_mission_id and groups:
                fname = None
                for g in groups:
                    if now - last_logged.get(g['label'], 0) <= COOLDOWN:
                        continue
                    last_logged[g['label']] = now
                    if fname is None:
                        fname = _save_detection_photo(annotated, g['conf'],
                                                      active_mission_id, detections_dir)
                    _log_detection(g['conf'], fname, active_mission_id,
                                   get_db_fn, socketio, browser_room,
                                   label=g['label'], category=g['category'])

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
