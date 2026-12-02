"""Scale-invariant chicken appearance signatures.

The audit found that the existing ``extract_chicken_appearance`` profiler was
never fed a real crop (``c_crop = None``). This module provides the signature
used by the persistent identity registry. It deliberately excludes raw pixel
area so the same bird is not rejected merely for walking closer to the camera.

Vector layout (12 floats, each 0..1):
    [luminance, saturation, hue0..hue7, texture_contrast, aspect]
"""

from __future__ import annotations

from typing import Any, Iterable, Optional, Sequence

import numpy as np

VECTOR_LENGTH = 12
WEIGHTS = np.array(
    [0.30, 0.30] + [0.025] * 8 + [0.10, 0.10],
    dtype=np.float32,
)
if len(WEIGHTS) != VECTOR_LENGTH:  # pragma: no cover - guard against edits
    raise ValueError("appearance weights must match the signature length")


def _clip01(value: float) -> float:
    return float(max(0.0, min(1.0, value)))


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

    return {"vector": vector.astype(np.float32), "quality": quality}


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
    """Weighted L1 distance in 0..1. Lower is more similar."""
    a = as_vector(first)
    b = as_vector(second)
    if a is None or b is None:
        return 1.0
    return float(np.sum(WEIGHTS * np.abs(a - b)))


def mean_signature(signatures: Iterable[Any]) -> Optional[dict]:
    vectors = [as_vector(item) for item in signatures]
    vectors = [item for item in vectors if item is not None]
    if not vectors:
        return None
    stacked = np.vstack(vectors)
    return {
        "vector": stacked.mean(axis=0).astype(np.float32),
        "quality": float(np.mean([1.0] * len(vectors))),
        "samples": len(vectors),
    }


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
