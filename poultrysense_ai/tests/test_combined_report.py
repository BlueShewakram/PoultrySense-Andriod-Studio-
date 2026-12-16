"""Tests for baseline-driven combined monitoring-day reports (Changes.md)."""

import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import poultrysense_ai as ps
from monitoring.service import MonitoringService

IDENTITY = "chicken_0001"
BASE = 1_700_000_000.0
SAMPLE_SECONDS = 60


def healthy_sample(index):
    slot = index % 10
    if slot <= 3:
        behavior = "walk"
    elif slot <= 6:
        behavior = "peck"
    elif slot <= 8:
        behavior = "stand"
    else:
        behavior = "rest"
    return {
        "behavior": behavior,
        "motion": 2.0 if behavior in ("walk", "peck") else 0.8,
        "is_isolated": False,
        "anomaly_score": 8,
        "anomaly_tier": "Normal",
        "stationary_sec": 0.0,
        "unhealthy_prob": 0.05,
        "critical_immobility": False,
    }


def low_activity_sample(index):
    return {
        "behavior": "recumbent" if index % 2 else "stand",
        "motion": 0.1,
        "is_isolated": True,
        "anomaly_score": 8,
        "anomaly_tier": "Normal",
        "stationary_sec": 30.0,
        "unhealthy_prob": 0.10,
        "critical_immobility": False,
    }


def resting_sample(index):
    """A naturally rest-heavy chicken. The old fixed-duration logic called this
    a provisional Monitor; that must not prevent its baseline from forming."""
    return {
        "behavior": "rest" if index % 3 else "stand",
        "motion": 0.2,
        "is_isolated": False,
        "anomaly_score": 40,
        "anomaly_tier": "Monitor",
        "stationary_sec": 45.0,
        "unhealthy_prob": 0.05,
        "critical_immobility": False,
    }


def simulate_day(service, day_number, *, anomaly=False, resting=False, samples=240):
    base = BASE + (day_number - 1) * 86400
    service.start_scan("batch_1", day_number, 4, timestamp=base)
    for index in range(samples):
        if resting:
            sample = resting_sample(index)
        elif anomaly:
            sample = low_activity_sample(index)
        else:
            sample = healthy_sample(index)
        service.observe_identity(
            IDENTITY,
            identity_confidence=1.0,
            identity_reliable=True,
            timestamp=base + index * SAMPLE_SECONDS,
            **sample,
        )
    return service.finish_scan(timestamp=base + samples * SAMPLE_SECONDS)


RESTING_STATS = {
    "observed_sec": 120.0,
    "walk_pct": 5.0,
    "feed_pct": 5.0,
    "rest_pct": 80.0,
    "rest_lying_pct": 85.0,
    "stand_pct": 10.0,
    "active_pct": 10.0,
    "avg_motion": 0.1,
    "isolation_pct": 2.0,
}


def simulate_resting_day_via_engine(service, day_number, *, samples=240):
    """A relaxed chicken scored high by the visual classifier.

    This reproduces the reported false alarm: the bird only rests for hours,
    but the health classifier reports 95% "unhealthy". Detection/tracking is
    untouched; the monitoring engine must not call this Critical.
    """
    base = BASE + (day_number - 1) * 86400
    service.start_scan("batch_1", day_number, 4, timestamp=base)
    for index in range(samples):
        live = service.get_live_baseline(IDENTITY)
        anomaly = ps.AnomalyDetectionEngine.compute_anomaly(
            stats=RESTING_STATS,
            baseline={},
            unhealthy_prob=0.95,
            is_isolated=False,
            stationary_sec=3600.0,
            behavior_label="recumbent",
            individual_baseline=live.get("aggregate") or None,
            baseline_trusted=bool(live.get("trusted", False)),
        )
        service.observe_identity(
            IDENTITY,
            behavior="recumbent",
            motion=0.1,
            is_isolated=False,
            anomaly_score=anomaly["anomaly_score"],
            anomaly_tier=anomaly["anomaly_tier"],
            stationary_sec=3600.0,
            unhealthy_prob=0.95,
            identity_confidence=1.0,
            identity_reliable=True,
            timestamp=base + index * SAMPLE_SECONDS,
        )
    return service.finish_scan(timestamp=base + samples * SAMPLE_SECONDS)


class CombinedReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.service = MonitoringService(
            self.tmp,
            sample_interval_sec=SAMPLE_SECONDS,
            appearance_sample_sec=0.5,
        )

    def test_combined_reports_cover_each_day_and_required_evidence(self):
        for day in range(1, 6):
            simulate_day(self.service, day)

        summaries = self.service.get_combined_summaries()[IDENTITY]
        self.assertEqual(len(summaries), 5)
        self.assertEqual(summaries[0]["monitoring_period"]["days"], 1)
        self.assertEqual(summaries[-1]["monitoring_period"]["days"], 5)

        # Even a single learned monitoring day establishes a usable baseline immediately
        # without requiring 5 consecutive days.
        self.assertEqual(summaries[0]["classification"], "Healthy")
        self.assertTrue(summaries[0]["reliability"]["trusted"])

        latest = summaries[-1]
        for key in (
            "identity_id",
            "profile",
            "current_observations",
            "changes",
            "deviations",
            "reliability",
            "classification",
            "explanation",
        ):
            self.assertIn(key, latest)
        self.assertTrue(latest["reliability"]["trusted"])
        self.assertEqual(latest["classification"], "Healthy")

        live = self.service.get_live_baseline(IDENTITY)
        self.assertTrue(live["trusted"])
        self.assertEqual(live["clean_days"], 5)
        self.assertIn("walk", live["aggregate"])

    def test_provisional_monitor_resting_days_still_build_a_baseline(self):
        for day in range(1, 6):
            result = simulate_day(self.service, day, resting=True)
            record = result["day"]["identities"][IDENTITY]
            # A rest-heavy bird's live Monitor label is provisional and must
            # not reject the day while the baseline is still being collected.
            self.assertEqual(record["day_status"], "Healthy")

        self.assertTrue(self.service.get_live_baseline(IDENTITY)["trusted"])
        self.assertEqual(self.service.get_combined_summary(IDENTITY)["classification"], "Healthy")

    def test_resting_chicken_is_never_flagged_critical_or_needs_inspection(self):
        # Reported bug: a healthy chicken that only rests for hours is flagged
        # Critical / needs inspection. It must instead establish a baseline and
        # remain Healthy across monitoring days.
        for day in range(1, 6):
            result = simulate_resting_day_via_engine(self.service, day)
            record = result["day"]["identities"][IDENTITY]
            self.assertEqual(record["day_status"], "Healthy")
            self.assertFalse(record["baseline_anomaly"])
            self.assertNotIn(
                record.get("final_state"),
                ("Needs Attention", "Critical Alert"),
            )

        live = self.service.get_live_baseline(IDENTITY)
        self.assertTrue(live["trusted"])
        self.assertEqual(self.service.get_combined_summary(IDENTITY)["classification"], "Healthy")
        active_states = [item.get("state") for item in self.service.get_alerts()]
        self.assertNotIn("Needs Attention", active_states)
        self.assertNotIn("Critical Alert", active_states)

    def test_combined_report_flags_day_level_deviation_and_keeps_baseline_clean(self):
        for day in range(1, 6):
            simulate_day(self.service, day)
        self.assertTrue(self.service.get_live_baseline(IDENTITY)["trusted"])

        simulate_day(self.service, 6, anomaly=True)

        summary = self.service.get_combined_summary(IDENTITY)
        self.assertEqual(summary["monitoring_period"]["days"], 6)
        self.assertEqual(summary["classification"], "Warning")
        self.assertGreaterEqual(len(summary["deviations"]), 1)
        self.assertTrue(summary["explanation"])
        self.assertTrue(summary["reliability"]["trusted"])

        # The anomalous day must not be absorbed into the normal profile.
        self.assertEqual(self.service.get_live_baseline(IDENTITY)["clean_days"], 5)

        # And the individual day record carries the same evidence.
        day_record = self.service.get_daily_records()["batch_1:day_6"]["identities"][IDENTITY]
        self.assertEqual(day_record["day_status"], "Needs Attention")
        self.assertEqual(day_record["combined_summary"]["classification"], "Warning")
        self.assertIn("deviations", day_record["combined_summary"])


if __name__ == "__main__":
    unittest.main()
