"""Per-identity multi-day behavior baselines (5-day collection & comparison).

During the initial collection period, each identified chicken is observed over
five consecutive healthy monitoring days to establish its individual baseline
(walking, movement, standing, resting/lying, isolation, and inactivity).
Once established, current behavior is compared against that bird's own
baseline to detect sustained or combined behavioral deviations recommending
physical inspection—never diagnosing a disease and never updating the baseline
with anomalous observations.

Comparison is day-based: all monitoring sessions of a day are merged into one
daily record, and only that completed record is compared with the multi-day
baseline. Live seconds/minutes of video are never used to diagnose an anomaly.
"""

from __future__ import annotations

import copy
import datetime as _dt
import os
import threading
import time
from typing import Optional

from .storage import JsonStore, clamp

BEHAVIOR_KEYS = ("walk", "peck", "stand", "rest", "recumbent")

DEFAULT_MIN_DAYS = 1
DEFAULT_MIN_DAY_SEC = 3600.0
# Keep a bounded trail of short/incomplete sessions for diagnostics.
MAX_INCOMPLETE_DAYS = 30

_MANILA_TZ = _dt.timezone(_dt.timedelta(hours=8))


def _to_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _date_key_from_epoch(epoch_sec: float) -> str:
    try:
        return _dt.datetime.fromtimestamp(float(epoch_sec), tz=_MANILA_TZ).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _parse_date_key(date_key: str) -> Optional[_dt.date]:
    if not date_key:
        return None
    try:
        return _dt.date.fromisoformat(str(date_key).strip())
    except ValueError:
        return None


def _day_identity_key(day: dict) -> str:
    """Stable identity for a monitoring day.

    ``date_key`` is the primary calendar-day identity; ``day_key`` alone can
    repeat when a batch/day is resumed on another calendar day.
    """
    key = str(day.get("day_key") or "").strip()
    date_key = str(day.get("date_key") or "").strip()
    if key and date_key:
        return f"{key}@{date_key}"
    if key:
        return key
    return "|".join(
        (
            str(day.get("batch_id") or ""),
            str(day.get("day_number") or ""),
            date_key,
        )
    )


def _day_sort_key(day: dict):
    return (
        str(day.get("date_key") or ""),
        int(_to_float(day.get("day_number"))),
        _to_float(day.get("recorded_at")),
    )


def _duration_ok(info: dict, min_day_sec: float) -> bool:
    """True when the day was actually monitored for the required duration."""
    return bool(info.get("seconds", 0.0) >= min_day_sec and not info.get("estimated"))


def _count_consecutive_days(days: list[dict]) -> int:
    """Return length of the trailing consecutive clean-day streak."""
    if not days:
        return 0
    if len(days) == 1:
        return 1
    streak = 1
    for i in range(len(days) - 1, 0, -1):
        prev_d = days[i - 1]
        cur_d = days[i]
        d_prev = _parse_date_key(prev_d.get("date_key", ""))
        d_cur = _parse_date_key(cur_d.get("date_key", ""))
        if d_prev is not None and d_cur is not None:
            delta_days = (d_cur - d_prev).days
            if delta_days == 1:
                streak += 1
                continue
            n_prev = int(prev_d.get("day_number", 0) or 0)
            n_cur = int(cur_d.get("day_number", 0) or 0)
            if delta_days == 0 and n_prev > 0 and (n_cur - n_prev == 1):
                streak += 1
                continue
            break
        n_prev = int(prev_d.get("day_number", 0) or 0)
        n_cur = int(cur_d.get("day_number", 0) or 0)
        if n_prev > 0 and n_cur > 0:
            if n_cur - n_prev == 1:
                streak += 1
                continue
            break
        streak += 1
    return streak


