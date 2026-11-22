"""
recorder.py — IronScout Mission Video Recorder
===============================================
Records unannotated raw frames from the rover stream to an MP4 file
for the duration of a mission.

Recording starts when a mission is created and stops when it ends.
Files are saved to rover_recordings/mission_<id>_<timestamp>.mp4

Raw (unannotated) frames are recorded so the video reflects exactly
what the camera saw, without YOLO bounding boxes burned in.

Each MP4 is written alongside a JSON sidecar of the same name holding the
wall-clock instant of its first frame. The report page needs that instant
to line detection markers up with the footage — see _record_stream().
"""

import os
import json
import time
import datetime
import threading
import cv2

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Thread control
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

_recorder_thread = None
# One stop Event PER recording, not one shared Event. A shared one was
# cleared by start_recorder() for the new mission — which silently revived
# a previous recorder still finalising its file (stop_recorder() only waits
# 5 s), leaving two recorders running and the old one never stopping.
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

# Timeline checkpoints: every CHECKPOINT_FRAMES written frames (1 s of video)
# the sidecar notes which wall-clock instant that frame count was reached.
# When the CPU is busy (YOLO on a throttled laptop) this loop falls behind and
# resyncs, so the file ends up SHORTER than the time it covers — measured
# 3.5-5.6% short, ~9 s over a 4-minute mission — and a marker placed by
# "seconds since the first frame" landed later and later in the footage.
# Interpolating between checkpoints maps any moment to the right frame no
# matter how many were skipped. Rewritten every SIDECAR_EVERY_FRAMES so a
# crash mid-mission still leaves a usable timeline.
CHECKPOINT_FRAMES    = int(RECORDING_FPS)
SIDECAR_EVERY_FRAMES = CHECKPOINT_FRAMES * 5


def _write_sidecar(meta_path, payload):
    """Write the recording's timeline metadata beside the MP4.

    Written once as soon as the first frame lands (so the origin survives a
    crash or a power cut) and rewritten on clean shutdown with the final
    counts. Kept as a sidecar file rather than a database row deliberately:
    it belongs to the file, moves and is deleted with it, and needs no
    schema migration to land.
    """
    try:
        tmp = meta_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, meta_path)     # atomic — never a half-written sidecar
    except OSError as e:
        print(f"[VIDEO] Could not write recording metadata: {e}")


