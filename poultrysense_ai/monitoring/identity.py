"""Persistent chicken identities with automatic visual color assignment.

Tracker IDs are ephemeral. A persistent identity (``chicken_0001`` / Chicken #1)
is backed by an appearance + lighting-invariant chromaticity profile and a small
viewpoint gallery on disk/Firebase, so the same bird keeps its original Chicken ID
and automatically assigned visual identification color across sessions and days.

Strict 1-to-1 exclusivity prevents two birds in the same view from sharing an ID.
When recognition confidence is insufficient or ambiguous, observations are marked
as uncertain rather than silently creating duplicate IDs or contaminating
behavioral baselines.
"""

from __future__ import annotations

import copy
import os
import re
import threading
import time
from typing import Any, Iterable, Optional

import numpy as np

from . import appearance
from .color_tag import (
    DEFAULT_COLOR_SPECS,
    MAX_CHICKENS,
    UNPAINTED_COLOR_KEY,
    UNPAINTED_SLOT_ID,
    normalize_color_key,
    slot_for_color,
)
from .storage import JsonStore, clamp

# High-contrast visual identification colors assigned automatically per Chicken ID (#1, #2, ...)
AUTO_ID_PALETTE: tuple[tuple[str, str], ...] = (
    ("Crimson", "#EF4444"),
    ("Ocean Blue", "#2563EB"),
    ("Emerald", "#10B981"),
    ("Amber", "#F59E0B"),
    ("Violet", "#8B5CF6"),
    ("Rose", "#EC4899"),
    ("Cyan", "#06B6D4"),
    ("Indigo", "#4F46E5"),
    ("Lime", "#65A30D"),
    ("Tangerine", "#EA580C"),
    ("Teal", "#0D9488"),
    ("Magenta", "#C026D3"),
)


def assign_visual_color_for_number(chicken_number: int) -> tuple[str, str]:
    """Deterministically assign a distinct visual identification color for Chicken #N."""
    idx = max(0, int(chicken_number) - 1) % len(AUTO_ID_PALETTE)
    return AUTO_ID_PALETTE[idx]


def _extract_chicken_number(identity_id: str, record: Optional[dict] = None) -> int:
    if isinstance(record, dict):
        num = record.get("chicken_number")
        if isinstance(num, int) and num > 0:
            return num
        slot = record.get("slot_id")
        if isinstance(slot, int) and slot > 0:
            return slot
    m = re.search(r"(\d+)$", str(identity_id or ""))
    if m:
        val = int(m.group(1))
        if val > 0:
            return val
    return 1


