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

Encoder
-------
H.264 through the ffmpeg binary bundled with imageio-ffmpeg (libx264,
quality-based CRF). OpenCV's own H.264 on Windows goes through Media
Foundation, which ignores every quality setting and writes a fixed
~2.3 Mbit/s at 640x480/15fps: 173 MB per 10 minutes. libx264 at CRF 26
measured 22–32 MB per 10 minutes on real mission footage, people and the
on-screen text still readable. If the bundled ffmpeg is missing or fails,
recording falls back to the old OpenCV writer rather than not recording.
"""

import os
import json
import time
import datetime
import subprocess
import threading
import cv2

try:
    import imageio_ffmpeg
except ImportError:          # optional: without it, the OpenCV writer is used
    imageio_ffmpeg = None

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

# libx264 settings. CRF is constant quality: a still scene costs almost
# nothing, a busy one more. 26 keeps faces and hands readable (compared
# frame by frame against the old files); 28 was smaller still but softer.
# A keyframe every 2 s lets the report's markers seek straight to the
# right moment, and bounds what a crash can lose (see FRAGMENTED below).
RECORDING_CRF    = 26
RECORDING_PRESET = 'veryfast'     # ~20% of one core at 640x480/15fps
KEYFRAME_EVERY   = int(RECORDING_FPS * 2)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Writers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Both have write(frame) / release() and a name for the log.

_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)   # no console flash on Windows
_ffmpeg_ok = None              # None = not checked yet; then the exe path or False
_ffmpeg_lock = threading.Lock()


def _ffmpeg_exe():
    """Path of a working ffmpeg with libx264, or None. Checked once per run
    by encoding one tiny frame, so a broken install is found before a
    mission depends on it, not halfway through one."""
    global _ffmpeg_ok
    with _ffmpeg_lock:
        if _ffmpeg_ok is None:
            _ffmpeg_ok = False
            if imageio_ffmpeg is None:
                print("[VIDEO] imageio-ffmpeg not installed — using OpenCV's "
                      "H.264 writer (about 6x larger files).")
            else:
                try:
                    exe = imageio_ffmpeg.get_ffmpeg_exe()
                    subprocess.run(
                        [exe, '-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
                         '-i', 'color=size=64x64:rate=1', '-frames:v', '1',
                         '-c:v', 'libx264', '-f', 'null', '-'],
                        check=True, timeout=20, capture_output=True, creationflags=_NO_WINDOW)
                    _ffmpeg_ok = exe
                except Exception as e:
                    print(f"[VIDEO] Bundled ffmpeg/libx264 not usable ({e}) — "
                          f"using OpenCV's H.264 writer.")
        return _ffmpeg_ok or None


class _FfmpegWriter:
    """libx264 in a separate ffmpeg process, fed raw BGR frames on stdin.

    The file is written as fragmented MP4, which stays playable up to the
    last keyframe if the server is killed mid-mission. The old writer only
    wrote its index on release(), so a crash left a file no player could
    open (2 of the last 8 recordings). On a clean release() it is rewritten
    once as an ordinary MP4 with its index at the front (+faststart), which
    is what lets the report page seek without downloading the whole file.
    The encoding runs in ffmpeg's process, off this server's Python threads.
    """
    is_ffmpeg = True

    def __init__(self, exe, path, fps, size):
        self.exe, self.path = exe, path
        w, h = size
        self.name = f"H.264 libx264 CRF {RECORDING_CRF}"
        self.proc = subprocess.Popen(
            [exe, '-hide_banner', '-loglevel', 'error', '-y',
             '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', f'{w}x{h}', '-r', f'{fps}',
             '-i', '-', '-an',
             '-c:v', 'libx264', '-preset', RECORDING_PRESET, '-crf', str(RECORDING_CRF),
             '-g', str(KEYFRAME_EVERY), '-pix_fmt', 'yuv420p',   # yuv420p: what browsers decode
             '-movflags', '+frag_keyframe+empty_moov+default_base_moof',
             # Write each fragment out as it is made. Without this ffmpeg
             # held them in its output buffer: a killed recording was 28
             # bytes on disk however long it had run.
             '-flush_packets', '1',
             path],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            creationflags=_NO_WINDOW)
        # ffmpeg's error output, read continuously so a chatty error can
        # never fill the pipe and stall the encoder.
        threading.Thread(target=self._log_stderr, name="ffmpeg-log", daemon=True).start()

    def _log_stderr(self):
        for line in iter(self.proc.stderr.readline, b''):
            print(f"[VIDEO] ffmpeg: {line.decode('utf-8', 'replace').rstrip()}")

    def write(self, frame):
        """Raises OSError if ffmpeg has gone away."""
        self.proc.stdin.write(frame.tobytes())

    def release(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        if self.proc.returncode == 0:
            self._faststart()

    def _faststart(self):
        tmp = os.path.splitext(self.path)[0] + '.remux.part'   # not *.mp4: never picked as the recording
        try:
            subprocess.run(
                [self.exe, '-hide_banner', '-loglevel', 'error', '-y', '-i', self.path,
                 '-c', 'copy', '-movflags', '+faststart', '-f', 'mp4', tmp],
                check=True, timeout=60, capture_output=True, creationflags=_NO_WINDOW)
            os.replace(tmp, self.path)
        except Exception as e:
            # The fragmented file is complete and plays; it just seeks slower.
            print(f"[VIDEO] Kept the fragmented MP4 (could not rewrite it: {e}).")
            try:
                os.remove(tmp)
            except OSError:
                pass


class _OpenCvWriter:
    """The original writer: OpenCV avc1 (Media Foundation on Windows)."""
    is_ffmpeg = False
    name = "H.264 OpenCV/Media Foundation (fallback)"

    def __init__(self, vw):
        self.vw = vw

    def write(self, frame):
        self.vw.write(frame)

    def release(self):
        self.vw.release()


def _open_writer(path, fps, size, use_ffmpeg=True):
    """libx264 if available, else the OpenCV writer. None if neither opens."""
    if use_ffmpeg:
        exe = _ffmpeg_exe()
        if exe:
            try:
                return _FfmpegWriter(exe, path, fps, size)
            except Exception as e:
                print(f"[VIDEO] Could not start ffmpeg ({e}) — using OpenCV's H.264 writer.")
    vw = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"avc1"), fps, size)
    if vw.isOpened():
        return _OpenCvWriter(vw)
    vw.release()
    return None


def _unique_path(path):
    """path, or path with _2, _3... if a file of that name exists (a fallback
    file can start within the same second as the one that failed)."""
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(path):
        path = f"{base}_{n}{ext}"
        n += 1
    return path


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


def _record_stream(mission_id, recordings_dir, camera_module, stop_event, use_ffmpeg=True):
    """Write raw frames to an MP4 file until this recording's stop_event is set.

    Returns True if the ffmpeg encoder died mid-recording: the file so far
    is kept, and the caller carries on in a new file with the OpenCV writer.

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
        use_ffmpeg      : False to go straight to the OpenCV writer
    """
    ts        = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    vpath     = _unique_path(os.path.join(recordings_dir, f"mission_{mission_id}_{ts}.mp4"))
    meta_path = os.path.splitext(vpath)[0] + ".json"
    writer    = None
    encoder_failed = False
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
                writer = _open_writer(vpath, RECORDING_FPS, (w, h), use_ffmpeg)
                if writer is None:
                    # No encoder at all lands here. Say so and keep the
                    # thread alive rather than dying silently and leaving
                    # the mission with no footage and no explanation.
                    print(f"[VIDEO] ERROR: could not open a writer for {vpath} "
                          f"(no usable H.264 encoder)")
                    time.sleep(1)
                    continue
                started_at = datetime.datetime.now()
                timeline.append([0, started_at.isoformat(timespec='milliseconds')])
                print(f"[VIDEO] Writer ready {w}x{h} @ {RECORDING_FPS:.0f}fps — {writer.name}")
                _write_sidecar(meta_path, meta())

            try:
                writer.write(frame)
            except OSError as e:
                if not writer.is_ffmpeg:
                    raise
                # ffmpeg exited (crashed, killed, disk full). Ending here
                # would leave the rest of the mission unrecorded.
                print(f"[VIDEO] Encoder stopped mid-recording ({e}) — "
                      f"continuing in a new file with OpenCV's writer.")
                encoder_failed = True
                break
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
            try:
                writer.release()
            except Exception as e:
                print(f"[VIDEO] Error closing {vpath}: {e}")
            print(f"[VIDEO] Saved → {vpath} "
                  f"({frames_written / RECORDING_FPS:.1f}s, "
                  f"{held_frames} held frames)")
            if started_at is not None:
                timeline.append([frames_written,
                                 datetime.datetime.now().isoformat(timespec='milliseconds')])
                _write_sidecar(meta_path, meta(final=True))
        else:
            print("[VIDEO] Nothing saved — no frames received.")
    return encoder_failed


def _recorder_main(mission_id, recordings_dir, camera_module, stop_event):
    """Record until stopped. If the ffmpeg encoder dies, carry on in a new
    file with the OpenCV writer (the report shows the newest file)."""
    use_ffmpeg = True
    while _record_stream(mission_id, recordings_dir, camera_module, stop_event, use_ffmpeg) \
            and not stop_event.is_set():
        use_ffmpeg = False


def start_recorder(mission_id, recordings_dir, camera_module):
    """Start a new recording for the given mission. Any recording still
    running is told to stop first — it keeps its own Event, so the new one
    can never un-stop it."""
    global _recorder_thread, _recorder_stop
    stop_recorder()
    _recorder_stop = threading.Event()
    _recorder_thread = threading.Thread(
        target=_recorder_main,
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