"""P1 integration regressions: crop association, slot recycling, Gemini queue.

These tests exercise the real production helpers. No network calls are made;
Firebase/Gemini paths are patched.
"""

import os
import queue
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if os.path.dirname(ROOT) not in sys.path:
    sys.path.insert(0, os.path.dirname(ROOT))

import poultrysense_ai as ps


def make_engine():
    """Build a Gemini engine without contacting the real API or starting a worker."""
    with mock.patch.object(ps.GeminiVerdictEngine, "_find_api_key", lambda self: ""), \
            mock.patch.object(ps.GeminiVerdictEngine, "_init_client", lambda self: None), \
            mock.patch.object(ps.threading.Thread, "start", lambda self: None):
        engine = ps.GeminiVerdictEngine()
    engine.client = None
    engine.model_name = "test-model"
    return engine


class CropAssociationTests(unittest.TestCase):
    def test_display_item_keeps_its_own_crop(self):
        crop_a = np.full((16, 16, 3), 10, dtype=np.uint8)
        crop_b = np.full((16, 16, 3), 220, dtype=np.uint8)

        item_a = ps.make_display_item(1, [0, 0, 10, 10], 0.9, 101, 5.0, 5.0, crop=crop_a)
        item_b = ps.make_display_item(2, [20, 20, 30, 30], 0.8, 202, 25.0, 25.0, crop=crop_b)

        self.assertIs(item_a["crop"], crop_a)
        self.assertIs(item_b["crop"], crop_b)
        self.assertIsNot(item_a["crop"], item_b["crop"])

    def test_coasting_item_has_no_crop(self):
        item = ps.make_display_item(3, [0, 0, 10, 10], 0.5, 303, 5.0, 5.0, is_coasting=True)
        self.assertIsNone(item["crop"])
        self.assertTrue(item["is_coasting"])


class EarlyEvaluationWindowTests(unittest.TestCase):
    def test_high_risk_bird_can_evaluate_at_ten_seconds(self):
        self.assertTrue(ps.evaluation_window_open(10.0, 0.70, is_sim=False))
        self.assertTrue(ps.evaluation_window_open(10.5, 0.95, is_sim=False))

    def test_high_risk_bird_still_calibrates_before_ten_seconds(self):
        self.assertFalse(ps.evaluation_window_open(9.9, 0.99, is_sim=False))

    def test_normal_bird_keeps_twenty_second_window(self):
        self.assertFalse(ps.evaluation_window_open(10.0, 0.10, is_sim=False))
        self.assertTrue(ps.evaluation_window_open(20.0, 0.10, is_sim=False))

    def test_simulation_window_is_unchanged(self):
        self.assertFalse(ps.evaluation_window_open(4.0, 0.0, is_sim=True))
        self.assertTrue(ps.evaluation_window_open(20.0, 0.0, is_sim=True))


class SlotRecycleTests(unittest.TestCase):
    def setUp(self):
        self._saved_requests = ps.requests
        ps.requests = None  # never touch Firebase from tests
        self._saved = {}
        for name in (
            "track_display_ids", "track_missed_counts", "track_last_positions",
            "track_first_seen", "track_stationary_duration", "track_appearance_profiles",
            "track_velocities", "inactive_tracks", "display_coasting_boxes",
        ):
            mapping = getattr(ps, name)
            self._saved[name] = dict(mapping)
            mapping.clear()
        self._saved_verdicts = dict(ps.gemini_escalator.verdicts)
        self._saved_alerts = dict(ps.gemini_escalator.active_alerts)
        ps.gemini_escalator.verdicts.clear()
        ps.gemini_escalator.active_alerts.clear()
        with ps._global_cooldown_lock:
            self._saved_cooldowns = dict(ps._last_alert_timestamp_by_id)
            ps._last_alert_timestamp_by_id.clear()
        self._saved_behavior_records = dict(ps.behavior_history.records)
        self._saved_behavior_baselines = dict(ps.behavior_history.baselines)
        ps.behavior_history.records.clear()
        ps.behavior_history.baselines.clear()

    def tearDown(self):
        for name, saved in self._saved.items():
            mapping = getattr(ps, name)
            mapping.clear()
            mapping.update(saved)
        ps.gemini_escalator.verdicts.clear()
        ps.gemini_escalator.verdicts.update(self._saved_verdicts)
        ps.gemini_escalator.active_alerts.clear()
        ps.gemini_escalator.active_alerts.update(self._saved_alerts)
        with ps._global_cooldown_lock:
            ps._last_alert_timestamp_by_id.clear()
            ps._last_alert_timestamp_by_id.update(self._saved_cooldowns)
        ps.behavior_history.records.clear()
        ps.behavior_history.records.update(self._saved_behavior_records)
        ps.behavior_history.baselines.clear()
        ps.behavior_history.baselines.update(self._saved_behavior_baselines)
        ps.requests = self._saved_requests

    def test_recycled_slot_does_not_inherit_previous_bird_state(self):
        now = time.time()
        max_slots = ps.MAX_TRACKED_CHICKENS
        for index in range(max_slots):
            raw = 7000 + index
            ps.track_display_ids[raw] = index + 1
            ps.track_missed_counts[raw] = index + 1
            ps.track_last_positions[raw] = (500000.0 + index, 500000.0, now)

        recycled = max_slots  # the bird missing the longest
        ps.track_first_seen[recycled] = now - 120.0
        ps.track_appearance_profiles[recycled] = {"size": 1.0}
        ps.gemini_escalator.verdicts[recycled] = {"tier": "High Concern"}
        ps.gemini_escalator.active_alerts[recycled] = {"chicken_id": recycled}
        ps.behavior_history.records[recycled] = [{"t": now}]
        with ps._global_cooldown_lock:
            ps._last_alert_timestamp_by_id[recycled] = now

        new_raw = 999999
        assigned = ps.assign_display_id(
            new_raw, cx=10.0, cy=10.0, box=[0.0, 0.0, 20.0, 20.0], crop=None
        )

        self.assertEqual(assigned, recycled)
        self.assertNotIn(recycled, ps.gemini_escalator.verdicts)
        self.assertNotIn(recycled, ps.gemini_escalator.active_alerts)
        self.assertNotIn(recycled, ps.track_appearance_profiles)
        self.assertNotIn(recycled, ps.behavior_history.records)
        self.assertGreaterEqual(ps.track_first_seen[recycled], now)
        with ps._global_cooldown_lock:
            self.assertNotIn(recycled, ps._last_alert_timestamp_by_id)