def _record_stream(mission_id, recordings_dir, camera_module, stop_event):
    """Write raw frames to an MP4 file until this recording's stop_event is set.

    Timeline guarantee
    ------------------
    Elapsed video time must equal elapsed wall-clock time since the first
    frame, because the report page maps detection timestamps onto the video
    by subtracting a wall-clock origin. Two things are needed for that:

      - The origin is the instant the FIRST frame is written, not the
        mission's StartTime. The rover stream typically takes a few seconds
        to come up, and a server restart mid-mission opens a new file
        entirely. It is recorded in the sidecar JSON.
      - Every frame interval gets a frame written, including during a
        stream outage, by repeating the last good frame. Skipping those
        ticks would make the file shorter than the wall-clock span it
        covers, and every detection marker after the gap would land late.

    Args:
        mission_id      : active mission ID (used in filename)
        recordings_dir  : directory path to save the MP4
        camera_module   : the camera module (camera.py) for frame buffer access
    """
    ts        = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    vpath     = os.path.join(recordings_dir, f"mission_{mission_id}_{ts}.mp4")
    meta_path = os.path.splitext(vpath)[0] + ".json"
    fourcc    = cv2.VideoWriter_fourcc(*"avc1")
    writer    = None
    last_frame     = None    # most recent real frame, repeated across gaps
    started_at     = None    # wall-clock of the first written frame
    frames_written = 0
    held_frames    = 0       # frames repeated to cover stream outages (total)
    gap_frames     = 0       # frames repeated during the CURRENT outage only
    waited         = 0
    in_gap         = False
    timeline       = []      # [[frames_written, wall-clock ISO time], ...]

    def meta(final=False):
        payload = {
            'mission_id':     mission_id,
            'video':          os.path.basename(vpath),
            'started_at':     started_at.isoformat(timespec='milliseconds'),
            'fps':            RECORDING_FPS,
            'frames_written': frames_written,
            'held_frames':    held_frames,
            'duration_s':     round(frames_written / RECORDING_FPS, 3),
            'timeline':       timeline,
        }
        if final:
            payload['ended_at'] = datetime.datetime.now().isoformat(timespec='milliseconds')
        return payload
    # Next scheduled write time (monotonic clock). Recomputed relative to
    # "now" whenever we (re)start writing, rather than accumulated purely
    # from sleep() calls — sleep() plus the time spent copying/writing a
    # frame both drift a fixed-sleep loop slower over a long mission;
    # scheduling against an absolute target keeps the long-run average
    # honestly at RECORDING_FPS instead of settling below it.
    next_write_time = None

    print(f"[VIDEO] Recording → {vpath}")
    try:
        while not stop_event.is_set():
            with camera_module.latest_frame_lock:
                frame = (camera_module.latest_frame.copy()
                         if camera_module.latest_frame is not None else None)

            if frame is None and writer is None:
                # Nothing written yet, so the frame size is still unknown and
                # the writer cannot be opened. This wait costs nothing: the
                # file's clock starts at its first real frame, so time spent
                # here is simply not part of the recording.
                waited += 1
                if waited == 10:
                    print("[VIDEO] WARNING: No frames received. Is rover stream running?")
                time.sleep(1)
                next_write_time = None
                continue

            if frame is None:
                # Mid-recording outage — hold the last good frame so the
                # timeline stays aligned (see the docstring above).
                frame = last_frame
                held_frames += 1
                gap_frames  += 1
                if not in_gap:
                    in_gap = True
                    print("[VIDEO] Stream gap — holding last frame to keep "
                          "the recording aligned with wall-clock time.")
            else:
                if in_gap:
                    in_gap = False
                    print(f"[VIDEO] Stream recovered after "
                          f"{gap_frames / RECORDING_FPS:.1f}s of held frames.")
                    gap_frames = 0
                last_frame = frame

            if writer is None:
                h, w = frame.shape[:2]
                writer = cv2.VideoWriter(vpath, fourcc, RECORDING_FPS, (w, h))
                if not writer.isOpened():
                    # A missing avc1/H.264 encoder lands here. Say so once and
                    # keep the thread alive rather than dying silently and
                    # leaving the mission with no footage and no explanation.
                    print(f"[VIDEO] ERROR: could not open a writer for {vpath} "
                          f"(is the avc1/H.264 encoder available?)")
                    writer = None
                    time.sleep(1)
                    continue
                started_at = datetime.datetime.now()
                timeline.append([0, started_at.isoformat(timespec='milliseconds')])
                print(f"[VIDEO] Writer ready {w}x{h} @ {RECORDING_FPS:.0f}fps")
                _write_sidecar(meta_path, meta())

            writer.write(frame)
            frames_written += 1
            if frames_written % CHECKPOINT_FRAMES == 0:
                timeline.append([frames_written,
                                 datetime.datetime.now().isoformat(timespec='milliseconds')])
                if frames_written % SIDECAR_EVERY_FRAMES == 0:
                    _write_sidecar(meta_path, meta())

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
            print(f"[VIDEO] Saved → {vpath} "
                  f"({frames_written / RECORDING_FPS:.1f}s, "
                  f"{held_frames} held frames)")
            if started_at is not None:
                timeline.append([frames_written,
                                 datetime.datetime.now().isoformat(timespec='milliseconds')])
                _write_sidecar(meta_path, meta(final=True))
        else:
            print("[VIDEO] Nothing saved — no frames received.")


def start_recorder(mission_id, recordings_dir, camera_module):
    """Start a new recording for the given mission. Any recording still
    running is told to stop first — it keeps its own Event, so the new one
    can never un-stop it."""
    global _recorder_thread, _recorder_stop
    stop_recorder()
    _recorder_stop = threading.Event()
    _recorder_thread = threading.Thread(
        target=_record_stream,
        args=(mission_id, recordings_dir, camera_module, _recorder_stop),
        name=f"recorder-{mission_id}",
        daemon=True
    )
    _recorder_thread.start()


def stop_recorder():
    """Signal the recorder to stop and wait for it to finish writing."""
    _recorder_stop.set()
    if _recorder_thread:
        _recorder_thread.join(timeout=5)