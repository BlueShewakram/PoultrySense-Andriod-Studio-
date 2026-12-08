"""Tests for pipeline.zones feeder & waterer ROI helpers."""

import tempfile
import unittest
from pathlib import Path

from pipeline.zones import check_zone_overlap, clear_zones, load_zones, set_zone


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


if __name__ == "__main__":
    unittest.main()