class BaselineManager:
    def __init__(
        self,
        store: JsonStore,
        *,
        window_days: int = 7,
        min_days: Optional[int] = None,
        min_coverage: float = 0.15,
        max_anomaly_sec: float = 30.0,
        min_samples: int = 5,
        min_day_sec: Optional[float] = None,
    ):
        self.store = store
        self.window_days = max(1, int(window_days))
        if min_days is None:
            min_days = int(
                _to_float(
                    os.environ.get("POULTRYSENSE_BASELINE_MIN_DAYS"),
                    DEFAULT_MIN_DAYS,
                )
            )
        self.min_days = max(1, int(min_days))
        self.min_coverage = clamp(float(min_coverage), 0.0, 1.0)
        self.max_anomaly_sec = max(0.0, float(max_anomaly_sec))
        self.min_samples = max(1, int(min_samples))
        if min_day_sec is None:
            min_day_sec = _to_float(
                os.environ.get("POULTRYSENSE_BASELINE_MIN_DAY_SEC"),
                DEFAULT_MIN_DAY_SEC,
            )
        self.min_day_sec = max(0.0, float(min_day_sec))
        self._lock = threading.RLock()
        self._data = self._default()
        self._load()

    @staticmethod
    def _default() -> dict:
        return {"schema": 1, "baselines": {}}

    # ------------------------------------------------------------------ durations
    @staticmethod
    def _duration_info(record: dict) -> dict:
        """Return the monitoring duration of a day record in seconds.

        New records carry ``scan_duration_sec``/``duration_hours``; older files
        may only carry ``started_at``/``ended_at``. A duration estimated from
        ``observed_sec / coverage`` is flagged and never counts as a valid day:
        only a real 4h+ monitoring window establishes the baseline.
        """
        record = record if isinstance(record, dict) else {}
        # Never let an estimated duration become "real" after one save/reload.
        estimated = bool(record.get("duration_estimated")) or (
            str(record.get("duration_source") or "") == "estimated_coverage"
        )
        duration = 0.0
        source = "none"
        for key in ("scan_duration_sec", "monitoring_sec", "scan_sec"):
            value = _to_float(record.get(key))
            if value > 0.0:
                duration = value
                source = key
                break
        if duration <= 0.0:
            hours = _to_float(record.get("duration_hours"))
            if hours > 0.0:
                duration = hours * 3600.0
                source = "duration_hours"
        if duration <= 0.0:
            started = _to_float(record.get("started_at"))
            ended = _to_float(record.get("ended_at"))
            if started > 0.0 and ended > started:
                duration = ended - started
                source = "started_ended"
        if duration <= 0.0:
            observed = _to_float(record.get("observed_sec"))
            coverage = _to_float(record.get("coverage"))
            if observed > 0.0 and coverage > 0.0:
                duration = observed / coverage
                source = "estimated_coverage"
                estimated = True
                estimated = True
        duration = max(0.0, duration)
        return {
            "seconds": round(duration, 1),
            "hours": round(duration / 3600.0, 2),
            "source": source,
            "estimated": estimated,
        }

    def _stamp_day(self, day: dict) -> dict:
        """Attach normalized duration fields + ``duration_valid`` to a day."""
        info = self._duration_info(day)
        day["observed_sec"] = round(_to_float(day.get("observed_sec")), 1)
        day["scan_duration_sec"] = info["seconds"]
        day["monitoring_sec"] = info["seconds"]
        day["duration_hours"] = info["hours"]
        day["duration_source"] = info["source"]
        day["duration_estimated"] = bool(info["estimated"])
        day["duration_valid"] = bool(
            info["seconds"] >= self.min_day_sec and not info["estimated"]
        )
        return day

    @staticmethod
    def _dedupe_days(days: list, *, exclude: Optional[set] = None) -> list:
        by_key = {}
        for day in days:
            if not isinstance(day, dict):
                continue
            key = _day_identity_key(day)
            if exclude and key in exclude:
                continue
            prev = by_key.get(key)
            if prev is None or _to_float(day.get("scan_duration_sec")) >= _to_float(
                prev.get("scan_duration_sec")
            ):
                by_key[key] = day
        return sorted(by_key.values(), key=_day_sort_key)

    def _recompute_totals(self, baseline: dict) -> bool:
        """Rebuild aggregate/counts/trust from the retained *valid* days.

        Trust is sticky once a baseline was genuinely established: a later
        anomalous or short day is rejected without revoking the historical
        baseline, but a legacy record that merely *claims* trust without the
        required clean days is downgraded.
        """
        days = baseline.get("days")
        if not isinstance(days, list):
            days = []
        baseline["days"] = days
        baseline["aggregate"] = self._aggregate(days) if days else {}
        baseline["clean_days"] = len(days)
        consecutive = _count_consecutive_days(days)
        baseline["consecutive_days"] = consecutive
        required = max(1, int(self.min_days))
        baseline["required_days"] = required
        established_at = _to_float(baseline.get("established_at"))
        trusted = bool(days) and (
            len(days) >= required
            or (established_at > 0.0 and len(days) >= required)
        )
        baseline["trusted"] = trusted
        baseline["baseline_status"] = "established" if trusted else "collecting"
        if trusted and established_at <= 0.0:
            baseline["established_at"] = max(
                _to_float(day.get("recorded_at")) for day in days
            )
        if not trusted:
            # A day-level verdict is only meaningful once the baseline is
            # established. Clearing it stops the live loop from surfacing an
            # old "Needs Attention" verdict for a chicken that was just seen.
            baseline["last_day_comparison"] = {}
        return trusted

    def _repair_baseline(self, baseline: dict) -> bool:
        """Normalize a persisted baseline and recompute its derived fields.

        Baseline files written by older builds (or interrupted saves) can claim
        ``trusted`` before enough clean days exist, can carry a stale
        ``last_day_comparison``, and can contain days built from only a few
        minutes of video. Re-deriving trust and splitting valid 4h+ days from
        short/incomplete sessions here prevents a fresh detection from
        inheriting an old anomaly verdict. Returns True when rewritten.
        """
        snapshot = copy.deepcopy(baseline)

        def normalize(day: dict) -> dict:
            behavior_pct = day.get("behavior_pct")
            if not isinstance(behavior_pct, dict):
                behavior_pct = {}
            for key in BEHAVIOR_KEYS:
                behavior_pct.setdefault(key, 0.0)
            day["behavior_pct"] = behavior_pct
            if not str(day.get("date_key") or "").strip():
                day["date_key"] = _date_key_from_epoch(_to_float(day.get("recorded_at")))
            day.setdefault("recorded_at", 0.0)
            return self._stamp_day(day)

        normalized: list[dict] = []
        for source in (
            baseline.get("days") if isinstance(baseline.get("days"), list) else [],
            baseline.get("incomplete_days")
            if isinstance(baseline.get("incomplete_days"), list)
            else [],
        ):
            for day in source:
                if isinstance(day, dict):
                    normalized.append(normalize(day))

        valid = [day for day in normalized if day.get("duration_valid")]
        valid = self._dedupe_days(valid)[-self.window_days :]
        valid_keys = {_day_identity_key(day) for day in valid}
        incomplete = [
            day for day in normalized if not day.get("duration_valid")
        ]
        incomplete = self._dedupe_days(incomplete, exclude=valid_keys)[
            -MAX_INCOMPLETE_DAYS:
        ]
        baseline["days"] = valid
        baseline["incomplete_days"] = incomplete
        self._recompute_totals(baseline)

        return bool(snapshot != baseline)

    def _load(self) -> None:
        data = self.store.load()
        if not isinstance(data, dict):
            data = self._default()
        data.setdefault("schema", 1)
        if not isinstance(data.get("baselines"), dict):
            data["baselines"] = {}
        repaired = False
        for identity_id, baseline in list(data["baselines"].items()):
            if not isinstance(baseline, dict):
                data["baselines"].pop(identity_id, None)
                repaired = True
                continue
            if self._repair_baseline(baseline):
                repaired = True
        self._data = data
        if repaired:
            self.save()

    def save(self) -> None:
        with self._lock:
            self.store.save(self._data)

    # ------------------------------------------------------------------ eligibility
    def ineligibility_reason(self, record: dict) -> Optional[str]:
        if not record:
            return "no_record"
        # Duration is checked first: a short session is still useful history,
        # but it is not a monitoring day and must never establish or reject a
        # baseline.
        duration = self._duration_info(record)
        if not _duration_ok(duration, self.min_day_sec):
            return "monitoring_day_incomplete"
        if not record.get("identity_reliable", False):
            return "identity_uncertain"
        if not record.get("coverage_valid", False):
            return "low_coverage"
        if record.get("baseline_anomaly", False):
            return "baseline_anomaly_detected"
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
    @staticmethod
    def _new_baseline(min_days: int) -> dict:
        return {
            "days": [],
            "incomplete_days": [],
            "aggregate": {},
            "clean_days": 0,
            "consecutive_days": 0,
            "required_days": min_days,
            "baseline_status": "collecting",
            "established_at": 0.0,
            "updated_at": 0.0,
            "trusted": False,
        }

    def add_day(self, identity_id: str, record: dict) -> dict:
        timestamp = float(record.get("ended_at") or time.time())
        comparison = record.get("baseline_comparison")
        comparison = copy.deepcopy(comparison) if isinstance(comparison, dict) else {}
        day_status = str(record.get("day_status") or record.get("final_state") or "")
        reason = self.ineligibility_reason(record)
        duration = self._duration_info(record)
        incomplete = reason == "monitoring_day_incomplete"
        with self._lock:
            existing = self._data["baselines"].get(identity_id)
            if existing is not None:
                # Keep the daily verdict even when the day is rejected: this is
                # what the live UI reports until the next completed day.
                existing["last_day_comparison"] = comparison
                existing["last_day_status"] = day_status
                existing["last_day_recorded_at"] = timestamp
                if comparison.get("ready") and comparison.get("verdict") == "Needs Attention":
                    existing["last_anomaly_at"] = timestamp

            if reason is not None and not incomplete:
                if existing is not None:
                    self.save()
                baseline = existing or {}
                return {
                    "accepted": False,
                    "reason": reason,
                    "clean_days": self._clean_days(identity_id),
                    "consecutive_days": int(baseline.get("consecutive_days", 0)),
                    "required_days": int(baseline.get("required_days", self.min_days)),
                    "baseline_status": baseline.get("baseline_status", "collecting"),
                    "trusted": bool(baseline.get("trusted", False)),
                    "monitoring_sec": duration["seconds"],
                    "duration_valid": False,
                }

            baseline = existing
            if baseline is None:
                baseline = self._new_baseline(self.min_days)
                self._data["baselines"][identity_id] = baseline
            if not isinstance(baseline.get("incomplete_days"), list):
                baseline["incomplete_days"] = []

            day_entry = self._build_day_entry(record, timestamp)
            day_key = _day_identity_key(day_entry)

            if incomplete:
                # Retain the short session as history so a farmer can see it,
                # but never count it as a monitoring day or let it age out a
                # genuinely established baseline day.
                baseline["incomplete_days"] = [
                    day
                    for day in baseline.get("incomplete_days", [])
                    if _day_identity_key(day) != day_key
                ]
                baseline["incomplete_days"].append(day_entry)
                baseline["incomplete_days"] = self._dedupe_days(
                    baseline["incomplete_days"]
                )[-MAX_INCOMPLETE_DAYS:]
                # Drop an identical day that an older build may have counted.
                baseline["days"] = [
                    day
                    for day in baseline.get("days", [])
                    if _day_identity_key(day) != day_key
                ]
                self._recompute_totals(baseline)
                baseline["updated_at"] = max(
                    _to_float(baseline.get("updated_at")), timestamp
                )
                self.save()
                return {
                    "accepted": False,
                    "reason": "monitoring_day_incomplete",
                    "clean_days": baseline["clean_days"],
                    "consecutive_days": baseline["consecutive_days"],
                    "required_days": baseline["required_days"],
                    "baseline_status": baseline["baseline_status"],
                    "trusted": bool(baseline.get("trusted", False)),
                    "monitoring_sec": duration["seconds"],
                    "duration_hours": duration["hours"],
                    "required_day_sec": self.min_day_sec,
                    "duration_valid": False,
                    "incomplete_days": len(baseline["incomplete_days"]),
                }

            baseline["incomplete_days"] = [
                day
                for day in baseline.get("incomplete_days", [])
                if _day_identity_key(day) != day_key
            ]
            days = [
                day
                for day in baseline.get("days", [])
                if _day_identity_key(day) != day_key
            ]
            days.append(day_entry)
            days = self._dedupe_days(days)[-self.window_days :]
            baseline["days"] = days
            baseline["last_day_comparison"] = comparison
            baseline["last_day_status"] = day_status
            baseline["last_day_recorded_at"] = timestamp
            baseline["updated_at"] = timestamp
            self._recompute_totals(baseline)
            if baseline["trusted"] and not _to_float(baseline.get("established_at")):
                baseline["established_at"] = timestamp
            self.save()
            return {
                "accepted": True,
                "reason": "clean_day",
                "clean_days": baseline["clean_days"],
                "consecutive_days": baseline["consecutive_days"],
                "required_days": baseline["required_days"],
                "baseline_status": baseline["baseline_status"],
                "trusted": bool(baseline.get("trusted", False)),
                "monitoring_sec": duration["seconds"],
                "duration_hours": duration["hours"],
                "duration_valid": True,
            }

    def _build_day_entry(self, record: dict, timestamp: float) -> dict:
        bpct = dict(record.get("behavior_pct", {}))
        rest_lying = float(
            record.get(
                "rest_lying_pct",
                float(bpct.get("rest", 0.0)) + float(bpct.get("recumbent", 0.0)),
            )
        )
        date_key = str(record.get("date_key") or "").strip()
        if not date_key:
            date_key = _date_key_from_epoch(timestamp)
        day_entry = {
            "day_key": record.get("day_key", ""),
            "date_key": date_key,
            "batch_id": record.get("batch_id", ""),
            "day_number": int(record.get("day_number", 0) or 0),
            "recorded_at": timestamp,
            "observed_sec": float(record.get("observed_sec", 0.0) or 0.0),
            "coverage": float(record.get("coverage", 0.0)),
            "sample_count": int(record.get("sample_count", 0)),
            "behavior_pct": bpct,
            "eating_pct": float(record.get("eating_pct", 0.0) or 0.0),
            "drinking_pct": float(record.get("drinking_pct", 0.0) or 0.0),
            "rest_lying_pct": round(rest_lying, 1),
            "avg_motion": float(record.get("avg_motion", 0.0)),
            "isolation_pct": float(record.get("isolation_pct", 0.0)),
            "isolation_duration_sec": float(record.get("isolation_duration_sec", 0.0)),
            "inactivity_pct": float(record.get("inactivity_pct", 0.0)),
            "inactivity_duration_sec": float(record.get("inactivity_duration_sec", 0.0)),
            "inactivity_periods_count": int(record.get("inactivity_periods_count", 0) or 0),
            "max_inactivity_sec": float(record.get("max_inactivity_sec", 0.0)),
        }
        # The day duration comes from the merged monitoring day, not from a
        # per-bird observation window.
        for key in ("scan_duration_sec", "monitoring_sec", "duration_hours"):
            if record.get(key) is not None:
                day_entry[key] = record.get(key)
        return self._stamp_day(day_entry)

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
            "eating_pct": round(weighted("eating_pct"), 1),
            "drinking_pct": round(weighted("drinking_pct"), 1),
            "rest_lying_pct": round(weighted("rest", nested=True) + weighted("recumbent", nested=True), 1),
            "avg_motion": weighted("avg_motion"),
            "isolation_pct": weighted("isolation_pct"),
            "isolation_duration_sec": weighted("isolation_duration_sec"),
            "inactivity_pct": weighted("inactivity_pct"),
            "inactivity_duration_sec": weighted("inactivity_duration_sec"),
            "max_inactivity_sec": weighted("max_inactivity_sec"),
            "coverage": weighted("coverage"),
            "days_used": len(days),
        }

    # ------------------------------------------------------------------- comparison
    def get(self, identity_id: str) -> Optional[dict]:
        with self._lock:
            baseline = self._data["baselines"].get(identity_id)
            return copy.deepcopy(baseline) if baseline else None

    def live_profile(self, identity_id: str) -> dict:
        """Lightweight baseline view for the live loop (no deep copy of day history)."""
        with self._lock:
            baseline = self._data["baselines"].get(identity_id)
            if not baseline:
                return {
                    "trusted": False,
                    "baseline_status": "collecting",
                    "clean_days": 0,
                    "consecutive_days": 0,
                    "required_days": self.min_days,
                    "aggregate": {},
                    "last_day": {},
                    "last_day_comparison": {},
                    "min_day_sec": self.min_day_sec,
                    "incomplete_days": 0,
                }
            days = baseline.get("days") if isinstance(baseline.get("days"), list) else []
            return {
                "trusted": bool(baseline.get("trusted", False)),
                "baseline_status": baseline.get("baseline_status", "collecting"),
                "clean_days": int(baseline.get("clean_days", 0)),
                "consecutive_days": int(baseline.get("consecutive_days", baseline.get("clean_days", 0))),
                "required_days": int(baseline.get("required_days", self.min_days)),
                "aggregate": dict(baseline.get("aggregate") or {}),
                "last_day": copy.deepcopy(days[-1]) if days else {},
                "last_day_comparison": dict(baseline.get("last_day_comparison") or {}),
                "min_day_sec": self.min_day_sec,
                "incomplete_days": len(baseline.get("incomplete_days") or []),
            }

    def all(self) -> dict:
        with self._lock:
            return {identity_id: copy.deepcopy(value) for identity_id, value in self._data["baselines"].items()}

    def export_baselines(self) -> dict:
        return self.all()

    @staticmethod
    def _richness(baseline: dict) -> tuple:
        """Ordering used to prefer the richer of two baseline records."""
        days = baseline.get("days") if isinstance(baseline.get("days"), list) else []
        incomplete = (
            baseline.get("incomplete_days")
            if isinstance(baseline.get("incomplete_days"), list)
            else []
        )
        return (
            int(_to_float(baseline.get("clean_days"))),
            len(days) + len(incomplete),
            _to_float(baseline.get("updated_at")),
        )

    def import_baselines(self, baselines: Optional[dict]) -> int:
        """Merge cloud baselines after normalizing/repairing them.

        Imported records may have been written by an older build that counted a
        few minutes as a day, or that trusted a baseline too early. Every record
        is re-validated before it is allowed to replace local state.
        """
        if not isinstance(baselines, dict):
            return 0
        imported = 0
        with self._lock:
            for iid, rec in baselines.items():
                if not isinstance(rec, dict):
                    continue
                candidate = copy.deepcopy(rec)
                if not isinstance(candidate.get("days"), list):
                    candidate["days"] = []
                if not isinstance(candidate.get("incomplete_days"), list):
                    candidate["incomplete_days"] = []
                self._repair_baseline(candidate)
                if not candidate.get("days") and not candidate.get("incomplete_days"):
                    continue
                existing = self._data["baselines"].get(iid)
                if existing is None or self._richness(candidate) > self._richness(existing):
                    self._data["baselines"][iid] = candidate
                    imported += 1
            if imported:
                self.save()
        return imported

    def backfill_durations(self, daily_records: Optional[dict]) -> int:
        """Copy real monitoring durations from daily records into old baseline days.

        Baseline files written before the 4h rule have no duration fields. The
        authoritative daily record for the same ``day_key`` does, so use it to
        document how long each historical session actually ran, then re-validate
        the record (which may move a genuinely long day back into ``days``).
        """
        if not isinstance(daily_records, dict):
            return 0
        changed = 0
        with self._lock:
            for baseline in self._data["baselines"].values():
                if not isinstance(baseline, dict):
                    continue
                dirty = False
                for bucket in ("days", "incomplete_days"):
                    for day in baseline.get(bucket) or []:
                        if not isinstance(day, dict):
                            continue
                        record = daily_records.get(day.get("day_key") or "")
                        if not isinstance(record, dict):
                            continue
                        duration = _to_float(record.get("scan_duration_sec"))
                        if duration <= 0.0:
                            duration = _to_float(record.get("duration_hours")) * 3600.0
                        if duration <= 0.0:
                            continue
                        if _to_float(day.get("scan_duration_sec")) >= duration:
                            continue
                        day["scan_duration_sec"] = round(duration, 1)
                        day["monitoring_sec"] = round(duration, 1)
                        day["duration_hours"] = round(duration / 3600.0, 2)
                        day["duration_source"] = "daily_record"
                        day["duration_estimated"] = False
                        self._stamp_day(day)
                        dirty = True
                if dirty:
                    self._repair_baseline(baseline)
                    changed += 1
            if changed:
                self.save()
        return changed

    def compare(self, identity_id: str, record: dict) -> dict:
        baseline = self.get(identity_id)
        duration = self._duration_info(record)
        clean_days = int(baseline.get("clean_days", 0)) if baseline else 0
        consec_days = int(baseline.get("consecutive_days", clean_days)) if baseline else 0
        trusted = bool(baseline.get("trusted", False)) if baseline else False
        baseline_status = (
            baseline.get("baseline_status", "collecting") if baseline else "collecting"
        )
        reliability = {
            "trusted": trusted,
            "status": "established" if trusted else "collecting",
            "clean_days": clean_days,
            "consecutive_days": consec_days,
            "required_days": self.min_days,
        }
        if not record:
            return {
                "ready": False,
                "reason": "no_record",
                "verdict": "Insufficient Data",
                "classification": "Establishing",
                "clean_days": clean_days,
                "consecutive_days": consec_days,
                "min_days": self.min_days,
                "baseline_status": baseline_status,
                "reliability": reliability,
                "explanation": "No completed monitoring day was available for comparison.",
            }
        if not _duration_ok(duration, self.min_day_sec):
            # A short session cannot be judged against a multi-day baseline:
            # behaviour over a few minutes is normal variation, not evidence.
            return {
                "ready": False,
                "reason": "monitoring_day_incomplete",
                "verdict": "Insufficient Data",
                "classification": "Establishing",
                "clean_days": clean_days,
                "consecutive_days": consec_days,
                "min_days": self.min_days,
                "baseline_status": baseline_status,
                "reliability": reliability,
                "monitoring_sec": duration["seconds"],
                "monitoring_hours": duration["hours"],
                "required_day_sec": self.min_day_sec,
                "duration_valid": False,
                "explanation": (
                    f"This monitoring session lasted {duration['hours']:.2f}h ({duration['seconds']:.0f}s); a baseline "
                    f"day requires at least {self.min_day_sec / 3600.0:.1f}h of monitoring. "
                    "The session is kept as history until enough baseline data is recorded."
                ),
            }
        if not record.get("coverage_valid", False):
            return {
                "ready": False,
                "reason": "low_coverage",
                "verdict": "Insufficient Data",
                "clean_days": clean_days,
                "consecutive_days": consec_days,
                "min_days": self.min_days,
                "baseline_status": baseline_status,
                "classification": "Establishing",
                "reliability": reliability,
                "monitoring_sec": duration["seconds"],
                "monitoring_hours": duration["hours"],
                "required_day_sec": self.min_day_sec,
                "explanation": (
                    "This monitoring day did not have enough observation coverage "
                    "for a reliable comparison. The day is preserved as history but "
                    "is not used to update or judge the established baseline."
                ),
            }
        if baseline is None or not baseline.get("trusted") or not baseline.get("aggregate"):
            clean_days = int(baseline.get("clean_days", 0)) if baseline else 0
            consec_days = int(baseline.get("consecutive_days", clean_days)) if baseline else 0
            return {
                "ready": False,
                "reason": "insufficient_baseline",
                "clean_days": clean_days,
                "consecutive_days": consec_days,
                "min_days": self.min_days,
                "baseline_status": "collecting",
                "verdict": "Insufficient Baseline",
                "classification": "Establishing",
                "reliability": {
                    "trusted": False,
                    "status": "collecting",
                    "clean_days": clean_days,
                    "consecutive_days": consec_days,
                    "required_days": self.min_days,
                },
                "explanation": (
                    f"Individual baseline still being established "
                    f"({consec_days}/{self.min_days} consecutive days). "
                    "Baseline-based anomaly classification is withheld until enough reliable days are collected."
                ),
            }

        aggregate = baseline["aggregate"]
        days = baseline.get("days") if isinstance(baseline.get("days"), list) else []
        today_bpct = record.get("behavior_pct") or {}
        today_walk = float(today_bpct.get("walk", 0.0))
        today_active = float(record.get("active_pct", today_walk + float(today_bpct.get("peck", 0.0))))
        today_motion = float(record.get("avg_motion", aggregate.get("avg_motion", 0.0)))
        today_rest_lying = float(
            record.get("rest_lying_pct", float(today_bpct.get("rest", 0.0)) + float(today_bpct.get("recumbent", 0.0)))
        )
        today_recumbent = float(today_bpct.get("recumbent", 0.0))
        today_iso = float(record.get("isolation_pct", 0.0))
        today_inact = float(record.get("inactivity_pct", 0.0))
        today_eating = float(record.get("eating_pct", 0.0))
        today_drinking = float(record.get("drinking_pct", 0.0))

        # Compare today's record against EACH stored baseline day as well as the weighted aggregate
        per_baseline_comparisons = []
        for bday in days:
            bp = bday.get("behavior_pct") or {}
            b_walk = float(bp.get("walk", 0.0))
            b_active = b_walk + float(bp.get("peck", 0.0))
            b_motion = float(bday.get("avg_motion", 0.0))
            b_rest = float(bday.get("rest_lying_pct", float(bp.get("rest", 0.0)) + float(bp.get("recumbent", 0.0))))
            b_iso = float(bday.get("isolation_pct", 0.0))
            b_inact = float(bday.get("inactivity_pct", 0.0))
            b_eat = float(bday.get("eating_pct", 0.0))
            b_drink = float(bday.get("drinking_pct", 0.0))
            per_baseline_comparisons.append({
                "day_key": bday.get("day_key", ""),
                "date_key": bday.get("date_key", ""),
                "day_number": int(bday.get("day_number", 0) or 0),
                "walk_drop": round(b_walk - today_walk, 1),
                "activity_drop": round(b_active - today_active, 1),
                "motion_drop_pct": round(((b_motion - today_motion) / max(b_motion, 0.5)) * 100.0, 1) if b_motion > 0.0 else 0.0,
                "rest_lying_rise": round(today_rest_lying - b_rest, 1),
                "isolation_rise": round(today_iso - b_iso, 1),
                "inactivity_rise": round(today_inact - b_inact, 1),
                "eating_drop_pct": round(((b_eat - today_eating) / b_eat) * 100.0, 1) if b_eat >= 5.0 else 0.0,
                "drinking_drop_pct": round(((b_drink - today_drinking) / b_drink) * 100.0, 1) if b_drink >= 5.0 else 0.0,
            })

        base_walk = float(aggregate.get("walk", 0.0))
        base_active = base_walk + float(aggregate.get("peck", 0.0))
        walk_drop = round(base_walk - today_walk, 1)
        activity_drop = round(base_active - today_active, 1)

        base_motion = float(aggregate.get("avg_motion", 0.0))
        motion_drop_pct = round(
            ((base_motion - today_motion) / max(base_motion, 0.5)) * 100.0, 1
        ) if base_motion > 0.0 else 0.0

        base_rest_lying = float(
            aggregate.get("rest_lying_pct", float(aggregate.get("rest", 0.0)) + float(aggregate.get("recumbent", 0.0)))
        )
        rest_lying_rise = round(today_rest_lying - base_rest_lying, 1)
        recumbent_rise = round(today_recumbent - float(aggregate.get("recumbent", 0.0)), 1)
        isolation_rise = round(today_iso - float(aggregate.get("isolation_pct", 0.0)), 1)
        inactivity_rise = round(today_inact - float(aggregate.get("inactivity_pct", 0.0)), 1)
        base_eat_agg = float(aggregate.get("eating_pct", 0.0))
        base_drink_agg = float(aggregate.get("drinking_pct", 0.0))
        eating_drop_pct = round(((base_eat_agg - today_eating) / base_eat_agg) * 100.0, 1) if base_eat_agg >= 5.0 else 0.0
        drinking_drop_pct = round(((base_drink_agg - today_drinking) / base_drink_agg) * 100.0, 1) if base_drink_agg >= 5.0 else 0.0

        # Also compare against the latest learned baseline day so sudden day-to-day drops aren't masked
        if per_baseline_comparisons:
            latest_cmp = per_baseline_comparisons[-1]
            walk_drop = max(walk_drop, latest_cmp["walk_drop"])
            activity_drop = max(activity_drop, latest_cmp["activity_drop"])
            motion_drop_pct = max(motion_drop_pct, latest_cmp["motion_drop_pct"])
            rest_lying_rise = max(rest_lying_rise, latest_cmp["rest_lying_rise"])
            isolation_rise = max(isolation_rise, latest_cmp["isolation_rise"])
            inactivity_rise = max(inactivity_rise, latest_cmp["inactivity_rise"])
            eating_drop_pct = max(eating_drop_pct, latest_cmp["eating_drop_pct"])
            drinking_drop_pct = max(drinking_drop_pct, latest_cmp["drinking_drop_pct"])

        deviations: list[str] = []
        if walk_drop >= 15.0 or activity_drop >= 18.0:
            deviations.append(f"reduced walking/activity (-{max(walk_drop, activity_drop):.1f}%)")
        if motion_drop_pct >= 30.0:
            deviations.append(f"lower movement level (-{motion_drop_pct:.0f}%)")
        if rest_lying_rise >= 15.0 or recumbent_rise >= 10.0:
            deviations.append(f"increased resting/lying (+{max(rest_lying_rise, recumbent_rise):.1f}%)")
        if isolation_rise >= 15.0:
            deviations.append(f"longer isolation (+{isolation_rise:.1f}%)")
        if inactivity_rise >= 18.0:
            deviations.append(f"more inactivity (+{inactivity_rise:.1f}%)")
        if eating_drop_pct >= 50.0:
            deviations.append(f"reduced feeder visits (-{eating_drop_pct:.0f}%)")
        if drinking_drop_pct >= 50.0:
            deviations.append(f"reduced waterer visits (-{drinking_drop_pct:.0f}%)")

        # Combined behavioral/movement deviations vs learned baselines
        severe_combined = (
            (activity_drop >= 35.0 and (rest_lying_rise >= 18.0 or recumbent_rise >= 18.0 or motion_drop_pct >= 45.0))
            or (len(deviations) >= 3 and activity_drop >= 25.0)
            or (isolation_rise >= 30.0 and activity_drop >= 20.0)
        )
        if severe_combined:
            verdict = "Needs Attention"
            classification = "Critical"
        elif (
            len(deviations) >= 2
            or activity_drop >= 20.0
            or motion_drop_pct >= 45.0
            or rest_lying_rise >= 20.0
            or recumbent_rise >= 15.0
            or isolation_rise >= 25.0
        ):
            verdict = "Needs Attention"
            classification = "Warning"
        elif (
            len(deviations) == 1
            or activity_drop >= 10.0
            or motion_drop_pct >= 25.0
            or rest_lying_rise >= 12.0
            or recumbent_rise >= 8.0
        ):
            verdict = "Monitor"
            classification = "Warning"
        else:
            verdict = "Healthy"
            classification = "Healthy"

        if verdict == "Needs Attention":
            detail_str = ", ".join(deviations) if deviations else f"activity drop {activity_drop:.1f}%"
            summary = (
                f"Unusual behavioral change vs. {int(baseline.get('clean_days', self.min_days))}-day baseline "
                f"({detail_str}). Physical inspection recommended."
            )
        elif verdict == "Monitor":
            detail_str = ", ".join(deviations) if deviations else f"mild activity shift (-{activity_drop:.1f}%)"
            summary = f"Mild behavioral shift vs. baseline ({detail_str}). Continue monitoring."
        else:
            summary = "Behavior consistent with established individual baseline."

        reliability = {
            "trusted": True,
            "status": "established",
            "clean_days": int(baseline.get("clean_days", 0)),
            "consecutive_days": int(baseline.get("consecutive_days", baseline.get("clean_days", 0))),
            "required_days": self.min_days,
        }
        if verdict == "Needs Attention":
            explanation = (
                f"Behavior differs from this chicken's established {reliability['consecutive_days']}-day "
                f"baseline: {', '.join(deviations) if deviations else f'activity drop {activity_drop:.1f}%'}. "
                "The combination and magnitude of deviations support physical inspection; "
                "this is not a diagnosis."
            )
        elif verdict == "Monitor":
            explanation = (
                f"A single/mild behavioral shift was measured against this chicken's own baseline: "
                f"{', '.join(deviations) if deviations else f'activity drop {activity_drop:.1f}%'}. "
                "Continue monitoring; one observation is not a Critical finding."
            )
        else:
            explanation = (
                "Current behavior is consistent with this chicken's established individual baseline. "
                "No baseline behavioral deviation was found."
            )

        return {
            "ready": True,
            "verdict": verdict,
            "classification": classification,
            "reliability": reliability,
            "baseline_status": baseline.get("baseline_status", "established"),
            "clean_days": int(baseline.get("clean_days", 0)),
            "consecutive_days": int(baseline.get("consecutive_days", baseline.get("clean_days", 0))),
            "baseline_active_pct": round(base_active, 1),
            "today_active_pct": round(today_active, 1),
            "walk_drop": walk_drop,
            "activity_drop": activity_drop,
            "motion_drop_pct": motion_drop_pct,
            "rest_lying_rise": rest_lying_rise,
            "recumbent_rise": recumbent_rise,
            "isolation_rise": isolation_rise,
            "inactivity_rise": inactivity_rise,
            "deviations": deviations,
            "per_baseline_comparisons": per_baseline_comparisons,
            "eating_drop_pct": eating_drop_pct,
            "drinking_drop_pct": drinking_drop_pct,
            "summary": summary,
            "explanation": explanation,
            "baseline": dict(aggregate),
        }
