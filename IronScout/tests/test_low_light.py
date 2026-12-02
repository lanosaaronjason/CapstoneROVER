"""Unit tests for server/low_light.py (dark-frame enhancement)."""

import os
import sys
import threading
import unittest

import cv2
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'server'))

import low_light as ll  # noqa: E402


def scene(level):
    """640x480 picture with some structure, scaled to roughly `level` lightness."""
    rng = np.random.default_rng(0)
    img = rng.integers(0, 256, (480, 640, 3), dtype=np.uint8)
    img = cv2.GaussianBlur(img, (0, 0), 6)
    cv2.rectangle(img, (200, 150), (440, 330), (230, 210, 190), -1)   # a "person"-sized patch
    img = cv2.normalize(img, None, 0, 255, cv2.NORM_MINMAX)
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    scale = level / max(lab[:, :, 0].mean(), 1)
    return cv2.convertScaleAbs(img, alpha=scale)


def lightness(img):
    return float(cv2.cvtColor(img, cv2.COLOR_BGR2LAB)[:, :, 0].mean())


class Threshold(unittest.TestCase):
    def test_threshold_matches_labeling_tool(self):
        self.assertEqual(ll.DARK_BELOW, 90)

    def test_brightness_close_to_full_size_measure(self):
        for level in (20, 60, 120, 200):
            img = scene(level)
            self.assertAlmostEqual(ll.brightness(img), lightness(img), delta=2)

    def test_dark_and_bright(self):
        self.assertTrue(ll.is_dark(scene(40)))
        self.assertTrue(ll.is_dark(np.zeros((480, 640, 3), np.uint8)))
        self.assertFalse(ll.is_dark(scene(140)))


class Enhance(unittest.TestCase):
    def test_bright_frame_passes_through_unchanged(self):
        img = scene(140)
        out, changed = ll.maybe_enhance(img)
        self.assertFalse(changed)
        self.assertIs(out, img)

    def test_dark_frame_is_brightened(self):
        img = scene(35)
        before = img.copy()
        out, changed = ll.maybe_enhance(img)
        self.assertTrue(changed)
        self.assertEqual(out.shape, img.shape)
        self.assertEqual(out.dtype, np.uint8)
        self.assertGreater(lightness(out), lightness(img) + 30)
        np.testing.assert_array_equal(img, before)       # input untouched (recorder's frame)

    def test_never_darkens(self):
        img = scene(85)
        self.assertGreaterEqual(lightness(ll.brighten(img)), lightness(img) - 1)

    def test_black_frame_does_not_crash(self):
        out, changed = ll.maybe_enhance(np.zeros((480, 640, 3), np.uint8))
        self.assertTrue(changed)
        self.assertEqual(out.shape, (480, 640, 3))

    def test_none_passes_through(self):
        self.assertEqual(ll.maybe_enhance(None), (None, False))

    def test_safe_from_several_threads(self):
        img = scene(40)
        expected = ll.brighten(img)
        errors = []

        def work():
            for _ in range(10):
                if not np.array_equal(ll.brighten(img), expected):
                    errors.append('different result')

        threads = [threading.Thread(target=work) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])


if __name__ == '__main__':
    unittest.main()
