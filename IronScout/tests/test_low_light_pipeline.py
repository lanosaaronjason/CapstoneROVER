"""Low-light toggle wired through YOLO and /annotated_feed (temp database,
fake camera frames, YOLO model replaced by a probe)."""

import threading
import types
import unittest
from unittest import mock

import cv2
import numpy as np

import app_harness as h

main = h.main
import camera as cam   # noqa: E402  (server/ is on sys.path via app_harness)
import yolo            # noqa: E402


def dark_frame():
    img = np.full((480, 640, 3), 25, np.uint8)
    cv2.rectangle(img, (200, 150), (440, 330), (60, 55, 50), -1)
    return img


def lightness(img):
    return float(cv2.cvtColor(img, cv2.COLOR_BGR2LAB)[:, :, 0].mean())


def first_feed_frame(client):
    r = client.get('/annotated_feed', buffered=False)
    try:
        chunk = next(iter(r.response))
    finally:
        r.close()
    jpeg = chunk.split(b'\r\n\r\n', 1)[1].rsplit(b'\r\n', 1)[0]
    return jpeg


class Feed(unittest.TestCase):
    def setUp(self):
        self.raw = dark_frame()
        self.raw_jpeg = cv2.imencode('.jpg', self.raw)[1].tobytes()
        cam._set_frame(self.raw, self.raw_jpeg)
        cam.clear_detections()
        self.client = h.logged_in_client()

    def tearDown(self):
        main.low_light_enabled = False
        cam._set_frame(None, None)

    def test_off_sends_rover_jpeg_untouched(self):
        main.low_light_enabled = False
        self.assertEqual(first_feed_frame(self.client), self.raw_jpeg)

    def test_on_sends_brightened_frame_and_leaves_buffer_raw(self):
        main.low_light_enabled = True
        jpeg = first_feed_frame(self.client)
        shown = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        self.assertGreater(lightness(shown), lightness(self.raw) + 30)
        # The shared buffer (what recorder.py records) is still the raw frame.
        np.testing.assert_array_equal(cam.latest_frame, dark_frame())
        self.assertEqual(cam.latest_jpeg, self.raw_jpeg)

    def test_on_bright_frame_passes_through(self):
        bright = np.full((480, 640, 3), 170, np.uint8)
        bright_jpeg = cv2.imencode('.jpg', bright)[1].tobytes()
        cam._set_frame(bright, bright_jpeg)
        main.low_light_enabled = True
        self.assertEqual(first_feed_frame(self.client), bright_jpeg)


class Yolo(unittest.TestCase):
    def run_one_pass(self, low_light_on):
        seen = {}

        def probe(frame, **kw):
            seen['lightness'] = lightness(frame)
            yolo._yolo_stop.set()            # one pass only
            return []

        fake_cam = types.SimpleNamespace(
            stream_connected=True, latest_frame=dark_frame(), latest_frame_time=None,
            latest_frame_lock=threading.Lock(), detections=[], detections_at=0.0,
            detections_lock=threading.Lock(), clear_detections=lambda: None)
        yolo._yolo_stop.clear()
        with mock.patch.object(yolo, 'model', probe), \
             mock.patch.object(yolo, 'YOLO_AVAILABLE', True):
            yolo.yolo_run(fake_cam, lambda: 1, main.get_db, main.socketio, main.BROWSER_ROOM,
                          '.', get_low_light_fn=lambda: low_light_on)
        yolo._yolo_stop.clear()
        return seen['lightness'], fake_cam

    def test_yolo_gets_raw_frame_when_off(self):
        lum, _ = self.run_one_pass(False)
        self.assertAlmostEqual(lum, lightness(dark_frame()), delta=1)

    def test_yolo_gets_enhanced_frame_when_on(self):
        lum, fake_cam = self.run_one_pass(True)
        self.assertGreater(lum, lightness(dark_frame()) + 30)
        np.testing.assert_array_equal(fake_cam.latest_frame, dark_frame())   # buffer untouched


if __name__ == '__main__':
    unittest.main()
