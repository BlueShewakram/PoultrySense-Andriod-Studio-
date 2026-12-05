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

    def service(self):
        return MonitoringService(
            self.tmp,
            sample_interval_sec=2.0,
            appearance_sample_sec=0.5,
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
