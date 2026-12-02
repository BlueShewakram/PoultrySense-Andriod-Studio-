"""Tests for seven-day per-identity baselines."""

import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from monitoring.baseline import BaselineManager
from monitoring.storage import JsonStore


def make_record(
    day_key,
    *,
    walk=40.0,
    peck=25.0,
    stand=20.0,
    rest=10.0,
    recumbent=5.0,
    coverage=0.5,
    state="Healthy",
    reliable=True,
    samples=100,
    anomaly_duration=0.0,
):
    active = walk + peck
    return {
        "day_key": day_key,
        "batch_id": "batch_1",
        "day_number": int(day_key.rsplit("_", 1)[-1]),
        "ended_at": 1000.0 + int(day_key.rsplit("_", 1)[-1]),
        "identity_reliable": reliable,
        "coverage": coverage,
        "coverage_valid": coverage >= 0.15,
        "final_state": state,
        "day_status": state,
        "anomaly_duration_sec": anomaly_duration,
        "sample_count": samples,
        "active_pct": active,
        "avg_motion": 2.0,
        "isolation_pct": 2.0,
        "behavior_pct": {
            "walk": walk,
            "peck": peck,
            "stand": stand,
            "rest": rest,
            "recumbent": recumbent,
        },
    }


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.manager = BaselineManager(
            JsonStore(os.path.join(self.tmp, "baselines.json")),
            window_days=7,
            min_days=2,
        )

    def test_baseline_not_trusted_before_minimum_days(self):
        self.manager.add_day("chicken_0001", make_record("b:day_1"))
        comparison = self.manager.compare("chicken_0001", make_record("b:day_2"))
        self.assertFalse(comparison["ready"])
        self.assertEqual(comparison["reason"], "insufficient_baseline")

    def test_baseline_becomes_trusted_after_two_clean_days(self):
        self.assertTrue(self.manager.add_day("chicken_0001", make_record("b:day_1"))["accepted"])
        second = self.manager.add_day("chicken_0001", make_record("b:day_2"))
        self.assertTrue(second["accepted"])
        self.assertTrue(second["trusted"])
        comparison = self.manager.compare("chicken_0001", make_record("b:day_3", walk=38.0, peck=24.0))
        self.assertTrue(comparison["ready"])
        self.assertEqual(comparison["verdict"], "Healthy")

    def test_abnormal_day_is_not_absorbed(self):
        self.manager.add_day("chicken_0001", make_record("b:day_1"))
        self.manager.add_day("chicken_0001", make_record("b:day_2"))
        rejected = self.manager.add_day(
            "chicken_0001",
            make_record("b:day_3", state="Needs Attention", walk=5.0, peck=5.0),
        )
        self.assertFalse(rejected["accepted"])
        self.assertIn("abnormal_day", rejected["reason"])
        self.assertEqual(self.manager.get("chicken_0001")["clean_days"], 2)

    def test_low_coverage_day_is_not_absorbed(self):
        rejected = self.manager.add_day(
            "chicken_0001",
            make_record("b:day_1", coverage=0.05),
        )
        self.assertFalse(rejected["accepted"])
        self.assertEqual(rejected["reason"], "low_coverage")

    def test_activity_drop_maps_to_needs_attention(self):
        self.manager.add_day("chicken_0001", make_record("b:day_1"))
        self.manager.add_day("chicken_0001", make_record("b:day_2"))
        comparison = self.manager.compare(
            "chicken_0001",
            make_record("b:day_3", walk=10.0, peck=5.0),
        )
        self.assertEqual(comparison["verdict"], "Needs Attention")
        self.assertGreaterEqual(comparison["activity_drop"], 20.0)

    def test_mild_activity_drop_maps_to_monitor(self):
        self.manager.add_day("chicken_0001", make_record("b:day_1"))
        self.manager.add_day("chicken_0001", make_record("b:day_2"))
        comparison = self.manager.compare(
            "chicken_0001",
            make_record("b:day_3", walk=30.0, peck=22.0),
        )
        self.assertEqual(comparison["verdict"], "Monitor")

    def test_recumbent_rise_maps_to_needs_attention(self):
        self.manager.add_day("chicken_0001", make_record("b:day_1"))
        self.manager.add_day("chicken_0001", make_record("b:day_2"))
        comparison = self.manager.compare(
            "chicken_0001",
            make_record("b:day_3", recumbent=25.0),
        )
        self.assertEqual(comparison["verdict"], "Needs Attention")

    def test_uncertain_identity_day_is_not_absorbed(self):
        rejected = self.manager.add_day(
            "chicken_0001",
            make_record("b:day_1", reliable=False),
        )
        self.assertFalse(rejected["accepted"])
        self.assertEqual(rejected["reason"], "identity_uncertain")

    def test_baseline_persists(self):
        self.manager.add_day("chicken_0001", make_record("b:day_1"))
        self.manager.add_day("chicken_0001", make_record("b:day_2"))
        reloaded = BaselineManager(JsonStore(os.path.join(self.tmp, "baselines.json")))
        self.assertTrue(reloaded.get("chicken_0001")["trusted"])


if __name__ == "__main__":
    unittest.main()
