"""Tests for back-paint color detection and cross-session chicken ReID (9 colors + #10 unpainted)."""

import os
import shutil
import sys
import tempfile
import unittest

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if os.path.dirname(ROOT) not in sys.path:
    sys.path.insert(0, os.path.dirname(ROOT))

from monitoring.color_tag import BackPaintColorDetector, UNPAINTED_SLOT_ID
from monitoring.identity import IdentityRegistry
from monitoring.service import MonitoringService
from monitoring.storage import JsonStore
import poultrysense_ai as ps


def make_chicken_crop(
    *,
    body_bgr=(238, 238, 238),
    paint_bgr=None,
    comb_bgr=None,
    size=96,
):
    crop = np.full((size, size, 3), body_bgr, dtype=np.uint8)
    if comb_bgr is not None:
        # Head-edge comb decoy outside the dorsal/back ROI
        crop[2:14, 6:20] = comb_bgr
    if paint_bgr is not None:
        # Compact paint mark inside the central back ROI (y: 28..56, x: 32..60)
        y1, y2 = int(size * 0.30), int(size * 0.58)
        x1, x2 = int(size * 0.34), int(size * 0.62)
        crop[y1:y2, x1:x2] = paint_bgr
    return crop


def bgr_from_hsv(h: int, s: int, v: int):
    pixel = np.uint8([[[h, s, v]]])
    bgr = cv2.cvtColor(pixel, cv2.COLOR_HSV2BGR)[0][0]
    return (int(bgr[0]), int(bgr[1]), int(bgr[2]))


class ColorPaintReIdTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_red_and_blue_paint_colors_detected_accurately(self):
        detector = BackPaintColorDetector(JsonStore(os.path.join(self.tmp, "color_reid.json")))
        # Only red (#1) and blue (#2) are recognised paint colours.
        expected = [
            ("red", 1, bgr_from_hsv(2, 220, 210)),
            ("blue", 2, bgr_from_hsv(112, 220, 210)),
        ]
        for color_name, slot_id, bgr in expected:
            crop = make_chicken_crop(paint_bgr=bgr)
            res = detector.detect(crop)
            self.assertIsNotNone(res, f"Expected {color_name} to be detected")
            self.assertEqual(res["color"], color_name)
            self.assertEqual(res["slot_id"], slot_id)

        # Non-configured colours (yellow, green, etc.) must not be detected.
        for other_name, _, other_bgr in [
            ("yellow", 3, bgr_from_hsv(28, 220, 230)),
            ("green", 4, bgr_from_hsv(60, 200, 190)),
            ("orange", 5, bgr_from_hsv(14, 230, 225)),
            ("purple", 6, bgr_from_hsv(142, 190, 190)),
            ("pink", 7, bgr_from_hsv(163, 180, 220)),
            ("cyan", 8, bgr_from_hsv(89, 210, 220)),
        ]:
            crop = make_chicken_crop(paint_bgr=other_bgr)
            self.assertIsNone(detector.detect(crop), f"{other_name} should not be detected (not enabled)")

    def test_unpainted_bird_with_red_comb_decoy_is_not_misclassified_as_red(self):
        detector = BackPaintColorDetector(JsonStore(os.path.join(self.tmp, "color_reid.json")))
        # Bright red comb on top-left head edge, no back paint
        crop = make_chicken_crop(body_bgr=(240, 240, 240), paint_bgr=None, comb_bgr=(20, 20, 220))
        self.assertIsNone(detector.detect(crop))

    def test_soft_shadow_does_not_trigger_black_paint(self):
        detector = BackPaintColorDetector(JsonStore(os.path.join(self.tmp, "color_reid.json")))
        # Soft gray shadow on white feathers (V ~ 105 > 52)
        crop = make_chicken_crop(body_bgr=(230, 230, 230), paint_bgr=(105, 105, 105))
        self.assertIsNone(detector.detect(crop))

    def test_identity_registry_persists_color_id_across_sessions(self):
        store = JsonStore(os.path.join(self.tmp, "identities.json"))
        reg1 = IdentityRegistry(store)
        r1 = reg1.resolve(2, None, 100.0, color_tag="blue", color_confidence=0.90)
        self.assertEqual(r1["identity_id"], "color_blue")
        self.assertEqual(r1["slot_id"], 2)
        self.assertTrue(r1["verified"])

        # Simulate server restart / 2nd monitoring session with different raw display_id
        reg2 = IdentityRegistry(store)
        r2 = reg2.resolve(7, None, 5000.0, color_tag="blue", color_confidence=0.88)
        self.assertEqual(r2["identity_id"], r1["identity_id"])
        self.assertEqual(r2["label"], "Blue #2")
        self.assertEqual(r2["decision"], "color_matched")

    def test_multi_session_reid_red_blue_reversed_order(self):
        ps.reset_all_tracking_state()
        self.addCleanup(ps.reset_all_tracking_state)

        # Only red (#1) and blue (#2) paint colours are recognised.
        paint_samples = [
            ("red", 1, bgr_from_hsv(2, 220, 210)),
            ("blue", 2, bgr_from_hsv(112, 220, 210)),
        ]

        # Session 1: birds enter in forward order
        session1_ids = {}
        for idx, (color_name, expected_slot, bgr) in enumerate(paint_samples):
            raw_id = 100 + idx
            crop = make_chicken_crop(paint_bgr=bgr)
            box = [float(idx * 50), 10.0, float(idx * 50 + 96), 106.0]
            disp = None
            for _ in range(3):
                disp = ps.assign_display_id(raw_id, cx=box[0] + 48, cy=58.0, box=box, crop=crop)
            session1_ids[color_name] = disp
            self.assertEqual(disp, expected_slot)

        # End Session 1, start Session 2 in REVERSED order with new tracker raw_ids
        ps.reset_all_tracking_state()

        for idx, (color_name, expected_slot, bgr) in enumerate(reversed(paint_samples)):
            raw_id = 901 + idx
            crop = make_chicken_crop(paint_bgr=bgr)
            box = [float((idx + 1) * 50), 10.0, float((idx + 1) * 50 + 96), 106.0]
            disp = None
            for _ in range(3):
                disp = ps.assign_display_id(raw_id, cx=box[0] + 48, cy=58.0, box=box, crop=crop)
            self.assertEqual(disp, session1_ids[color_name], f"{color_name} did not keep ID in Session 2")

    def test_color_lock_survives_tracker_handoff(self):
        ps.reset_all_tracking_state()
        self.addCleanup(ps.reset_all_tracking_state)

        crop = make_chicken_crop(paint_bgr=bgr_from_hsv(2, 220, 210))  # red
        box = [10.0, 10.0, 106.0, 106.0]
        self.assertEqual(
            ps.assign_display_id(500, cx=58.0, cy=58.0, box=box, crop=crop), 1
        )
        self.assertEqual(ps.track_locked_color[500]["color"], "red")

        # The tracker loses the raw ID for one frame, then re-acquires the same
        # moving chicken under a new raw ID and a blurry (unreadable) back.
        ps.track_missed_counts[500] = 1
        disp = ps.assign_display_id(
            501, cx=62.0, cy=60.0, box=[14.0, 12.0, 110.0, 108.0], crop=None
        )
        self.assertEqual(disp, 1)
        self.assertEqual(ps.track_locked_color[501]["color"], "red")
        self.assertEqual(ps.track_locked_color[501]["slot_id"], 1)

    def test_paint_slot_color_lock_survives_slot_cleanup(self):
        ps.reset_all_tracking_state()
        self.addCleanup(ps.reset_all_tracking_state)

        crop = make_chicken_crop(paint_bgr=bgr_from_hsv(112, 220, 210))  # blue
        self.assertEqual(
            ps.assign_display_id(
                600, cx=58.0, cy=58.0, box=[10.0, 10.0, 106.0, 106.0], crop=crop
            ),
            2,
        )
        ps.purge_display_id_data(2)
        self.assertIn(2, ps.display_locked_color)

        ps.display_locked_color[UNPAINTED_SLOT_ID] = {
            "color": "unpainted",
            "slot_id": UNPAINTED_SLOT_ID,
            "confidence": 0.5,
        }
        ps.purge_display_id_data(UNPAINTED_SLOT_ID)
        self.assertNotIn(UNPAINTED_SLOT_ID, ps.display_locked_color)

    def test_frame_identity_uses_paint_color_across_raw_track_changes(self):
        store = JsonStore(os.path.join(self.tmp, "identities_auto.json"))
        reg = IdentityRegistry(store)
        res = reg.resolve_frame_identities(
            [
                {
                    "raw_id": 7,
                    "signature": None,
                    "color_tag": "blue",
                    "color_confidence": 0.90,
                }
            ],
            timestamp=100.0,
        )
        self.assertEqual(res[7]["identity_id"], "color_blue")
        self.assertEqual(res[7]["chicken_number"], 2)
        self.assertEqual(res[7]["assigned_color_name"], "Blue")

        # New raw tracker ID, same physical paint mark -> same Chicken ID.
        res2 = reg.resolve_frame_identities(
            [
                {
                    "raw_id": 8,
                    "signature": None,
                    "color_tag": "blue",
                    "color_confidence": 0.88,
                }
            ],
            timestamp=5000.0,
        )
        self.assertEqual(res2[8]["identity_id"], "color_blue")
        self.assertEqual(res2[8]["chicken_number"], 2)

    def test_frame_level_1_to_1_arbitration(self):
        ps.reset_all_tracking_state()
        self.addCleanup(ps.reset_all_tracking_state)

        frame = np.full((240, 400, 3), 238, dtype=np.uint8)
        blue_bgr = bgr_from_hsv(112, 220, 210)
        # Bird A (strong large blue paint)
        frame[40:140, 40:140] = 238
        frame[70:115, 65:115] = blue_bgr
        # Bird B (tiny weaker blue speck)
        frame[40:140, 220:320] = 238
        frame[75:92, 255:272] = blue_bgr

        candidates = [
            {"raw_id": 11, "box": np.array([40, 40, 140, 140], dtype=float), "conf": 0.9, "cx": 90.0, "cy": 90.0},
            {"raw_id": 12, "box": np.array([220, 40, 320, 140], dtype=float), "conf": 0.9, "cx": 270.0, "cy": 90.0},
        ]
        resolved = {}
        for t in range(3):
            resolved = ps.resolve_frame_paint_assignments(candidates, frame, 1000.0 + t * 0.2)

        blue_claimants = [rid for rid, m in resolved.items() if m.get("slot_id") == 2]
        self.assertEqual(len(blue_claimants), 1)
        self.assertEqual(blue_claimants[0], 11)

    def test_api_reid_colors_route_updates_enabled_colors(self):
        client = ps.flask_app.test_client()
        original = ps.get_color_detector().get_enabled_colors()
        self.addCleanup(ps.get_color_detector().set_enabled_colors, original)

        resp = client.post("/api/reid/colors", json={"enabled_colors": ["red", "blue"]})
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(payload["enabled_colors"], ["red", "blue"])
        self.assertEqual(payload["reserved_slots"], [1, 2])

    def test_service_observe_uses_paint_color_for_persistent_identity(self):
        service = MonitoringService(self.tmp)
        service.start_scan("batch_paint", 1, 4, timestamp=1000.0)
        det = {
            "behavior": "walk",
            "motion": 2.0,
            "isolated": False,
            "anomaly_score": 5,
            "anomaly_tier": "Normal",
            "paint_color": "red",
            "paint_confidence": 0.91,
        }
        res = service.observe(4, det, timestamp=1001.0)
        self.assertEqual(res["identity_id"], "color_red")
        self.assertEqual(res["identity_label"], "Red #1")
        self.assertTrue(res["identity_reliable"])

    def test_back_color_persists_across_multiple_days_and_caps_at_ten(self):
        self.assertFalse(ps.AUTO_IDENTITY_ENABLED)
        self.assertEqual(ps.MAX_TRACKED_CHICKENS, 10)

        # Day 1: 2 painted chickens (Red and Blue)
        srv1 = MonitoringService(self.tmp)
        srv1.start_scan("batch_2birds", 1, 4, timestamp=1000.0)
        r_d1 = srv1.observe(
            1,
            {"behavior": "walk", "motion": 2.1, "isolated": False, "anomaly_score": 5, "anomaly_tier": "Normal", "paint_color": "red", "paint_confidence": 0.92},
            timestamp=1005.0,
        )
        b_d1 = srv1.observe(
            2,
            {"behavior": "stand", "motion": 0.5, "isolated": False, "anomaly_score": 5, "anomaly_tier": "Normal", "paint_color": "blue", "paint_confidence": 0.89},
            timestamp=1005.0,
        )
        srv1.finish_scan(timestamp=2000.0)
        self.assertEqual((r_d1["identity_id"], r_d1["chicken_number"], r_d1["assigned_color_name"]), ("color_red", 1, "Red"))
        self.assertEqual((b_d1["identity_id"], b_d1["chicken_number"], b_d1["assigned_color_name"]), ("color_blue", 2, "Blue"))

        # Day 2 after restart in swapped order: Red stays #1 Red, Blue stays #2 Blue
        srv2 = MonitoringService(self.tmp)
        srv2.start_scan("batch_2birds", 2, 4, timestamp=90000.0)
        b_d2 = srv2.observe(
            2,
            {"behavior": "peck", "motion": 1.2, "isolated": False, "anomaly_score": 5, "anomaly_tier": "Normal", "paint_color": "blue", "paint_confidence": 0.90},
            timestamp=90005.0,
        )
        r_d2 = srv2.observe(
            1,
            {"behavior": "walk", "motion": 2.3, "isolated": False, "anomaly_score": 5, "anomaly_tier": "Normal", "paint_color": "red", "paint_confidence": 0.93},
            timestamp=90005.0,
        )
        srv2.finish_scan(timestamp=91000.0)
        self.assertEqual((r_d2["identity_id"], r_d2["chicken_number"], r_d2["assigned_color_hex"]), ("color_red", 1, "#FF1744"))
        self.assertEqual((b_d2["identity_id"], b_d2["chicken_number"], b_d2["assigned_color_hex"]), ("color_blue", 2, "#0091EA"))
        self.assertEqual(len(srv2.get_identities()), 2)

        # Unpainted fallback never creates > 10 identities
        reg = srv2.identities
        for idx in range(1, 16):
            crop_vec = np.full((12,), float(idx) / 20.0, dtype=np.float32)
            crop_vec /= max(1e-6, float(np.sum(crop_vec)))
            reg.resolve(idx, {"vector": crop_vec.tolist(), "quality": 0.9}, timestamp=92000.0 + idx)
        self.assertLessEqual(len(reg.list_identities()), 10)


if __name__ == "__main__":
    unittest.main()
