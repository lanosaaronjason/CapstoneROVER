"""
camera.py — IronScout Laptop Camera Reader
==========================================
Maintains the single MJPEG connection from the rover stream to the laptop.
Writes raw frames to a shared buffer consumed by:
  - yolo.py       (inference + annotation)
  - recorder.py   (MP4 recording)
  - web_routes.py (/annotated_feed → browser)

Frame flow:
  Rover MJPEG :8000 → _camera_reader_thread → _latest_frame (raw)
                                                      ↓
                                              yolo._yolo_run → _annotated_frame
                                                      ↓
                                            /annotated_feed → browser
"""

import time
import threading
import cv2

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Shared frame buffers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Raw frame from rover — written by camera reader, read by YOLO and recorder
latest_frame      = None
latest_frame_lock = threading.Lock()

# YOLO-annotated frame — written by YOLO thread, read by /annotated_feed
annotated_frame      = None
annotated_frame_lock = threading.Lock()

# True only while the camera reader is actively receiving frames.
# YOLO checks this before running inference so stale frames are never processed.
stream_connected = False

# Cache of last working stream URL for fast reconnect
_last_working_url = None


def get_rover_stream_candidates(rover_stream_candidates):
    """Return a deduplicated candidate list with last working URL first."""
    seen = []
    for url in rover_stream_candidates:
        if url and url not in seen:
            seen.append(url)

    # Prioritise the last working URL for fast reconnect
    if _last_working_url and _last_working_url in seen:
        seen = [_last_working_url] + [u for u in seen if u != _last_working_url]
    return seen


def open_rover_capture(rover_stream_candidates):
    """Try each candidate URL with a 2s timeout so dead IPs fail fast.
    Returns (VideoCapture, url) on success or (None, None) on failure."""
    global _last_working_url
    candidates = get_rover_stream_candidates(rover_stream_candidates)

    for url in candidates:
        # Timeouts must be passed AT open. Setting them with cap.set()
        # afterwards (as this used to) does nothing — the open had already
        # finished. Measured: 90 s to give up on an unreachable address that
        # way, 2.1 s this way, so a stale candidate no longer stalls the feed.
        cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 2000,
            cv2.CAP_PROP_READ_TIMEOUT_MSEC, 2000,
        ])
        if cap.isOpened():
            print(f"[STREAM] Connected → {url}")
            _last_working_url = url
            return cap, url
        cap.release()
    return None, None


def camera_reader_thread(rover_stream_candidates):
    """Maintain the MJPEG connection to the rover.
    Writes raw frames to latest_frame.
    Clears both frame buffers on disconnect so YOLO stops and
    /annotated_feed falls back to the placeholder frame."""
    global latest_frame, annotated_frame, stream_connected
    cap = None

    while True:
        try:
            if cap is None or not cap.isOpened():
                cap, url = open_rover_capture(rover_stream_candidates)
                if not cap:
                    stream_connected = False
                    time.sleep(1)
                    continue
                stream_connected = True

            ret, frame = cap.read()
            if not ret:
                cap.release()
                cap = None
                stream_connected = False
                with latest_frame_lock:
                    latest_frame = None
                with annotated_frame_lock:
                    annotated_frame = None
                time.sleep(0.5)
                continue

            with latest_frame_lock:
                latest_frame = frame

        except Exception:
            if cap:
                cap.release()
            cap = None
            stream_connected = False
            with latest_frame_lock:
                latest_frame = None
            with annotated_frame_lock:
                annotated_frame = None
            time.sleep(1)
