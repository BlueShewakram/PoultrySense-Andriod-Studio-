"""Tests for pipeline.zones feeder & waterer ROI helpers and session recording."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from monitoring.behavior_daily import DailyBehaviorAggregator
from pipeline.zones import (
    apply_zones_state,
    check_zone_overlap,
    clear_zones,
    estimate_chicken_head_point,
    get_zones_state,
    load_zones,
    set_zone,
)


class TestZones(unittest.TestCase):
    def test_set_load_clear_and_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "zones.json"
            set_zone("feeder", 0.25, 0.25, radius=0.10, path=zpath)
            set_zone("waterer", 0.75, 0.75, radius=0.10, path=zpath)
            zones = load_zones(zpath)
            self.assertIn("feeder", zones)
            self.assertIn("waterer", zones)

            # Box centered on feeder -> Eating
            self.assertEqual(check_zone_overlap((200, 200, 300, 300), 1000, 1000, zones), "Eating")
            # Box centered on waterer -> Drinking
            self.assertEqual(check_zone_overlap((700, 700, 800, 800), 1000, 1000, zones), "Drinking")
            # Box far away -> None
            self.assertIsNone(check_zone_overlap((450, 450, 520, 520), 1000, 1000, zones))

            clear_zones(zpath)
            self.assertEqual(load_zones(zpath), {})

    def test_head_inside_or_facing_away_from_zone(self) -> None:
        zones = {
            "feeder": {"x": 0.25, "y": 0.50, "radius": 0.08},
            "waterer": {"x": 0.75, "y": 0.50, "radius": 0.08},
        }
        # Chicken body stands just right of feeder (0.35..0.55), reaching head left into feeder (0.29, 0.50)
        self.assertEqual(
            check_zone_overlap((350, 440, 550, 560), 1000, 1000, zones, head_xy=(290, 500)),
            "Eating",
        )
        # Same body position, but chicken head points far right (0.53, 0.50) away from feeder
        self.assertIsNone(
            check_zone_overlap((350, 440, 550, 560), 1000, 1000, zones, head_xy=(530, 500)),
        )
        # Waterer head reach without explicit head_xy (left edge near waterer)
        self.assertEqual(
            check_zone_overlap((560, 450, 660, 550), 1000, 1000, {"waterer": {"x": 0.72, "y": 0.50, "radius": 0.08}}),
            "Drinking",
        )

    def test_estimate_head_point_ignores_center_back_paint(self) -> None:
        # 100x100 neutral crop with a red patch in the exact center back AND a bright comb at top-left head
        crop = np.full((100, 100, 3), 180, dtype=np.uint8)
        # Red spot in center back (should be ignored for comb estimation)
        crop[40:55, 40:55] = (0, 0, 230)
        # Without peripheral comb -> returns None instead of latching onto back paint
        self.assertIsNone(estimate_chicken_head_point(crop, (100, 200, 200, 300)))
        # Add comb near left head edge -> detected at ~x=112, y=220
        crop[15:26, 8:18] = (0, 0, 240)
        head = estimate_chicken_head_point(crop, (100, 200, 200, 300))
        self.assertIsNotNone(head)
        self.assertLess(head[0], 130.0)
        self.assertLess(head[1], 235.0)

    def test_firebase_zone_state_sync_and_clear_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "zones.json"
            set_zone("feeder", 0.30, 0.40, radius=0.12, path=zpath, updated_at=1000)
            state = get_zones_state(zpath)
            self.assertEqual(state["updated_at"], 1000)
            self.assertIn("feeder", state["zones"])

            # Older remote update is ignored
            apply_zones_state(
                {"zones": {"waterer": {"x": 0.8, "y": 0.8, "radius": 0.1}}, "updated_at": 900},
                path=zpath,
            )
            self.assertIn("feeder", load_zones(zpath))
            self.assertNotIn("waterer", load_zones(zpath))

            # Newer Firebase snapshot restores both zones
            restored = apply_zones_state(
                {
                    "zones": {
                        "feeder": {"x": 0.2, "y": 0.3, "radius": 0.11},
                        "waterer": {"x": 0.8, "y": 0.7, "radius": 0.09},
                    },
                    "updated_at": 2000,
                    "cleared_at": 0,
                },
                path=zpath,
            )
            self.assertIn("feeder", restored)
            self.assertIn("waterer", restored)

            # Explicit newer clear removes zones cleanly even if RTDB omitted empty zones dict
            cleared = apply_zones_state({"updated_at": 3000, "cleared_at": 3000}, path=zpath)
            self.assertEqual(cleared, {})
            self.assertEqual(load_zones(zpath), {})

    def test_daily_aggregator_and_scan_stop_record_eating_and_drinking(self) -> None:
        agg = DailyBehaviorAggregator(sample_interval_sec=1.0, min_coverage=0.1)
        agg.start_day("batch_z", 1, started_at=1000.0)
        agg.sample("bird_1", behavior="Eating", motion=1.0, is_isolated=False, anomaly_tier="Normal", timestamp=1001.0)
        agg.sample("bird_1", behavior="Eating", motion=1.0, is_isolated=False, anomaly_tier="Normal", timestamp=1002.0)
        agg.sample("bird_1", behavior="Drinking", motion=0.8, is_isolated=False, anomaly_tier="Normal", timestamp=1003.0)
        agg.sample("bird_1", behavior="walk", motion=2.5, is_isolated=False, anomaly_tier="Normal", timestamp=1004.0)
        day = agg.finish_day(ended_at=1005.0)
        rec = day["identities"]["bird_1"]
        self.assertEqual(rec["eating_pct"], 50.0)
        self.assertEqual(rec["drinking_pct"], 25.0)
        self.assertEqual(rec["eating_events"], 1)
        self.assertEqual(rec["drinking_events"], 1)
        self.assertGreater(rec["eating_duration_sec"], 0.0)
        self.assertGreater(rec["drinking_duration_sec"], 0.0)
        # Eating & drinking also preserve activity in peck + active_pct
        self.assertEqual(rec["behavior_pct"]["peck"], 75.0)
        self.assertEqual(rec["active_pct"], 100.0)

        import poultrysense_ai as ps

        with patch.object(ps, "monitoring_service", None), \
             patch.object(ps, "_upload_video_to_firebase_storage", return_value=""), \
             patch.object(ps, "restore_monitoring_state_from_firebase", return_value={}), \
             patch.object(ps, "restore_zones_from_firebase", return_value={}), \
             patch.object(ps, "sync_zones_to_firebase", return_value=True), \
             patch.object(ps, "requests", None), \
             patch.object(ps._session_recorder, "start", return_value=""), \
             patch.object(ps._session_recorder, "stop", return_value=("", "")):
            ps.scan_start(batch_id="batch_z", day_number=1, duration_hours=4)
            ps.scan_record({"track_id": 1, "behavior": "Eating", "anomaly_score": 0, "anomaly_tier": "Normal", "motion": 1.0})
            ps.scan_record({"track_id": 1, "behavior": "Drinking", "anomaly_score": 0, "anomaly_tier": "Normal", "motion": 0.8})
            summary = ps.scan_stop("Barn 1")
            db = summary["day_baseline"]
            self.assertEqual(db["eating_pct"], 50.0)
            self.assertEqual(db["drinking_pct"], 50.0)
            self.assertEqual(db["feeding_events"], 1)
            self.assertEqual(db["drinking_events"], 1)
            det1 = summary["chicken_details"][0]
            self.assertEqual(det1["eating_pct"], 50.0)
            self.assertEqual(det1["drinking_pct"], 50.0)
            self.assertEqual(det1["feeding_events"], 1)
            self.assertEqual(det1["drinking_events"], 1)


if __name__ == "__main__":
    unittest.main()
