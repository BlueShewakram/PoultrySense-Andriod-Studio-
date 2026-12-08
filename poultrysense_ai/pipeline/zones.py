"""Manual Feeder & Waterer ROI zone helpers for PoultrySense."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Optional, Tuple

DEFAULT_ZONE_RADIUS = 0.10
DEFAULT_ZONES_PATH = Path(__file__).resolve().parents[1] / "data" / "zones.json"


def load_zones(path: Path = DEFAULT_ZONES_PATH) -> Dict[str, Dict[str, float]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_zones(zones: Dict[str, Dict[str, float]], path: Path = DEFAULT_ZONES_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(zones, indent=2), encoding="utf-8")


def set_zone(
    zone_name: str,
    cx: float,
    cy: float,
    radius: float = DEFAULT_ZONE_RADIUS,
    path: Path = DEFAULT_ZONES_PATH,
) -> Dict[str, Dict[str, float]]:
    key = zone_name.strip().lower()
    if key not in {"feeder", "waterer"}:
        raise ValueError(f"Unsupported zone: {zone_name}")
    zones = load_zones(path)
    zones[key] = {
        "x": max(0.0, min(1.0, float(cx))),
        "y": max(0.0, min(1.0, float(cy))),
        "radius": max(0.03, min(0.35, float(radius))),
    }
    save_zones(zones, path)
    return zones


def clear_zones(path: Path = DEFAULT_ZONES_PATH) -> Dict[str, Dict[str, float]]:
    save_zones({}, path)
    return {}


def check_zone_overlap(
    box_xyxy: Tuple[float, float, float, float],
    frame_w: int,
    frame_h: int,
    zones: Dict[str, Dict[str, float]],
) -> Optional[str]:
    """Return 'Eating' if box overlaps feeder, 'Drinking' if waterer, else None."""
    if not zones or frame_w <= 0 or frame_h <= 0:
        return None
    x1, y1, x2, y2 = box_xyxy
    bx = ((x1 + x2) * 0.5) / frame_w
    by = ((y1 + y2) * 0.5) / frame_h
    bw = max(0.0, (x2 - x1) / frame_w)
    bh = max(0.0, (y2 - y1) / frame_h)
    box_r = 0.35 * max(bw, bh)

    for key, label in (("feeder", "Eating"), ("waterer", "Drinking")):
        z = zones.get(key)
        if not z:
            continue
        dx = bx - float(z["x"])
        dy = by - float(z["y"])
        r = float(z.get("radius", DEFAULT_ZONE_RADIUS)) + box_r
        if (dx * dx + dy * dy) <= (r * r):
            return label
    return None


def draw_zones(frame, zones: Dict[str, Dict[str, float]]) -> None:
    """Draw configured feeder/waterer circles onto a BGR frame in-place."""
    if not zones or frame is None:
        return
    import cv2

    h, w = frame.shape[:2]
    styles = {
        "feeder": ("Feeder", (0, 140, 255)),
        "waterer": ("Waterer", (255, 200, 0)),
    }
    for key, (label, color) in styles.items():
        z = zones.get(key)
        if not z:
            continue
        cx = int(float(z["x"]) * w)
        cy = int(float(z["y"]) * h)
        rad = max(12, int(float(z.get("radius", DEFAULT_ZONE_RADIUS)) * min(w, h)))
        cv2.circle(frame, (cx, cy), rad, color, 2)
        cv2.putText(
            frame,
            label,
            (max(4, cx - rad), max(18, cy - rad - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            color,
            2,
            cv2.LINE_AA,
        )
