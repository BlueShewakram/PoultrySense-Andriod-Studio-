"""P3: serious anomalies escalate immediately; missing baseline is explicit."""

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from monitoring.alerts import AlertStateMachine
from monitoring.baseline import BaselineManager
from monitoring.storage import JsonStore


class ImmediateEscalationTests(unittest.TestCase):
    def test_critical_anomaly_escalates_without_a_trusted_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            machine = AlertStateMachine(JsonStore(os.path.join(tmp, "alerts.json")))
            record = machine.update(
                "id-day3",
                tier="High Concern",
                timestamp=1000.0,
                identity_confident=True,
                data_sufficient=True,
                critical_immobility=True,
                reason="day 3 acute collapse",
            )
        self.assertEqual(record["state"], "Critical Alert")

    def test_missing_baseline_is_reported_as_insufficient_not_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = BaselineManager(JsonStore(os.path.join(tmp, "baselines.json")))
            comparison = manager.compare(
                "id-new",
                {
                    "coverage_valid": True,
                    "scan_duration_sec": 4 * 3600.0,
                    "active_pct": 40.0,
                    "behavior_pct": {},
                },
            )
        self.assertFalse(comparison["ready"])
        self.assertEqual(comparison["reason"], "insufficient_baseline")
        self.assertEqual(comparison["verdict"], "Insufficient Baseline")


if __name__ == "__main__":
    unittest.main()
