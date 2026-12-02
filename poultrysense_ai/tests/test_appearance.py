"""Tests for appearance signatures used by persistent identity matching."""

import os
import sys
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from monitoring import appearance


def make_vector(lum, sat, hue_index=0, hue_weight=0.8, texture=0.3, aspect=0.33):
    hue = [0.0] * 8
    hue[hue_index] = hue_weight
    remainder = (1.0 - hue_weight) / 7.0
    for index in range(8):
        if index != hue_index:
            hue[index] = remainder
    return appearance.as_vector([lum, sat] + hue + [texture, aspect])


class AppearanceDistanceTests(unittest.TestCase):
    def test_same_vector_has_zero_distance(self):
        vector = make_vector(0.8, 0.1)
        self.assertAlmostEqual(appearance.distance(vector, vector), 0.0, places=6)

    def test_distance_is_symmetric(self):
        white = make_vector(0.9, 0.05, hue_index=0)
        brown = make_vector(0.35, 0.7, hue_index=3)
        self.assertAlmostEqual(
            appearance.distance(white, brown),
            appearance.distance(brown, white),
            places=6,
        )

    def test_white_and_brown_are_far_apart(self):
        white = make_vector(0.90, 0.05, hue_index=0, hue_weight=0.05)
        brown = make_vector(0.35, 0.70, hue_index=3, hue_weight=0.90)
        self.assertGreater(appearance.distance(white, brown), 0.32)

    def test_lighting_variation_stays_close(self):
        white = make_vector(0.90, 0.05, hue_index=0, hue_weight=0.05)
        white_dim = make_vector(0.78, 0.10, hue_index=0, hue_weight=0.08)
        self.assertLess(appearance.distance(white, white_dim), 0.15)


class AppearanceCropTests(unittest.TestCase):
    def test_small_crop_is_rejected(self):
        crop = np.zeros((10, 10, 3), dtype=np.uint8)
        self.assertIsNone(appearance.signature_from_crop(crop, [0, 0, 10, 10]))

    def test_solid_white_and_brown_crops_separate(self):
        white = np.full((64, 64, 3), 245, dtype=np.uint8)
        brown = np.zeros((64, 64, 3), dtype=np.uint8)
        brown[:, :] = (30, 70, 140)  # BGR brown
        white_sig = appearance.signature_from_crop(white, [0, 0, 64, 64])
        brown_sig = appearance.signature_from_crop(brown, [0, 0, 64, 64])
        self.assertIsNotNone(white_sig)
        self.assertIsNotNone(brown_sig)
        self.assertGreater(appearance.distance(white_sig, brown_sig), 0.28)

    def test_mean_signature_averages_samples(self):
        first = {"vector": make_vector(0.8, 0.1), "quality": 1.0}
        second = {"vector": make_vector(0.6, 0.1), "quality": 1.0}
        mean = appearance.mean_signature([first, second])
        self.assertAlmostEqual(float(mean["vector"][0]), 0.7, places=5)


if __name__ == "__main__":
    unittest.main()
