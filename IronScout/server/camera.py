"""
camera.py — IronScout Laptop Camera Reader
==========================================
Maintains the single MJPEG connection from the rover stream to the laptop.
Writes raw frames to a shared buffer consumed by:
  - yolo.py       (inference + annotation)
  - recorder.py   (MP4 recording)
  - web_routes.py (/annotated_feed → browser)

Frame flow:
  Rover MJPEG :8000 → camera_reader_thread → latest_frame / latest_jpeg (newest only)
                                                  ↓                ↓
                                     yolo.yolo_run → detections    │
                                     (boxes only, as fast as       │
                                      YOLO manages)                │
                                                  ↓                ↓
                          /annotated_feed: every new frame + the latest boxes → browser
"""

import datetime
import socket
import time
import threading
from urllib.parse import urlsplit

import cv2
import numpy as np

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Shared frame buffers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# Raw frame from rover — written by camera reader, read by YOLO and recorder.
# latest_frame_time is the wall-clock moment it arrived: YOLO stamps its
# detections with it, so a detection points at the frame it was found in,
# not at the moment inference finished (~0.6 s later on this laptop's CPU).
# latest_jpeg is the rover's own JPEG for that frame, so /annotated_feed can
# pass it straight through when there are no boxes to draw, and frame_seq
# counts frames so each viewer sends every new frame exactly once.
latest_frame      = None
latest_frame_time = None
latest_jpeg       = None
frame_seq         = 0
latest_frame_lock = threading.Lock()

# Latest YOLO results — written by the YOLO thread, drawn over each live frame
# by /annotated_feed. Boxes, not a finished picture: the feed used to show
# YOLO's own annotated frame, so the live view only moved as fast as
# inference ran (measured ~0.6 s per frame: under 2 fps, each frame late).
detections      = []    # part_grouping.group_detections() output (dicts)
detections_at   = 0.0   # time.monotonic() of the YOLO pass that produced them
detections_lock = threading.Lock()


def clear_detections():
    global detections, detections_at
    with detections_lock:
        detections, detections_at = [], 0.0


# True only while the camera reader is actively receiving frames.
# YOLO checks this before running inference so stale frames are never processed.
stream_connected = False

# Cache of last working stream URL for fast reconnect
_last_working_url = None

# Connect and read timeout. A dead candidate address fails within this, and
# a stream that stops sending is dropped and reconnected.
STREAM_TIMEOUT_S = 2.0
# A buffer that grows past this without a complete JPEG is garbage.
MAX_BUFFER_BYTES = 4 * 1024 * 1024

JPEG_START = b'\xff\xd8'
JPEG_END   = b'\xff\xd9'
HEADER_END = b'\r\n\r\n'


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


def _open_stream(url):
    """Open an HTTP MJPEG stream. Returns (socket, bytes already read past
    the response headers). Raises OSError if it cannot be opened."""
    u = urlsplit(url)
    path = (u.path or '/') + (f'?{u.query}' if u.query else '')
    sock = socket.create_connection((u.hostname, u.port or 80), timeout=STREAM_TIMEOUT_S)
    try:
        request = f"GET {path} HTTP/1.1\r\nHost: {u.hostname}\r\n\r\n"
        sock.sendall(request.encode('ascii'))
        buf = b''
        while HEADER_END not in buf:
            chunk = sock.recv(4096)
            if not chunk or len(buf) > 65536:
                raise OSError('no HTTP response')
            buf += chunk
        head, rest = buf.split(HEADER_END, 1)
        status = head.split(b'\r\n', 1)[0]
        if b' 200' not in status:
            raise OSError(status.decode('latin-1', 'replace'))
        return sock, rest
    except Exception:
        sock.close()
        raise


def open_rover_capture(rover_stream_candidates):
    """Try each candidate URL with a 2 s timeout so dead IPs fail fast.
    Returns (socket, leftover bytes, url), or (None, None, None)."""
    global _last_working_url
    for url in get_rover_stream_candidates(rover_stream_candidates):
        try:
            sock, rest = _open_stream(url)
        except OSError:
            continue
        print(f"[STREAM] Connected → {url}")
        _last_working_url = url
        return sock, rest, url
    return None, None, None


def _pop_newest_jpeg(buf):
    """Split complete JPEGs off the front of buf. Returns (newest complete
    JPEG or None, remaining bytes). Every older complete frame is dropped."""
    newest = None
    while True:
        start = buf.find(JPEG_START)
        if start < 0:
            return newest, buf[-1:]          # keep a possibly split marker byte
        end = buf.find(JPEG_END, start + 2)
        if end < 0:
            return newest, buf[start:]
        newest, buf = buf[start:end + 2], buf[end + 2:]


def _set_frame(frame, jpeg):
    global latest_frame, latest_frame_time, latest_jpeg, frame_seq
    with latest_frame_lock:
        latest_frame      = frame
        latest_jpeg       = jpeg
        latest_frame_time = datetime.datetime.now() if frame is not None else None
        if frame is not None:
            frame_seq += 1


def camera_reader_thread(rover_stream_candidates):
    """Maintain the MJPEG connection to the rover.
    Writes the newest frame to latest_frame / latest_jpeg.
    Clears the frame and the YOLO boxes on disconnect so YOLO stops and
    /annotated_feed falls back to the placeholder frame.

    Reads the stream's bytes itself and decodes only the NEWEST complete
    frame in whatever has arrived. It used to decode every frame in order
    with OpenCV's video reader: when the laptop could not decode 30 fps (CPU
    busy with YOLO), unread frames queued up in the network buffers and the
    picture fell behind the camera — measured 1.5 s behind, at 12 fps.
    Skipping the backlog keeps the picture current whatever the CPU manages.
    """
    global stream_connected

    while True:
        sock = None
        try:
            sock, buf, url = open_rover_capture(rover_stream_candidates)
            if sock is None:
                stream_connected = False
                time.sleep(1)
                continue
            stream_connected = True
            while True:
                chunk = sock.recv(262144)    # raises socket.timeout on a silent stream
                if not chunk:
                    raise ConnectionError('rover closed the stream')
                buf += chunk
                jpeg, buf = _pop_newest_jpeg(buf)
                if len(buf) > MAX_BUFFER_BYTES:
                    buf = b''
                if jpeg is None:
                    continue
                frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
                if frame is not None:
                    _set_frame(frame, jpeg)
        except Exception:
            pass
        finally:
            if sock is not None:
                sock.close()
        stream_connected = False
        _set_frame(None, None)
        clear_detections()
        time.sleep(0.5)
