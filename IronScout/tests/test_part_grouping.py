"""
test_part_grouping.py — tests for server/part_grouping.py
==========================================================
Runs on any machine, no model or camera needed.

    python -m unittest discover -s tests -v      (from IronScout/)
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'server'))

import part_grouping as pg  # noqa: E402

PARTS_NAMES = {0: 'animal', 1: 'arm', 2: 'foot', 3: 'hand', 4: 'head', 5: 'leg', 6: 'torso'}


class ModelModeTests(unittest.TestCase):

    def test_body_part_model(self):
        self.assertEqual(pg.model_mode(PARTS_NAMES), ('parts', []))

    def test_body_part_model_without_head(self):
        names = {0: 'animal', 1: 'arm', 2: 'foot', 3: 'hand', 4: 'leg', 5: 'torso'}
        self.assertEqual(pg.model_mode(names)[0], 'parts')

    def test_current_best_pt_single_class_named_zero(self):
        # The shipped best.pt has one class whose name is the string "0".
        self.assertEqual(pg.model_mode({0: '0'}), ('person', [0]))

    def test_named_person_class(self):
        self.assertEqual(pg.model_mode({0: 'car', 1: 'Person'}), ('person', [1]))

    def test_unknown_multi_class_model(self):
        self.assertEqual(pg.model_mode({0: 'car', 1: 'truck'}), ('generic', []))


class GroupingTests(unittest.TestCase):

    def test_two_different_touching_parts_are_a_person(self):
        dets = [('arm', 0.8, (100, 100, 140, 200)),
                ('hand', 0.6, (130, 195, 160, 225))]
        groups = pg.group_detections(dets, 'parts')
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['label'], 'person')
        self.assertEqual(groups[0]['category'], 'person')
        self.assertAlmostEqual(groups[0]['conf'], 0.8)
        self.assertEqual(groups[0]['box'], (100.0, 100.0, 160.0, 225.0))

    def test_single_part_is_reported_by_its_name(self):
        groups = pg.group_detections([('hand', 0.7, (10, 10, 40, 40))], 'parts')
        self.assertEqual([(g['label'], g['category']) for g in groups], [('hand', 'part')])

    def test_two_hands_alone_stay_hand(self):
        dets = [('hand', 0.7, (10, 10, 40, 40)), ('hand', 0.5, (45, 10, 75, 40))]
        groups = pg.group_detections(dets, 'parts')
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['label'], 'hand')

    def test_far_apart_parts_are_not_merged(self):
        dets = [('hand', 0.7, (10, 10, 40, 40)), ('foot', 0.6, (500, 400, 540, 440))]
        labels = sorted(g['label'] for g in pg.group_detections(dets, 'parts'))
        self.assertEqual(labels, ['foot', 'hand'])

    def test_animal_never_counts_toward_a_person(self):
        dets = [('hand', 0.7, (10, 10, 40, 40)), ('animal', 0.9, (20, 20, 120, 120))]
        groups = pg.group_detections(dets, 'parts')
        self.assertEqual(sorted((g['label'], g['category']) for g in groups),
                         [('animal', 'animal'), ('hand', 'part')])

    def test_whole_body_of_parts_is_one_person(self):
        dets = [('head', 0.9, (200, 50, 240, 95)),
                ('torso', 0.9, (185, 90, 255, 200)),
                ('arm', 0.8, (150, 95, 190, 200)),
                ('arm', 0.8, (250, 95, 290, 200)),
                ('leg', 0.8, (190, 195, 225, 330)),
                ('leg', 0.8, (225, 195, 260, 330)),
                ('foot', 0.6, (185, 325, 225, 345))]
        groups = pg.group_detections(dets, 'parts')
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['label'], 'person')
        self.assertEqual(len(groups[0]['parts']), 7)

    def test_person_model_reports_every_box_as_person(self):
        groups = pg.group_detections([('0', 0.55, (1, 2, 3, 4))], 'person')
        self.assertEqual(groups[0]['label'], 'person')
        self.assertEqual(groups[0]['category'], 'person')

    def test_sorted_by_confidence(self):
        dets = [('hand', 0.3, (10, 10, 40, 40)), ('animal', 0.9, (500, 500, 600, 600))]
        groups = pg.group_detections(dets, 'parts')
        self.assertEqual([g['label'] for g in groups], ['animal', 'hand'])

    def test_no_detections(self):
        self.assertEqual(pg.group_detections([], 'parts'), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
