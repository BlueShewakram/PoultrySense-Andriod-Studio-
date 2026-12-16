"""Tests covering Changes.md requirements:
1. Automatic visual characteristic & identification color assignment (no manual paint).
2. Strict 1-to-1 persistent ID retention across restarts/days & uncertain-ID handling.
3. 5-consecutive-day individual baseline collection and sustained/combined Day 6 anomaly detection.
4. Multi-session same-day accumulation and cloud state export/import.
"""

import os
import shutil
import sys
import tempfile
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from monitoring import appearance
from monitoring.baseline import BaselineManager
from monitoring.identity import IdentityRegistry
from monitoring.service import MonitoringService
from monitoring.storage import JsonStore


def _bird_crop(bgr, *, size=96):
    img = np.full((size, size, 3), bgr, dtype=np.uint8)
    # Add subtle feather texture so std > 0
    img[::4, ::4] = np.clip(np.array(bgr, dtype=np.int16) - 10, 0, 255).astype(np.uint8)
    return img


class AutoColorAndIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_automatic_visual_characteristics_and_color_assignment(self):
        white_crop = _bird_crop((240, 240, 240))
        brown_crop = _bird_crop((35, 75, 150))

        w_chars = appearance.describe_visual_characteristics(white_crop)
        b_chars = appearance.describe_visual_characteristics(brown_crop)
        self.assertEqual(w_chars["plumage_color"], "White")
        self.assertIn(b_chars["plumage_color"], ("Brown", "Red-Brown"))

        reg = IdentityRegistry(JsonStore(os.path.join(self.tmp, "identities.json")))
        res = reg.resolve_frame_identities(
            [
                {"raw_id": 10, "signature": appearance.signature_from_crop(white_crop, [0, 0, 96, 96]), "hit_streak": 4},
                {"raw_id": 11, "signature": appearance.signature_from_crop(brown_crop, [120, 0, 216, 96]), "hit_streak": 4},
            ],
            timestamp=1000.0,
        )
        self.assertEqual(res[10]["chicken_number"], 1)
        self.assertEqual(res[11]["chicken_number"], 2)
        self.assertNotEqual(res[10]["assigned_color_hex"], res[11]["assigned_color_hex"])
        self.assertTrue(res[10]["assigned_color_hex"].startswith("#"))
        self.assertEqual(res[10]["visual_characteristics"]["plumage_color"], "White")

        # Day 2 / Restart in reversed detection order retains original Chicken IDs & assigned colors
        reg2 = IdentityRegistry(JsonStore(os.path.join(self.tmp, "identities.json")))
        res2 = reg2.resolve_frame_identities(
            [
                {"raw_id": 50, "signature": appearance.signature_from_crop(brown_crop, [0, 0, 96, 96]), "hit_streak": 3},
                {"raw_id": 51, "signature": appearance.signature_from_crop(white_crop, [120, 0, 216, 96]), "hit_streak": 3},
            ],
            timestamp=90000.0,
        )
        self.assertEqual(res2[50]["chicken_number"], 2)
        self.assertEqual(res2[50]["assigned_color_hex"], res[11]["assigned_color_hex"])
        self.assertEqual(res2[51]["chicken_number"], 1)
        self.assertEqual(res2[51]["assigned_color_hex"], res[10]["assigned_color_hex"])

    def test_strict_one_to_one_and_uncertain_flag_prevents_duplicate_ids(self):
        white_crop = _bird_crop((240, 240, 240))
        similar_crop = _bird_crop((235, 235, 235))
        reg = IdentityRegistry(JsonStore(os.path.join(self.tmp, "identities.json")))

        # Register Chicken #1 (white)
        first = reg.resolve_frame_identities(
            [{"raw_id": 1, "signature": appearance.signature_from_crop(white_crop, [0, 0, 96, 96]), "hit_streak": 4}],
            timestamp=100.0,
        )
        self.assertEqual(first[1]["chicken_number"], 1)

        # Two similar white birds in the same frame: at most ONE claims Chicken #1;
        # the second cannot steal #1 and is flagged uncertain (no duplicate ID created).
        both = reg.resolve_frame_identities(
            [
                {"raw_id": 2, "signature": appearance.signature_from_crop(white_crop, [0, 0, 96, 96]), "hit_streak": 2},
                {"raw_id": 3, "signature": appearance.signature_from_crop(similar_crop, [120, 0, 216, 96]), "hit_streak": 2},
            ],
            timestamp=105.0,
        )
        claimed = [r["identity_id"] for r in both.values() if r.get("identity_id")]
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0], first[1]["identity_id"])
        uncertain = [r for r in both.values() if r.get("uncertain")]
        self.assertEqual(len(uncertain), 1)
        self.assertEqual(len(reg.list_identities()), 1)


class FiveDayBaselineAndMultiDayAnomalyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_five_consecutive_days_then_day6_combined_anomaly_and_no_contamination(self):
        mgr = BaselineManager(
            JsonStore(os.path.join(self.tmp, "baselines.json")),
            min_days=5,
            min_day_sec=4 * 3600.0,
        )
        self.assertEqual(mgr.min_days, 5)

        for day in range(1, 5):
            r = mgr.add_day(
                "chicken_0001",
                {
                    "day_key": f"b:day_{day}",
                    "date_key": f"2026-12-0{day}",
                    "batch_id": "b",
                    "day_number": day,
                    "ended_at": 1000.0 + day * 86400,
                    "scan_duration_sec": 4 * 3600.0,
                    "identity_reliable": True,
                    "coverage": 0.6,
                    "coverage_valid": True,
                    "day_status": "Healthy",
                    "anomaly_duration_sec": 0.0,
                    "sample_count": 100,
                    "active_pct": 65.0,
                    "avg_motion": 2.4,
                    "isolation_pct": 5.0,
                    "inactivity_pct": 25.0,
                    "behavior_pct": {"walk": 40.0, "peck": 25.0, "stand": 20.0, "rest": 15.0, "recumbent": 0.0},
                },
            )
            self.assertTrue(r["accepted"])
            self.assertFalse(r["trusted"])
            self.assertEqual(r["baseline_status"], "collecting")

        # Day 5 establishes the baseline permanently
        r5 = mgr.add_day(
            "chicken_0001",
            {
                "day_key": "b:day_5",
                "date_key": "2026-12-05",
                "batch_id": "b",
                "day_number": 5,
                "ended_at": 1000.0 + 5 * 86400,
                "scan_duration_sec": 4 * 3600.0,
                "identity_reliable": True,
                "coverage": 0.6,
                "coverage_valid": True,
                "day_status": "Healthy",
                "anomaly_duration_sec": 0.0,
                "sample_count": 100,
                "active_pct": 65.0,
                "avg_motion": 2.4,
                "isolation_pct": 5.0,
                "inactivity_pct": 25.0,
                "behavior_pct": {"walk": 40.0, "peck": 25.0, "stand": 20.0, "rest": 15.0, "recumbent": 0.0},
            },
        )
        self.assertTrue(r5["trusted"])
        self.assertEqual(r5["baseline_status"], "established")

        # Day 6: reduced walking, increased resting, longer isolation & inactivity
        cmp6 = mgr.compare(
            "chicken_0001",
            {
                "coverage_valid": True,
                "scan_duration_sec": 4 * 3600.0,
                "active_pct": 20.0,
                "avg_motion": 0.7,
                "isolation_pct": 35.0,
                "inactivity_pct": 65.0,
                "rest_lying_pct": 55.0,
                "behavior_pct": {"walk": 10.0, "peck": 10.0, "stand": 25.0, "rest": 45.0, "recumbent": 10.0},
            },
        )
        self.assertTrue(cmp6["ready"])
        self.assertEqual(cmp6["verdict"], "Needs Attention")
        self.assertIn("Physical inspection recommended", cmp6["summary"])
        self.assertGreaterEqual(len(cmp6["deviations"]), 2)

        # Anomaly day must NOT update/corrupt baseline
        r6 = mgr.add_day(
            "chicken_0001",
            {
                "day_key": "b:day_6",
                "date_key": "2026-12-06",
                "batch_id": "b",
                "day_number": 6,
                "ended_at": 1000.0 + 6 * 86400,
                "scan_duration_sec": 4 * 3600.0,
                "identity_reliable": True,
                "coverage": 0.6,
                "coverage_valid": True,
                "day_status": "Needs Attention",
                "baseline_anomaly": True,
                "anomaly_duration_sec": 120.0,
                "sample_count": 100,
                "active_pct": 20.0,
                "avg_motion": 0.7,
                "isolation_pct": 35.0,
                "behavior_pct": {"walk": 10.0, "peck": 10.0, "stand": 25.0, "rest": 45.0, "recumbent": 10.0},
            },
        )
        self.assertFalse(r6["accepted"])
        self.assertEqual(mgr.get("chicken_0001")["clean_days"], 5)

    def test_cloud_import_repairs_short_and_prematurely_trusted_baselines(self):
        cloud = {
            "color_blue": {
                "days": [
                    {
                        "day_key": "batch_1:day_1",
                        "date_key": "2026-12-01",
                        "day_number": 1,
                        "sample_count": 30,
                        "scan_duration_sec": 90.0,  # 1.5 minutes, not a day
                        "behavior_pct": {"walk": 40.0, "peck": 10.0},
                    }
                ],
                "aggregate": {"walk": 40.0, "days_used": 1},
                "clean_days": 1,
                "consecutive_days": 1,
                "required_days": 2,
                "trusted": True,
                "baseline_status": "established",
            }
        }
        mgr = BaselineManager(
            JsonStore(os.path.join(self.tmp, "baselines.json")),
            min_days=5,
            min_day_sec=4 * 3600.0,
        )
        imported = mgr.import_baselines(cloud)
        self.assertEqual(imported, 1)
        record = mgr.get("color_blue")
        self.assertFalse(record["trusted"])
        self.assertEqual(record["clean_days"], 0)
        self.assertEqual(record["baseline_status"], "collecting")
        self.assertEqual(len(record["incomplete_days"]), 1)
        self.assertTrue(record["incomplete_days"][0]["duration_valid"] is False)

    def test_cloud_state_export_import_preserves_profiles_and_baselines(self):
        svc1 = MonitoringService(self.tmp, sample_interval_sec=1.0)
        white_crop = _bird_crop((240, 240, 240))
        res = svc1.resolve_frame_identities(
            [{"raw_id": 1, "signature": appearance.signature_from_crop(white_crop, [0, 0, 96, 96]), "hit_streak": 4}],
            timestamp=1000.0,
        )
        iid = res[1]["identity_id"]
        exported = svc1.export_cloud_state()

        tmp2 = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp2, True)
        svc2 = MonitoringService(tmp2, sample_interval_sec=1.0)
        restored = svc2.import_cloud_state(exported)
        self.assertEqual(restored["profiles"], 1)
        prof = svc2.identities.get(iid)
        self.assertEqual(prof["assigned_color_hex"], res[1]["assigned_color_hex"])
        self.assertEqual(prof["visual_characteristics"]["plumage_color"], "White")


if __name__ == "__main__":
    unittest.main()
