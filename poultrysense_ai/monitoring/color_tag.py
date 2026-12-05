"""Back-paint color tag detection and calibration for persistent chicken ReID.

Each chicken wears a distinct non-toxic paint mark on its back (dorsal torso),
mapped deterministically to slots #1..#9, with slot #10 reserved for up to one
unpainted chicken (max flock size 10).
"""

from __future__ import annotations

import copy
import threading
from typing import Any, Iterable, Optional

import numpy as np

from .storage import JsonStore, clamp

UNPAINTED_SLOT_ID = 10
UNPAINTED_COLOR_KEY = "unpainted"
MAX_CHICKENS = 10

# Canonical 9-color back-paint palette aligned with POULTRY_TAG_PALETTE (#1..#9)
# and Android ChickenTagHelper.
DEFAULT_COLOR_SPECS: dict[str, dict[str, Any]] = {
    "red": {
        "slot_id": 1,
        "display_name": "Red",
        "hex": "#FF1744",
        "hue_ranges": [(0, 8), (171, 180)],
        "min_s": 105,
        "min_v": 60,
        "max_area_frac": 0.55,
    },
    "blue": {
        "slot_id": 2,
        "display_name": "Blue",
        "hex": "#0091EA",
        "hue_ranges": [(97, 130)],
        "min_s": 90,
        "min_v": 50,
        "max_area_frac": 0.85,
    },
    "yellow": {
        "slot_id": 3,
        "display_name": "Yellow",
        "hex": "#FFD600",
        "hue_ranges": [(20, 36)],
        "min_s": 100,
        "min_v": 90,
        "max_area_frac": 0.85,
    },
    "green": {
        "slot_id": 4,
        "display_name": "Green",
        "hex": "#00E676",
        "hue_ranges": [(40, 81)],
        "min_s": 80,
        "min_v": 50,
        "max_area_frac": 0.85,
    },
    "orange": {
        "slot_id": 5,
        "display_name": "Orange",
        "hex": "#FF6D00",
        "hue_ranges": [(9, 19)],
        "min_s": 115,
        "min_v": 90,
        "max_area_frac": 0.55,
    },
    "purple": {
        "slot_id": 6,
        "display_name": "Purple",
        "hex": "#AA00FF",
        "hue_ranges": [(131, 155)],
        "min_s": 75,
        "min_v": 50,
        "max_area_frac": 0.85,
    },
    "pink": {
        "slot_id": 7,
        "display_name": "Pink",
        "hex": "#FF4081",
        "hue_ranges": [(156, 170)],
        "min_s": 80,
        "min_v": 80,
        "max_area_frac": 0.80,
    },
    "cyan": {
        "slot_id": 8,
        "display_name": "Cyan",
        "hex": "#00E5FF",
        "hue_ranges": [(82, 96)],
        "min_s": 85,
        "min_v": 70,
        "max_area_frac": 0.85,
    },
    "black": {
        "slot_id": 9,
        "display_name": "Black",
        "hex": "#1E293B",
        "hue_ranges": [],
        "min_s": 0,
        "max_s": 95,
        "min_v": 0,
        "max_v": 52,
        "min_contrast_v": 42.0,
        "max_area_frac": 0.55,
    },
}

SLOT_TO_COLOR: dict[int, str] = {
    int(spec["slot_id"]): key for key, spec in DEFAULT_COLOR_SPECS.items()
}
SLOT_TO_COLOR[UNPAINTED_SLOT_ID] = UNPAINTED_COLOR_KEY


def normalize_color_key(color_name: Optional[str]) -> Optional[str]:
    if not color_name:
        return None
    cleaned = str(color_name).strip().lower()
    if cleaned in DEFAULT_COLOR_SPECS:
        return cleaned
    if cleaned in (UNPAINTED_COLOR_KEY, "natural", "none", "no_paint", "no paint"):
        return UNPAINTED_COLOR_KEY
    return None


