"""Wiring tests: the server actually uses the monitoring subsystem."""

import os
import sys
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if os.path.dirname(ROOT) not in sys.path:
    sys.path.insert(0, os.path.dirname(ROOT))

import poultrysense_ai as ps


class MonitoringWiringTests(unittest.TestCase):
    def test_history_sampling_default_is_two_seconds(self):
        self.assertAlmostEqual(ps.BEHAVIOR_HISTORY_SAMPLE_SEC, 2.0, places=3)

    def test_monitoring_service_is_enabled(self):
        self.assertIsNotNone(ps.monitoring_service)

    def test_monitoring_routes_are_registered(self):
        rules = {str(rule) for rule in ps.flask_app.url_map.iter_rules()}
        for path in (
            "/monitoring/status",
            "/monitoring/identities",
            "/monitoring/baseline",
            "/monitoring/alerts",
        ):
            self.assertIn(path, rules)

    def test_real_crop_reaches_display_id_assignment(self):
        raw_id = 987654
        crop = np.full((64, 64, 3), 180, dtype=np.uint8)
        box = [10.0, 10.0, 74.0, 74.0]
        try:
            display_id = ps.assign_display_id(raw_id, cx=42.0, cy=42.0, box=box, crop=crop)
            self.assertIsNotNone(display_id)
            self.assertIn(display_id, ps.track_appearance_profiles)
        finally:
            display_id = ps.track_display_ids.pop(raw_id, None)
            ps.track_missed_counts.pop(raw_id, None)
            ps.track_last_positions.pop(raw_id, None)
            if display_id is not None:
                ps.track_appearance_profiles.pop(display_id, None)


if __name__ == "__main__":
    unittest.main()
