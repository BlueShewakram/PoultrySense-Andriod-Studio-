"""Scale- and lighting-resilient chicken appearance & visual characteristic profiler.

Provides:
1. Compatible 12-float signature vector ``[luminance, saturation, hue0..hue7, texture_contrast, aspect]``.
2. Lighting-invariant chromaticity + multi-region plumage descriptor (``chroma_vector``)
   so recognition survives brightness shifts, shadows, and viewing-angle changes.
3. Automatic visible plumage characteristic extraction (dominant color, pattern,
   human-readable summary) with zero manual color input.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional, Sequence

import numpy as np

VECTOR_LENGTH = 12
CHROMA_VECTOR_LENGTH = 14
WEIGHTS = np.array(
    [0.30, 0.30] + [0.025] * 8 + [0.10, 0.10],
    dtype=np.float32,
)
CHROMA_WEIGHTS = np.array(
    [0.20, 0.20, 0.14] + [0.045] * 8 + [0.033, 0.033, 0.034],
    dtype=np.float32,
)
if len(WEIGHTS) != VECTOR_LENGTH:  # pragma: no cover - guard against edits
    raise ValueError("appearance weights must match the signature length")
if len(CHROMA_WEIGHTS) != CHROMA_VECTOR_LENGTH:  # pragma: no cover - guard against edits
    raise ValueError("chroma weights must match the chroma vector length")


def _clip01(value: float) -> float:
    return float(max(0.0, min(1.0, value)))


def _torso_roi(crop: Any):
    """Return central torso crop to reduce background, comb, and foot contamination."""
    height, width = crop.shape[:2]
    if height < 32 or width < 32:
        return crop
    y1 = max(0, int(round(height * 0.14)))
    y2 = min(height, int(round(height * 0.84)))
    x1 = max(0, int(round(width * 0.14)))
    x2 = min(width, int(round(width * 0.86)))
    if (y2 - y1) < 16 or (x2 - x1) < 16:
        return crop
    return crop[y1:y2, x1:x2]


def describe_visual_characteristics(crop: Any, box: Optional[Sequence[float]] = None) -> Optional[dict]:
    """Automatically extract visible plumage color & pattern characteristics from a crop."""
    if crop is None:
        return None
    try:
        if getattr(crop, "size", 0) == 0:
            return None
        height, width = crop.shape[:2]
    except Exception:
        return None
    if height < 16 or width < 16:
        return None

    try:
        import cv2  # noqa: PLC0415 - lazy on purpose

        roi = _torso_roi(crop)
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        lab = cv2.cvtColor(roi, cv2.COLOR_BGR2LAB)

        l_ch = lab[:, :, 0].astype(np.float32)
        a_ch = lab[:, :, 1].astype(np.float32)
        b_ch = lab[:, :, 2].astype(np.float32)
        h_ch = hsv[:, :, 0].astype(np.float32)
        s_ch = hsv[:, :, 1].astype(np.float32)
        v_ch = hsv[:, :, 2].astype(np.float32)

        med_l = float(np.median(l_ch))
        med_a = float(np.median(a_ch))
        med_b = float(np.median(b_ch))
        med_s = float(np.median(s_ch))
        med_v = float(np.median(v_ch))

        sat_mask = s_ch >= 42.0
        sat_frac = float(np.mean(sat_mask))
        dark_frac = float(np.mean(l_ch < 75.0))
        bright_frac = float(np.mean(l_ch > 180.0))

        # Classify visible plumage color automatically from LAB + HSV
        if sat_frac < 0.28 or med_s < 42.0:
            if med_l >= 190.0:
                primary = "White"
            elif med_l >= 150.0:
                primary = "Cream" if med_b >= 134.0 else "Light Grey"
            elif med_l >= 85.0:
                primary = "Grey"
            else:
                primary = "Black"
        else:
            sat_hues = h_ch[sat_mask] if np.any(sat_mask) else h_ch.reshape(-1)
            # Circular-safe median for red wrap-around
            rad = sat_hues * (2.0 * np.pi / 180.0)
            mean_angle = float(np.arctan2(np.mean(np.sin(rad)), np.mean(np.cos(rad))))
            if mean_angle < 0:
                mean_angle += 2.0 * np.pi
            dom_h = mean_angle * (180.0 / (2.0 * np.pi))

            if dom_h < 11.0 or dom_h >= 165.0:
                primary = "Red-Brown" if med_l < 155.0 else "Reddish"
            elif dom_h < 22.0:
                primary = "Brown" if med_l < 140.0 else "Golden"
            elif dom_h < 38.0:
                primary = "Golden" if med_l >= 120.0 else "Brown"
            elif med_b > 134.0:
                primary = "Brown" if med_l < 130.0 else "Buff"
            else:
                primary = "Dark" if med_l < 95.0 else "Grey-Brown"

        l_std = float(np.std(l_ch))
        if bright_frac >= 0.20 and dark_frac >= 0.20:
            pattern = "Bicolor"
        elif l_std >= 38.0 or (sat_frac >= 0.18 and sat_frac <= 0.72 and l_std >= 26.0):
            pattern = "Speckled"
        else:
            pattern = "Solid"

        secondary = None
        if pattern in ("Bicolor", "Speckled"):
            if primary != "Black" and dark_frac >= 0.22:
                secondary = "Dark"
            elif primary != "White" and bright_frac >= 0.22:
                secondary = "White"
            elif primary not in ("Brown", "Red-Brown") and sat_frac >= 0.22 and med_b >= 134.0:
                secondary = "Brown"

        if secondary:
            summary = f"{primary}/{secondary} {pattern} Plumage"
        elif pattern != "Solid":
            summary = f"{primary} {pattern} Plumage"
        else:
            summary = f"{primary} Plumage"

        return {
            "plumage_color": primary,
            "plumage_secondary": secondary,
            "pattern": pattern,
            "summary": summary,
            "lab_l": round(med_l, 1),
            "lab_a": round(med_a, 1),
            "lab_b": round(med_b, 1),
            "saturation": round(med_s, 1),
            "brightness": round(med_v, 1),
        }
    except Exception:
        return None


def signature_from_crop(crop: Any, box: Optional[Sequence[float]] = None) -> Optional[dict]:
    """Build a signature from a BGR chicken crop.

    Returns ``None`` when the crop is too small or unusable. OpenCV is
    imported lazily so the pure-data tests do not need a display stack.
    """
    if crop is None:
        return None
    try:
        if getattr(crop, "size", 0) == 0:
            return None
        height, width = crop.shape[:2]
    except Exception:
        return None
    if height < 24 or width < 24:
        return None

    try:
        import cv2  # noqa: PLC0415 - lazy on purpose

        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        lab = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB)
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)

        lum = _clip01(float(lab[:, :, 0].mean()) / 255.0)
        sat = _clip01(float(hsv[:, :, 1].mean()) / 255.0)

        # Weight the hue histogram by saturation so a white bird (undefined
        # hue at low saturation) keeps a stable, near-empty hue profile.
        mask = (hsv[:, :, 1] >= 30).astype(np.uint8) * 255
        hist = cv2.calcHist([hsv], [0], mask, [8], [0, 180]).astype(np.float32).reshape(-1)
        total = float(hist.sum())
        if total > 0.0:
            hist = hist / total
        else:
            hist = np.zeros(8, dtype=np.float32)

        small = cv2.resize(gray, (16, 16), interpolation=cv2.INTER_AREA).astype(np.float32)
        texture = _clip01(float(small.std()) / 64.0)

        # Lighting- & angle-resilient torso chromaticity + spatial contrast signature
        torso = _torso_roi(crop)
        t_hsv = cv2.cvtColor(torso, cv2.COLOR_BGR2HSV)
        t_lab = cv2.cvtColor(torso, cv2.COLOR_BGR2LAB)
        t_gray = cv2.cvtColor(torso, cv2.COLOR_BGR2GRAY).astype(np.float32)
        norm_a = _clip01(float(np.median(t_lab[:, :, 1])) / 255.0)
        norm_b = _clip01(float(np.median(t_lab[:, :, 2])) / 255.0)
        sat_rel = _clip01(float(np.median(t_hsv[:, :, 1])) / 255.0)
        t_mask = (t_hsv[:, :, 1] >= 30).astype(np.uint8) * 255
        t_hist = cv2.calcHist([t_hsv], [0], t_mask, [8], [0, 180]).astype(np.float32).reshape(-1)
        t_total = float(t_hist.sum())
        if t_total > 0.0:
            t_hist = t_hist / t_total
        else:
            t_hist = np.zeros(8, dtype=np.float32)
        # Split torso vertically into 3 lighting-normalized bands (mean-subtracted contrast)
        t_small = cv2.resize(t_gray, (12, 12), interpolation=cv2.INTER_AREA)
        t_norm = t_small - float(t_small.mean())
        band_stds = [
            _clip01(float(t_norm[0:4, :].std()) / 48.0),
            _clip01(float(t_norm[4:8, :].std()) / 48.0),
            _clip01(float(t_norm[8:12, :].std()) / 48.0),
        ]
        chroma_vector = np.concatenate(
            [
                np.array([norm_a, norm_b, sat_rel], dtype=np.float32),
                t_hist.astype(np.float32),
                np.array(band_stds, dtype=np.float32),
            ]
        )
        characteristics = describe_visual_characteristics(crop, box)
    except Exception:
        return None

    aspect = 1.0
    if box is not None and len(box) >= 4:
        bw = max(1.0, float(box[2]) - float(box[0]))
        bh = max(1.0, float(box[3]) - float(box[1]))
        aspect = bw / bh
    aspect_norm = _clip01(aspect / 3.0)

    vector = np.concatenate(
        [np.array([lum, sat], dtype=np.float32), hist, np.array([texture, aspect_norm], dtype=np.float32)]
    )
    quality = _clip01(min(width, height) / 48.0)

    result = {
        "vector": vector.astype(np.float32),
        "chroma_vector": chroma_vector.astype(np.float32),
        "quality": quality,
    }
    if characteristics is not None:
        result["characteristics"] = characteristics
    return result


def as_chroma_vector(signature: Any) -> Optional[np.ndarray]:
    if not isinstance(signature, dict):
        return None
    vec = signature.get("chroma_vector")
    if vec is None:
        return None
    array = np.asarray(vec, dtype=np.float32).reshape(-1)
    if array.size != CHROMA_VECTOR_LENGTH:
        return None
    return np.clip(array, 0.0, 1.0)


def as_vector(signature: Any) -> Optional[np.ndarray]:
    """Accept either a full signature dict or a raw sequence."""
    if signature is None:
        return None
    vector = signature.get("vector") if isinstance(signature, dict) else signature
    if vector is None:
        return None
    array = np.asarray(vector, dtype=np.float32).reshape(-1)
    if array.size != VECTOR_LENGTH:
        return None
    return np.clip(array, 0.0, 1.0)


def distance(first: Any, second: Any) -> float:
    """Weighted L1 distance in 0..1. Blends lighting-invariant chroma when present."""
    a = as_vector(first)
    b = as_vector(second)
    if a is None or b is None:
        return 1.0
    base_dist = float(np.sum(WEIGHTS * np.abs(a - b)))
    ca = as_chroma_vector(first)
    cb = as_chroma_vector(second)
    if ca is not None and cb is not None:
        chroma_dist = float(np.sum(CHROMA_WEIGHTS * np.abs(ca - cb)))
        return float(0.45 * base_dist + 0.55 * chroma_dist)
    return base_dist


def mean_signature(signatures: Iterable[Any]) -> Optional[dict]:
    items = list(signatures)
    vectors = [as_vector(item) for item in items]
    vectors = [item for item in vectors if item is not None]
    if not vectors:
        return None
    stacked = np.vstack(vectors)
    res = {
        "vector": stacked.mean(axis=0).astype(np.float32),
        "quality": float(np.mean([1.0] * len(vectors))),
        "samples": len(vectors),
    }
    chromas = [as_chroma_vector(item) for item in items]
    chromas = [c for c in chromas if c is not None]
    if chromas:
        res["chroma_vector"] = np.vstack(chromas).mean(axis=0).astype(np.float32)
    return res


def signatures_from_images(paths: Iterable[str], box: Optional[Sequence[float]] = None) -> list:
    """Load image files and return one signature per readable image."""
    import cv2  # noqa: PLC0415 - lazy on purpose

    result = []
    for path in paths:
        try:
            image = cv2.imread(str(path))
            if image is None:
                continue
            signature = signature_from_crop(image, box)
            if signature is not None:
                result.append(signature)
        except Exception:
            continue
    return result
