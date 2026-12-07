"""Tests for body-size-normalized spatial grouping & isolation (Saman-Asghari component)."""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from pipeline.social_grouping import compute_flock_grouping


class SocialGroupingTests(unittest.TestCase):
    def test_empty_frame_returns_empty(self):
        self.assertEqual(compute_flock_grouping([]), [])

    def test_single_bird_is_never_marked_isolated(self):
        items = [{"cx": 100, "cy": 100, "box": [60, 60, 140, 140]}]
        res = compute_flock_grouping(items, frame_width=640)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["group_size"], 1)
        self.assertFalse(res[0]["is_alone"])
        self.assertIsNone(res[0]["nearest_neighbor_dist"])

    def test_clustered_flock_and_isolated_outlier(self):
        # Mean bird width = 60 px -> threshold = 2.0 * 60 = 120 px
        items = [
            {"cx": 100, "cy": 100, "box": [70, 70, 130, 130]},
            {"cx": 180, "cy": 110, "box": [150, 80, 210, 140]},
            {"cx": 250, "cy": 120, "box": [220, 90, 280, 150]},
            {"cx": 560, "cy": 400, "box": [530, 370, 590, 430]},  # far away
        ]
        res = compute_flock_grouping(items, frame_width=640)
        self.assertEqual([r["group_size"] for r in res], [3, 3, 3, 1])
        self.assertEqual([r["is_alone"] for r in res], [False, False, False, True])
        self.assertGreater(res[3]["nearest_neighbor_dist"], 300.0)

    def test_threshold_scales_with_bird_body_size(self):
        # Large close-up birds (width=160 -> threshold=320px): 220px apart is still grouped,
        # whereas the old fixed 0.25*640=160px threshold would falsely flag both as isolated.
        large_birds = [
            {"cx": 120, "cy": 200, "box": [40, 120, 200, 280]},
            {"cx": 340, "cy": 200, "box": [260, 120, 420, 280]},
        ]
        res_large = compute_flock_grouping(large_birds, frame_width=640)
        self.assertEqual([r["group_size"] for r in res_large], [2, 2])
        self.assertEqual([r["is_alone"] for r in res_large], [False, False])

        # Small far-away birds (width=40 -> threshold=80px): 120px apart IS isolated.
        small_birds = [
            {"cx": 100, "cy": 200, "box": [80, 180, 120, 220]},
            {"cx": 220, "cy": 200, "box": [200, 180, 240, 220]},
        ]
        res_small = compute_flock_grouping(small_birds, frame_width=640)
        self.assertEqual([r["group_size"] for r in res_small], [1, 1])
        self.assertEqual([r["is_alone"] for r in res_small], [True, True])

    def test_zero_width_boxes_fall_back_to_frame_width(self):
        items = [
            {"cx": 100, "cy": 100, "box": [100, 100, 100, 100]},
            {"cx": 400, "cy": 100, "box": [400, 100, 400, 100]},
        ]
        res = compute_flock_grouping(items, frame_width=640)
        self.assertEqual([r["is_alone"] for r in res], [True, True])
        self.assertEqual(res[0]["nearest_neighbor_dist"], 300.0)


if __name__ == "__main__":
    unittest.main()