class VerdictQueueTests(unittest.TestCase):
    def setUp(self):
        self.engine = make_engine()
        with ps._global_cooldown_lock:
            self._saved_cooldowns = dict(ps._last_alert_timestamp_by_id)
            ps._last_alert_timestamp_by_id.clear()

    def tearDown(self):
        with ps._global_cooldown_lock:
            ps._last_alert_timestamp_by_id.clear()
            ps._last_alert_timestamp_by_id.update(self._saved_cooldowns)

    def _submit(self, track_id, now=None):
        now = time.time() if now is None else now
        return self.engine.request_verdict_async(
            track_id=track_id,
            stats={},
            baseline=None,
            anomaly_info={},
            crop=np.zeros((32, 32, 3), dtype=np.uint8),
            curr_time=now,
            is_isolated=False,
            stationary_sec=30.0,
        )

    def test_duplicate_request_is_not_queued_twice(self):
        now = time.time()
        self._submit(11, now=now)
        # Simulate the cooldown expiring while the first request is still pending.
        with ps._global_cooldown_lock:
            ps._last_alert_timestamp_by_id.pop(11, None)
        self._submit(11, now=now + 1.0)

        self.assertEqual(self.engine._verdict_queue.qsize(), 1)
        self.assertIn(11, self.engine._pending_track_ids)

    def test_queue_is_bounded(self):
        self.engine._verdict_queue = queue.Queue(maxsize=1)
        now = time.time()
        self._submit(21, now=now)
        self._submit(22, now=now)

        self.assertEqual(self.engine._verdict_queue.qsize(), 1)
        self.assertNotIn(22, self.engine._pending_track_ids)

    def test_stale_request_is_detected(self):
        now = time.time()
        self.assertTrue(ps.verdict_request_is_stale(now - 120.0, now=now, max_age=30.0))
        self.assertFalse(ps.verdict_request_is_stale(now - 5.0, now=now, max_age=30.0))


class VerdictSourceTests(unittest.TestCase):
    def setUp(self):
        self.engine = make_engine()
        self.snapshot = os.path.join(ROOT, "tests", "_p1_fake_snapshot.jpg")
        import cv2
        cv2.imwrite(self.snapshot, np.full((40, 40, 3), 128, dtype=np.uint8))
        self._patches = [
            mock.patch.object(ps, "sync_verdict_to_firebase", lambda payload: True),
            mock.patch.object(ps, "get_current_climate", lambda: (24.0, 55.0, "Normal")),
            mock.patch.object(ps, "encode_alert_snapshot_b64", lambda path, **kw: ""),
        ]
        for patch in self._patches:
            patch.start()

    def tearDown(self):
        for patch in self._patches:
            patch.stop()
        try:
            os.remove(self.snapshot)
        except OSError:
            pass

    def _run(self):
        return self.engine._verdict_worker(
            track_id=42,
            stats={"rest_pct": 10.0},
            baseline=None,
            anomaly_info={"anomaly_score": 72, "anomaly_tier": "Suspicious", "sub_scores": {}},
            snapshot_path=self.snapshot,
            curr_time=time.time(),
            is_isolated=False,
            stationary_sec=35.0,
            abnormal_flags=["test flag"],
            behavior_label="recumbent",
        )

    def test_missing_client_is_marked_local_fallback(self):
        alert = self._run()
        self.assertFalse(alert["gemini_evaluated"])
        self.assertEqual(alert["verdict_source"], "local_fallback")
        self.assertTrue(alert["gemini_failure_reason"])

    def test_real_gemini_verdict_is_marked_gemini(self):
        class FakeModels:
            def generate_content(self, **kwargs):
                return SimpleNamespace(parsed={
                    "severity": "High",
                    "reason": "Bird is lethargic with drooping wings.",
                    "farmer_action": "Isolate and consult a veterinarian.",
                })

        fake_types = SimpleNamespace(
            Part=SimpleNamespace(from_bytes=lambda **kwargs: b"image"),
            GenerateContentConfig=lambda **kwargs: None,
        )
        self.engine.client = SimpleNamespace(models=FakeModels())
        with mock.patch.object(ps, "types", fake_types, create=True):
            alert = self._run()
        self.assertTrue(alert["gemini_evaluated"])
        self.assertEqual(alert["verdict_source"], "gemini")
        self.assertEqual(alert["gemini_failure_reason"], "")

    def test_failed_request_uses_short_backoff_not_full_cooldown(self):
        self.engine.client = SimpleNamespace(models=SimpleNamespace(
            generate_content=mock.Mock(side_effect=RuntimeError("network down"))
        ))
        self._run()
        now = time.time()
        remaining = ps.get_track_cooldown_remaining(42, curr_time=now)
        self.assertLessEqual(remaining, ps.FAILED_VERDICT_RETRY_BACKOFF_SEC + 5.0)
        self.assertGreater(remaining, ps.FAILED_VERDICT_RETRY_BACKOFF_SEC - 5.0)


if __name__ == "__main__":
    unittest.main()
