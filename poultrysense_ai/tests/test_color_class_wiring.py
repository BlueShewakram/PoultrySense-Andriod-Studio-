"""Detector color-class wiring: a fine-tuned model whose class names are paint
colors (red/blue/...) must feed the same identity layer as the paint detector."""

import os
import sys
import unittest
from unittest import mock

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if os.path.dirname(ROOT) not in sys.path:
    sys.path.insert(0, os.path.dirname(ROOT))

import poultrysense_ai as ps


class ColorClassMapTests(unittest.TestCase):
    def setUp(self):
        ps.reset_all_tracking_state()
        self.addCleanup(ps.reset_all_tracking_state)

    def test_color_names_map_to_paint_slots(self):
        m = ps.build_color_class_map({0: "red", 1: "blue", 2: "chicken"})
        self.assertEqual(set(m), {0, 1})
        self.assertEqual(m[0]["slot_id"], 1)
        self.assertEqual(m[0]["color"], "red")
        self.assertEqual(m[1]["slot_id"], 2)
        self.assertEqual(m[1]["color"], "blue")

    def test_generic_chicken_model_has_no_color_classes(self):
        self.assertEqual(ps.build_color_class_map({0: "chicken"}), {})

    def test_names_are_case_insensitive_and_unpainted_is_ignored(self):
        m = ps.build_color_class_map({0: "Red", 1: "BLUE", 2: "unpainted"})
        self.assertEqual(set(m), {0, 1})
        self.assertEqual(m[0]["color"], "red")
        self.assertEqual(m[1]["color"], "blue")

    def test_class_color_fills_a_frame_with_no_visible_paint(self):
        frame = np.zeros((96, 96, 3), dtype=np.uint8)  # black -> paint detector sees nothing
        cand = {
            "raw_id": 7,
            "box": [10, 10, 80, 80],
            "class_color": {"color": "red", "display_name": "Red", "slot_id": 1, "confidence": 1.0, "votes": 1},
        }
        resolved = ps.resolve_frame_paint_assignments([cand], frame, ps.time.time())
        self.assertIn(7, resolved)
        self.assertEqual(resolved[7]["slot_id"], 1)

    def test_more_confident_paint_wins_over_weaker_class(self):
        frame = np.zeros((96, 96, 3), dtype=np.uint8)
        cand = {
            "raw_id": 8,
            "box": [10, 10, 80, 80],
            "class_color": {"color": "red", "display_name": "Red", "slot_id": 1, "confidence": 0.5, "votes": 1},
        }
        measured = {"color": "blue", "display_name": "Blue", "slot_id": 2, "confidence": 0.9, "votes": 3}
        with mock.patch.object(ps, "detect_track_color_vote", return_value=dict(measured)):
            resolved = ps.resolve_frame_paint_assignments([cand], frame, ps.time.time())
        self.assertEqual(resolved[8]["slot_id"], 2, "a weak class guess must not override confident paint")

    def test_red_and_blue_classes_are_hardwired_to_slots_1_and_2(self):
        frame = np.zeros((96, 96, 3), dtype=np.uint8)
        cand = {
            "raw_id": 11,
            "box": [10, 10, 80, 80],
            "class_color": {"color": "blue", "display_name": "Blue", "slot_id": 2, "confidence": 0.8, "votes": 1},
        }
        # Even a HIGHER-confidence paint misread (blue paint read as orange)
        # must not move the blue chicken off #2.
        measured = {"color": "orange", "display_name": "Orange", "slot_id": 5, "confidence": 0.9, "votes": 3}
        with mock.patch.object(ps, "detect_track_color_vote", return_value=dict(measured)):
            resolved = ps.resolve_frame_paint_assignments([cand], frame, ps.time.time())
        self.assertEqual(resolved[11]["slot_id"], 2)

    def test_more_confident_class_wins_over_weak_paint(self):
        frame = np.zeros((96, 96, 3), dtype=np.uint8)
        cand = {
            "raw_id": 9,
            "box": [10, 10, 80, 80],
            "class_color": {"color": "blue", "display_name": "Blue", "slot_id": 2, "confidence": 0.88, "votes": 1},
        }
        measured = {"color": "orange", "display_name": "Orange", "slot_id": 5, "confidence": 0.49, "votes": 2}
        with mock.patch.object(ps, "detect_track_color_vote", return_value=dict(measured)):
            resolved = ps.resolve_frame_paint_assignments([cand], frame, ps.time.time())
        self.assertEqual(resolved[9]["slot_id"], 2, "a confident color class must beat a weak paint misread")


if __name__ == "__main__":
    unittest.main()
