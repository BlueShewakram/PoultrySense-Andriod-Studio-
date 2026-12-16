"""Daily behavior aggregation with explicit observation coverage.

The audit found ``BEHAVIOR_HISTORY_SAMPLE_SEC = 999.0``: the live 3-minute
history was effectively never refreshed. This aggregator samples on a
configurable interval (2 s by default), keeps the video loop free, and
produces a daily record whose percentages always carry a coverage number.
"""

from __future__ import annotations

import copy
import threading
import time
from typing import Optional

from .storage import clamp

BEHAVIOR_KEYS = ("walk", "peck", "stand", "rest", "recumbent")
EATING_BEHAVIORS = frozenset({"eating", "eat", "feed", "feeding"})
DRINKING_BEHAVIORS = frozenset({"drinking", "drink"})
ABNORMAL_TIERS = ("Suspicious", "High Concern")


class DailyBehaviorAggregator:
    def __init__(
        self,
        *,
        sample_interval_sec: float = 2.0,
        min_coverage: float = 0.15,
    ):
        self.sample_interval_sec = max(0.25, float(sample_interval_sec))
        self.min_coverage = clamp(float(min_coverage), 0.0, 1.0)
        self._lock = threading.RLock()
        self._day: Optional[dict] = None

    # ------------------------------------------------------------------ lifecycle
    def start_day(
        self,
        batch_id: str,
        day_number: int,
        *,
        started_at: Optional[float] = None,
        duration_hours: float = 4.0,
        date_key: str = "",
    ) -> dict:
        with self._lock:
            self._day = {
                "batch_id": str(batch_id or "batch_default"),
                "day_number": int(day_number or 1),
                "date_key": str(date_key or ""),
                "started_at": float(started_at if started_at is not None else time.time()),
                "duration_hours": float(duration_hours or 4.0),
                "identities": {},
                "unresolved_samples": 0,
            }
            return dict(self._day)

    def active_day(self) -> Optional[dict]:
        with self._lock:
            return dict(self._day) if self._day else None

    def snapshot(self) -> Optional[dict]:
        """Deep copy of the live day, safe to persist for restart recovery."""
        with self._lock:
            return copy.deepcopy(self._day) if self._day else None

    def restore(self, snapshot: Optional[dict]) -> bool:
        if not isinstance(snapshot, dict):
            return False
        if not isinstance(snapshot.get("identities"), dict):
            return False
        with self._lock:
            self._day = copy.deepcopy(snapshot)
            return True

    def discard_day(self) -> None:
        with self._lock:
            self._day = None

    # ------------------------------------------------------------------- sampling
    def sample(
        self,
        identity_id: str,
        *,
        behavior: str,
        motion: float,
        is_isolated: bool,
        anomaly_tier: str,
        timestamp: Optional[float] = None,
        identity_confidence: float = 1.0,
        identity_reliable: bool = True,
    ) -> bool:
        """Record one observation. Returns True when it was aggregated.

        Calls inside the sampling interval still refresh ``last_seen`` so an
        alert can tell the difference between "seen but not sampled" and
        "not seen at all".
        """
        timestamp = float(timestamp if timestamp is not None else time.time())
        with self._lock:
            if self._day is None:
                return False
            record = self._day["identities"].get(identity_id)
            if record is None:
                record = {
                    "identity_id": identity_id,
                    "first_seen": timestamp,
                    "last_seen": timestamp,
                    "last_sample_at": 0.0,
                    "observed_sec": 0.0,
                    "sample_count": 0,
                    "behavior_counts": {key: 0 for key in BEHAVIOR_KEYS},
                    "eating_samples": 0,
                    "drinking_samples": 0,
                    "eating_duration_sec": 0.0,
                    "drinking_duration_sec": 0.0,
                    "eating_events": 0,
                    "drinking_events": 0,
                    "in_eating_bout": False,
                    "in_drinking_bout": False,
                    "motion_sum": 0.0,
                    "isolation_samples": 0,
                    "isolation_duration_sec": 0.0,
                    "inactivity_samples": 0,
                    "inactivity_duration_sec": 0.0,
                    "inactivity_periods_count": 0,
                    "current_inactivity_sec": 0.0,
                    "max_inactivity_sec": 0.0,
                    "in_inactivity_bout": False,
                    "tier_counts": {"Normal": 0, "Monitor": 0, "Suspicious": 0, "High Concern": 0},
                    "anomaly_duration_sec": 0.0,
                    "monitor_duration_sec": 0.0,
                    "baseline_anomaly": False,
                    "identity_confidence": float(identity_confidence),
                    "identity_reliable": bool(identity_reliable),
                    "last_tier": "Normal",
                }
                self._day["identities"][identity_id] = record

            record["last_seen"] = timestamp
            record["identity_confidence"] = float(identity_confidence)
            record["identity_reliable"] = bool(identity_reliable)

            if timestamp - float(record["last_sample_at"]) < self.sample_interval_sec:
                return False

            if record["last_sample_at"] <= 0.0:
                delta = self.sample_interval_sec
            else:
                delta = timestamp - float(record["last_sample_at"])
                delta = min(delta, self.sample_interval_sec * 2.5)
            delta = max(0.0, float(delta))

            raw_behavior = (behavior or "stand").strip().lower()
            is_eating = raw_behavior in EATING_BEHAVIORS
            is_drinking = raw_behavior in DRINKING_BEHAVIORS
            if is_eating or is_drinking:
                behavior = "peck"
            elif raw_behavior in ("resting", "sleep", "sleeping", "sit", "sitting", "recumbent"):
                behavior = "rest"
            elif raw_behavior not in BEHAVIOR_KEYS:
                behavior = "stand"
            else:
                behavior = raw_behavior
            tier = anomaly_tier if anomaly_tier in record["tier_counts"] else "Normal"

            record["last_sample_at"] = timestamp
            record["observed_sec"] = float(record["observed_sec"]) + delta
            record["sample_count"] = int(record["sample_count"]) + 1
            record["behavior_counts"][behavior] += 1
            if is_eating:
                record["eating_samples"] = int(record.get("eating_samples", 0)) + 1
                record["eating_duration_sec"] = float(record.get("eating_duration_sec", 0.0)) + delta
                if not record.get("in_eating_bout", False):
                    record["in_eating_bout"] = True
                    record["eating_events"] = int(record.get("eating_events", 0)) + 1
            else:
                record["in_eating_bout"] = False
            if is_drinking:
                record["drinking_samples"] = int(record.get("drinking_samples", 0)) + 1
                record["drinking_duration_sec"] = float(record.get("drinking_duration_sec", 0.0)) + delta
                if not record.get("in_drinking_bout", False):
                    record["in_drinking_bout"] = True
                    record["drinking_events"] = int(record.get("drinking_events", 0)) + 1
            else:
                record["in_drinking_bout"] = False
            motion_val = float(motion or 0.0)
            record["motion_sum"] = float(record["motion_sum"]) + motion_val
            if is_isolated:
                record["isolation_samples"] = int(record["isolation_samples"]) + 1
                record["isolation_duration_sec"] = float(record.get("isolation_duration_sec", 0.0)) + delta
            is_inactive = (motion_val < 1.6) or (behavior in ("rest", "recumbent"))
            if is_inactive:
                record["inactivity_samples"] = int(record.get("inactivity_samples", 0)) + 1
                record["inactivity_duration_sec"] = float(record.get("inactivity_duration_sec", 0.0)) + delta
                cur_inact = float(record.get("current_inactivity_sec", 0.0)) + delta
                record["current_inactivity_sec"] = cur_inact
                if cur_inact > float(record.get("max_inactivity_sec", 0.0)):
                    record["max_inactivity_sec"] = cur_inact
                if not record.get("in_inactivity_bout", False):
                    record["in_inactivity_bout"] = True
                    record["inactivity_periods_count"] = int(record.get("inactivity_periods_count", 0)) + 1
            else:
                record["current_inactivity_sec"] = 0.0
                record["in_inactivity_bout"] = False
            record["tier_counts"][tier] += 1
            if tier in ABNORMAL_TIERS:
                record["anomaly_duration_sec"] = float(record["anomaly_duration_sec"]) + delta
            if tier == "Monitor":
                record["monitor_duration_sec"] = float(record["monitor_duration_sec"]) + delta
            record["last_tier"] = tier
            return True

    def note_unresolved(self, timestamp: Optional[float] = None) -> None:
        with self._lock:
            if self._day is not None:
                self._day["unresolved_samples"] = int(self._day["unresolved_samples"]) + 1

    # --------------------------------------------------------------------- finish
    def finish_day(
        self,
        *,
        ended_at: Optional[float] = None,
        status_transitions: Optional[dict] = None,
        final_states: Optional[dict] = None,
    ) -> dict:
        """Finalize and return the day record, then clear the active day."""
        ended_at = float(ended_at if ended_at is not None else time.time())
        status_transitions = status_transitions or {}
        final_states = final_states or {}
        with self._lock:
            if self._day is None:
                return {
                    "day_key": "",
                    "batch_id": "",
                    "day_number": 0,
                    "scan_duration_sec": 0.0,
                    "identities": {},
                    "unresolved_samples": 0,
                }

            day = self._day
            scan_duration = max(1.0, ended_at - float(day["started_at"]))
            records = {}
            for identity_id, record in day["identities"].items():
                sample_count = int(record["sample_count"])
                counts = record["behavior_counts"]
                behavior_pct = {
                    key: round((counts.get(key, 0) / sample_count) * 100.0, 1) if sample_count else 0.0
                    for key in BEHAVIOR_KEYS
                }
                coverage = clamp(float(record["observed_sec"]) / scan_duration, 0.0, 1.0)
                records[identity_id] = {
                    "identity_id": identity_id,
                    "first_seen": round(float(record["first_seen"]), 3),
                    "last_seen": round(float(record["last_seen"]), 3),
                    "observed_sec": round(float(record["observed_sec"]), 1),
                    "coverage": round(coverage, 3),
                    "coverage_valid": coverage >= self.min_coverage,
                    "sample_count": sample_count,
                    "behavior_pct": behavior_pct,
                    "eating_samples": int(record.get("eating_samples", 0)),
                    "drinking_samples": int(record.get("drinking_samples", 0)),
                    "eating_pct": round(
                        (int(record.get("eating_samples", 0)) / sample_count) * 100.0, 1
                    ) if sample_count else 0.0,
                    "drinking_pct": round(
                        (int(record.get("drinking_samples", 0)) / sample_count) * 100.0, 1
                    ) if sample_count else 0.0,
                    "eating_duration_sec": round(float(record.get("eating_duration_sec", 0.0)), 1),
                    "drinking_duration_sec": round(float(record.get("drinking_duration_sec", 0.0)), 1),
                    "eating_events": int(record.get("eating_events", 0)),
                    "drinking_events": int(record.get("drinking_events", 0)),
                    "active_pct": round(behavior_pct.get("walk", 0.0) + behavior_pct.get("peck", 0.0), 1),
                    "rest_lying_pct": round(behavior_pct.get("rest", 0.0) + behavior_pct.get("recumbent", 0.0), 1),
                    "avg_motion": round(float(record["motion_sum"]) / sample_count, 2) if sample_count else 0.0,
                    "isolation_pct": round(
                        (int(record["isolation_samples"]) / sample_count) * 100.0, 1
                    ) if sample_count else 0.0,
                    "anomaly_counts": dict(record["tier_counts"]),
                    "isolation_duration_sec": round(float(record.get("isolation_duration_sec", 0.0)), 1),
                    "inactivity_pct": round(
                        (int(record.get("inactivity_samples", 0)) / sample_count) * 100.0, 1
                    ) if sample_count else 0.0,
                    "inactivity_duration_sec": round(float(record.get("inactivity_duration_sec", 0.0)), 1),
                    "inactivity_periods_count": int(record.get("inactivity_periods_count", 0)),
                    "max_inactivity_sec": round(float(record.get("max_inactivity_sec", 0.0)), 1),
                    "baseline_anomaly": bool(record.get("baseline_anomaly", False)),
                    "anomaly_duration_sec": round(float(record["anomaly_duration_sec"]), 1),
                    "monitor_duration_sec": round(float(record["monitor_duration_sec"]), 1),
                    "identity_confidence": round(float(record["identity_confidence"]), 3),
                    "identity_reliable": bool(record["identity_reliable"]),
                    "status_transitions": list(status_transitions.get(identity_id, [])),
                    "final_state": final_states.get(identity_id, "Healthy"),
                }

            result = {
                "day_key": f"{day['batch_id']}:day_{int(day['day_number'])}",
                "date_key": day.get("date_key", ""),
                "batch_id": day["batch_id"],
                "day_number": int(day["day_number"]),
                "started_at": round(float(day["started_at"]), 3),
                "ended_at": round(ended_at, 3),
                "scan_duration_sec": round(scan_duration, 1),
                "duration_hours": round(scan_duration / 3600.0, 2),
                "identities": records,
                "unresolved_samples": int(day["unresolved_samples"]),
            }
            self._day = None
            return result