def slot_for_color(color_name: Optional[str]) -> Optional[int]:
    key = normalize_color_key(color_name)
    if key is None:
        return None
    if key == UNPAINTED_COLOR_KEY:
        return UNPAINTED_SLOT_ID
    return int(DEFAULT_COLOR_SPECS[key]["slot_id"])


def extract_back_roi(crop: Any) -> Optional[np.ndarray]:
    """Slice the interior dorsal/back torso ROI, excluding head/comb edges and feet."""
    if crop is None:
        return None
    try:
        if getattr(crop, "size", 0) == 0:
            return None
        h, w = crop.shape[:2]
    except Exception:
        return None
    if h < 24 or w < 24:
        return None

    y1 = max(0, int(round(h * 0.18)))
    y2 = min(h, int(round(h * 0.68)))
    x1 = max(0, int(round(w * 0.22)))
    x2 = min(w, int(round(w * 0.78)))
    if (y2 - y1) < 8 or (x2 - x1) < 8:
        return None
    return crop[y1:y2, x1:x2]


class BackPaintColorDetector:
    """Detects back-paint color marks on chicken crops with persistence & calibration."""

    def __init__(
        self,
        store: Optional[JsonStore] = None,
        *,
        min_area_frac: float = 0.015,
        min_pixels: int = 14,
        min_confidence: float = 0.35,
    ):
        self.store = store
        self.min_area_frac = float(min_area_frac)
        self.min_pixels = int(min_pixels)
        self.min_confidence = float(min_confidence)
        self._lock = threading.RLock()
        self._config = self._default_config()
        self._load()

    @staticmethod
    def _default_config() -> dict[str, Any]:
        return {
            "schema": 1,
            "enabled_colors": list(DEFAULT_COLOR_SPECS.keys()),
            "custom_overrides": {},
        }

    def _load(self) -> None:
        if self.store is None:
            return
        data = self.store.load()
        if not isinstance(data, dict):
            return
        enabled_raw = data.get("enabled_colors")
        enabled = []
        if isinstance(enabled_raw, list):
            for item in enabled_raw:
                key = normalize_color_key(item)
                if key in DEFAULT_COLOR_SPECS and key not in enabled:
                    enabled.append(key)
        if not enabled and enabled_raw is None:
            enabled = list(DEFAULT_COLOR_SPECS.keys())
        overrides = data.get("custom_overrides")
        if not isinstance(overrides, dict):
            overrides = {}
        with self._lock:
            self._config = {
                "schema": 1,
                "enabled_colors": enabled,
                "custom_overrides": copy.deepcopy(overrides),
            }

    def save(self) -> None:
        if self.store is None:
            return
        with self._lock:
            self.store.save(self._config)

    def get_enabled_colors(self) -> list[str]:
        with self._lock:
            return list(self._config.get("enabled_colors", []))

    def set_enabled_colors(self, colors: Iterable[str]) -> list[str]:
        cleaned: list[str] = []
        for item in colors:
            key = normalize_color_key(item)
            if key in DEFAULT_COLOR_SPECS and key not in cleaned:
                cleaned.append(key)
        with self._lock:
            self._config["enabled_colors"] = cleaned
            self.save()
            return list(cleaned)

    def get_reserved_slots(self) -> set[int]:
        with self._lock:
            return {
                int(DEFAULT_COLOR_SPECS[key]["slot_id"])
                for key in self._config.get("enabled_colors", [])
                if key in DEFAULT_COLOR_SPECS
            }

    def get_fallback_slots(self, max_slots: int = MAX_CHICKENS) -> list[int]:
        reserved = self.get_reserved_slots()
        slots: list[int] = []
        if max_slots >= UNPAINTED_SLOT_ID and UNPAINTED_SLOT_ID not in reserved:
            slots.append(UNPAINTED_SLOT_ID)
        for slot in range(1, max_slots + 1):
            if slot not in reserved and slot not in slots:
                slots.append(slot)
        return slots

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            enabled_set = set(self._config.get("enabled_colors", []))
            palette = []
            for key, spec in DEFAULT_COLOR_SPECS.items():
                palette.append(
                    {
                        "key": key,
                        "slot_id": int(spec["slot_id"]),
                        "display_name": spec["display_name"],
                        "hex": spec["hex"],
                        "enabled": key in enabled_set,
                        "calibrated": key in (self._config.get("custom_overrides") or {}),
                    }
                )
            palette.append(
                {
                    "key": UNPAINTED_COLOR_KEY,
                    "slot_id": UNPAINTED_SLOT_ID,
                    "display_name": "Unpainted",
                    "hex": "#64748B",
                    "enabled": True,
                    "calibrated": False,
                    "is_unpainted_fallback": True,
                }
            )
            return {
                "enabled_colors": list(self._config.get("enabled_colors", [])),
                "reserved_slots": sorted(self.get_reserved_slots()),
                "fallback_slots": self.get_fallback_slots(),
                "palette": palette,
            }

    def _effective_spec(self, color_key: str) -> dict[str, Any]:
        spec = copy.deepcopy(DEFAULT_COLOR_SPECS[color_key])
        override = (self._config.get("custom_overrides") or {}).get(color_key)
        if isinstance(override, dict):
            for field in ("hue_ranges", "min_s", "max_s", "min_v", "max_v", "min_contrast_v"):
                if field in override:
                    spec[field] = override[field]
        return spec

    def detect(
        self,
        crop: Any,
        *,
        enabled_colors: Optional[Iterable[str]] = None,
    ) -> Optional[dict[str, Any]]:
        """Detect the dominant paint mark inside the crop's dorsal/back ROI.

        Returns ``None`` when no paint color passes area/saturation/contrast gates.
        """
        roi = extract_back_roi(crop)
        if roi is None:
            return None

        try:
            import cv2  # noqa: PLC0415 - lazy import for lightweight testability

            hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        except Exception:
            return None

        with self._lock:
            if enabled_colors is None:
                active_keys = list(self._config.get("enabled_colors", []))
            else:
                active_keys = [
                    k for k in (normalize_color_key(c) for c in enabled_colors)
                    if k in DEFAULT_COLOR_SPECS
                ]
            if not active_keys:
                return None
            specs = {key: self._effective_spec(key) for key in active_keys}

        h_ch = hsv[:, :, 0]
        s_ch = hsv[:, :, 1]
        v_ch = hsv[:, :, 2]
        roi_area = float(roi.shape[0] * roi.shape[1])
        min_px = max(self.min_pixels, int(round(roi_area * self.min_area_frac)))
        kernel = np.ones((3, 3), dtype=np.uint8) if min(roi.shape[:2]) >= 16 else None

        scores: dict[str, float] = {}
        best_details: dict[str, dict[str, Any]] = {}

        for key, spec in specs.items():
            if key == "black":
                mask = (
                    (s_ch <= int(spec.get("max_s", 95)))
                    & (v_ch <= int(spec.get("max_v", 52)))
                ).astype(np.uint8) * 255
            else:
                hue_mask = np.zeros(h_ch.shape, dtype=bool)
                for h_lo, h_hi in spec.get("hue_ranges", []):
                    hue_mask |= (h_ch >= int(h_lo)) & (h_ch <= int(h_hi))
                mask = (
                    hue_mask
                    & (s_ch >= int(spec.get("min_s", 80)))
                    & (v_ch >= int(spec.get("min_v", 50)))
                ).astype(np.uint8) * 255

            if kernel is not None:
                mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)

            num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
            if num_labels <= 1:
                continue

            # Find largest coherent blob (label 0 is background)
            areas = stats[1:, cv2.CC_STAT_AREA]
            if areas.size == 0:
                continue
            best_idx = int(np.argmax(areas)) + 1
            comp_area = int(stats[best_idx, cv2.CC_STAT_AREA])
            if comp_area < min_px:
                continue

            area_frac = comp_area / roi_area
            if area_frac > float(spec.get("max_area_frac", 0.55)):
                continue

            comp_mask = labels == best_idx
            area_score = clamp(area_frac / 0.25, 0.0, 1.0)

            if key == "black":
                blob_v = float(v_ch[comp_mask].mean())
                outside = ~comp_mask
                if not np.any(outside):
                    continue
                surround_v = float(v_ch[outside].mean())
                contrast = surround_v - blob_v
                if contrast < float(spec.get("min_contrast_v", 42.0)):
                    continue
                quality_score = clamp((contrast - 30.0) / 110.0, 0.0, 1.0)
                score = 0.65 * quality_score + 0.35 * area_score
            else:
                mean_s = float(s_ch[comp_mask].mean())
                sat_score = clamp((mean_s - 60.0) / 175.0, 0.0, 1.0)
                score = 0.55 * sat_score + 0.45 * area_score

            if score >= self.min_confidence:
                scores[key] = round(float(score), 4)
                best_details[key] = {
                    "color": key,
                    "display_name": spec["display_name"],
                    "slot_id": int(spec["slot_id"]),
                    "confidence": round(float(score), 4),
                    "area_frac": round(float(area_frac), 4),
                }

        if not scores:
            return None

        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        winner_key, winner_score = ranked[0]
        if len(ranked) > 1:
            runner_score = ranked[1][1]
            if (winner_score - runner_score) < 0.06 and winner_score < 0.65:
                return None

        result = dict(best_details[winner_key])
        result["scores"] = scores
        return result

    def calibrate_from_crop(self, color_name: str, crop: Any) -> Optional[dict[str, Any]]:
        """Adapt HSV/contrast thresholds for ``color_name`` from a live chicken crop."""
        key = normalize_color_key(color_name)
        if key not in DEFAULT_COLOR_SPECS:
            return None
        roi = extract_back_roi(crop)
        if roi is None:
            return None

        try:
            import cv2  # noqa: PLC0415

            hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        except Exception:
            return None

        h_ch = hsv[:, :, 0]
        s_ch = hsv[:, :, 1]
        v_ch = hsv[:, :, 2]

        if key == "black":
            dark_mask = v_ch <= 85
            if int(np.count_nonzero(dark_mask)) < self.min_pixels:
                return None
            med_v = int(np.median(v_ch[dark_mask]))
            med_s = int(np.median(s_ch[dark_mask]))
            override = {
                "max_v": min(85, max(35, med_v + 22)),
                "max_s": min(125, max(75, med_s + 30)),
                "min_contrast_v": 35.0,
            }
        else:
            sat_mask = (s_ch >= 75) & (v_ch >= 45)
            if int(np.count_nonzero(sat_mask)) < self.min_pixels:
                return None
            hues = h_ch[sat_mask]
            sats = s_ch[sat_mask]
            vals = v_ch[sat_mask]
            med_h = int(np.median(hues))
            med_s = int(np.median(sats))
            med_v = int(np.median(vals))
            lo = med_h - 14
            hi = med_h + 14
            if lo < 0:
                hue_ranges = [(0, hi), (180 + lo, 180)]
            elif hi > 180:
                hue_ranges = [(lo, 180), (0, hi - 180)]
            else:
                hue_ranges = [(lo, hi)]
            override = {
                "hue_ranges": hue_ranges,
                "min_s": max(55, med_s - 45),
                "min_v": max(35, med_v - 45),
            }

        with self._lock:
            self._config.setdefault("custom_overrides", {})[key] = override
            if key not in self._config.get("enabled_colors", []):
                self._config.setdefault("enabled_colors", []).append(key)
            self.save()
        return {"color": key, "slot_id": DEFAULT_COLOR_SPECS[key]["slot_id"], "override": override}

    def clear_calibration(self, color_name: Optional[str] = None) -> None:
        with self._lock:
            if color_name is None:
                self._config["custom_overrides"] = {}
            else:
                key = normalize_color_key(color_name)
                if key:
                    self._config.get("custom_overrides", {}).pop(key, None)
            self.save()
