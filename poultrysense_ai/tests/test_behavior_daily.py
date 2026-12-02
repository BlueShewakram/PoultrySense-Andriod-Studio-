"""Tests for configurable sampling and daily coverage aggregation."""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from monitoring.behavior_daily import DailyBehaviorAggregator


class DailyBehaviorTests(unittest.TestCase):
    def setUp(self):
        self.aggregator = DailyBehaviorAggregator(sample_interval_sec=2.0, min_coverage=0.15)
        self.aggregator.start_day("batch_1", 1, started_at=1000.0, duration_hours=4.0)

    def sample(self, timestamp, behavior="walk", tier="Normal", motion=2.0, isolated=False):
        return self.aggregator.sample(
            "chicken_0001",
            behavior=behavior,
            motion=motion,
            is_isolated=isolated,
            anomaly_tier=tier,
            timestamp=timestamp,
        )

    def test_sampling_interval_is_respected(self):
        self.assertTrue(self.sample(1000.0))
        self.assertFalse(self.sample(1000.5))
        self.assertFalse(self.sample(1001.5))
        self.assertTrue(self.sample(1002.0))

    def test_behavior_percentages_and_coverage(self):
        self.sample(1000.0, "walk")
        self.sample(1002.0, "peck")
        self.sample(1004.0, "stand")
        self.sample(1006.0, "stand")
        day = self.aggregator.finish_day(ended_at=1010.0)
        record = day["identities"]["chicken_0001"]
        self.assertEqual(record["sample_count"], 4)
        self.assertEqual(record["behavior_pct"]["walk"], 25.0)
        self.assertEqual(record["behavior_pct"]["peck"], 25.0)
        self.assertEqual(record["behavior_pct"]["stand"], 50.0)
        self.assertGreater(record["coverage"], 0.0)
        self.assertLessEqual(record["coverage"], 1.0)
        self.assertTrue(record["coverage_valid"])

    def test_anomaly_duration_only_counts_abnormal_tiers(self):
        self.sample(1000.0, tier="Normal")
        self.sample(1002.0, tier="Suspicious")
        self.sample(1004.0, tier="Suspicious")
        self.sample(1006.0, tier="Monitor")
        day = self.aggregator.finish_day(ended_at=1010.0)
        record = day["identities"]["chicken_0001"]
        self.assertAlmostEqual(record["anomaly_duration_sec"], 4.0, places=1)
        self.assertEqual(record["anomaly_counts"]["Suspicious"], 2)
        self.assertEqual(record["anomaly_counts"]["Monitor"], 1)

    def test_low_coverage_is_flagged(self):
        self.sample(1000.0)
        day = self.aggregator.finish_day(ended_at=1100.0)
        record = day["identities"]["chicken_0001"]
        self.assertFalse(record["coverage_valid"])

    def test_unresolved_samples_are_counted(self):
        self.aggregator.note_unresolved(1001.0)
        self.aggregator.note_unresolved(1002.0)
        day = self.aggregator.finish_day(ended_at=1005.0)
        self.assertEqual(day["unresolved_samples"], 2)

    def test_snapshot_and_restore_preserve_counts(self):
        self.sample(1000.0, "walk")
        self.sample(1002.0, "peck")
        snapshot = self.aggregator.snapshot()
        restored = DailyBehaviorAggregator(sample_interval_sec=2.0)
        self.assertTrue(restored.restore(snapshot))
        day = restored.finish_day(ended_at=1005.0)
        self.assertEqual(day["identities"]["chicken_0001"]["sample_count"], 2)


if __name__ == "__main__":
    unittest.main()
