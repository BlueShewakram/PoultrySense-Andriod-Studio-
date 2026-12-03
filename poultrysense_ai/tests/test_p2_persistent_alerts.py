"""P2: persistent monitoring alerts must reach Firebase keyed by identity."""

import os
import sys
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if os.path.dirname(ROOT) not in sys.path:
    sys.path.insert(0, os.path.dirname(ROOT))

import poultrysense_ai as ps


def alert_record(**overrides):
    record = {
        "identity_id": "id-abc",
        "state": "Needs Attention",
        "since": 1000.0,
        "updated_at": 1000.0,
        "last_seen": 1000.0,
        "last_tier": "Suspicious",
        "data_sufficient": True,
    }
    record.update(overrides)
    return record


class PersistentAlertPayloadTests(unittest.TestCase):
    def test_payload_is_keyed_by_identity_and_carries_state(self):
        payload = ps.build_persistent_alert_payload(alert_record(), identity_label="Hen A")

        self.assertEqual(payload["identity_id"], "id-abc")
        self.assertEqual(payload["identity_label"], "Hen A")
        self.assertEqual(payload["alert_state"], "Needs Attention")
        self.assertEqual(payload["source"], "persistent_monitoring")
        self.assertEqual(payload["severity"], "High")
        self.assertEqual(payload["anomaly_tier"], "Suspicious")
        self.assertTrue(payload["data_sufficient"])
        self.assertFalse(payload["review_required"])
        self.assertIn("timestamp_epoch", payload)

    def test_critical_state_maps_to_critical_severity(self):
        payload = ps.build_persistent_alert_payload(
            alert_record(state="Critical Alert"), identity_label="Hen B"
        )
        self.assertEqual(payload["severity"], "Critical")
        self.assertEqual(payload["anomaly_tier"], "High Concern")

    def test_missing_bird_is_data_insufficient_and_needs_review_after_a_day(self):
        now = time.time()
        payload = ps.build_persistent_alert_payload(
            alert_record(data_sufficient=False, last_seen=now - (25 * 3600)),
            identity_label="Hen C",
            now=now,
        )
        self.assertFalse(payload["data_sufficient"])
        self.assertTrue(payload["review_required"])
        self.assertEqual(payload["alert_state"], "Needs Attention")

    def test_brief_occlusion_does_not_require_review(self):
        now = time.time()
        payload = ps.build_persistent_alert_payload(
            alert_record(data_sufficient=False, last_seen=now - 60),
            identity_label="Hen D",
            now=now,
        )
        self.assertFalse(payload["review_required"])


class FakeResponse:
    status_code = 200

    def json(self):
        return {}


class FakeRequests:
    def __init__(self):
        self.puts = {}
        self.deletes = []

    def put(self, url, json=None, timeout=None):
        self.puts[url] = json
        return FakeResponse()

    def delete(self, url, timeout=None):
        self.deletes.append(url)
        return FakeResponse()


class FakeMonitoringService:
    def __init__(self, active):
        self._active = active

    def get_alerts(self):
        return [dict(item) for item in self._active]

    def get_identities(self):
        return []


class PersistentAlertSyncTests(unittest.TestCase):
    def setUp(self):
        self._saved_service = ps.monitoring_service
        self._saved_requests = ps.requests
        self.fake_requests = FakeRequests()
        ps.requests = self.fake_requests
        ps._persistent_alert_synced_ids.clear()

    def tearDown(self):
        ps.monitoring_service = self._saved_service
        ps.requests = self._saved_requests
        ps._persistent_alert_synced_ids.clear()

    def test_active_alert_is_written_under_identity_key(self):
        ps.monitoring_service = FakeMonitoringService([alert_record()])
        ps._sync_persistent_alerts_now()

        url = f"{ps.FIREBASE_DATABASE_URL}/persistent_alerts/id-abc.json"
        self.assertIn(url, self.fake_requests.puts)
        self.assertEqual(self.fake_requests.puts[url]["alert_state"], "Needs Attention")
        self.assertIn("id-abc", ps._persistent_alert_synced_ids)

    def test_recovered_alert_is_removed_from_firebase(self):
        ps.monitoring_service = FakeMonitoringService([])
        ps._persistent_alert_synced_ids.add("id-old")
        ps._sync_persistent_alerts_now()

        url = f"{ps.FIREBASE_DATABASE_URL}/persistent_alerts/id-old.json"
        self.assertIn(url, self.fake_requests.deletes)
        self.assertNotIn("id-old", ps._persistent_alert_synced_ids)

    def test_empty_scene_does_not_discard_the_day(self):
        # note_unresolved is storage-only; it must not clear daily records.
        from monitoring.behavior_daily import DailyBehaviorAggregator

        daily = DailyBehaviorAggregator()
        daily.start_day("batch_1", 1, started_at=900.0)
        daily.sample("id-1", behavior="walk", motion=2.0, is_isolated=False,
                     anomaly_tier="Normal", timestamp=1000.0)
        daily.note_unresolved(1100.0)
        snapshot = daily.snapshot()
        self.assertIn("id-1", snapshot["identities"])
        self.assertEqual(snapshot["unresolved_samples"], 1)


class MonitoringStatusTests(unittest.TestCase):
    def test_long_missing_alert_is_flagged_for_review(self):
        import tempfile
        from monitoring.service import MonitoringService

        now = 2_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            service = MonitoringService(tmp, now_fn=lambda: now)
            service.alerts._data["alerts"]["id-x"] = {
                "identity_id": "id-x",
                "state": "Needs Attention",
                "since": now - (30 * 3600),
                "last_seen": now - (25 * 3600),
                "data_sufficient": False,
                "history": [],
            }
            status = service.get_status()

        record = next(a for a in status["active_alerts"] if a["identity_id"] == "id-x")
        self.assertTrue(record["review_required"])
        self.assertEqual(status["review_required_count"], 1)
        self.assertGreaterEqual(status["baseline_insufficient_count"], 0)


if __name__ == "__main__":
    unittest.main()
