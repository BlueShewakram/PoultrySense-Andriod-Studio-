"""Manual Feeder & Waterer ROI zone helpers for PoultrySense."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_ZONE_RADIUS = 0.10
DEFAULT_ZONES_PATH = Path(__file__).resolve().parents[1] / "data" / "zones.json"
_ZONES_CACHE: Dict[str, Tuple[int, Dict[str, Dict[str, float]]]] = {}


def _meta_path(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".meta.json")


def _load_meta(path: Path) -> Dict[str, Any]:
    mp = _meta_path(path)
    if not mp.exists():
        return {"updated_at": 0, "cleared_at": 0}
    try:
        data = json.loads(mp.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "updated_at": int(data.get("updated_at", 0) or 0),
                "cleared_at": int(data.get("cleared_at", 0) or 0),
            }
    except Exception:
        pass
    return {"updated_at": 0, "cleared_at": 0}


def _save_meta(path: Path, updated_at: Optional[int] = None, cleared_at: Optional[int] = None) -> Dict[str, Any]:
    meta = _load_meta(path)
    now_ms = int(time.time() * 1000)
    if updated_at is not None:
        meta["updated_at"] = int(updated_at)
    else:
        meta["updated_at"] = max(meta.get("updated_at", 0) + 1, now_ms)
    if cleared_at is not None:
        meta["cleared_at"] = int(cleared_at)
    mp = _meta_path(path)
    try:
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    except Exception:
        pass
    return meta


def normalize_zones_dict(raw: Any) -> Dict[str, Dict[str, float]]:
    """Sanitize a dict into valid feeder/waterer ROI entries."""
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Dict[str, float]] = {}
    for key in ("feeder", "waterer"):
        entry = raw.get(key)
        if not isinstance(entry, dict):
            continue
        try:
            x = max(0.0, min(1.0, float(entry["x"])))
            y = max(0.0, min(1.0, float(entry["y"])))
            r = max(0.03, min(0.35, float(entry.get("radius", DEFAULT_ZONE_RADIUS))))
            out[key] = {"x": x, "y": y, "radius": r}
        except (KeyError, TypeError, ValueError):
            continue
    return out


def load_zones(path: Path = DEFAULT_ZONES_PATH) -> Dict[str, Dict[str, float]]:
    if not path.exists():
        _ZONES_CACHE.pop(str(path), None)
        return {}
    try:
        mtime_ns = path.stat().st_mtime_ns
        cached = _ZONES_CACHE.get(str(path))
        if cached is not None and cached[0] == mtime_ns:
            return dict(cached[1])
        data = json.loads(path.read_text(encoding="utf-8"))
        zones = normalize_zones_dict(data)
        _ZONES_CACHE[str(path)] = (mtime_ns, zones)
        return dict(zones)
    except Exception:
        return {}


def save_zones(
    zones: Dict[str, Dict[str, float]],
    path: Path = DEFAULT_ZONES_PATH,
    *,
    updated_at: Optional[int] = None,
    cleared_at: Optional[int] = None,
) -> None:
    clean = normalize_zones_dict(zones)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(clean, indent=2), encoding="utf-8")
    _save_meta(path, updated_at=updated_at, cleared_at=cleared_at)
    try:
        _ZONES_CACHE[str(path)] = (path.stat().st_mtime_ns, clean)
    except Exception:
        _ZONES_CACHE.pop(str(path), None)


def set_zone(
    zone_name: str,
    cx: float,
    cy: float,
    radius: float = DEFAULT_ZONE_RADIUS,
    path: Path = DEFAULT_ZONES_PATH,
    *,
    updated_at: Optional[int] = None,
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
    save_zones(zones, path, updated_at=updated_at)
    return zones


def clear_zones(
    path: Path = DEFAULT_ZONES_PATH,
    *,
    cleared_at: Optional[int] = None,
) -> Dict[str, Dict[str, float]]:
    now_ms = int(cleared_at if cleared_at is not None else time.time() * 1000)
    save_zones({}, path, updated_at=now_ms, cleared_at=now_ms)
    return {}


def get_zones_state(path: Path = DEFAULT_ZONES_PATH) -> Dict[str, Any]:
    """Return zones alongside sync timestamps for Firebase persistence."""
    zones = load_zones(path)
    meta = _load_meta(path)
    updated_at = int(meta.get("updated_at", 0) or 0)
    if updated_at == 0 and zones and path.exists():
        try:
            updated_at = int(path.stat().st_mtime * 1000)
        except Exception:
            updated_at = 0
    return {
        "zones": zones,
        "updated_at": updated_at,
        "cleared_at": int(meta.get("cleared_at", 0) or 0),
    }


def apply_zones_state(
    remote_state: Optional[Dict[str, Any]],
    path: Path = DEFAULT_ZONES_PATH,
) -> Dict[str, Dict[str, float]]:
    """Apply a remote/Firebase ROI zones snapshot when it is newer than local."""
    if not isinstance(remote_state, dict):
        return load_zones(path)
    local_state = get_zones_state(path)
    local_ts = int(local_state.get("updated_at", 0) or 0)
    try:
        remote_ts = int(remote_state.get("updated_at", 0) or 0)
    except (TypeError, ValueError):
        remote_ts = 0
    try:
        remote_cleared = int(remote_state.get("cleared_at", 0) or 0)
    except (TypeError, ValueError):
        remote_cleared = 0

    if remote_ts <= local_ts:
        return local_state["zones"]

    if "zones" in remote_state and isinstance(remote_state["zones"], dict):
        candidate = remote_state["zones"]
    else:
        candidate = {
            k: remote_state[k]
            for k in ("feeder", "waterer")
            if isinstance(remote_state.get(k), dict)
        }
    clean = normalize_zones_dict(candidate)
    if remote_cleared >= remote_ts and not clean:
        return clear_zones(path, cleared_at=remote_cleared)
    save_zones(clean, path, updated_at=remote_ts, cleared_at=remote_cleared)
    return clean


def estimate_chicken_head_point(
    crop,
    box_xyxy: Tuple[float, float, float, float],
) -> Optional[Tuple[float, float]]:
    """Estimate chicken head/comb pixel coordinate from a BGR crop, if clearly visible.

    Excludes the center-back patch region so red ID paint on a bird's back is not
    confused with its comb/head. Returns (hx, hy) in full-frame pixel coords or None.
    """
    if crop is None:
        return None
    try:
        import cv2
        import numpy as np

        h, w = crop.shape[:2]
        if h < 20 or w < 20:
            return None

        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        lower_red1 = np.array([0, 95, 85], dtype=np.uint8)
        upper_red1 = np.array([12, 255, 255], dtype=np.uint8)
        lower_red2 = np.array([165, 95, 85], dtype=np.uint8)
        upper_red2 = np.array([180, 255, 255], dtype=np.uint8)
        mask = cv2.bitwise_or(
            cv2.inRange(hsv, lower_red1, upper_red1),
            cv2.inRange(hsv, lower_red2, upper_red2),
        )

        # Mask out central torso/back area where red back-paint markers sit.
        bx1, bx2 = int(w * 0.28), int(w * 0.72)
        by1, by2 = int(h * 0.28), int(h * 0.72)
        if bx2 > bx1 and by2 > by1:
            mask[by1:by2, bx1:bx2] = 0

        ys, xs = np.nonzero(mask)
        if len(xs) < 6:
            return None

        # Keep only a compact cluster (avoid noisy background red tint across whole box)
        if len(xs) > int(0.18 * w * h):
            return None

        hx = float(box_xyxy[0]) + float(np.median(xs))
        hy = float(box_xyxy[1]) + float(np.median(ys))
        return (hx, hy)
    except Exception:
        return None


def check_zone_overlap(
    box_xyxy: Tuple[float, float, float, float],
    frame_w: int,
    frame_h: int,
    zones: Dict[str, Dict[str, float]],
    head_xy: Optional[Tuple[float, float]] = None,
) -> Optional[str]:
    """Return 'Eating' if bird/head enters feeder, 'Drinking' if waterer, else None."""
    if not zones or frame_w <= 0 or frame_h <= 0:
        return None
    x1, y1, x2, y2 = box_xyxy
    nx1 = float(x1) / frame_w
    ny1 = float(y1) / frame_h
    nx2 = float(x2) / frame_w
    ny2 = float(y2) / frame_h
    bx = 0.5 * (nx1 + nx2)
    by = 0.5 * (ny1 + ny2)
    bw = max(0.0, nx2 - nx1)
    bh = max(0.0, ny2 - ny1)

    hx_n = (float(head_xy[0]) / frame_w) if head_xy is not None else None
    hy_n = (float(head_xy[1]) / frame_h) if head_xy is not None else None

    # Candidate anatomical anchors representing torso center + head/neck reach inside box
    head_reach_anchors = (
        (bx, ny1 + 0.22 * bh),
        (nx1 + 0.15 * bw, by),
        (nx2 - 0.15 * bw, by),
        (nx1 + 0.20 * bw, ny1 + 0.25 * bh),
        (nx2 - 0.20 * bw, ny1 + 0.25 * bh),
        (bx, ny2 - 0.20 * bh),
    )

    best_label: Optional[str] = None
    best_dist = float("inf")

    for key, label in (("feeder", "Eating"), ("waterer", "Drinking")):
        z = zones.get(key)
        if not z:
            continue
        try:
            zx = float(z["x"])
            zy = float(z["y"])
            zr = float(z.get("radius", DEFAULT_ZONE_RADIUS))
        except (KeyError, TypeError, ValueError):
            continue

        d_body = math.hypot(bx - zx, by - zy)

        if hx_n is not None and hy_n is not None:
            d_head = math.hypot(hx_n - zx, hy_n - zy)
            head_pad = min(0.045, 0.20 * min(bw, bh))
            # If the head is clearly far outside and facing away from the zone, do not trigger.
            if d_head > (zr + 0.08) and d_head > d_body:
                continue
            if d_head <= (zr + head_pad) or d_body <= zr:
                score = min(d_head, d_body)
                if score < best_dist:
                    best_dist = score
                    best_label = label
        else:
            box_center_pad = 0.14 * max(bw, bh)
            head_anchor_dist = min(math.hypot(ax - zx, ay - zy) for ax, ay in head_reach_anchors)
            if d_body <= (zr + box_center_pad) or head_anchor_dist <= (zr + 0.02):
                score = min(d_body, head_anchor_dist)
                if score < best_dist:
                    best_dist = score
                    best_label = label

    return best_label


def draw_zones(frame, zones: Dict[str, Dict[str, float]]) -> None:
    """Draw configured feeder/waterer normalized ellipses onto a BGR frame in-place."""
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
        r_norm = float(z.get("radius", DEFAULT_ZONE_RADIUS))
        rx = max(12, int(r_norm * w))
        ry = max(12, int(r_norm * h))
        cv2.ellipse(frame, (cx, cy), (rx, ry), 0, 0, 360, color, 2)
        cv2.putText(
            frame,
            label,
            (max(4, cx - rx), max(18, cy - ry - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            color,
            2,
            cv2.LINE_AA,
        )
