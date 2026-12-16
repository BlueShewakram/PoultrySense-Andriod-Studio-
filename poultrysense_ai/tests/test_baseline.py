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
    duration_sec=4 * 3600.0,
):
    active = walk + peck
    return {
        "day_key": day_key,
        "batch_id": "batch_1",
        "day_number": int(day_key.rsplit("_", 1)[-1]),
        "ended_at": 1000.0 + int(day_key.rsplit("_", 1)[-1]),
        "scan_duration_sec": duration_sec,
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
        reloaded = BaselineManager(
            JsonStore(os.path.join(self.tmp, "baselines.json")),
            min_days=2,
        )
        self.assertTrue(reloaded.get("chicken_0001")["trusted"])

    def test_legacy_two_day_requirement_is_raised_to_five_days(self):
        # A file written while the app only required two days must not keep a
        # two-day baseline trusted after the requirement became five days.
        store = JsonStore(os.path.join(self.tmp, "baselines.json"))
        store.save(
            {
                "schema": 1,
                "baselines": {
                    "chicken_0001": {
                        "days": [
                            {
                                "day_key": "b:day_1",
                                "date_key": "2026-12-01",
                                "day_number": 1,
                                "sample_count": 100,
                                "scan_duration_sec": 14400.0,
                                "behavior_pct": {"walk": 40.0, "peck": 25.0},
                            },
                            {
                                "day_key": "b:day_2",
                                "date_key": "2026-12-02",
                                "day_number": 2,
                                "sample_count": 100,
                                "scan_duration_sec": 14400.0,
                                "behavior_pct": {"walk": 40.0, "peck": 25.0},
                            },
                        ],
                        "aggregate": {"walk": 40.0, "days_used": 2},
                        "clean_days": 2,
                        "consecutive_days": 2,
                        "required_days": 2,
                        "trusted": True,
                        "baseline_status": "established",
                    }
                },
            }
        )
        repaired = BaselineManager(store, min_days=5)
        record = repaired.get("chicken_0001")
        self.assertFalse(record["trusted"])
        self.assertEqual(record["required_days"], 5)
        self.assertEqual(record["baseline_status"], "collecting")

    def test_corrupted_baseline_is_repaired_on_load(self):
        # Simulates a legacy/corrupted file: only two days collected, but the
        # record claims to be trusted and carries a stale "Needs Attention"
        # comparison. Loading must rebuild trust from the actual days.
        store = JsonStore(os.path.join(self.tmp, "baselines.json"))
        store.save(
            {
                "schema": 1,
                "baselines": {
                    "color_blue": {
                        "days": [
                            {
                                "day_key": "b:day_1",
                                "date_key": "2026-12-01",
                                "day_number": 1,
                                "sample_count": 100,
                                "scan_duration_sec": 14400.0,
                                "behavior_pct": {"walk": 40.0, "peck": 25.0, "stand": 20.0, "rest": 15.0},
                            },
                            {
                                "day_key": "b:day_2",
                                "date_key": "2026-12-02",
                                "day_number": 2,
                                "sample_count": 100,
                                "scan_duration_sec": 14400.0,
                                "behavior_pct": {"walk": 40.0, "peck": 25.0, "stand": 20.0, "rest": 15.0},
                            },
                        ],
                        "aggregate": {"walk": 40.0, "days_used": 2},
                        "clean_days": 2,
                        "consecutive_days": 2,
                        "trusted": True,
                        "baseline_status": "established",
                        "last_day_comparison": {
                            "ready": True,
                            "verdict": "Needs Attention",
                            "classification": "Critical",
                        },
                    }
                },
            }
        )

        repaired = BaselineManager(store, min_days=5)
        record = repaired.get("color_blue")
        self.assertFalse(record["trusted"])
        self.assertEqual(record["clean_days"], 2)
        self.assertEqual(record["consecutive_days"], 2)
        self.assertEqual(record["baseline_status"], "collecting")
        self.assertEqual(record["last_day_comparison"], {})
        self.assertEqual(record["required_days"], 5)
        # The repair must be written back, not only held in memory.
        on_disk = JsonStore(os.path.join(self.tmp, "baselines.json")).load()
        self.assertFalse(on_disk["baselines"]["color_blue"]["trusted"])
        self.assertEqual(on_disk["baselines"]["color_blue"]["last_day_comparison"], {})

    def test_short_session_is_history_not_a_monitoring_day(self):
        # Very brief scans under the 60s baseline minimum are kept as incomplete history.
        short = make_record("b:day_1", duration_sec=30.0)
        result = self.manager.add_day("chicken_0001", short)
        self.assertFalse(result["accepted"])
        self.assertEqual(result["reason"], "monitoring_day_incomplete")
        self.assertFalse(result["duration_valid"])
        record = self.manager.get("chicken_0001")
        self.assertEqual(record["clean_days"], 0)
        self.assertEqual(len(record["incomplete_days"]), 1)
        self.assertFalse(record["trusted"])
        comparison = self.manager.compare("chicken_0001", short)
        self.assertFalse(comparison["ready"])
        self.assertEqual(comparison["reason"], "monitoring_day_incomplete")
        self.assertEqual(comparison["classification"], "Establishing")

    def test_legacy_days_without_duration_are_not_counted(self):
        store = JsonStore(os.path.join(self.tmp, "baselines.json"))
        store.save(
            {
                "schema": 1,
                "baselines": {
                    "color_red": {
                        "days": [
                            {
                                "day_key": "b:day_1",
                                "date_key": "2026-12-01",
                                "day_number": 1,
                                "sample_count": 30,
                                "behavior_pct": {"walk": 10.0, "peck": 0.0},
                            },
                            {
                                "day_key": "b:day_2",
                                "date_key": "2026-12-02",
                                "day_number": 2,
                                "sample_count": 30,
                                "behavior_pct": {"walk": 10.0, "peck": 0.0},
                            },
                        ],
                        "aggregate": {"walk": 10.0, "days_used": 2},
                        "clean_days": 2,
                        "consecutive_days": 2,
                        "required_days": 2,
                        "trusted": True,
                        "baseline_status": "established",
                    }
                },
            }
        )
        repaired = BaselineManager(store, min_days=2)
        record = repaired.get("color_red")
        # Legacy sessions without any duration evidence are retained, but they
        # cannot be trusted as monitoring days.
        self.assertEqual(record["clean_days"], 0)
        self.assertFalse(record["trusted"])
        self.assertEqual(len(record["incomplete_days"]), 2)
        self.assertEqual(record["aggregate"], {})


    def test_estimated_duration_never_becomes_a_valid_baseline_day(self):
        # A legacy record can only *estimate* its duration from observed time.
        # That estimate must stay untrusted even after it is persisted/reloaded.
        record = make_record("b:day_1")
        del record["scan_duration_sec"]
        record["observed_sec"] = 4.5 * 3600.0
        record["coverage"] = 1.0
        result = self.manager.add_day("chicken_0001", record)
        self.assertFalse(result["accepted"])
        self.assertEqual(result["reason"], "monitoring_day_incomplete")

        reloaded = BaselineManager(JsonStore(os.path.join(self.tmp, "baselines.json")))
        stored = reloaded.get("chicken_0001")
        self.assertEqual(stored["clean_days"], 0)
        self.assertFalse(stored["trusted"])
        self.assertTrue(stored["incomplete_days"][0]["duration_estimated"])

    def test_backfill_uses_daily_records_to_restore_real_durations(self):
        store = JsonStore(os.path.join(self.tmp, "baselines.json"))
        store.save(
            {
                "schema": 1,
                "baselines": {
                    "short_bird": {
                        "days": [],
                        "incomplete_days": [
                            {
                                "day_key": "b:short_1",
                                "date_key": "2026-12-01",
                                "day_number": 1,
                                "sample_count": 100,
                                "behavior_pct": {"walk": 40.0},
                            }
                        ],
                        "clean_days": 0,
                        "trusted": False,
                    },
                    "long_bird": {
                        "days": [],
                        "incomplete_days": [
                            {
                                "day_key": "b:long_1",
                                "date_key": "2026-12-01",
                                "day_number": 1,
                                "sample_count": 100,
                                "behavior_pct": {"walk": 40.0},
                            }
                        ],
                        "clean_days": 0,
                        "trusted": False,
                    },
                },
            }
        )
        mgr = BaselineManager(store, min_days=1)
        mgr.backfill_durations(
            {
                "b:short_1": {"scan_duration_sec": 30.0},
                "b:long_1": {"scan_duration_sec": 5 * 3600.0},
            }
        )
        # Legacy days inherit the daily-record duration; only >= min_day_sec is restored.
        long_rec = mgr.get("long_bird")
        self.assertEqual(long_rec["clean_days"], 1)
        self.assertTrue(long_rec["trusted"])
        self.assertEqual(long_rec["days"][0]["scan_duration_sec"], 18000.0)
        short_rec = mgr.get("short_bird")
        self.assertEqual(short_rec["clean_days"], 0)
        self.assertFalse(short_rec["trusted"])
        self.assertEqual(short_rec["incomplete_days"][0]["scan_duration_sec"], 30.0)


if __name__ == "__main__":
    unittest.main()
