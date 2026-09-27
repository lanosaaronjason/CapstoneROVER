"""
recorder.py — IronScout Mission Video Recorder
===============================================
Records unannotated raw frames from the rover stream to an MP4 file
for the duration of a mission.

Recording starts when a mission is created and stops when it ends.
Files are saved to rover_recordings/mission_<id>_<timestamp>.mp4

Raw (unannotated) frames are recorded so the video reflects exactly
what the camera saw, without YOLO bounding boxes burned in.
"""

import os
import time
import datetime
import threading
import cv2

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Thread control
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

_recorder_thread = None
_recorder_stop   = threading.Event()

# The declared container fps and the actual write cadence must always match
# — that mismatch (15fps declared, ~30fps actual writes) was the original
# bug here: the saved video played back at ~2x real mission time, which
# also silently broke the report page's detection-timeline seeking (it
# computes marker position and video.currentTime from real wall-clock
# offsets divided against the file's own, now-inflated, duration).
# Single source of truth for both the writer and the pacing loop below.
RECORDING_FPS    = 15.0
FRAME_INTERVAL_S = 1.0 / RECORDING_FPS


def _record_stream(mission_id, recordings_dir, camera_module):
    """Write raw frames to an MP4 file until _recorder_stop is set.

    Args:
        mission_id      : active mission ID (used in filename)
        recordings_dir  : directory path to save the MP4
        camera_module   : the camera module (camera.py) for frame buffer access
    """
    ts     = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    vpath  = os.path.join(recordings_dir, f"mission_{mission_id}_{ts}.mp4")
    fourcc = cv2.VideoWriter_fourcc(*"avc1")
    writer = None
    waited = 0
    # Next scheduled write time (monotonic clock). Recomputed relative to
    # "now" whenever we (re)start writing, rather than accumulated purely
    # from sleep() calls — sleep() plus the time spent copying/writing a
    # frame both drift a fixed-sleep loop slower over a long mission;
    # scheduling against an absolute target keeps the long-run average
    # honestly at RECORDING_FPS instead of settling below it.
    next_write_time = None

    print(f"[VIDEO] Recording → {vpath}")
    try:
        while not _recorder_stop.is_set():
            with camera_module.latest_frame_lock:
                frame = (camera_module.latest_frame.copy()
                         if camera_module.latest_frame is not None else None)

            if frame is None:
                waited += 1
                if waited == 10:
                    print("[VIDEO] WARNING: No frames received. Is rover stream running?")
                time.sleep(1)
                # Don't let a stream outage count against the schedule —
                # resume pacing fresh from whenever frames come back rather
                # than bursting writes to "catch up" on the gap.
                next_write_time = None
                continue

            if writer is None:
                h, w = frame.shape[:2]
                writer = cv2.VideoWriter(vpath, fourcc, RECORDING_FPS, (w, h))
                print(f"[VIDEO] Writer ready {w}x{h} @ {RECORDING_FPS:.0f}fps")

            writer.write(frame)

            now = time.monotonic()
            if next_write_time is None:
                next_write_time = now
            next_write_time += FRAME_INTERVAL_S
            sleep_time = next_write_time - now
            if sleep_time > 0:
                time.sleep(sleep_time)
            else:
                # Fell behind schedule (a write or frame copy took longer
                # than one frame interval) — resync to now instead of
                # trying to catch up, which would burst-write frames.
                next_write_time = time.monotonic()

    except Exception as e:
        print(f"[VIDEO] Recorder error: {e}")
    finally:
        if writer:
            writer.release()
            print(f"[VIDEO] Saved → {vpath}")
        else:
            print("[VIDEO] Nothing saved — no frames received.")


def start_recorder(mission_id, recordings_dir, camera_module):
    """Start a new recording for the given mission."""
    global _recorder_thread
    _recorder_stop.clear()
    _recorder_thread = threading.Thread(
        target=_record_stream,
        args=(mission_id, recordings_dir, camera_module),
        name="recorder",
        daemon=True
    )
    _recorder_thread.start()


def stop_recorder():
    """Signal the recorder to stop and wait for it to finish writing."""
    _recorder_stop.set()
    if _recorder_thread:
        _recorder_thread.join(timeout=5)