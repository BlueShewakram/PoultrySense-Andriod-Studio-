"""Changes.md regression tests: behavior baseline drives classification, not minutes."""

import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import poultrysense_ai as ps
from monitoring.baseline import BaselineManager
from monitoring.storage import JsonStore


BASELINE = {
    "walk": 40.0,
    "peck": 25.0,
    "stand": 20.0,
    "rest": 15.0,
    "recumbent": 0.0,
    "rest_lying_pct": 15.0,
    "avg_motion": 2.0,
    "isolation_pct": 5.0,
}


def stats(**overrides):
    base = {
        "observed_sec": 120.0,
        "walk_pct": 38.0,
        "feed_pct": 23.0,
        "rest_pct": 18.0,
        "rest_lying_pct": 18.0,
        "stand_pct": 20.0,
        "active_pct": 61.0,
        "avg_motion": 1.9,
        "isolation_pct": 4.0,
    }
    base.update(overrides)
    return base


class BaselineDrivenAnomalyTests(unittest.TestCase):
    def test_long_normal_resting_matches_baseline_and_is_not_anomalous(self):
        result = ps.AnomalyDetectionEngine.compute_anomaly(
            stats=stats(),
            baseline={},
            unhealthy_prob=0.05,
            is_isolated=False,
            stationary_sec=1800.0,  # 30 minutes without moving
            behavior_label="rest",
            individual_baseline=BASELINE,
            baseline_trusted=True,
        )
        self.assertEqual(result["anomaly_tier"], "Normal")
        self.assertEqual(result["classification"], "Healthy")
        self.assertLess(result["anomaly_score"], 30)
        self.assertIn("consistent", result["explanation"].lower())

    def test_baseline_deviations_without_visual_evidence_stay_below_needs_attention_live(self):
        result = ps.AnomalyDetectionEngine.compute_anomaly(
            stats=stats(
                walk_pct=5.0,
                feed_pct=5.0,
                rest_pct=70.0,
                rest_lying_pct=70.0,
                avg_motion=0.1,
                isolation_pct=40.0,
            ),
            baseline={},
            unhealthy_prob=0.10,
            is_isolated=True,
            stationary_sec=900.0,
            behavior_label="rest",
            individual_baseline=BASELINE,
            baseline_trusted=True,
        )
        # Live short-window frames must stay below Needs Attention/Critical (< 60);
        # completed monitoring-day comparison decides Needs Attention / Critical.
        self.assertLess(result["anomaly_score"], 60)
        self.assertNotIn(result["anomaly_tier"], ("Suspicious", "High Concern"))
        self.assertNotEqual(result["classification"], "Critical")
        self.assertGreaterEqual(len(result["deviations"]), 2)
        self.assertIn("baseline", result["explanation"].lower())

    def test_resting_recumbent_never_escalates_from_duration_or_visual_score(self):
        # A chicken that is simply lying down must never become Needs
        # Attention/Critical, even after an hour and even if a classifier scores
        # the relaxed posture highly.
        result = ps.AnomalyDetectionEngine.compute_anomaly(
            stats=stats(),
            baseline={},
            unhealthy_prob=0.95,
            is_isolated=False,
            stationary_sec=3600.0,
            behavior_label="recumbent",
            individual_baseline=None,
            baseline_trusted=False,
        )
        self.assertNotIn(result["anomaly_tier"], ("Suspicious", "High Concern"))
        self.assertNotEqual(result["status"], "Needs Attention")
        self.assertEqual(result["classification"], "Establishing")
        self.assertLess(result["anomaly_score"], 60)

    def test_non_rest_visual_evidence_is_held_at_watch_while_establishing(self):
        result = ps.AnomalyDetectionEngine.compute_anomaly(
            stats=stats(),
            baseline={},
            unhealthy_prob=0.95,
            is_isolated=False,
            stationary_sec=1800.0,
            behavior_label="stand",
            individual_baseline=None,
            baseline_trusted=False,
        )
        # Strong visual evidence may be watched, but a long stand is not enough
        # to recommend inspection before the individual baseline exists.
        self.assertEqual(result["anomaly_tier"], "Monitor")
        self.assertEqual(result["classification"], "Establishing")
        self.assertLess(result["anomaly_score"], 60)

    def test_trusted_baseline_resting_live_stays_at_watch(self):
        result = ps.AnomalyDetectionEngine.compute_anomaly(
            stats=stats(rest_pct=80.0, rest_lying_pct=80.0, avg_motion=0.0),
            baseline={},
            unhealthy_prob=0.95,
            is_isolated=False,
            stationary_sec=3600.0,
            behavior_label="rest",
            individual_baseline=BASELINE,
            baseline_trusted=True,
        )
        # Live samples never trigger Suspicious / High Concern in a short test window
        self.assertNotIn(result["anomaly_tier"], ("Suspicious", "High Concern"))
        self.assertLessEqual(result["anomaly_score"], 59)
        self.assertNotEqual(result["classification"], "Critical")

    def test_untrusted_baseline_withholds_long_term_classification(self):
        result = ps.AnomalyDetectionEngine.compute_anomaly(
            stats=stats(
                walk_pct=5.0,
                feed_pct=5.0,
                rest_lying_pct=70.0,
                avg_motion=0.1,
            ),
            baseline={},
            unhealthy_prob=0.10,
            is_isolated=False,
            stationary_sec=1800.0,
            behavior_label="rest",
            individual_baseline=BASELINE,
            baseline_trusted=False,
        )
        self.assertEqual(result["anomaly_basis"], "establishing")
        self.assertNotEqual(result["classification"], "Critical")
        self.assertIn("still being established", result["explanation"].lower())


class BaselineComparisonReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.mgr = BaselineManager(JsonStore(os.path.join(self.tmp, "baselines.json")))

    def _add_clean_days(self, count=5):
        for day in range(1, count + 1):
            self.mgr.add_day(
                "chicken_0001",
                {
                    "day_key": f"b:day_{day}",
                    "date_key": f"2026-12-{day:02d}",
                    "batch_id": "b",
                    "day_number": day,
                    "ended_at": 1000.0 + day * 86400,
                    "scan_duration_sec": 4 * 3600.0,
                    "identity_reliable": True,
                    "coverage_valid": True,
                    "day_status": "Healthy",
                    "sample_count": 100,
                    "active_pct": 65.0,
                    "avg_motion": 2.0,
                    "isolation_pct": 5.0,
                    "inactivity_pct": 25.0,
                    "behavior_pct": {"walk": 40.0, "peck": 25.0, "stand": 20.0, "rest": 15.0, "recumbent": 0.0},
                },
            )

    def test_comparison_reports_classification_reliability_and_explanation(self):
        self._add_clean_days()
        cmp = self.mgr.compare(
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
        self.assertTrue(cmp["ready"])
        # Several strong deviations collectively justify a Critical day-level
        # classification (Changes.md section 6), not a mere single-observation alert.
        self.assertIn(cmp["classification"], ("Warning", "Critical"))
        self.assertTrue(cmp["reliability"]["trusted"])
        self.assertIn("baseline", cmp["explanation"].lower())

    def test_single_learned_baseline_is_already_ready_and_compares_each_baseline(self):
        self._add_clean_days(2)
        cmp = self.mgr.compare(
            "chicken_0001",
            {
                "coverage_valid": True,
                "scan_duration_sec": 3600.0,
                "active_pct": 15.0,
                "avg_motion": 0.4,
                "isolation_pct": 30.0,
                "inactivity_pct": 70.0,
                "rest_lying_pct": 60.0,
                "behavior_pct": {"walk": 10.0, "peck": 5.0, "stand": 25.0, "rest": 60.0, "recumbent": 0.0},
            },
        )
        self.assertTrue(cmp["ready"])
        self.assertTrue(cmp["reliability"]["trusted"])
        self.assertEqual(cmp["verdict"], "Needs Attention")
        self.assertEqual(len(cmp["per_baseline_comparisons"]), 2)


class MultiDayScanAndFirebaseStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_short_scan_never_flags_anomaly_and_exports_active_behavior_for_firebase(self):
        from monitoring.service import MonitoringService

        self.assertFalse(ps.ALLOW_LIVE_SHORT_TERM_ALERTS)
        svc = MonitoringService(self.tmp, sample_interval_sec=1.0)
        svc.start_scan("batch_short", 1, 4, timestamp=1000.0)
        for sec in range(30):
            svc.observe(
                1,
                {
                    "behavior": "recumbent",
                    "motion": 0.0,
                    "isolated": True,
                    "anomaly_score": 0,
                    "anomaly_tier": "Normal",
                    "stationary_sec": float(sec),
                    "unhealthy_prob": 0.90,
                    "paint_color": "red",
                    "paint_confidence": 0.95,
                },
                timestamp=1000.0 + sec,
            )

        cloud_state = svc.export_cloud_state()
        self.assertIn("color_red", cloud_state["baselines"])
        red_base = cloud_state["baselines"]["color_red"]
        self.assertIn("active_day_behavior", red_base)
        self.assertIn("profile_meta", red_base)
        self.assertEqual(red_base["profile_meta"]["color_tag"], "red")

        finished = svc.finish_scan(timestamp=1030.0)
        upd = finished["baseline_updates"]["color_red"]
        self.assertEqual(upd["comparison"]["reason"], "monitoring_day_incomplete")
        self.assertFalse(upd["comparison"]["ready"])
        self.assertNotIn(upd["day_status"], ("Needs Attention", "Critical Alert"))

    def test_scan_stop_uses_multi_day_baseline_not_short_term_counters(self):
        from monitoring.service import MonitoringService
        from unittest.mock import patch

        svc = MonitoringService(self.tmp, sample_interval_sec=60.0)
        # Simulate 5 full 4h clean baseline days
        base0 = 1_700_000_000.0
        for day in range(1, 6):
            t0 = base0 + (day - 1) * 86400
            svc.start_scan("batch_md", day, 4, timestamp=t0)
            for idx in range(240):
                beh = "walk" if idx % 2 == 0 else "peck"
                svc.observe(
                    1,
                    {"behavior": beh, "motion": 2.2, "isolated": False, "anomaly_score": 0, "anomaly_tier": "Normal", "paint_color": "red", "paint_confidence": 0.95},
                    timestamp=t0 + idx * 60.0,
                )
            svc.finish_scan(timestamp=t0 + 4 * 3600.0)

        # Day 6 full 4h monitoring day with severe activity drop -> scan_stop flags Action Needed from baseline
        t6 = base0 + 5 * 86400
        svc.start_scan("batch_md", 6, 4, timestamp=t6)
        for idx in range(240):
            svc.observe(
                1,
                {"behavior": "recumbent", "motion": 0.05, "isolated": True, "anomaly_score": 0, "anomaly_tier": "Normal", "paint_color": "red", "paint_confidence": 0.95},
                timestamp=t6 + idx * 60.0,
            )

        with patch.object(ps, "monitoring_service", svc), \
             patch.object(ps, "sync_monitoring_state_to_firebase", return_value=True), \
             patch.object(ps, "send_scan_summary_sms", return_value=True):
            with ps._scan_lock:
                ps._scan_state["active"] = True
                ps._scan_state["started_at"] = t6
                ps._scan_state["batch_id"] = "batch_md"
                ps._scan_state["day_number"] = 6
                ps._scan_state["duration_hours"] = 4
                ps._scan_state["seen_ids"] = {1}
                ps._scan_state["warning_ids"] = set()
                ps._scan_state["alert_ids"] = set()
                ps._scan_state["critical_immobile_ids"] = set()
                ps._scan_state["chickens"] = {1: {"chicken_id": 1, "identity_id": "color_red", "anomaly_score": 0, "anomaly_tier": "Normal"}}
                ps._scan_state["behavior_counts"] = ps.Counter({"recumbent": 240})
                ps._scan_state["motion_sum"] = 12.0
                ps._scan_state["sample_count"] = 240
            # Override finish_scan timestamp inside scan_stop by calling service.finish_scan with t6 + 4h
            orig_finish = svc.finish_scan
            with patch.object(svc, "finish_scan", side_effect=lambda timestamp=None: orig_finish(timestamp=t6 + 4 * 3600.0)):
                summary = ps.scan_stop("Barn 1")

        self.assertIn(summary["day_verdict"], ("Action Needed", "Critical Alert"))
        self.assertGreaterEqual(summary["illCount"], 1)


if __name__ == "__main__":
    unittest.main()
