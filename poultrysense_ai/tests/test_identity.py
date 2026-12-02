"""Tests for persistent appearance-based chicken identity."""

import os
import shutil
import sys
import tempfile
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import cv2

from monitoring import appearance
from monitoring.identity import IdentityRegistry
from monitoring.storage import JsonStore


def vector(lum, sat, hue_index=0, hue_weight=0.8, texture=0.3, aspect=0.33):
    hue = [0.0] * 8
    hue[hue_index] = hue_weight
    remainder = (1.0 - hue_weight) / 7.0
    for index in range(8):
        if index != hue_index:
            hue[index] = remainder
    return appearance.as_vector([lum, sat] + hue + [texture, aspect])


def signature(lum, sat, **kwargs):
    return {"vector": vector(lum, sat, **kwargs), "quality": 1.0}


class IdentityRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = JsonStore(os.path.join(self.tmp, "identities.json"))

    def registry(self):
        return IdentityRegistry(self.store, match_threshold=0.28, margin=0.06)

    def test_two_distinct_birds_get_distinct_ids(self):
        registry = self.registry()
        white = registry.resolve(1, signature(0.90, 0.05, hue_index=0, hue_weight=0.05), 100.0)
        brown = registry.resolve(2, signature(0.35, 0.70, hue_index=3, hue_weight=0.90), 101.0)
        self.assertEqual(white["decision"], "new_identity")
        self.assertEqual(brown["decision"], "new_identity")
        self.assertNotEqual(white["identity_id"], brown["identity_id"])

    def test_same_bird_keeps_id_with_lighting_change(self):
        registry = self.registry()
        first = registry.resolve(1, signature(0.90, 0.05, hue_index=0, hue_weight=0.05), 100.0)
        second = registry.resolve(1, signature(0.80, 0.09, hue_index=0, hue_weight=0.08), 200.0)
        self.assertEqual(second["identity_id"], first["identity_id"])
        self.assertIn(second["decision"], ("bound_confirmed", "matched"))

    def test_persistence_across_registry_restart(self):
        registry = self.registry()
        first = registry.resolve(1, signature(0.90, 0.05, hue_index=0, hue_weight=0.05), 100.0)
        registry.save()

        reloaded = self.registry()
        second = reloaded.resolve(7, signature(0.89, 0.06, hue_index=0, hue_weight=0.05), 500.0)
        self.assertEqual(second["identity_id"], first["identity_id"])
        self.assertIn(second["decision"], ("matched", "new_identity"))
        self.assertNotEqual(second["decision"], "ambiguous_new_identity")

    def test_display_id_change_reuses_persistent_identity(self):
        registry = self.registry()
        first = registry.resolve(1, signature(0.90, 0.05, hue_index=0, hue_weight=0.05), 100.0)
        second = registry.resolve(9, signature(0.90, 0.05, hue_index=0, hue_weight=0.05), 200.0)
        self.assertEqual(second["identity_id"], first["identity_id"])
        self.assertEqual(second["decision"], "matched")

    def test_ambiguous_match_does_not_merge(self):
        enroll = os.path.join(self.tmp, "enroll")
        os.makedirs(os.path.join(enroll, "white_a"))
        os.makedirs(os.path.join(enroll, "white_b"))
        cv2.imwrite(os.path.join(enroll, "white_a", "a.jpg"), np.full((48, 48, 3), 200, dtype=np.uint8))
        cv2.imwrite(os.path.join(enroll, "white_b", "b.jpg"), np.full((48, 48, 3), 202, dtype=np.uint8))

        registry = self.registry()
        self.assertEqual(registry.enroll_directory(enroll), 2)
        before = {item["identity_id"] for item in registry.list_identities()}
        result = registry.resolve(1, signature_from_solid(201), 300.0)
        self.assertEqual(result["decision"], "ambiguous_new_identity")
        self.assertNotIn(result["identity_id"], before)
        self.assertEqual(len(registry.list_identities()), 3)

    def test_rebound_when_bound_bird_clearly_matches_another_identity(self):
        registry = self.registry()
        white = registry.resolve(1, signature(0.90, 0.05, hue_index=0, hue_weight=0.05), 100.0)
        brown = registry.resolve(2, signature(0.35, 0.70, hue_index=3, hue_weight=0.90), 110.0)
        # Display 1 is later clearly brown (e.g. track handoff).
        rebound = registry.resolve(1, signature(0.35, 0.70, hue_index=3, hue_weight=0.90), 200.0)
        self.assertEqual(rebound["identity_id"], brown["identity_id"])
        self.assertIn(rebound["decision"], ("rebound_to_better_match", "matched"))

    def test_forget_display_does_not_reuse_identity_for_a_different_bird(self):
        registry = self.registry()
        first = registry.resolve(1, signature(0.90, 0.05, hue_index=0, hue_weight=0.05), 100.0)
        registry.forget_display(1)
        # Same recycled display slot, clearly different bird.
        second = registry.resolve(1, signature(0.35, 0.70, hue_index=3, hue_weight=0.90), 200.0)
        self.assertNotEqual(second["identity_id"], first["identity_id"])
        self.assertEqual(second["decision"], "new_identity")

    def test_unverified_identity_becomes_reliable_after_samples(self):
        registry = self.registry()
        first = registry.resolve(1, signature(0.90, 0.05, hue_index=0, hue_weight=0.05), 100.0)
        self.assertFalse(first["reliable"])
        result = first
        for index in range(6):
            result = registry.resolve(1, signature(0.90, 0.05, hue_index=0, hue_weight=0.05), 110.0 + index)
        self.assertTrue(result["reliable"])
        self.assertFalse(result["verified"])


def signature_from_solid(value):
    image = np.full((48, 48, 3), int(value), dtype=np.uint8)
    return appearance.signature_from_crop(image, [0, 0, 48, 48])


if __name__ == "__main__":
    unittest.main()
