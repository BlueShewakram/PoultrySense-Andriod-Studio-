"""End-to-end seven-day simulation of the monitoring pipeline.

These are deterministic time-driven simulations, not camera tests. They prove
the state machine and persistence logic; they do not prove real-camera ReID
accuracy (that needs labelled footage).
"""

import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from monitoring.service import MonitoringService

BASE = 1_700_000_000.0
DAY_SECONDS = 4 * 3600
GAP_SECONDS = 3600
SAMPLE_SECONDS = 60
IDENTITY = "chicken_0001"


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
        "reason": behavior,
    }


def anomaly_sample(index):
    return {
        "behavior": "recumbent" if index % 2 else "stand",
        "motion": 0.1,
        "is_isolated": True,
        "anomaly_score": 72,
        "anomaly_tier": "Suspicious",
        "stationary_sec": 180.0,
        "unhealthy_prob": 0.72,
        "critical_immobility": False,
        "reason": "sustained abnormal posture",
    }


def day_base(day_number):
    return BASE + (day_number - 1) * (DAY_SECONDS + GAP_SECONDS)


def simulate_day(service, day_number, *, anomaly=False, skip_window=None):
    base = day_base(day_number)
    service.start_scan("batch_1", day_number, 4, timestamp=base)
    swept = False
    for index in range(int(DAY_SECONDS / SAMPLE_SECONDS)):
        timestamp = base + index * SAMPLE_SECONDS
        if skip_window and skip_window[0] <= timestamp <= skip_window[1]:
            continue
        if skip_window and not swept and timestamp > skip_window[1]:
            service.alerts.sweep_missing(timestamp=skip_window[1] + 30, grace_sec=15.0)
            swept = True
        sample = anomaly_sample(index) if anomaly else healthy_sample(index)
        service.observe_identity(
            IDENTITY,
            identity_confidence=1.0,
            identity_reliable=True,
            timestamp=timestamp,
            **sample,
        )
    return service.finish_scan(timestamp=base + DAY_SECONDS)


class SevenDayIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.service = MonitoringService(
            self.tmp,
            sample_interval_sec=SAMPLE_SECONDS,
            appearance_sample_sec=0.5,
        )

    def simulate_healthy_week(self):
        results = {}
        for day in range(1, 8):
            results[day] = simulate_day(self.service, day)
        return results

    def test_healthy_chicken_across_seven_days(self):
        results = self.simulate_healthy_week()
        baseline = self.service.get_baselines()[IDENTITY]
        self.assertEqual(baseline["clean_days"], 7)
        self.assertTrue(baseline["trusted"])
        self.assertEqual([entry["day_number"] for entry in baseline["days"]], [1, 2, 3, 4, 5, 6, 7])
        for day in range(1, 8):
            record = results[day]["day"]["identities"][IDENTITY]
            self.assertEqual(record["day_status"], "Healthy")

    def test_anomaly_day3_through_day4_then_recovery(self):
        results = {}
        for day in (1, 2):
            results[day] = simulate_day(self.service, day)
        results[3] = simulate_day(self.service, 3, anomaly=True)
        results[4] = simulate_day(self.service, 4, anomaly=True)
        for day in (5, 6, 7):
            results[day] = simulate_day(self.service, day)

        self.assertEqual(results[3]["day"]["identities"][IDENTITY]["day_status"], "Needs Attention")
        self.assertEqual(results[4]["day"]["identities"][IDENTITY]["day_status"], "Needs Attention")
        self.assertFalse(results[3]["baseline_updates"][IDENTITY]["update"]["accepted"])
        self.assertFalse(results[4]["baseline_updates"][IDENTITY]["update"]["accepted"])

        baseline = self.service.get_baselines()[IDENTITY]
        self.assertEqual([entry["day_number"] for entry in baseline["days"]], [1, 2, 5, 6, 7])
        self.assertEqual(results[7]["day"]["identities"][IDENTITY]["day_status"], "Healthy")

        history = self.service.alerts.history(IDENTITY)
        states = [event["to"] for event in history if event["from"] != event["to"]]
        self.assertIn("Needs Attention", states)
        self.assertIn("Monitor", states)
        self.assertIn("Healthy", states)

    def test_temporary_occlusion_holds_alert(self):
        simulate_day(self.service, 1)
        simulate_day(self.service, 2)
        base = day_base(3)
        skip = (base + 2 * 3600, base + 2 * 3600 + 300)
        result = simulate_day(self.service, 3, anomaly=True, skip_window=skip)
        record = result["day"]["identities"][IDENTITY]
        self.assertEqual(record["final_state"], "Needs Attention")
        alert = self.service.alerts.get(IDENTITY)
        self.assertEqual(alert["state"], "Needs Attention")
        self.assertTrue(any(event["reason"].startswith("missing:") for event in alert["history"]))

    def test_restart_preserves_baseline_daily_records_and_alert_state(self):
        simulate_day(self.service, 1)
        simulate_day(self.service, 2)
        simulate_day(self.service, 3, anomaly=True)
        self.service.flush()

        restarted = MonitoringService(
            self.tmp,
            sample_interval_sec=SAMPLE_SECONDS,
            appearance_sample_sec=0.5,
        )
        baseline = restarted.get_baselines()[IDENTITY]
        self.assertEqual(baseline["clean_days"], 2)
        self.assertIn("batch_1:day_3", restarted.get_daily_records())
        self.assertEqual(restarted.alerts.get(IDENTITY)["state"], "Needs Attention")

    def test_insufficient_baseline_still_flags_serious_anomaly(self):
        result = simulate_day(self.service, 1, anomaly=True)
        record = result["day"]["identities"][IDENTITY]
        self.assertEqual(record["day_status"], "Needs Attention")
        self.assertFalse(record["baseline_comparison"]["ready"])
        self.assertEqual(record["baseline_comparison"]["reason"], "insufficient_baseline")
        self.assertEqual(self.service.alerts.get(IDENTITY)["state"], "Needs Attention")
        self.assertNotIn(IDENTITY, self.service.get_baselines())


if __name__ == "__main__":
    unittest.main()
