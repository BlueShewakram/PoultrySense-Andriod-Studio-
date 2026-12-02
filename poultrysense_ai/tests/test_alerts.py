"""Tests for the persistent alert state machine (hysteresis, recovery, restarts)."""

import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from monitoring.alerts import AlertStateMachine
from monitoring.storage import JsonStore


class AlertStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "alerts.json")
        self.machine = AlertStateMachine(JsonStore(self.path), stale_sec=120.0)

    def update(self, tier, timestamp, **kwargs):
        return self.machine.update("chicken_0001", tier=tier, timestamp=timestamp, **kwargs)

    def test_healthy_stays_healthy(self):
        record = self.update("Normal", 0.0)
        self.assertEqual(record["state"], "Healthy")
        self.assertFalse(record["state"] in ("Monitor", "Needs Attention", "Critical Alert"))

    def test_monitor_requires_enter_delay(self):
        self.update("Monitor", 0.0)
        self.assertEqual(self.machine.get("chicken_0001")["state"], "Healthy")
        record = self.update("Monitor", 5.0)
        self.assertEqual(record["state"], "Healthy")
        record = self.update("Monitor", 10.0)
        self.assertEqual(record["state"], "Monitor")

    def test_needs_attention_requires_longer_delay(self):
        self.update("Monitor", 0.0)
        self.update("Monitor", 10.0)
        self.assertEqual(self.machine.get("chicken_0001")["state"], "Monitor")
        self.update("Suspicious", 10.0)
        self.assertEqual(self.machine.get("chicken_0001")["state"], "Monitor")
        record = self.update("Suspicious", 30.0)
        self.assertEqual(record["state"], "Needs Attention")

    def test_alert_stays_active_while_anomaly_persists(self):
        self.update("Monitor", 0.0)
        self.update("Monitor", 10.0)
        self.update("Suspicious", 10.0)
        self.update("Suspicious", 30.0)
        for timestamp in (60.0, 120.0, 300.0, 600.0, 1200.0):
            record = self.update("Suspicious", timestamp)
            self.assertEqual(record["state"], "Needs Attention")
        transitions = [
            event for event in self.machine.history("chicken_0001")
            if event["from"] != event["to"]
        ]
        self.assertEqual(len(transitions), 2)  # Healthy->Monitor, Monitor->Needs Attention

    def test_recovery_steps_down_with_hysteresis(self):
        self.update("Monitor", 0.0)
        self.update("Monitor", 10.0)
        self.update("Suspicious", 10.0)
        self.update("Suspicious", 30.0)
        self.assertEqual(self.machine.get("chicken_0001")["state"], "Needs Attention")

        self.update("Normal", 100.0)
        self.assertEqual(self.machine.get("chicken_0001")["state"], "Needs Attention")
        self.update("Normal", 219.0)
        self.assertEqual(self.machine.get("chicken_0001")["state"], "Needs Attention")
        record = self.update("Normal", 220.0)
        self.assertEqual(record["state"], "Monitor")
        self.update("Normal", 399.0)
        self.assertEqual(self.machine.get("chicken_0001")["state"], "Monitor")
        self.update("Normal", 578.0)
        self.assertEqual(self.machine.get("chicken_0001")["state"], "Monitor")
        record = self.update("Normal", 579.0)
        self.assertEqual(record["state"], "Healthy")

    def test_missing_data_blocks_recovery(self):
        self.update("Monitor", 0.0)
        self.update("Monitor", 10.0)
        self.update("Suspicious", 10.0)
        self.update("Suspicious", 30.0)
        self.update("Normal", 100.0)
        blocked = self.update("Normal", 260.0, data_sufficient=False)
        self.assertEqual(blocked["state"], "Needs Attention")
        self.assertFalse(blocked["data_sufficient"])

    def test_occlusion_sweep_holds_state(self):
        self.update("Monitor", 0.0)
        self.update("Monitor", 10.0)
        self.update("Suspicious", 10.0)
        self.update("Suspicious", 30.0)
        marked = self.machine.sweep_missing(timestamp=100.0, grace_sec=15.0)
        self.assertIn("chicken_0001", marked)
        record = self.machine.get("chicken_0001")
        self.assertEqual(record["state"], "Needs Attention")
        self.assertFalse(record["data_sufficient"])

    def test_restart_keeps_state_but_marks_stale(self):
        self.update("Monitor", 0.0)
        self.update("Monitor", 10.0)
        self.update("Suspicious", 10.0)
        self.update("Suspicious", 30.0)
        self.machine.save(force=True)

        reloaded = AlertStateMachine(JsonStore(self.path), stale_sec=120.0)
        changed = reloaded.restore(now=1000.0)
        self.assertIn("chicken_0001", changed)
        record = reloaded.get("chicken_0001")
        self.assertEqual(record["state"], "Needs Attention")
        self.assertFalse(record["data_sufficient"])
        self.assertEqual(record["history"][-1]["reason"], "stale_after_restart")

    def test_critical_immobility_enters_immediately(self):
        record = self.update("High Concern", 0.0, critical_immobility=True)
        self.assertEqual(record["state"], "Critical Alert")
        self.assertTrue(record["critical"])

    def test_uncertain_identity_blocks_recovery(self):
        self.update("Monitor", 0.0)
        self.update("Monitor", 10.0)
        self.update("Suspicious", 10.0)
        self.update("Suspicious", 30.0)
        self.update("Normal", 100.0)
        record = self.update("Normal", 300.0, identity_confident=False)
        self.assertEqual(record["state"], "Needs Attention")
        self.assertIsNone(record["recovery_since"])

    def test_transitions_since_returns_only_requested_window(self):
        self.update("Monitor", 0.0)
        self.update("Monitor", 10.0)
        self.update("Suspicious", 10.0)
        self.update("Suspicious", 30.0)
        transitions = self.machine.transitions_since(5.0)
        self.assertIn("chicken_0001", transitions)
        self.assertEqual(len(transitions["chicken_0001"]), 2)
        self.assertEqual(self.machine.transitions_since(100.0), {})


if __name__ == "__main__":
    unittest.main()
