"""Recorder encoder: libx264 output, crash safety, and the fallback to
OpenCV's writer. Writes only to a temp folder."""

import glob
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import cv2
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'server'))

import recorder  # noqa: E402

HAVE_FFMPEG = recorder._ffmpeg_exe() is not None
SIZE = (320, 240)


def frame(i):
    """A moving test picture, so the encoder has real work to do."""
    img = np.full((SIZE[1], SIZE[0], 3), 40, np.uint8)
    cv2.circle(img, (20 + (i * 7) % 280, 120), 25, (0, 200, 255), -1)
    cv2.putText(img, f"{i:04d}", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
    return img


def frame_count(path):
    cap = cv2.VideoCapture(path)
    n = 0
    while cap.read()[0]:
        n += 1
    cap.release()
    return n


class _TempDir(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='ironscout_rec_')

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, name='t.mp4'):
        return os.path.join(self.dir, name)


@unittest.skipUnless(HAVE_FFMPEG, 'imageio-ffmpeg / libx264 not available')
class FfmpegWriter(_TempDir):
    def test_writes_playable_faststart_mp4(self):
        w = recorder._open_writer(self.path(), 15.0, SIZE)
        self.assertTrue(w.is_ffmpeg, w.name)
        for i in range(45):
            w.write(frame(i))
        w.release()
        self.assertEqual(frame_count(self.path()), 45)
        head = open(self.path(), 'rb').read(4096)
        # Index before the data: the browser can start and seek at once.
        self.assertIn(b'moov', head)
        self.assertNotIn(b'moof', open(self.path(), 'rb').read())
        self.assertFalse(glob.glob(os.path.join(self.dir, '*.part')))

    def test_much_smaller_than_opencv_writer(self):
        frames = [frame(i) for i in range(150)]
        w = recorder._open_writer(self.path('x264.mp4'), 15.0, SIZE)
        for f in frames:
            w.write(f)
        w.release()
        cv = recorder._open_writer(self.path('cv.mp4'), 15.0, SIZE, use_ffmpeg=False)
        for f in frames:
            cv.write(f)
        cv.release()
        self.assertLess(os.path.getsize(self.path('x264.mp4')),
                        os.path.getsize(self.path('cv.mp4')) / 2)

    def test_killed_server_still_leaves_a_playable_file(self):
        w = recorder._open_writer(self.path(), 15.0, SIZE)
        for i in range(90):                       # 6 s: three 2-s fragments
            w.write(frame(i))
        w.proc.stdin.flush()
        time.sleep(1.0)                           # let ffmpeg write what it has
        w.proc.kill()                             # no release(): like a crash
        w.proc.wait()
        self.assertGreaterEqual(frame_count(self.path()), 30)


class Fallback(_TempDir):
    def test_no_imageio_ffmpeg_uses_opencv_writer(self):
        with mock.patch.object(recorder, '_ffmpeg_ok', None), \
             mock.patch.object(recorder, 'imageio_ffmpeg', None):
            w = recorder._open_writer(self.path(), 15.0, SIZE)
        self.assertFalse(w.is_ffmpeg)
        for i in range(15):
            w.write(frame(i))
        w.release()
        self.assertEqual(frame_count(self.path()), 15)

    def test_broken_ffmpeg_binary_uses_opencv_writer(self):
        fake = types.SimpleNamespace(get_ffmpeg_exe=lambda: os.path.join(self.dir, 'missing.exe'))
        with mock.patch.object(recorder, '_ffmpeg_ok', None), \
             mock.patch.object(recorder, 'imageio_ffmpeg', fake):
            w = recorder._open_writer(self.path(), 15.0, SIZE)
            self.assertFalse(w.is_ffmpeg)
            w.release()

    def test_unique_path(self):
        p = self.path('mission_1_x.mp4')
        open(p, 'w').close()
        self.assertEqual(recorder._unique_path(p), self.path('mission_1_x_2.mp4'))


class _FakeCamera:
    def __init__(self):
        self.latest_frame_lock = threading.Lock()
        self.latest_frame = frame(0)


class RecordStream(_TempDir):
    def run_recorder(self, seconds):
        cam = _FakeCamera()
        stop = threading.Event()
        t = threading.Thread(target=recorder._recorder_main, args=(7, self.dir, cam, stop), daemon=True)
        t.start()
        end = time.monotonic() + seconds
        i = 0
        while time.monotonic() < end:
            with cam.latest_frame_lock:
                cam.latest_frame = frame(i)
            i += 1
            time.sleep(1 / 30)
        stop.set()
        t.join(timeout=30)
        self.assertFalse(t.is_alive())
        return sorted(glob.glob(os.path.join(self.dir, 'mission_7_*.mp4')))

    def test_recording_and_sidecar_agree(self):
        files = self.run_recorder(2.5)
        self.assertEqual(len(files), 1)
        meta = json.load(open(os.path.splitext(files[0])[0] + '.json'))
        self.assertGreater(meta['frames_written'], 20)
        self.assertEqual(frame_count(files[0]), meta['frames_written'])
        self.assertEqual(meta['fps'], recorder.RECORDING_FPS)

    @unittest.skipUnless(HAVE_FFMPEG, 'imageio-ffmpeg / libx264 not available')
    def test_encoder_dying_mid_mission_continues_in_new_file(self):
        real_write = recorder._FfmpegWriter.write
        calls = {'n': 0}

        def dying_write(self, f):
            calls['n'] += 1
            if calls['n'] > 10:
                raise BrokenPipeError(32, 'simulated ffmpeg exit')
            real_write(self, f)

        with mock.patch.object(recorder._FfmpegWriter, 'write', dying_write):
            files = self.run_recorder(2.5)
        self.assertEqual(len(files), 2, files)
        first, second = files
        self.assertEqual(json.load(open(os.path.splitext(first)[0] + '.json'))['frames_written'], 10)
        self.assertGreater(frame_count(second), 10)       # rest of the mission, OpenCV writer


if __name__ == '__main__':
    unittest.main()