class IdentityRegistry:
    def __init__(
        self,
        store: JsonStore,
        *,
        match_threshold: float = 0.28,
        novelty_threshold: float = 0.34,
        margin: float = 0.06,
        min_quality: float = 0.15,
        reliable_samples: int = 5,
        reliable_confidence: float = 0.60,
    ):
        self.store = store
        self.match_threshold = float(match_threshold)
        self.novelty_threshold = max(float(novelty_threshold), self.match_threshold)
        self.margin = float(margin)
        self.min_quality = float(min_quality)
        self.reliable_samples = int(reliable_samples)
        self.reliable_confidence = float(reliable_confidence)
        self._lock = threading.RLock()
        self._bindings: dict[int, str] = {}
        self._raw_bindings: dict[int, str] = {}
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
                if vector is None and not record.get("color_tag"):
                    continue
                sig_dict = record.get("signature") if isinstance(record.get("signature"), dict) else {}
                chroma = appearance.as_chroma_vector(sig_dict)
                if vector is not None:
                    normalized_sig = {
                        "vector": vector.tolist(),
                        "quality": float(record.get("quality", 0.5)),
                    }
                    if chroma is not None:
                        normalized_sig["chroma_vector"] = chroma.tolist()
                    record["signature"] = normalized_sig
                else:
                    record["signature"] = {
                        "vector": np.zeros(appearance.VECTOR_LENGTH, dtype=np.float32).tolist(),
                        "quality": 0.0,
                    }
                record.setdefault("identity_id", identity_id)
                chicken_num = _extract_chicken_number(identity_id, record)
                record["chicken_number"] = chicken_num
                record.setdefault("label", f"Chicken #{chicken_num}")
                color_name, color_hex = assign_visual_color_for_number(chicken_num)
                record.setdefault("assigned_color_name", color_name)
                record.setdefault("assigned_color_hex", color_hex)
                record.setdefault("visual_characteristics", {})
                record.setdefault("gallery", [])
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
            self._raw_bindings.clear()
            self._display_decisions.clear()

    def forget_display(self, display_id: int) -> None:
        """Drop one tracker binding, e.g. when a display slot is recycled.

        The persistent identity itself is untouched; the next crop must
        resolve again from appearance instead of inheriting the old bird.
        """
        with self._lock:
            self._bindings.pop(int(display_id), None)
            self._display_decisions.pop(int(display_id), None)

    def forget_raw_track(self, raw_id: int) -> None:
        with self._lock:
            self._raw_bindings.pop(int(raw_id), None)

    def _signature_distance(self, sig_or_vec: Any, record: dict) -> float:
        """Minimum appearance distance against primary signature and viewpoint gallery."""
        best = appearance.distance(sig_or_vec, record.get("signature"))
        for item in record.get("gallery") or ():
            d = appearance.distance(sig_or_vec, item)
            if d < best:
                best = d
        return best

    def _update_gallery_and_characteristics(self, record: dict, signature: Any) -> None:
        if not isinstance(signature, dict):
            return
        chars = signature.get("characteristics")
        if isinstance(chars, dict) and chars.get("summary"):
            existing_chars = record.get("visual_characteristics") or {}
            # Keep rich plumage summary; smooth numeric LAB stats when available
            updated = dict(chars)
            if isinstance(existing_chars, dict) and existing_chars.get("lab_l") is not None and chars.get("lab_l") is not None:
                for k in ("lab_l", "lab_a", "lab_b", "saturation", "brightness"):
                    if k in existing_chars and k in chars:
                        updated[k] = round(0.8 * float(existing_chars[k]) + 0.2 * float(chars[k]), 1)
            record["visual_characteristics"] = updated

        vec = appearance.as_vector(signature)
        if vec is None:
            return
        chroma = appearance.as_chroma_vector(signature)
        gallery = list(record.get("gallery") or [])
        # Only add a new gallery exemplar if it differs meaningfully from existing ones
        min_g_dist = min(
            [appearance.distance(signature, g) for g in gallery] + [appearance.distance(signature, record.get("signature"))]
        )
        if min_g_dist >= 0.08 or len(gallery) < 2:
            entry = {"vector": vec.tolist()}
            if chroma is not None:
                entry["chroma_vector"] = chroma.tolist()
            if len(gallery) >= 4:
                gallery.pop(0)
            gallery.append(entry)
            record["gallery"] = gallery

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
        color_tag: Optional[str] = None,
        color_confidence: float = 0.0,
        allow_create: bool = True,
    ) -> dict:
        """Map a tracker display ID to a persistent identity.

        When ``color_tag`` is present (a confirmed back-paint color or explicit
        unpainted slot), resolution is deterministic by color across sessions and
        restarts. Otherwise falls back to bound/appearance matching.
        """
        timestamp = float(timestamp if timestamp is not None else time.time())
        display_id = int(display_id)
        vector = appearance.as_vector(signature)
        quality = float(signature.get("quality", 0.0)) if isinstance(signature, dict) else 0.0
        color_key = normalize_color_key(color_tag)

        with self._lock:
            if color_key is not None:
                return self._resolve_by_color(
                    display_id,
                    color_key,
                    vector,
                    quality,
                    timestamp,
                    color_confidence=float(color_confidence or 0.85),
                )

            bound_id = self._bindings.get(display_id)
            if bound_id is not None and bound_id in self._data["identities"]:
                return self._resolve_bound(display_id, bound_id, vector, quality, timestamp)

            if vector is None or quality < self.min_quality:
                self._display_decisions[display_id] = "no_appearance"
                return self._result(None, "no_appearance", 0.0, uncertain=True)

            match = self._match(signature if isinstance(signature, dict) else vector)
            if match["decision"] == "matched":
                identity_id = match["identity_id"]
                self._bind(display_id, identity_id)
                self._apply_observation(identity_id, signature if isinstance(signature, dict) else vector, match["distance"], timestamp)
                return self._result(identity_id, "matched", match["confidence"])

            if match["decision"] == "ambiguous":
                if not allow_create or len(self._data["identities"]) >= MAX_CHICKENS:
                    return self._result(None, "ambiguous", match.get("confidence", 0.0), uncertain=True)
                identity_id = self._create_identity(signature if isinstance(signature, dict) else vector, timestamp, verified=False, label=None)
                self._bind(display_id, identity_id)
                return self._result(identity_id, "ambiguous_new_identity", 0.35)

            if not allow_create or len(self._data["identities"]) >= MAX_CHICKENS:
                return self._result(None, "no_match", 0.0, uncertain=True)
            identity_id = self._create_identity(signature if isinstance(signature, dict) else vector, timestamp, verified=False, label=None)
            self._bind(display_id, identity_id)
            return self._result(identity_id, "new_identity", 0.5)

    def resolve_frame_identities(
        self,
        observations: list[dict],
        timestamp: Optional[float] = None,
        *,
        allow_auto_register: bool = True,
        min_register_quality: float = 0.28,
        min_register_hits: int = 3,
        max_identities: int = 10,
    ) -> dict[int, dict]:
        """Resolve all visible detections in a frame with strict 1-to-1 ID exclusivity.

        Each item in ``observations`` carries ``raw_id``, ``signature`` (or ``None``),
        and optional ``hit_streak`` (consecutive frames seen).
        Returns ``{raw_id: result_dict}`` where ``uncertain=True`` whenever confidence
        is insufficient or ambiguous rather than creating duplicate IDs or swapping birds.
        """
        timestamp = float(timestamp if timestamp is not None else time.time())
        results: dict[int, dict] = {}
        if not observations:
            return results

        with self._lock:
            used_identities: set[str] = set()
            unbound: list[dict] = []

            # Phase 0: A confirmed back-paint color is the strongest identity
            # signal. The paint mark is physically fixed to one bird, so it
            # resolves the persistent ID (and its colour) even while the
            # tracker keeps recycling raw IDs as the chicken moves.
            color_claims: dict[str, list[tuple[float, int, dict]]] = {}
            for obs in observations:
                color_key = normalize_color_key(obs.get("color_tag"))
                if color_key is None or color_key == UNPAINTED_COLOR_KEY:
                    continue
                color_claims.setdefault(color_key, []).append(
                    (float(obs.get("color_confidence", 0.0) or 0.0), int(obs["raw_id"]), obs)
                )
            color_resolved_raw: set[int] = set()
            for color_key, claimants in color_claims.items():
                claimants.sort(key=lambda item: item[0], reverse=True)
                best_conf, raw_id, obs = claimants[0]
                # Two detections claiming the same colour cannot both be right.
                # When the confidences are close, let appearance/arbitration
                # decide instead of duplicating the colour identity.
                if len(claimants) > 1 and (best_conf - claimants[1][0]) < 0.05:
                    continue
                sig = obs.get("signature")
                res = self._resolve_by_color(
                    raw_id,
                    color_key,
                    appearance.as_vector(sig),
                    float(sig.get("quality", 0.0)) if isinstance(sig, dict) else 0.0,
                    timestamp,
                    color_confidence=best_conf or 0.85,
                    bind_display=False,
                )
                self._raw_bindings[raw_id] = res["identity_id"]
                used_identities.add(res["identity_id"])
                color_resolved_raw.add(raw_id)
                results[raw_id] = res

            if color_resolved_raw:
                observations = [
                    obs for obs in observations if int(obs["raw_id"]) not in color_resolved_raw
                ]

            # Phase 1: Keep valid existing raw-track bindings in 1-to-1 fashion
            for obs in observations:
                raw_id = int(obs["raw_id"])
                sig = obs.get("signature")
                vec = appearance.as_vector(sig)
                qual = float(sig.get("quality", 0.0)) if isinstance(sig, dict) else 0.0
                bound_id = self._raw_bindings.get(raw_id)

                if bound_id and bound_id in self._data["identities"] and bound_id not in used_identities:
                    rec = self._data["identities"][bound_id]
                    if vec is None or qual < self.min_quality:
                        used_identities.add(bound_id)
                        results[raw_id] = self._result(
                            bound_id,
                            "bound_low_quality",
                            float(rec.get("confidence", 0.5)),
                            uncertain=False,
                        )
                        continue
                    dist = self._signature_distance(sig, rec)
                    # Check if another unbound identity is a much stronger match (ID switch guard)
                    better = self._match(sig, exclude_ids=used_identities)
                    if (
                        better.get("decision") == "matched"
                        and better.get("identity_id") != bound_id
                        and better.get("distance", 1.0) + self.margin < dist
                    ):
                        unbound.append(obs)
                        self._raw_bindings.pop(raw_id, None)
                        continue

                    if dist <= self.novelty_threshold:
                        used_identities.add(bound_id)
                        self._apply_observation(bound_id, sig, dist, timestamp)
                        conf = clamp(1.0 - dist / (2.0 * self.match_threshold), 0.35, 0.99)
                        results[raw_id] = self._result(bound_id, "bound_confirmed", conf, uncertain=False)
                        continue

                    # Appearance diverged sharply from the bound bird — re-resolve below
                    self._raw_bindings.pop(raw_id, None)

                unbound.append(obs)

            # Phase 2: Global greedy 1-to-1 matching against remaining registered identities
            candidate_pairs: list[tuple[float, int, str, float]] = []
            obs_by_raw = {int(obs["raw_id"]): obs for obs in unbound}
            per_raw_ranked: dict[int, list[tuple[float, str]]] = {}

            for obs in unbound:
                raw_id = int(obs["raw_id"])
                sig = obs.get("signature")
                vec = appearance.as_vector(sig)
                qual = float(sig.get("quality", 0.0)) if isinstance(sig, dict) else 0.0
                if vec is None or qual < self.min_quality:
                    per_raw_ranked[raw_id] = []
                    continue
                ranked = sorted(
                    (self._signature_distance(sig, rec), iid)
                    for iid, rec in self._data["identities"].items()
                    if iid not in used_identities
                )
                per_raw_ranked[raw_id] = ranked
                for idx, (dist, iid) in enumerate(ranked):
                    if dist <= self.match_threshold:
                        second = ranked[1][0] if len(ranked) > 1 else 1.0
                        margin_ok = (len(ranked) == 1) or ((second - dist) >= self.margin)
                        if margin_ok or idx == 0:
                            candidate_pairs.append((dist, raw_id, iid, second - dist))

            candidate_pairs.sort(key=lambda item: item[0])
            matched_raw: set[int] = set()
            for dist, raw_id, iid, gap in candidate_pairs:
                if raw_id in matched_raw or iid in used_identities:
                    continue
                ranked = per_raw_ranked.get(raw_id, [])
                # Reject ambiguous match when two available registered identities are within margin
                available_after = [d for d, other_id in ranked if other_id != iid and other_id not in used_identities]
                if available_after and (available_after[0] - dist) < self.margin:
                    continue
                obs = obs_by_raw[raw_id]
                sig = obs["signature"]
                used_identities.add(iid)
                matched_raw.add(raw_id)
                self._raw_bindings[raw_id] = iid
                self._apply_observation(iid, sig, dist, timestamp)
                conf = clamp(1.0 - dist / max(0.05, self.match_threshold), 0.55, 0.99)
                results[raw_id] = self._result(iid, "matched", conf, uncertain=False)

            # Phase 3: Remaining unbound detections — either clearly novel new chicken OR uncertain!
            for obs in unbound:
                raw_id = int(obs["raw_id"])
                if raw_id in matched_raw:
                    continue
                sig = obs.get("signature")
                vec = appearance.as_vector(sig)
                qual = float(sig.get("quality", 0.0)) if isinstance(sig, dict) else 0.0
                hits = int(obs.get("hit_streak", 1) or 1)
                ranked = per_raw_ranked.get(raw_id, [])

                if vec is None or qual < self.min_quality:
                    results[raw_id] = self._result(
                        None,
                        "uncertain_low_quality",
                        0.0,
                        uncertain=True,
                        characteristics=sig.get("characteristics") if isinstance(sig, dict) else None,
                    )
                    continue

                best_dist = ranked[0][0] if ranked else 1.0
                best_id = ranked[0][1] if ranked else None
                best_label = self._data["identities"][best_id].get("label") if best_id else None

                # If an observation is moderately close to an existing registered chicken,
                # or ambiguous between registered chickens, flag as UNCERTAIN instead of
                # inventing a duplicate ID or assigning the wrong chicken.
                in_ambiguous_band = bool(ranked) and (best_dist <= self.novelty_threshold)
                # When capacity exists, an ambiguous track still gets auto-registered as a
                # new chicken after enough consecutive hits. Without this, two same-breed
                # unpainted chickens (e.g. #1 and #2) can never both be confirmed: the
                # second bird stays "confirming ID" forever because it is always within
                # the ambiguous band of the first. Requiring double the hits for ambiguous
                # cases gives the classifier extra frames to disambiguate before creating
                # the new identity.
                can_register_new = (
                    allow_auto_register
                    and len(self._data["identities"]) < max_identities
                    and qual >= min_register_quality
                    and hits >= min_register_hits
                    and (not in_ambiguous_band or hits >= min_register_hits * 2)
                )

                if can_register_new:
                    new_id = self._create_identity(sig, timestamp, verified=True, label=None)
                    used_identities.add(new_id)
                    self._raw_bindings[raw_id] = new_id
                    results[raw_id] = self._result(new_id, "new_identity", clamp(qual, 0.60, 0.90), uncertain=False)
                else:
                    conf_est = clamp(1.0 - best_dist / max(0.05, self.novelty_threshold), 0.10, 0.49) if best_id else 0.25
                    res = self._result(
                        None,
                        "uncertain_identity",
                        conf_est,
                        uncertain=True,
                        characteristics=sig.get("characteristics") if isinstance(sig, dict) else None,
                    )
                    if best_id is not None:
                        res["candidate_identity_id"] = best_id
                        res["candidate_label"] = best_label
                    results[raw_id] = res

            return results

    def confirm_uncertain_identity(
        self,
        raw_id: Optional[int],
        *,
        target_identity_id: Optional[str] = None,
        confirm_new: bool = False,
        signature: Optional[Any] = None,
        timestamp: Optional[float] = None,
    ) -> dict:
        """Manually confirm an uncertain detection as an existing Chicken #N or a new chicken."""
        timestamp = float(timestamp if timestamp is not None else time.time())
        with self._lock:
            if target_identity_id and target_identity_id in self._data["identities"]:
                if signature is not None:
                    self._apply_observation(target_identity_id, signature, 0.05, timestamp)
                if raw_id is not None:
                    self._raw_bindings[int(raw_id)] = target_identity_id
                return self._result(target_identity_id, "verified_match", 0.95, uncertain=False)
            if confirm_new and signature is not None:
                new_id = self._create_identity(signature, timestamp, verified=True, label=None)
                if raw_id is not None:
                    self._raw_bindings[int(raw_id)] = new_id
                return self._result(new_id, "verified_new_identity", 0.90, uncertain=False)
            return self._result(None, "verification_failed", 0.0, uncertain=True)

    def export_profiles(self) -> dict[str, dict]:
        """Return deep copy of persisted chicken profiles for Firebase RTDB sync."""
        with self._lock:
            return copy.deepcopy(self._data.get("identities", {}))

    def import_profiles(self, profiles: Optional[dict]) -> int:
        """Merge persisted profiles from Firebase RTDB into local registry."""
        if not isinstance(profiles, dict):
            return 0
        imported = 0
        with self._lock:
            max_num = int(self._data.get("next_index", 1)) - 1
            ordered_items = sorted(
                profiles.items(),
                key=lambda kv: (
                    0 if (str(kv[0]).startswith("color_") or (isinstance(kv[1], dict) and kv[1].get("color_tag"))) else 1,
                    str(kv[0]),
                ),
            )
            for iid, rec in ordered_items:
                if not isinstance(rec, dict):
                    continue
                is_color_profile = str(iid).startswith("color_") or bool(rec.get("color_tag"))
                if not is_color_profile and iid not in self._data["identities"] and len(self._data["identities"]) >= MAX_CHICKENS:
                    continue
                vec = appearance.as_vector(rec.get("signature"))
                if vec is None:
                    continue
                chicken_num = _extract_chicken_number(iid, rec)
                max_num = max(max_num, chicken_num)
                existing = self._data["identities"].get(iid)
                if existing is None or int(rec.get("sample_count", 0) or 0) > int(existing.get("sample_count", 0) or 0):
                    clean = copy.deepcopy(rec)
                    clean["identity_id"] = iid
                    clean["chicken_number"] = chicken_num
                    color_key = normalize_color_key(rec.get("color_tag") or (str(iid)[6:] if str(iid).startswith("color_") else None))
                    if color_key == UNPAINTED_COLOR_KEY:
                        clean.setdefault("label", f"Unpainted #{chicken_num}")
                        clean["assigned_color_name"] = "Unpainted"
                        clean["assigned_color_hex"] = "#64748B"
                    elif color_key in DEFAULT_COLOR_SPECS:
                        spec = DEFAULT_COLOR_SPECS[color_key]
                        c_name = spec.get("display_name", color_key.title())
                        clean.setdefault("label", f"{c_name} #{chicken_num}")
                        clean["assigned_color_name"] = c_name
                        clean["assigned_color_hex"] = spec.get("hex", "#10B981")
                    else:
                        clean.setdefault("label", f"Chicken #{chicken_num}")
                        c_name, c_hex = assign_visual_color_for_number(chicken_num)
                        clean.setdefault("assigned_color_name", c_name)
                        clean.setdefault("assigned_color_hex", c_hex)
                    clean.setdefault("visual_characteristics", {})
                    clean.setdefault("gallery", [])
                    self._data["identities"][iid] = clean
                    imported += 1
            self._data["next_index"] = max(int(self._data.get("next_index", 1)), max_num + 1)
            if imported:
                self.save()
        return imported

    def _resolve_by_color(
        self,
        display_id: int,
        color_key: str,
        vector: Optional[np.ndarray],
        quality: float,
        timestamp: float,
        *,
        color_confidence: float = 0.85,
        bind_display: bool = True,
    ) -> dict:
        existing_id = next(
            (
                iid
                for iid, rec in self._data["identities"].items()
                if rec.get("color_tag") == color_key
            ),
            None,
        )
        slot_id = slot_for_color(color_key) or UNPAINTED_SLOT_ID
        if color_key == UNPAINTED_COLOR_KEY:
            display_label = f"Unpainted #{slot_id}"
            color_display_name = "Unpainted"
            color_hex = "#64748B"
        else:
            spec = DEFAULT_COLOR_SPECS.get(color_key, {})
            color_display_name = spec.get("display_name", color_key.title())
            color_hex = spec.get("hex", "#10B981")
            display_label = f"{color_display_name} #{slot_id}"

        conf = clamp(float(color_confidence), 0.55, 0.99)
        if existing_id is None:
            identity_id = f"color_{color_key}"
            if identity_id in self._data["identities"]:
                identity_id = self._next_identity_id()
            sig_vec = (
                vector.tolist()
                if vector is not None
                else np.zeros(appearance.VECTOR_LENGTH, dtype=np.float32).tolist()
            )
            self._data["identities"][identity_id] = {
                "identity_id": identity_id,
                "chicken_number": int(slot_id),
                "label": display_label,
                "color_tag": color_key,
                "slot_id": slot_id,
                "assigned_color_name": color_display_name,
                "assigned_color_hex": color_hex,
                "visual_characteristics": {},
                "gallery": [],
                "verified": True,
                "auto_created": False,
                "created_at": timestamp,
                "last_seen": timestamp,
                "sample_count": 1,
                "confidence": conf,
                "signature": {"vector": sig_vec, "quality": max(0.5, quality)},
                "quality": max(0.5, quality),
            }
            self.save()
            decision = "color_enrolled"
        else:
            identity_id = existing_id
            record = self._data["identities"][identity_id]
            record["chicken_number"] = int(slot_id)
            record["label"] = display_label
            record["slot_id"] = slot_id
            record["assigned_color_name"] = color_display_name
            record["assigned_color_hex"] = color_hex
            record.setdefault("visual_characteristics", {})
            record.setdefault("gallery", [])
            record["verified"] = True
            if vector is not None and quality >= self.min_quality:
                old = appearance.as_vector(record.get("signature"))
                if old is not None and float(np.sum(np.abs(old))) > 0.0:
                    record["signature"]["vector"] = (0.90 * old + 0.10 * vector).astype(np.float32).tolist()
                else:
                    record["signature"] = {"vector": vector.tolist(), "quality": quality}
            record["sample_count"] = int(record.get("sample_count", 0)) + 1
            prev_conf = float(record.get("confidence", conf))
            record["confidence"] = round(max(prev_conf, conf), 4)
            record["last_seen"] = timestamp
            self.save()
            decision = "color_matched"

        if bind_display:
            self._bind(display_id, identity_id)
            self._display_decisions[display_id] = decision
        return self._result(identity_id, decision, conf)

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

    def _match(self, signature_or_vec: Any, *, exclude_ids: Optional[set[str]] = None) -> dict:
        identities = self._data["identities"]
        if not identities:
            return {"decision": "no_match"}
        excluded = exclude_ids or set()
        ranked = sorted(
            (
                self._signature_distance(signature_or_vec, record),
                identity_id,
            )
            for identity_id, record in identities.items()
            if identity_id not in excluded
        )
        if not ranked:
            return {"decision": "no_match"}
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
        signature_or_vec: Any,
        timestamp: float,
        *,
        verified: bool,
        label: Optional[str],
    ) -> str:
        identity_id = self._next_identity_id()
        chicken_number = _extract_chicken_number(identity_id)
        next_label = label or f"Chicken #{chicken_number}"
        color_name, color_hex = assign_visual_color_for_number(chicken_number)
        vector = appearance.as_vector(signature_or_vec)
        if vector is None:
            vector = np.zeros(appearance.VECTOR_LENGTH, dtype=np.float32)
        chroma = appearance.as_chroma_vector(signature_or_vec)
        sig_payload: dict[str, Any] = {"vector": vector.tolist(), "quality": 1.0}
        if chroma is not None:
            sig_payload["chroma_vector"] = chroma.tolist()
        chars = signature_or_vec.get("characteristics") if isinstance(signature_or_vec, dict) else None
        gallery_entry: dict[str, Any] = {"vector": vector.tolist()}
        if chroma is not None:
            gallery_entry["chroma_vector"] = chroma.tolist()

        self._data["identities"][identity_id] = {
            "identity_id": identity_id,
            "chicken_number": chicken_number,
            "label": next_label,
            "assigned_color_name": color_name,
            "assigned_color_hex": color_hex,
            "visual_characteristics": dict(chars) if isinstance(chars, dict) else {},
            "gallery": [gallery_entry],
            "verified": bool(verified),
            "auto_created": not verified,
            "created_at": timestamp,
            "last_seen": timestamp,
            "sample_count": 1,
            "confidence": 0.50 if not verified else 0.78,
            "signature": sig_payload,
            "quality": 1.0,
        }
        self.save()
        return identity_id

    def _apply_observation(
        self,
        identity_id: str,
        signature_or_vec: Any,
        dist: float,
        timestamp: float,
    ) -> None:
        record = self._data["identities"].get(identity_id)
        if record is None:
            return
        vector = appearance.as_vector(signature_or_vec)
        signature = record["signature"]
        old = appearance.as_vector(signature)
        if old is not None and vector is not None:
            # Slow EMA: a single bad frame cannot rewrite a trusted signature.
            signature["vector"] = (0.90 * old + 0.10 * vector).astype(np.float32).tolist()
        chroma = appearance.as_chroma_vector(signature_or_vec)
        old_chroma = appearance.as_chroma_vector(signature)
        if chroma is not None:
            if old_chroma is not None:
                signature["chroma_vector"] = (0.90 * old_chroma + 0.10 * chroma).astype(np.float32).tolist()
            else:
                signature["chroma_vector"] = chroma.tolist()
        self._update_gallery_and_characteristics(record, signature_or_vec)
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

    def _result(
        self,
        identity_id: Optional[str],
        decision: str,
        confidence: float,
        *,
        uncertain: bool = False,
        characteristics: Optional[dict] = None,
    ) -> dict:
        record = self._data["identities"].get(identity_id) if identity_id else None
        verified = bool(record.get("verified", False)) if record else False
        sample_count = int(record.get("sample_count", 0)) if record else 0
        stored_confidence = float(record.get("confidence", 0.0)) if record else 0.0
        reliable = bool(
            not uncertain
            and record
            and (
                verified
                or (
                    sample_count >= self.reliable_samples
                    and stored_confidence >= self.reliable_confidence
                )
            )
        )
        chicken_number = record.get("chicken_number") if record else None
        visual_chars = (
            dict(record.get("visual_characteristics") or {})
            if record
            else (dict(characteristics) if isinstance(characteristics, dict) else {})
        )
        return {
            "identity_id": identity_id,
            "chicken_number": chicken_number,
            "label": record.get("label") if record else None,
            "assigned_color_name": record.get("assigned_color_name") if record else None,
            "assigned_color_hex": record.get("assigned_color_hex") if record else None,
            "visual_characteristics": visual_chars,
            "color_tag": record.get("color_tag") if record else None,
            "slot_id": record.get("slot_id") if record else None,
            "decision": decision,
            "identity_status": "uncertain" if uncertain else ("confirmed" if reliable else "verifying"),
            "uncertain": bool(uncertain),
            "confidence": round(float(confidence), 4),
            "stored_confidence": round(stored_confidence, 4),
            "verified": verified,
            "reliable": reliable,
            "sample_count": sample_count,
        }
