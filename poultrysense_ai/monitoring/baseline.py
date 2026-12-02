"""Rolling seven-day, per-identity behavior baselines.

Only clean days are absorbed. A day is clean when the bird was reliably
identified, had valid observation coverage, finished Healthy, and did not
accumulate a meaningful amount of abnormal time. Confirmed abnormal behavior
therefore never becomes the new normal.
"""

from __future__ import annotations

import threading
import time
from typing import Optional

from .storage import JsonStore, clamp

BEHAVIOR_KEYS = ("walk", "peck", "stand", "rest", "recumbent")


class BaselineManager:
    def __init__(
        self,
        store: JsonStore,
        *,
        window_days: int = 7,
        min_days: int = 2,
        min_coverage: float = 0.15,
        max_anomaly_sec: float = 30.0,
        min_samples: int = 5,
    ):
        self.store = store
        self.window_days = max(1, int(window_days))
        self.min_days = max(1, int(min_days))
        self.min_coverage = clamp(float(min_coverage), 0.0, 1.0)
        self.max_anomaly_sec = max(0.0, float(max_anomaly_sec))
        self.min_samples = max(1, int(min_samples))
        self._lock = threading.RLock()
        self._data = self._default()
        self._load()

    @staticmethod
    def _default() -> dict:
        return {"schema": 1, "baselines": {}}

    def _load(self) -> None:
        data = self.store.load()
        if not isinstance(data, dict):
            data = self._default()
        data.setdefault("schema", 1)
        if not isinstance(data.get("baselines"), dict):
            data["baselines"] = {}
        self._data = data

    def save(self) -> None:
        with self._lock:
            self.store.save(self._data)

    # ------------------------------------------------------------------ eligibility
    def ineligibility_reason(self, record: dict) -> Optional[str]:
        if not record:
            return "no_record"
        if not record.get("identity_reliable", False):
            return "identity_uncertain"
        if not record.get("coverage_valid", False):
            return "low_coverage"
        day_status = record.get("day_status") or record.get("final_state")
        if day_status != "Healthy":
            return f"abnormal_day:{day_status}"
        if float(record.get("anomaly_duration_sec", 0.0)) > self.max_anomaly_sec:
            return "abnormal_duration"
        if int(record.get("sample_count", 0)) < self.min_samples:
            return "too_few_samples"
        return None

    def is_eligible(self, record: dict) -> bool:
        return self.ineligibility_reason(record) is None

    # --------------------------------------------------------------------- updates
    def add_day(self, identity_id: str, record: dict) -> dict:
        timestamp = float(record.get("ended_at") or time.time())
        reason = self.ineligibility_reason(record)
        with self._lock:
            if reason is not None:
                return {"accepted": False, "reason": reason, "clean_days": self._clean_days(identity_id)}
            baseline = self._data["baselines"].setdefault(
                identity_id,
                {"days": [], "aggregate": {}, "clean_days": 0, "updated_at": 0.0, "trusted": False},
            )
            day_entry = {
                "day_key": record.get("day_key", ""),
                "batch_id": record.get("batch_id", ""),
                "day_number": int(record.get("day_number", 0) or 0),
                "recorded_at": timestamp,
                "coverage": float(record.get("coverage", 0.0)),
                "sample_count": int(record.get("sample_count", 0)),
                "behavior_pct": dict(record.get("behavior_pct", {})),
                "avg_motion": float(record.get("avg_motion", 0.0)),
                "isolation_pct": float(record.get("isolation_pct", 0.0)),
            }
            days = [day for day in baseline.get("days", []) if day.get("day_key") != day_entry["day_key"]]
            days.append(day_entry)
            baseline["days"] = days[-self.window_days :]
            baseline["aggregate"] = self._aggregate(baseline["days"])
            baseline["clean_days"] = len(baseline["days"])
            baseline["trusted"] = baseline["clean_days"] >= self.min_days
            baseline["updated_at"] = timestamp
            self.save()
            return {
                "accepted": True,
                "reason": "clean_day",
                "clean_days": baseline["clean_days"],
                "trusted": baseline["trusted"],
            }

    def _clean_days(self, identity_id: str) -> int:
        baseline = self._data["baselines"].get(identity_id)
        return int(baseline.get("clean_days", 0)) if baseline else 0

    @staticmethod
    def _aggregate(days: list) -> dict:
        if not days:
            return {}
        weights = [max(1.0, float(day.get("sample_count", 0) or 0)) for day in days]
        total_weight = sum(weights)

        def weighted(key: str, nested: bool = False) -> float:
            if nested:
                return round(
                    sum(float(day.get("behavior_pct", {}).get(key, 0.0)) * weight for day, weight in zip(days, weights))
                    / total_weight,
                    1,
                )
            return round(
                sum(float(day.get(key, 0.0)) * weight for day, weight in zip(days, weights)) / total_weight,
                2,
            )

        return {
            **{key: weighted(key, nested=True) for key in BEHAVIOR_KEYS},
            "avg_motion": weighted("avg_motion"),
            "isolation_pct": weighted("isolation_pct"),
            "coverage": weighted("coverage"),
            "days_used": len(days),
        }

    # ------------------------------------------------------------------- comparison
    def get(self, identity_id: str) -> Optional[dict]:
        with self._lock:
            baseline = self._data["baselines"].get(identity_id)
            return dict(baseline) if baseline else None

    def all(self) -> dict:
        with self._lock:
            return {identity_id: dict(value) for identity_id, value in self._data["baselines"].items()}

    def compare(self, identity_id: str, record: dict) -> dict:
        baseline = self.get(identity_id)
        if not record or not record.get("coverage_valid", False):
            return {"ready": False, "reason": "low_coverage", "verdict": "Insufficient Data"}
        if baseline is None or not baseline.get("trusted") or not baseline.get("aggregate"):
            clean_days = int(baseline.get("clean_days", 0)) if baseline else 0
            return {
                "ready": False,
                "reason": "insufficient_baseline",
                "clean_days": clean_days,
                "min_days": self.min_days,
                "verdict": "Insufficient Baseline",
            }

        aggregate = baseline["aggregate"]
        base_active = float(aggregate.get("walk", 0.0)) + float(aggregate.get("peck", 0.0))
        today_active = float(record.get("active_pct", 0.0))
        activity_drop = round(base_active - today_active, 1)
        recumbent_rise = round(float(record.get("behavior_pct", {}).get("recumbent", 0.0)) - float(aggregate.get("recumbent", 0.0)), 1)
        isolation_rise = round(float(record.get("isolation_pct", 0.0)) - float(aggregate.get("isolation_pct", 0.0)), 1)

        if activity_drop >= 20.0 or recumbent_rise >= 15.0 or isolation_rise >= 25.0:
            verdict = "Needs Attention"
        elif activity_drop >= 10.0 or recumbent_rise >= 8.0:
            verdict = "Monitor"
        else:
            verdict = "Healthy"

        return {
            "ready": True,
            "verdict": verdict,
            "clean_days": int(baseline.get("clean_days", 0)),
            "baseline_active_pct": round(base_active, 1),
            "today_active_pct": round(today_active, 1),
            "activity_drop": activity_drop,
            "recumbent_rise": recumbent_rise,
            "isolation_rise": isolation_rise,
            "baseline": dict(aggregate),
        }
