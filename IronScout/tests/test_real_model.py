"""
test_real_model.py — the deployed IronScout/best.pt is the body-part model
===========================================================================
Loads the real weights file, so it catches a wrong or stale best.pt (for
example the old single-class person model left in place). Skipped when
best.pt or ultralytics is missing, so it never blocks a machine without
the model.

    python -m unittest discover -s tests -v      (from IronScout/)
"""

import importlib.util
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'server'))

import part_grouping as pg  # noqa: E402

MODEL_PATH = os.path.join(ROOT, 'best.pt')
EXPECTED_NAMES = {0: 'animal', 1: 'arm', 2: 'foot', 3: 'hand',
                  4: 'head', 5: 'leg', 6: 'torso'}


@unittest.skipUnless(os.path.isfile(MODEL_PATH), 'best.pt not present')
@unittest.skipUnless(importlib.util.find_spec('ultralytics'), 'ultralytics not installed')
class RealModelTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # Same offline switch as server/yolo.py: no network on import.
        os.environ.setdefault('YOLO_OFFLINE', 'true')
        from ultralytics import YOLO
        cls.names = dict(YOLO(MODEL_PATH).names)

    def test_has_the_seven_classes(self):
        self.assertEqual(self.names, EXPECTED_NAMES)

    def test_model_mode_is_parts(self):
        self.assertEqual(pg.model_mode(self.names), ('parts', []))


if __name__ == '__main__':
    unittest.main()
