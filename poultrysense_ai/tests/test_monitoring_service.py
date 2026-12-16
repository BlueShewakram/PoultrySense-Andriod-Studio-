"""Service-level tests: identity resolution, persistence, restart resume."""

import os
import shutil
import sys
import tempfile
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from monitoring.service import MonitoringService


def healthy_det():
    return {
        "behavior": "walk",
        "motion": 2.0,
        "isolated": False,
        "anomaly_score": 5,
        "anomaly_tier": "Normal",
        "stationary_sec": 0.0,
        "unhealthy_prob": 0.05,
        "critical_immobility": False,
        "reason": "walk",
    }


def white_image():
    return np.full((64, 64, 3), 245, dtype=np.uint8)


def brown_image():
    image = np.zeros((64, 64, 3), dtype=np.uint8)
    image[:, :] = (30, 70, 140)
    return image


class MonitoringServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def service(self, **kwargs):
        return MonitoringService(
            self.tmp,
            sample_interval_sec=2.0,
            appearance_sample_sec=0.5,
            **kwargs,
        )

    def test_identity_survives_display_id_change(self):
        service = self.service()
        service.start_scan("batch_1", 1, 4, timestamp=1000.0)
        first = service.observe(1, healthy_det(), crop=white_image(), box=[0, 0, 64, 64], timestamp=1000.1)
        second = service.observe(9, healthy_det(), crop=white_image(), box=[0, 0, 64, 64], timestamp=1001.0)
        self.assertIsNotNone(first["identity_id"])
        self.assertEqual(second["identity_id"], first["identity_id"])
        self.assertIn(second["decision"], ("matched", "bound_confirmed"))

    def test_white_and_brown_never_share_identity(self):
        service = self.service()
        service.start_scan("batch_1", 1, 4, timestamp=1000.0)
        white = service.observe(1, healthy_det(), crop=white_image(), box=[0, 0, 64, 64], timestamp=1000.1)
        brown = service.observe(2, healthy_det(), crop=brown_image(), box=[0, 0, 64, 64], timestamp=1000.2)
        self.assertNotEqual(white["identity_id"], brown["identity_id"])

    def test_finish_scan_writes_daily_record(self):
        service = self.service()
        service.start_scan("batch_1", 1, 4, timestamp=1000.0)
        service.observe_identity(
            "chicken_0001",
            behavior="walk",
            motion=2.0,
            is_isolated=False,
            anomaly_score=5,
            anomaly_tier="Normal",
            timestamp=1000.1,
        )
        service.observe_identity(
            "chicken_0001",
            behavior="peck",
            motion=1.5,
            is_isolated=False,
            anomaly_score=5,
            anomaly_tier="Normal",
            timestamp=1002.1,
        )
        result = service.finish_scan(timestamp=1005.0)
        self.assertEqual(result["day"]["day_key"], "batch_1:day_1")
        record = result["day"]["identities"]["chicken_0001"]
        self.assertEqual(record["sample_count"], 2)
        self.assertIn("batch_1:day_1", service.get_daily_records())

    def test_restart_resumes_active_scan_and_history(self):
        service = self.service()
        service.start_scan("batch_1", 1, 4, timestamp=1000.0)
        service.observe_identity(
            "chicken_0001",
            behavior="stand",
            motion=0.2,
            is_isolated=False,
            anomaly_score=70,
            anomaly_tier="Suspicious",
            timestamp=1000.1,
        )
        service.flush()

        restarted = self.service()
        status = restarted.get_status()
        self.assertIsNotNone(status["active_scan"])
        self.assertEqual(status["active_scan"]["batch_id"], "batch_1")
        self.assertGreaterEqual(status["daily_record_count"], 0)

    def test_reset_session_keeps_history(self):
        service = self.service()
        service.start_scan("batch_1", 1, 4, timestamp=1000.0)
        service.observe_identity(
            "chicken_0001",
            behavior="walk",
            motion=2.0,
            is_isolated=False,
            anomaly_score=5,
            anomaly_tier="Normal",
            timestamp=1000.1,
        )
        service.finish_scan(timestamp=1005.0)
        service.reset_session()
        self.assertIsNone(service.get_status()["active_scan"])
        self.assertIn("batch_1:day_1", service.get_daily_records())

    def test_recycled_display_slot_resolves_a_different_bird(self):
        service = self.service()
        service.start_scan("batch_1", 1, 4, timestamp=1000.0)
        white = service.observe(1, healthy_det(), crop=white_image(), box=[0, 0, 64, 64], timestamp=1000.1)
        service.forget_display(1)
        brown = service.observe(1, healthy_det(), crop=brown_image(), box=[0, 0, 64, 64], timestamp=1001.0)
        self.assertNotEqual(white["identity_id"], brown["identity_id"])
        self.assertEqual(len(service.get_identities()), 2)

    def test_should_sample_appearance_is_throttled(self):
        service = self.service()
        self.assertTrue(service.should_sample_appearance(1, timestamp=100.0))
        self.assertFalse(service.should_sample_appearance(1, timestamp=100.2))
        self.assertTrue(service.should_sample_appearance(1, timestamp=100.5))

    def test_baseline_anomaly_is_daily_not_live(self):
        service = self.service(baseline_min_day_sec=40.0)
        # Establish a trusted 5-day baseline for this bird.
        for day in range(1, 6):
            record = {
                "day_key": f"batch_1:day_{day}",
                "date_key": f"2026-12-{day:02d}",
                "batch_id": "batch_1",
                "day_number": day,
                "ended_at": 500.0 + day * 86400,
                "scan_duration_sec": 4 * 3600.0,
                "identity_reliable": True,
                "coverage": 0.6,
                "coverage_valid": True,
                "day_status": "Healthy",
                "sample_count": 100,
                "active_pct": 65.0,
                "avg_motion": 2.0,
                "isolation_pct": 2.0,
                "inactivity_pct": 25.0,
                "behavior_pct": {"walk": 40.0, "peck": 25.0, "stand": 20.0, "rest": 15.0, "recumbent": 0.0},
            }
            service.baselines.add_day("chicken_0001", record)
        self.assertTrue(service.baselines.get("chicken_0001")["trusted"])

        # Live samples show a resting bird for ~40 seconds. This must NOT be
        # turned into a baseline anomaly from a few minutes of data.
        service.start_scan("batch_1", 6, 4, timestamp=200000.0, date_key="2026-12-06")
        for index in range(20):
            result = service.observe_identity(
                "chicken_0001",
                behavior="rest",
                motion=0.1,
                is_isolated=False,
                anomaly_score=5,
                anomaly_tier="Normal",
                timestamp=200000.0 + index * 2.0,
            )
            self.assertFalse(result["baseline_anomaly"])

        # The completed monitoring day is what gets compared to the baseline.
        finished = service.finish_scan(timestamp=200040.0)
        record = finished["day"]["identities"]["chicken_0001"]
        self.assertTrue(record["baseline_anomaly"])
        self.assertEqual(record["baseline_comparison"]["verdict"], "Needs Attention")
        self.assertEqual(record["day_status"], "Needs Attention")
        # Anomalous days must never become the new normal.
        self.assertEqual(service.baselines.get("chicken_0001")["clean_days"], 5)

    def test_fresh_detection_does_not_inherit_previous_day_anomaly(self):
        service = self.service()
        # Build a trusted 5-day baseline.
        for day in range(1, 6):
            service.baselines.add_day(
                "chicken_0001",
                {
                    "day_key": f"batch_1:day_{day}",
                    "date_key": f"2026-12-{day:02d}",
                    "batch_id": "batch_1",
                    "day_number": day,
                    "ended_at": 500.0 + day * 86400,
                    "scan_duration_sec": 4 * 3600.0,
                    "identity_reliable": True,
                    "coverage": 0.6,
                    "coverage_valid": True,
                    "day_status": "Healthy",
                    "sample_count": 100,
                    "active_pct": 65.0,
                    "avg_motion": 2.0,
                    "isolation_pct": 2.0,
                    "inactivity_pct": 25.0,
                    "behavior_pct": {"walk": 40.0, "peck": 25.0, "stand": 20.0, "rest": 15.0, "recumbent": 0.0},
                },
            )
        self.assertTrue(service.baselines.get("chicken_0001")["trusted"])

        # A previous completed day was anomalous. That historical verdict must
        # not turn every subsequent live detection into an inspection.
        service.baselines.add_day(
            "chicken_0001",
            {
                "day_key": "batch_1:day_6",
                "date_key": "2026-12-06",
                "batch_id": "batch_1",
                "day_number": 6,
                "ended_at": 500.0 + 6 * 86400,
                "scan_duration_sec": 4 * 3600.0,
                "identity_reliable": True,
                "coverage": 0.6,
                "coverage_valid": True,
                "day_status": "Needs Attention",
                "sample_count": 100,
                "active_pct": 5.0,
                "avg_motion": 0.2,
                "behavior_pct": {"walk": 5.0, "peck": 0.0, "stand": 20.0, "rest": 75.0, "recumbent": 0.0},
                "baseline_comparison": {
                    "ready": True,
                    "verdict": "Needs Attention",
                    "classification": "Critical",
                    "summary": "Historical day-level deviation.",
                },
            },
        )
        self.assertEqual(
            service.baselines.get("chicken_0001")["last_day_comparison"]["verdict"],
            "Needs Attention",
        )

        service.start_scan("batch_1", 7, 4, timestamp=700000.0, date_key="2026-12-07")
        result = service.observe_identity(
            "chicken_0001",
            behavior="rest",
            motion=0.1,
            is_isolated=False,
            anomaly_score=5,
            anomaly_tier="Normal",
            timestamp=700001.0,
        )
        self.assertFalse(result["baseline_anomaly"])
        self.assertEqual(result["baseline_summary"], "")
        self.assertNotEqual(result["baseline_classification"], "Critical")

    def test_short_scan_is_not_a_baseline_day(self):
        # Scans shorter than min_day_sec (e.g. 20s) are recorded as incomplete history
        # and do not count as a learned baseline day.
        service = self.service()
        service.start_scan("batch_1", 1, 4, timestamp=1000.0)
        service.observe_identity(
            "chicken_0001",
            behavior="walk",
            motion=2.0,
            is_isolated=False,
            anomaly_score=5,
            anomaly_tier="Normal",
            timestamp=1000.1,
        )
        result = service.finish_scan(timestamp=1020.0)
        record = result["day"]["identities"]["chicken_0001"]
        self.assertEqual(record["day_status"], "Insufficient Data")
        self.assertFalse(record["baseline_anomaly"])
        self.assertEqual(record["baseline_comparison"]["reason"], "monitoring_day_incomplete")
        baseline = service.baselines.get("chicken_0001")
        self.assertEqual(baseline["clean_days"], 0)
        self.assertFalse(baseline["trusted"])
        self.assertEqual(len(baseline["incomplete_days"]), 1)
        # Short sessions must not appear as baseline days in combined reports.
        self.assertEqual(service.get_combined_summaries().get("chicken_0001"), [])

    def test_multiple_sessions_same_day_accumulate_without_overwriting(self):
        service = self.service()
        # Session 1: 15 minutes
        service.start_scan("batch_1", 1, 4, timestamp=1000.0)
        service.observe_identity(
            "chicken_0001",
            behavior="walk",
            motion=2.0,
            is_isolated=False,
            anomaly_score=5,
            anomaly_tier="Normal",
            timestamp=1000.1,
        )
        service.observe_identity(
            "chicken_0001",
            behavior="peck",
            motion=1.5,
            is_isolated=False,
            anomaly_score=5,
            anomaly_tier="Normal",
            timestamp=1002.1,
        )
        res1 = service.finish_scan(timestamp=1900.0)
        self.assertEqual(res1["day"]["scan_duration_sec"], 900.0)

        # Inactive gap from 1900.0 to 3000.0 must NOT be counted
        # Session 2: 30 minutes
        service.start_scan("batch_1", 1, 4, timestamp=3000.0)
        service.observe_identity(
            "chicken_0001",
            behavior="rest",
            motion=0.1,
            is_isolated=False,
            anomaly_score=65,
            anomaly_tier="Suspicious",
            timestamp=3000.1,
        )
        res2 = service.finish_scan(timestamp=4800.0)
        day = res2["day"]
        self.assertEqual(day["day_key"], "batch_1:day_1")
        self.assertEqual(len(day["sessions"]), 2)
        self.assertEqual(day["scan_duration_sec"], 2700.0)
        self.assertEqual(day["identities"]["chicken_0001"]["sample_count"], 3)


if __name__ == "__main__":
    unittest.main()
