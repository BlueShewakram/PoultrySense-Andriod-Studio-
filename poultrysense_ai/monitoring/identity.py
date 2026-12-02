"""Persistent chicken identities.

Tracker IDs (1..10) are ephemeral. A persistent identity (``chicken_0001``)
is backed by an appearance signature on disk, so the same bird can be
recognised again after a display-ID handoff, a scan restart, or a server
restart.

Ambiguity is never resolved by merging. If two identities are too close to
call, the observation is attached to a new ``unverified`` identity and the
baseline layer ignores it until it is confirmed.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Iterable, Optional

import numpy as np

from . import appearance
from .storage import JsonStore, clamp


class IdentityRegistry:
    def __init__(
        self,
        store: JsonStore,
        *,
        match_threshold: float = 0.28,
        margin: float = 0.06,
        min_quality: float = 0.15,
        reliable_samples: int = 5,
        reliable_confidence: float = 0.60,
    ):
        self.store = store
        self.match_threshold = float(match_threshold)
        self.margin = float(margin)
        self.min_quality = float(min_quality)
        self.reliable_samples = int(reliable_samples)
        self.reliable_confidence = float(reliable_confidence)
        self._lock = threading.RLock()
        self._bindings: dict[int, str] = {}
        self._display_decisions: dict[int, str] = {}
        self._data = self._default()
        self.reload()

    @staticmethod
    def _default() -> dict:
        return {"schema": 1, "next_index": 1, "identities": {}}

    def reload(self) -> None:
        with self._lock:
            data = self.store.load()
            if not isinstance(data, dict):
                data = self._default()
            data.setdefault("schema", 1)
            data.setdefault("next_index", 1)
            identities = data.get("identities")
            if not isinstance(identities, dict):
                identities = {}
            cleaned = {}
            for identity_id, record in identities.items():
                if not isinstance(record, dict):
                    continue
                vector = appearance.as_vector(record.get("signature"))
                if vector is None:
                    continue
                record["signature"] = {
                    "vector": vector.tolist(),
                    "quality": float(record.get("quality", 0.5)),
                }
                record.setdefault("identity_id", identity_id)
                record.setdefault("label", identity_id)
                record.setdefault("verified", False)
                record.setdefault("auto_created", True)
                record.setdefault("sample_count", 0)
                record.setdefault("confidence", 0.0)
                record.setdefault("created_at", time.time())
                record.setdefault("last_seen", 0.0)
                cleaned[identity_id] = record
            data["identities"] = cleaned
            try:
                data["next_index"] = max(int(data.get("next_index", 1)), 1)
            except (TypeError, ValueError):
                data["next_index"] = 1
            self._data = data

    def save(self) -> None:
        with self._lock:
            self.store.save(self._data)

    # ------------------------------------------------------------------ lookup
    def get(self, identity_id: str) -> Optional[dict]:
        with self._lock:
            record = self._data["identities"].get(identity_id)
            return dict(record) if record else None

    def list_identities(self) -> list:
        with self._lock:
            return [dict(item) for item in self._data["identities"].values()]

    def identity_for_display(self, display_id: int) -> Optional[str]:
        with self._lock:
            return self._bindings.get(int(display_id))

    def clear_session_bindings(self) -> None:
        """Forget tracker-ID bindings but keep persistent identities."""
        with self._lock:
            self._bindings.clear()
            self._display_decisions.clear()

    def forget_display(self, display_id: int) -> None:
        """Drop one tracker binding, e.g. when a display slot is recycled.

        The persistent identity itself is untouched; the next crop must
        resolve again from appearance instead of inheriting the old bird.
        """
        with self._lock:
            self._bindings.pop(int(display_id), None)
            self._display_decisions.pop(int(display_id), None)

    # --------------------------------------------------------------- enrolment
    def enroll_directory(self, root: str) -> int:
        """Create/update verified identities from ``root/<label>/*.jpg``.

        Returns the number of labels enrolled. Existing labels are refreshed
        in place, so re-running enrolment never creates duplicates.
        """
        if not root or not os.path.isdir(root):
            return 0
        label_dirs = [
            entry for entry in sorted(os.listdir(root))
            if os.path.isdir(os.path.join(root, entry))
        ]
        enrolled = 0
        for label in label_dirs:
            folder = os.path.join(root, label)
            images = [
                os.path.join(folder, name)
                for name in sorted(os.listdir(folder))
                if name.lower().endswith((".jpg", ".jpeg", ".png", ".bmp", ".webp"))
            ]
            if not images:
                continue
            mean = appearance.mean_signature(appearance.signatures_from_images(images))
            if mean is None:
                continue
            with self._lock:
                existing = next(
                    (item for item in self._data["identities"].values() if item.get("label") == label),
                    None,
                )
                if existing is None:
                    identity_id = self._next_identity_id()
                    self._data["identities"][identity_id] = {
                        "identity_id": identity_id,
                        "label": label,
                        "verified": True,
                        "auto_created": False,
                        "created_at": time.time(),
                        "last_seen": 0.0,
                        "sample_count": 0,
                        "confidence": 1.0,
                        "signature": {"vector": mean["vector"].tolist(), "quality": 1.0},
                        "quality": 1.0,
                    }
                else:
                    existing["signature"] = {"vector": mean["vector"].tolist(), "quality": 1.0}
                    existing["quality"] = 1.0
                    existing["verified"] = True
                    existing["auto_created"] = False
                    existing["confidence"] = max(float(existing.get("confidence", 0.0)), 0.99)
                enrolled += 1
        if enrolled:
            self.save()
        return enrolled

    # ----------------------------------------------------------------- resolve
    def resolve(
        self,
        display_id: int,
        signature: Optional[Any],
        timestamp: Optional[float] = None,
        *,
        allow_create: bool = True,
    ) -> dict:
        """Map a tracker display ID to a persistent identity.

        Returns a dict with ``identity_id``, ``decision``, ``confidence``,
        ``verified`` and ``reliable``. ``identity_id`` may be ``None`` when
        the crop is unusable and no binding exists.
        """
        timestamp = float(timestamp if timestamp is not None else time.time())
        display_id = int(display_id)
        vector = appearance.as_vector(signature)
        quality = float(signature.get("quality", 0.0)) if isinstance(signature, dict) else 0.0

        with self._lock:
            bound_id = self._bindings.get(display_id)
            if bound_id is not None and bound_id in self._data["identities"]:
                return self._resolve_bound(display_id, bound_id, vector, quality, timestamp)

            if vector is None or quality < self.min_quality:
                self._display_decisions[display_id] = "no_appearance"
                return self._result(None, "no_appearance", 0.0)

            match = self._match(vector)
            if match["decision"] == "matched":
                identity_id = match["identity_id"]
                self._bind(display_id, identity_id)
                self._apply_observation(identity_id, vector, match["distance"], timestamp)
                return self._result(identity_id, "matched", match["confidence"])

            if match["decision"] == "ambiguous":
                if not allow_create:
                    return self._result(None, "ambiguous", match.get("confidence", 0.0))
                identity_id = self._create_identity(vector, timestamp, verified=False, label=None)
                self._bind(display_id, identity_id)
                return self._result(identity_id, "ambiguous_new_identity", 0.35)

            if not allow_create:
                return self._result(None, "no_match", 0.0)
            identity_id = self._create_identity(vector, timestamp, verified=False, label=None)
            self._bind(display_id, identity_id)
            return self._result(identity_id, "new_identity", 0.5)

    def _resolve_bound(
        self,
        display_id: int,
        bound_id: str,
        vector: Optional[np.ndarray],
        quality: float,
        timestamp: float,
    ) -> dict:
        record = self._data["identities"][bound_id]
        if vector is None or quality < self.min_quality:
            self._display_decisions[display_id] = "bound_no_appearance"
            return self._result(bound_id, "bound_no_appearance", float(record.get("confidence", 0.0)))

        dist = appearance.distance(vector, record["signature"])
        if dist <= self.match_threshold:
            self._apply_observation(bound_id, vector, dist, timestamp)
            self._display_decisions[display_id] = "bound_confirmed"
            return self._result(bound_id, "bound_confirmed", 1.0 - dist / self.match_threshold)

        # The bound bird no longer looks like this crop. Only rebind when
        # another identity is a clear winner; otherwise keep the binding and
        # lower confidence rather than silently swapping identities.
        match = self._match(vector)
        if (
            match["decision"] == "matched"
            and match["identity_id"] != bound_id
            and match["distance"] + self.margin < dist
        ):
            new_id = match["identity_id"]
            self._bind(display_id, new_id)
            self._apply_observation(new_id, vector, match["distance"], timestamp)
            self._display_decisions[display_id] = "rebound_to_better_match"
            return self._result(new_id, "rebound_to_better_match", match["confidence"])

        confidence = float(record.get("confidence", 0.0))
        record["confidence"] = max(0.2, confidence * 0.85)
        record["last_seen"] = timestamp
        self._display_decisions[display_id] = "bound_low_appearance_confidence"
        return self._result(
            bound_id,
            "bound_low_appearance_confidence",
            min(0.49, max(0.2, 1.0 - dist / (2.0 * self.match_threshold))),
        )

    def _match(self, vector: np.ndarray) -> dict:
        identities = self._data["identities"]
        if not identities:
            return {"decision": "no_match"}
        ranked = sorted(
            (
                appearance.distance(vector, record["signature"]),
                identity_id,
            )
            for identity_id, record in identities.items()
        )
        best_distance, best_id = ranked[0]
        if best_distance > self.match_threshold:
            return {"decision": "no_match", "best_distance": best_distance}
        if len(ranked) > 1:
            second_distance = ranked[1][0]
            if (second_distance - best_distance) < self.margin:
                return {
                    "decision": "ambiguous",
                    "identity_id": best_id,
                    "distance": best_distance,
                    "confidence": 1.0 - best_distance / self.match_threshold,
                }
        return {
            "decision": "matched",
            "identity_id": best_id,
            "distance": best_distance,
            "confidence": 1.0 - best_distance / self.match_threshold,
        }

    def _create_identity(
        self,
        vector: np.ndarray,
        timestamp: float,
        *,
        verified: bool,
        label: Optional[str],
    ) -> str:
        identity_id = self._next_identity_id()
        next_label = label or f"Chicken #{int(identity_id.rsplit('_', 1)[-1])}"
        self._data["identities"][identity_id] = {
            "identity_id": identity_id,
            "label": next_label,
            "verified": bool(verified),
            "auto_created": not verified,
            "created_at": timestamp,
            "last_seen": timestamp,
            "sample_count": 1,
            "confidence": 0.50,
            "signature": {"vector": vector.tolist(), "quality": 1.0},
            "quality": 1.0,
        }
        self.save()
        return identity_id

    def _apply_observation(
        self,
        identity_id: str,
        vector: np.ndarray,
        dist: float,
        timestamp: float,
    ) -> None:
        record = self._data["identities"].get(identity_id)
        if record is None:
            return
        signature = record["signature"]
        old = appearance.as_vector(signature)
        if old is not None:
            # Slow EMA: a single bad frame cannot rewrite a trusted signature.
            signature["vector"] = (0.90 * old + 0.10 * vector).astype(np.float32).tolist()
        record["sample_count"] = int(record.get("sample_count", 0)) + 1
        observed_confidence = clamp(1.0 - dist / (2.0 * self.match_threshold), 0.0, 0.99)
        previous = float(record.get("confidence", 0.5))
        record["confidence"] = round(0.80 * previous + 0.20 * observed_confidence, 4)
        record["last_seen"] = timestamp
        self.save()

    def _bind(self, display_id: int, identity_id: str) -> None:
        self._bindings[display_id] = identity_id

    def _next_identity_id(self) -> str:
        index = int(self._data.get("next_index", 1))
        self._data["next_index"] = index + 1
        return f"chicken_{index:04d}"

    def _result(self, identity_id: Optional[str], decision: str, confidence: float) -> dict:
        record = self._data["identities"].get(identity_id) if identity_id else None
        verified = bool(record.get("verified", False)) if record else False
        sample_count = int(record.get("sample_count", 0)) if record else 0
        stored_confidence = float(record.get("confidence", 0.0)) if record else 0.0
        reliable = bool(
            record
            and (
                verified
                or (
                    sample_count >= self.reliable_samples
                    and stored_confidence >= self.reliable_confidence
                )
            )
        )
        return {
            "identity_id": identity_id,
            "label": record.get("label") if record else None,
            "decision": decision,
            "confidence": round(float(confidence), 4),
            "stored_confidence": round(stored_confidence, 4),
            "verified": verified,
            "reliable": reliable,
            "sample_count": sample_count,
        }
