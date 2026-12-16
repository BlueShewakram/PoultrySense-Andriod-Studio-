"""Orchestrates identity, daily aggregation, baselines, and alert persistence.

The server only calls ``start_scan``, ``observe`` and ``finish_scan``. Every
public method is defensive: a monitoring failure must never stop the video
loop or break ``/scan/stop``.
"""

from __future__ import annotations

import copy
import datetime as _dt
import os
import threading
import time
from typing import Optional

_MANILA_TZ = _dt.timezone(_dt.timedelta(hours=8))


def _manila_date_key(epoch_sec: float) -> str:
    return _dt.datetime.fromtimestamp(float(epoch_sec), tz=_MANILA_TZ).strftime("%Y-%m-%d")

from .alerts import AlertStateMachine, RANK
from .appearance import signature_from_crop
from .baseline import BaselineManager
from .behavior_daily import DailyBehaviorAggregator
from .color_tag import BackPaintColorDetector
from .identity import IdentityRegistry
from .storage import JsonStore


class MonitoringService:
    def __init__(
        self,
        data_dir: str,
        *,
        sample_interval_sec: float = 2.0,
        appearance_sample_sec: float = 0.75,
        enroll_dir: Optional[str] = None,
        now_fn=time.time,
        baseline_min_day_sec: Optional[float] = None,
    ):
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.now_fn = now_fn
        self.sample_interval_sec = max(0.25, float(sample_interval_sec))
        self.appearance_sample_sec = max(0.1, float(appearance_sample_sec))
        self._lock = threading.RLock()
        self._last_appearance: dict[int, float] = {}
        self._last_persist = 0.0
        self.persist_interval_sec = 30.0

        self.identities = IdentityRegistry(
            JsonStore(os.path.join(self.data_dir, "identities.json"))
        )
        if enroll_dir:
            try:
                self.identities.enroll_directory(enroll_dir)
            except Exception:
                pass

        self.daily = DailyBehaviorAggregator(sample_interval_sec=self.sample_interval_sec)
        self.color_detector = BackPaintColorDetector(
            JsonStore(os.path.join(self.data_dir, "color_reid.json"))
        )
        self.baselines = BaselineManager(
            JsonStore(os.path.join(self.data_dir, "baselines.json")),
            min_day_sec=baseline_min_day_sec,
        )
        self.alerts = AlertStateMachine(JsonStore(os.path.join(self.data_dir, "alerts.json")))
        self.alerts.restore(now=self.now_fn())

        self._daily_store = JsonStore(os.path.join(self.data_dir, "daily_records.json"))
        self._daily_data = self._daily_store.load()
        if not isinstance(self._daily_data, dict):
            self._daily_data = {"schema": 1, "records": {}}
        self._daily_data.setdefault("schema", 1)
        if not isinstance(self._daily_data.get("records"), dict):
            self._daily_data["records"] = {}

        self._session_store = JsonStore(os.path.join(self.data_dir, "session.json"))
        self._snapshot_store = JsonStore(os.path.join(self.data_dir, "daily_snapshot.json"))
        self._current_scan: Optional[dict] = None
        try:
            self.baselines.backfill_durations(self._daily_data.get("records", {}))
        except Exception:
            pass
        self._resume_active_scan()

    # ------------------------------------------------------------------ restart
    def _resume_active_scan(self) -> None:
        try:
            session = self._session_store.load()
            active = session.get("active_scan") if isinstance(session, dict) else None
            if not isinstance(active, dict) or not active.get("batch_id"):
                return
            self._current_scan = {
                "batch_id": active.get("batch_id", ""),
                "day_number": int(active.get("day_number", 1) or 1),
                "date_key": str(
                    active.get("date_key")
                    or _manila_date_key(float(active.get("started_at", self.now_fn()) or self.now_fn()))
                ),
                "started_at": float(active.get("started_at", self.now_fn())),
                "duration_hours": float(active.get("duration_hours", 4.0) or 4.0),
                "resumed": True,
            }
            self.daily.start_day(
                self._current_scan["batch_id"],
                self._current_scan["day_number"],
                started_at=self._current_scan["started_at"],
                duration_hours=self._current_scan["duration_hours"],
                date_key=self._current_scan["date_key"],
            )
            snapshot = self._snapshot_store.load()
            if isinstance(snapshot, dict) and snapshot.get("identities") is not None:
                restored = copy.deepcopy(snapshot)
                restored["batch_id"] = self._current_scan["batch_id"]
                restored["day_number"] = self._current_scan["day_number"]
                restored["date_key"] = self._current_scan["date_key"]
                restored["started_at"] = self._current_scan["started_at"]
                self.daily.restore(restored)
            print(f"[MONITOR] Resumed active scan {self._current_scan['batch_id']} "
                  f"day {self._current_scan['day_number']} after restart.")
        except Exception as exc:
            print(f"[MONITOR] Notice restoring active scan: {exc}")

    # ----------------------------------------------------------------- lifecycle
    def start_scan(
        self,
        batch_id: str,
        day_number: int,
        duration_hours: float = 4.0,
        *,
        timestamp: Optional[float] = None,
        date_key: Optional[str] = None,
    ) -> dict:
        timestamp = float(timestamp if timestamp is not None else self.now_fn())
        eff_date_key = str(date_key or _manila_date_key(timestamp))
        with self._lock:
            self.identities.clear_session_bindings()
            self._last_appearance.clear()
            self._current_scan = {
                "batch_id": str(batch_id or "batch_default"),
                "day_number": int(day_number or 1),
                "date_key": eff_date_key,
                "started_at": timestamp,
                "duration_hours": float(duration_hours or 4.0),
                "resumed": False,
            }
            self.daily.start_day(
                self._current_scan["batch_id"],
                self._current_scan["day_number"],
                started_at=timestamp,
                duration_hours=self._current_scan["duration_hours"],
                date_key=eff_date_key,
            )
            self._session_store.save({"schema": 1, "active_scan": self._current_scan})
            self._snapshot_store.save({})
            self._last_persist = timestamp
            return dict(self._current_scan)

    def finish_scan(self, *, timestamp: Optional[float] = None) -> dict:
        timestamp = float(timestamp if timestamp is not None else self.now_fn())
        with self._lock:
            scan = self._current_scan or {}
            started_at = float(scan.get("started_at", timestamp))
            transitions = self.alerts.transitions_since(started_at)
            final_states = {
                identity_id: record.get("state", "Healthy")
                for identity_id, record in self.alerts.all().items()
            }
            session_day = self.daily.finish_day(
                ended_at=timestamp,
                status_transitions=transitions,
                final_states=final_states,
            )

            day_key = session_day.get("day_key", "")
            date_key = session_day.get("date_key", "") or (scan.get("date_key", "") if isinstance(scan, dict) else "")
            if date_key and not session_day.get("date_key"):
                session_day["date_key"] = date_key
            existing_day = self._daily_data["records"].get(day_key) if day_key else None
            if existing_day is None and date_key and session_day.get("batch_id"):
                # Also merge if another session today used the same batch_id, day_number, and Asia/Manila date_key
                sess_day_num = session_day.get("day_number")
                for k, rec in self._daily_data["records"].items():
                    if (
                        isinstance(rec, dict)
                        and rec.get("batch_id") == session_day.get("batch_id")
                        and rec.get("date_key") == date_key
                        and rec.get("day_number") == sess_day_num
                    ):
                        day_key = k
                        session_day["day_key"] = k
                        existing_day = rec
                        break
            if isinstance(existing_day, dict) and existing_day.get("day_key") == day_key:
                day = self._merge_day_records(existing_day, session_day)
            else:
                day = copy.deepcopy(session_day)
                if day_key:
                    day["sessions"] = [self._session_summary_entry(session_day, 1)]

            baseline_updates = {}
            day_duration_sec = float(day.get("scan_duration_sec", 0.0) or 0.0)
            sess_duration_sec = float(session_day.get("scan_duration_sec", 0.0) or 0.0)
            session_identities = session_day.get("identities") or {}
            verdict_rank = {"Insufficient Data": 0, "Insufficient Baseline": 0, "Healthy": 1, "Monitor": 2, "Needs Attention": 3}

            for identity_id, record in day.get("identities", {}).items():
                prior_baseline = self.baselines.get(identity_id)
                prior_trusted = bool(prior_baseline and prior_baseline.get("trusted"))

                baseline_record = dict(record)
                baseline_record.update(
                    {
                        "day_key": day.get("day_key", ""),
                        "date_key": day.get("date_key", ""),
                        "batch_id": day.get("batch_id", ""),
                        "day_number": day.get("day_number", 0),
                        "ended_at": day.get("ended_at", timestamp),
                        "scan_duration_sec": day_duration_sec,
                        "monitoring_sec": day_duration_sec,
                        "duration_hours": round(day_duration_sec / 3600.0, 2),
                    }
                )
                comparison = self.baselines.compare(identity_id, baseline_record)

                # If a bird already has a learned baseline and this was an additional session on
                # the same day, also compare this session's own record so sudden behavioral drops
                # are not diluted by earlier sessions in the day.
                if prior_trusted and isinstance(existing_day, dict) and identity_id in session_identities:
                    sess_rec = dict(session_identities[identity_id])
                    sess_rec.update(
                        {
                            "day_key": session_day.get("day_key", ""),
                            "date_key": session_day.get("date_key", ""),
                            "batch_id": session_day.get("batch_id", ""),
                            "day_number": session_day.get("day_number", 0),
                            "ended_at": session_day.get("ended_at", timestamp),
                            "scan_duration_sec": sess_duration_sec,
                            "monitoring_sec": sess_duration_sec,
                            "duration_hours": round(sess_duration_sec / 3600.0, 2),
                        }
                    )
                    sess_cmp = self.baselines.compare(identity_id, sess_rec)
                    if sess_cmp.get("ready") and (
                        not comparison.get("ready")
                        or verdict_rank.get(sess_cmp.get("verdict", ""), 0) > verdict_rank.get(comparison.get("verdict", ""), 0)
                    ):
                        comparison = sess_cmp
                        baseline_record = sess_rec

                day_status = self._effective_day_status(record, comparison)
                if comparison.get("ready") and comparison.get("verdict") in ("Needs Attention", "Monitor"):
                    day_status = comparison["verdict"] if verdict_rank.get(comparison["verdict"], 0) >= verdict_rank.get(day_status, 0) else day_status
                baseline_anomaly = bool(
                    comparison.get("ready") and comparison.get("verdict") == "Needs Attention"
                )
                baseline_record["day_status"] = day_status
                baseline_record["baseline_anomaly"] = baseline_anomaly
                baseline_record["baseline_comparison"] = comparison
                update = self.baselines.add_day(identity_id, baseline_record)
                record["baseline_comparison"] = comparison
                record["day_status"] = day_status
                record["baseline_anomaly"] = baseline_anomaly
                record["baseline_update"] = update
                baseline_updates[identity_id] = {
                    "day_status": day_status,
                    "comparison": comparison,
                    "update": update,
                }

            if day_key:
                self._daily_data["records"][day_key] = day
                keys = list(self._daily_data["records"].keys())
                if len(keys) > 100:
                    for stale in keys[:-100]:
                        self._daily_data["records"].pop(stale, None)
                # Cumulative Day 1, Days 1-2, ... evidence reports for every
                # chicken seen in this scan. These are derived from daily
                # records only, never from live seconds of video.
                for identity_id, record in day.get("identities", {}).items():
                    try:
                        summaries = self.refresh_combined_summaries(identity_id)
                        if summaries:
                            record["combined_summaries"] = summaries
                            record["combined_summary"] = summaries[-1]
                    except Exception:
                        pass
                self._daily_store.save(self._daily_data)

            self._session_store.save({"schema": 1, "active_scan": None})
            self._snapshot_store.save({})
            self._current_scan = None
            self.alerts.save(force=True)
            return {
                "day": day,
                "baseline_updates": baseline_updates,
                "alert_transitions": transitions,
                "day_status": self._day_summary(day),
            }

    @staticmethod
    def _session_summary_entry(session_day: dict, session_index: int) -> dict:
        return {
            "session_number": int(session_index),
            "started_at": session_day.get("started_at", 0.0),
            "ended_at": session_day.get("ended_at", 0.0),
            "scan_duration_sec": session_day.get("scan_duration_sec", 0.0),
            "identity_count": len(session_day.get("identities", {})),
        }

    def _merge_day_records(self, existing_day: dict, session_day: dict) -> dict:
        """Accumulate multiple sessions on the same monitoring day without discarding earlier sessions."""
        merged = copy.deepcopy(existing_day)
        sessions = list(merged.get("sessions") or [])
        if not sessions:
            sessions.append(self._session_summary_entry(existing_day, 1))
        sessions.append(self._session_summary_entry(session_day, len(sessions) + 1))
        merged["sessions"] = sessions

        old_dur = float(merged.get("scan_duration_sec", 0.0) or 0.0)
        new_dur = float(session_day.get("scan_duration_sec", 0.0) or 0.0)
        total_dur = round(max(1.0, old_dur + new_dur), 1)
        merged["started_at"] = min(
            float(merged.get("started_at", session_day.get("started_at", 0.0)) or 0.0),
            float(session_day.get("started_at", 0.0) or 0.0),
        )
        merged["ended_at"] = max(
            float(merged.get("ended_at", 0.0) or 0.0),
            float(session_day.get("ended_at", 0.0) or 0.0),
        )
        merged["scan_duration_sec"] = total_dur
        merged["duration_hours"] = round(total_dur / 3600.0, 2)
        merged["unresolved_samples"] = int(merged.get("unresolved_samples", 0) or 0) + int(
            session_day.get("unresolved_samples", 0) or 0
        )

        merged_identities = merged.setdefault("identities", {})
        for identity_id, rec in (session_day.get("identities") or {}).items():
            prev = merged_identities.get(identity_id)
            if prev is None:
                updated = copy.deepcopy(rec)
                updated_cov = min(1.0, max(0.0, float(updated.get("observed_sec", 0.0)) / total_dur))
                updated["coverage"] = round(updated_cov, 3)
                updated["coverage_valid"] = updated_cov >= self.daily.min_coverage
                merged_identities[identity_id] = updated
                continue

            old_samples = int(prev.get("sample_count", 0) or 0)
            new_samples = int(rec.get("sample_count", 0) or 0)
            total_samples = old_samples + new_samples
            denom = max(1, total_samples)

            old_pct = prev.get("behavior_pct") or {}
            new_pct = rec.get("behavior_pct") or {}
            behavior_pct = {
                key: round(
                    (float(old_pct.get(key, 0.0)) * old_samples + float(new_pct.get(key, 0.0)) * new_samples)
                    / denom,
                    1,
                )
                for key in ("walk", "peck", "stand", "rest", "recumbent")
            }

            observed_sec = round(float(prev.get("observed_sec", 0.0)) + float(rec.get("observed_sec", 0.0)), 1)
            coverage = min(1.0, max(0.0, observed_sec / total_dur))
            old_counts = prev.get("anomaly_counts") or {}
            new_counts = rec.get("anomaly_counts") or {}
            merged_counts = {
                tier: int(old_counts.get(tier, 0)) + int(new_counts.get(tier, 0))
                for tier in ("Normal", "Monitor", "Suspicious", "High Concern")
            }

            prev_transitions = list(prev.get("status_transitions") or [])
            new_transitions = list(rec.get("status_transitions") or [])
            prev_final = prev.get("final_state", "Healthy")
            new_final = rec.get("final_state", "Healthy")
            final_state = new_final if RANK.get(new_final, 0) >= RANK.get(prev_final, 0) else prev_final

            old_eating_samples = int(prev.get("eating_samples", 0) or 0)
            new_eating_samples = int(rec.get("eating_samples", 0) or 0)
            old_drinking_samples = int(prev.get("drinking_samples", 0) or 0)
            new_drinking_samples = int(rec.get("drinking_samples", 0) or 0)
            eating_samples = old_eating_samples + new_eating_samples
            drinking_samples = old_drinking_samples + new_drinking_samples

            merged_identities[identity_id] = {
                "identity_id": identity_id,
                "first_seen": min(float(prev.get("first_seen", rec.get("first_seen", 0.0))), float(rec.get("first_seen", 0.0))),
                "last_seen": max(float(prev.get("last_seen", 0.0)), float(rec.get("last_seen", 0.0))),
                "observed_sec": observed_sec,
                "coverage": round(coverage, 3),
                "coverage_valid": coverage >= self.daily.min_coverage,
                "sample_count": total_samples,
                "behavior_pct": behavior_pct,
                "eating_samples": eating_samples,
                "drinking_samples": drinking_samples,
                "eating_pct": round((eating_samples / denom) * 100.0, 1) if total_samples else round(
                    (float(prev.get("eating_pct", 0.0)) * old_samples + float(rec.get("eating_pct", 0.0)) * new_samples) / denom,
                    1,
                ),
                "drinking_pct": round((drinking_samples / denom) * 100.0, 1) if total_samples else round(
                    (float(prev.get("drinking_pct", 0.0)) * old_samples + float(rec.get("drinking_pct", 0.0)) * new_samples) / denom,
                    1,
                ),
                "eating_duration_sec": round(
                    float(prev.get("eating_duration_sec", 0.0)) + float(rec.get("eating_duration_sec", 0.0)), 1
                ),
                "drinking_duration_sec": round(
                    float(prev.get("drinking_duration_sec", 0.0)) + float(rec.get("drinking_duration_sec", 0.0)), 1
                ),
                "eating_events": int(prev.get("eating_events", 0) or 0) + int(rec.get("eating_events", 0) or 0),
                "drinking_events": int(prev.get("drinking_events", 0) or 0) + int(rec.get("drinking_events", 0) or 0),
                "active_pct": round(behavior_pct.get("walk", 0.0) + behavior_pct.get("peck", 0.0), 1),
                "rest_lying_pct": round(behavior_pct.get("rest", 0.0) + behavior_pct.get("recumbent", 0.0), 1),
                "avg_motion": round(
                    (float(prev.get("avg_motion", 0.0)) * old_samples + float(rec.get("avg_motion", 0.0)) * new_samples)
                    / denom,
                    2,
                ),
                "isolation_pct": round(
                    (float(prev.get("isolation_pct", 0.0)) * old_samples + float(rec.get("isolation_pct", 0.0)) * new_samples)
                    / denom,
                    1,
                ),
                "isolation_duration_sec": round(
                    float(prev.get("isolation_duration_sec", 0.0)) + float(rec.get("isolation_duration_sec", 0.0)), 1
                ),
                "inactivity_pct": round(
                    (float(prev.get("inactivity_pct", 0.0)) * old_samples + float(rec.get("inactivity_pct", 0.0)) * new_samples)
                    / denom,
                    1,
                ),
                "inactivity_duration_sec": round(
                    float(prev.get("inactivity_duration_sec", 0.0)) + float(rec.get("inactivity_duration_sec", 0.0)), 1
                ),
                "inactivity_periods_count": int(prev.get("inactivity_periods_count", 0) or 0) + int(rec.get("inactivity_periods_count", 0) or 0),
                "max_inactivity_sec": round(
                    max(float(prev.get("max_inactivity_sec", 0.0)), float(rec.get("max_inactivity_sec", 0.0))), 1
                ),
                "anomaly_counts": merged_counts,
                "anomaly_duration_sec": round(
                    float(prev.get("anomaly_duration_sec", 0.0)) + float(rec.get("anomaly_duration_sec", 0.0)), 1
                ),
                "monitor_duration_sec": round(
                    float(prev.get("monitor_duration_sec", 0.0)) + float(rec.get("monitor_duration_sec", 0.0)), 1
                ),
                "baseline_anomaly": bool(prev.get("baseline_anomaly", False) or rec.get("baseline_anomaly", False)),
                "identity_confidence": float(rec.get("identity_confidence", prev.get("identity_confidence", 0.0))),
                "identity_reliable": bool(prev.get("identity_reliable", False) or rec.get("identity_reliable", False)),
                "status_transitions": prev_transitions + new_transitions,
                "final_state": final_state,
            }

        # Refresh coverage on identities that were only present in earlier sessions
        for identity_id, prec in merged_identities.items():
            if identity_id not in (session_day.get("identities") or {}):
                cov = min(1.0, max(0.0, float(prec.get("observed_sec", 0.0)) / total_dur))
                prec["coverage"] = round(cov, 3)
                prec["coverage_valid"] = cov >= self.daily.min_coverage

        return merged

    @staticmethod
    def _effective_day_status(record: dict, comparison: dict) -> str:
        final_state = record.get("final_state", "Healthy")
        if final_state == "Critical Alert":
            return "Critical Alert"
        if final_state == "Needs Attention":
            return "Needs Attention"
        if comparison.get("reason") == "monitoring_day_incomplete":
            # A short session is history, not a monitoring day: it must not
            # reject the baseline or be mistaken for a healthy day.
            return "Insufficient Data"
        if comparison.get("ready"):
            # The individual multi-day baseline is reliable: its combined
            # behavioural verdict takes precedence over the live label.
            if comparison.get("verdict") in ("Needs Attention", "Monitor"):
                return comparison["verdict"]
            if not record.get("coverage_valid", False):
                return "Insufficient Data"
            return "Healthy"
        # Baseline still being established. A live "Monitor" is provisional
        # (normal resting differs by bird) and must not reject the day, or the
        # first monitoring days could never establish a baseline.
        if not record.get("coverage_valid", False):
            return "Insufficient Data"
        return "Healthy"

    @staticmethod
    def _day_summary(day: dict) -> dict:
        statuses = [record.get("day_status", "Healthy") for record in day.get("identities", {}).values()]
        if "Critical Alert" in statuses:
            status = "Critical Alert"
        elif "Needs Attention" in statuses:
            status = "Needs Attention"
        elif "Monitor" in statuses:
            status = "Monitor"
        elif statuses and all(item == "Insufficient Data" for item in statuses):
            status = "Insufficient Data"
        elif statuses:
            status = "Healthy"
        else:
            status = "No Birds Detected"
        return {
            "day_key": day.get("day_key", ""),
            "day_number": day.get("day_number", 0),
            "status": status,
            "identities": len(statuses),
        }

    # --------------------------------------------------------- combined reports
    @staticmethod
    def _weighted_behavior(records: list[dict]) -> dict:
        weights = [max(1, int(rec.get("sample_count", 0) or 0)) for rec in records]
        total = max(1, sum(weights))

        def weighted(key: str, default=0.0) -> float:
            return round(
                sum(float(rec.get(key, default) or 0.0) * weight for rec, weight in zip(records, weights))
                / total,
                1,
            )

        behavior_pct = {}
        for key in ("walk", "peck", "stand", "rest", "recumbent"):
            behavior_pct[key] = round(
                sum(
                    float((rec.get("behavior_pct") or {}).get(key, 0.0)) * weight
                    for rec, weight in zip(records, weights)
                )
                / total,
                1,
            )

        active_pct = round(behavior_pct.get("walk", 0.0) + behavior_pct.get("peck", 0.0), 1)
        rest_lying_pct = round(behavior_pct.get("rest", 0.0) + behavior_pct.get("recumbent", 0.0), 1)
        return {
            "sample_count": total,
            "behavior_pct": behavior_pct,
            "active_pct": active_pct,
            "rest_lying_pct": rest_lying_pct,
            "avg_motion": weighted("avg_motion"),
            "isolation_pct": weighted("isolation_pct"),
            "inactivity_pct": weighted("inactivity_pct"),
        }

    def _identity_day_entries(self, identity_id: str) -> list[tuple[dict, dict]]:
        entries = []
        for day in self._daily_data.get("records", {}).values():
            if not isinstance(day, dict):
                continue
            # Combined reports describe *monitoring days*, so short exploratory
            # sessions must not masquerade as Day 1, Day 2, ... in the timeline.
            if float(day.get("scan_duration_sec", 0.0) or 0.0) < self.baselines.min_day_sec:
                continue
            record = (day.get("identities") or {}).get(identity_id)
            if isinstance(record, dict):
                entries.append((day, record))
        entries.sort(
            key=lambda item: (
                str(item[0].get("date_key", "")),
                int(item[0].get("day_number", 0) or 0),
                float(item[0].get("started_at", 0.0) or 0.0),
            )
        )
        return entries

    @staticmethod
    def _combined_classification(day_statuses: list[str], comparison: dict) -> str:
        if "Critical Alert" in day_statuses:
            return "Critical"
        if "Needs Attention" in day_statuses:
            return "Warning"
        if comparison.get("ready"):
            return str(comparison.get("classification") or "Healthy")
        return "Establishing"

    def _build_combined_summary(
        self,
        identity_id: str,
        entries: list[tuple[dict, dict]],
        *,
        previous_observation: Optional[dict] = None,
    ) -> dict:
        records = [record for _, record in entries]
        observation = self._weighted_behavior(records)
        day_statuses = [str(record.get("day_status") or record.get("final_state") or "Healthy") for record in records]

        baseline = self.get_live_baseline(identity_id)
        aggregate = baseline.get("aggregate") or {}
        trusted = bool(baseline.get("trusted", False))
        clean_days = int(baseline.get("clean_days", 0) or 0)
        consecutive_days = int(baseline.get("consecutive_days", clean_days) or 0)
        required_days = int(baseline.get("required_days", self.baselines.min_days) or self.baselines.min_days)

        synthetic = {
            "coverage_valid": any(bool(record.get("coverage_valid", False)) for record in records),
            "behavior_pct": observation["behavior_pct"],
            "active_pct": observation["active_pct"],
            "rest_lying_pct": observation["rest_lying_pct"],
            "avg_motion": observation["avg_motion"],
            "isolation_pct": observation["isolation_pct"],
            "inactivity_pct": observation["inactivity_pct"],
            "sample_count": observation["sample_count"],
            # The combined report spans several completed monitoring days.
            "scan_duration_sec": sum(
                float(day.get("scan_duration_sec", 0.0) or 0.0) for day, _ in entries
            ),
        }
        comparison = self.baselines.compare(identity_id, synthetic)

        classification = self._combined_classification(day_statuses, comparison)
        deviations = list(comparison.get("deviations") or [])

        changes = []
        if previous_observation:
            active_delta = round(observation["active_pct"] - float(previous_observation.get("active_pct", 0.0)), 1)
            rest_delta = round(observation["rest_lying_pct"] - float(previous_observation.get("rest_lying_pct", 0.0)), 1)
            motion_delta = round(observation["avg_motion"] - float(previous_observation.get("avg_motion", 0.0)), 2)
            isolation_delta = round(observation["isolation_pct"] - float(previous_observation.get("isolation_pct", 0.0)), 1)
            if abs(active_delta) >= 5.0:
                changes.append(f"active behavior {'+' if active_delta > 0 else ''}{active_delta}% vs previous day")
            if abs(rest_delta) >= 5.0:
                changes.append(f"resting/lying {'+' if rest_delta > 0 else ''}{rest_delta}% vs previous day")
            if abs(motion_delta) >= 0.3:
                changes.append(f"movement {'+' if motion_delta > 0 else ''}{motion_delta} vs previous day")
            if abs(isolation_delta) >= 5.0:
                changes.append(f"isolation {'+' if isolation_delta > 0 else ''}{isolation_delta}% vs previous day")

        reliability = comparison.get("reliability") or {
            "trusted": trusted,
            "status": baseline.get("baseline_status", "collecting"),
            "clean_days": clean_days,
            "consecutive_days": consecutive_days,
            "required_days": required_days,
        }

        if classification == "Critical":
            explanation = (
                "Critical combined evidence across this monitoring period: "
                + ("; ".join(deviations) if deviations else "; ".join(
                    f"day {entry[0].get('day_number', '?')} reached Critical Alert" for entry in entries
                ))
                + ". Immediate physical inspection is recommended."
            )
        elif classification == "Warning":
            evidence = deviations or [
                f"day {day.get('day_number', '?')} status {record.get('day_status', '')}"
                for day, record in entries
                if record.get("day_status") in ("Needs Attention", "Monitor")
            ]
            explanation = (
                "Combined behavior differs from this chicken's own established profile: "
                + ("; ".join(evidence) if evidence else "sustained deviation")
                + ". Continue monitoring and consider inspection; a single observation is not Critical."
            )
        elif classification == "Establishing":
            explanation = (
                f"Individual baseline still being established ({consecutive_days}/{required_days} consecutive days "
                f"of at least {self.baselines.min_day_sec / 3600.0:.1f}h monitoring). "
                "This combined report records observations but withholds a long-term anomaly verdict "
                "until enough reliable monitoring days are collected."
            )
        else:
            explanation = (
                "Combined behavior is consistent with this chicken's established individual baseline; "
                "no reliable behavioral deviation was found."
            )

        identity = self.identities.get(identity_id) or {}
        label = identity.get("label")
        first_day = entries[0][0] if entries else {}
        last_day = entries[-1][0] if entries else {}
        period_label = "Day 1" if len(entries) == 1 else f"Days 1\u2013{len(entries)}"

        return {
            "identity_id": identity_id,
            "identity_label": label,
            "period_label": period_label,
            "monitoring_period": {
                "days": len(entries),
                "label": period_label,
                "first_day_number": int(first_day.get("day_number", 0) or 0),
                "last_day_number": int(last_day.get("day_number", 0) or 0),
                "first_date_key": first_day.get("date_key", ""),
                "last_date_key": last_day.get("date_key", ""),
                "day_keys": [day.get("day_key", "") for day, _ in entries],
            },
            "profile": {
                "baseline_status": baseline.get("baseline_status", "collecting"),
                "trusted": trusted,
                "clean_days": clean_days,
                "consecutive_days": consecutive_days,
                "required_days": required_days,
                "behavior_pct": {
                    key: aggregate.get(key, 0.0) for key in ("walk", "peck", "stand", "rest", "recumbent")
                },
                "avg_motion": aggregate.get("avg_motion", 0.0),
                "isolation_pct": aggregate.get("isolation_pct", 0.0),
                "inactivity_pct": aggregate.get("inactivity_pct", 0.0),
            },
            "current_observations": observation,
            "changes": changes,
            "deviations": deviations,
            "reliability": reliability,
            "classification": classification,
            "explanation": explanation,
            "days": [
                {
                    "day_key": day.get("day_key", ""),
                    "day_number": int(day.get("day_number", 0) or 0),
                    "date_key": day.get("date_key", ""),
                    "period_label": f"Day {int(day.get('day_number', 0) or 0)}",
                    "day_status": record.get("day_status", record.get("final_state", "Healthy")),
                    "classification": (
                        str((record.get("baseline_comparison") or {}).get("classification"))
                        if (record.get("baseline_comparison") or {}).get("ready")
                        else ("Warning" if record.get("day_status") in ("Needs Attention", "Critical Alert") else "Establishing")
                    ),
                    "observations": {
                        "active_pct": float(record.get("active_pct", 0.0) or 0.0),
                        "rest_lying_pct": float(record.get("rest_lying_pct", 0.0) or 0.0),
                        "avg_motion": float(record.get("avg_motion", 0.0) or 0.0),
                        "isolation_pct": float(record.get("isolation_pct", 0.0) or 0.0),
                        "inactivity_pct": float(record.get("inactivity_pct", 0.0) or 0.0),
                    },
                    "deviations": list((record.get("baseline_comparison") or {}).get("deviations") or []),
                    "reliability": (record.get("baseline_comparison") or {}).get("reliability") or reliability,
                    "explanation": (record.get("baseline_comparison") or {}).get("explanation", ""),
                }
                for day, record in entries
            ],
        }

    def refresh_combined_summaries(self, identity_id: str) -> list[dict]:
        """Build cumulative Day 1, Days 1-2, ... reports for one chicken.

        Historical reports are preserved: a Day 1 report keeps the reliability
        and Establishing classification it had at the end of Day 1 instead of
        being rewritten with a baseline learned on later days.
        """
        entries = self._identity_day_entries(identity_id)
        summaries: list[dict] = []
        for index in range(len(entries)):
            day_record, identity_record = entries[index]
            existing = identity_record.get("combined_summary")
            expected_days = index + 1
            if (
                isinstance(existing, dict)
                and int((existing.get("monitoring_period") or {}).get("days", 0) or 0) == expected_days
            ):
                summary = existing
            else:
                previous_observation = (
                    summaries[-1].get("current_observations") if summaries else None
                )
                summary = self._build_combined_summary(
                    identity_id,
                    entries[:expected_days],
                    previous_observation=previous_observation,
                )
                identity_record["combined_summary"] = summary
            summaries.append(summary)
        if summaries and entries:
            entries[-1][1]["combined_summaries"] = summaries
        return summaries

    def get_combined_summary(self, identity_id: str) -> dict:
        summaries = self.refresh_combined_summaries(identity_id)
        return summaries[-1] if summaries else {}

    def get_combined_summaries(self) -> dict:
        """Cumulative Day 1, Days 1-2, ... reports for every known chicken."""
        identity_ids = {
            identity.get("identity_id")
            for identity in self.identities.list_identities()
            if identity.get("identity_id")
        }
        for day in self._daily_data.get("records", {}).values():
            if isinstance(day, dict):
                identity_ids.update((day.get("identities") or {}).keys())
        identity_ids.update(self.baselines.all().keys())
        result = {}
        for identity_id in sorted(identity_ids):
            if identity_id:
                result[identity_id] = self.refresh_combined_summaries(identity_id)
        return result

    # ---------------------------------------------------------------- appearance
    def should_sample_appearance(self, track_id: int, *, timestamp: Optional[float] = None) -> bool:
        timestamp = float(timestamp if timestamp is not None else self.now_fn())
        with self._lock:
            last = self._last_appearance.get(int(track_id), 0.0)
            if timestamp - last >= self.appearance_sample_sec:
                self._last_appearance[int(track_id)] = timestamp
                return True
            return False

    # ------------------------------------------------------------------ observe
    def observe(
        self,
        track_id: int,
        det: dict,
        *,
        crop=None,
        box=None,
        timestamp: Optional[float] = None,
    ) -> dict:
        """Resolve identity, aggregate a sample, and update the alert state."""
        timestamp = float(timestamp if timestamp is not None else self.now_fn())
        try:
            with self._lock:
                if det.get("identity_uncertain"):
                    self.daily.note_unresolved(timestamp)
                    return {
                        "identity_id": None,
                        "identity_label": None,
                        "identity_status": "uncertain",
                        "identity_uncertain": True,
                        "identity_confidence": float(det.get("identity_confidence", 0.0) or 0.0),
                        "identity_reliable": False,
                        "assigned_color_name": None,
                        "assigned_color_hex": None,
                        "visual_characteristics": det.get("visual_characteristics") or {},
                        "alert_state": "Unknown",
                        "alert_active": False,
                        "decision": "uncertain_identity",
                    }

                pre_identity_id = det.get("identity_id")
                if pre_identity_id and self.identities.get(pre_identity_id) is not None:
                    identity_id = pre_identity_id
                    resolution = {
                        "identity_id": identity_id,
                        "confidence": float(det.get("identity_confidence", 0.85) or 0.85),
                        "reliable": bool(det.get("identity_reliable", True)),
                        "decision": det.get("reid_source", "auto_visual"),
                    }
                else:
                    color_tag = det.get("paint_color")
                    color_conf = float(det.get("paint_confidence", 0.0) or 0.0)
                    if color_tag is None and crop is not None and not det.get("auto_identity_mode", False):
                        detected = self.color_detector.detect(crop)
                        if detected is not None:
                            color_tag = detected.get("color")
                            color_conf = float(detected.get("confidence", 0.0) or 0.0)
                    signature = None
                    if crop is not None:
                        signature = signature_from_crop(crop, box)
                    resolution = self.identities.resolve(
                        int(track_id),
                        signature,
                        timestamp,
                        color_tag=color_tag,
                        color_confidence=color_conf,
                    )
                    identity_id = resolution.get("identity_id")
                if not identity_id:
                    self.daily.note_unresolved(timestamp)
                    return {
                        "identity_id": None,
                        "identity_label": None,
                        "identity_status": "uncertain",
                        "identity_uncertain": True,
                        "identity_confidence": 0.0,
                        "identity_reliable": False,
                        "assigned_color_name": None,
                        "assigned_color_hex": None,
                        "visual_characteristics": {},
                        "alert_state": "Unknown",
                        "alert_active": False,
                        "decision": resolution.get("decision", "no_appearance"),
                    }

                result = self.observe_identity(
                    identity_id,
                    behavior=det.get("behavior", "stand"),
                    motion=det.get("motion", 0.0),
                    is_isolated=bool(det.get("isolated", False)),
                    anomaly_score=det.get("anomaly_score", 0),
                    anomaly_tier=det.get("anomaly_tier", "Normal"),
                    stationary_sec=det.get("stationary_sec", 0.0),
                    unhealthy_prob=det.get("unhealthy_prob", 0.0),
                    identity_confidence=float(resolution.get("confidence", 0.0)),
                    identity_reliable=bool(resolution.get("reliable", False)),
                    critical_immobility=bool(det.get("critical_immobility", False)),
                    timestamp=timestamp,
                    reason=det.get("reason", ""),
                    decision=resolution.get("decision", "unknown"),
                )
                self._maybe_persist(timestamp)
                return result
        except Exception as exc:
            return {
                "identity_id": None,
                "identity_label": None,
                "identity_confidence": 0.0,
                "identity_reliable": False,
                "alert_state": "Unknown",
                "alert_active": False,
                "decision": f"monitoring_error:{exc}",
            }

    def resolve_frame_identities(
        self,
        candidates: list[dict],
        *,
        timestamp: Optional[float] = None,
        allow_auto_register: bool = True,
        max_identities: int = 10,
    ) -> dict[int, dict]:
        """Resolve all frame detections 1-to-1 against persistent profiles using visual appearance."""
        timestamp = float(timestamp if timestamp is not None else self.now_fn())
        observations = []
        for cand in candidates:
            crop = cand.get("crop")
            box = cand.get("box")
            sig = cand.get("signature")
            if sig is None and crop is not None:
                sig = signature_from_crop(crop, box)
            observations.append(
                {
                    "raw_id": int(cand["raw_id"]),
                    "signature": sig,
                    "hit_streak": int(cand.get("hit_streak", 1) or 1),
                    # A confirmed back-paint colour is fixed to one bird, so it
                    # resolves the persistent chicken ID across raw-track churn.
                    "color_tag": cand.get("paint_color") or cand.get("color_tag"),
                    "color_confidence": float(
                        cand.get("paint_confidence", cand.get("color_confidence", 0.0)) or 0.0
                    ),
                }
            )
        with self._lock:
            return self.identities.resolve_frame_identities(
                observations,
                timestamp=timestamp,
                allow_auto_register=allow_auto_register,
                max_identities=max_identities,
            )

    def confirm_uncertain_identity(
        self,
        raw_id: Optional[int],
        *,
        target_identity_id: Optional[str] = None,
        confirm_new: bool = False,
        crop=None,
        box=None,
        timestamp: Optional[float] = None,
    ) -> dict:
        timestamp = float(timestamp if timestamp is not None else self.now_fn())
        sig = signature_from_crop(crop, box) if crop is not None else None
        with self._lock:
            return self.identities.confirm_uncertain_identity(
                raw_id,
                target_identity_id=target_identity_id,
                confirm_new=confirm_new,
                signature=sig,
                timestamp=timestamp,
            )

    def observe_identity(
        self,
        identity_id: str,
        *,
        behavior: str,
        motion: float,
        is_isolated: bool,
        anomaly_score: float,
        anomaly_tier: str,
        stationary_sec: float = 0.0,
        unhealthy_prob: float = 0.0,
        identity_confidence: float = 1.0,
        identity_reliable: bool = True,
        critical_immobility: bool = False,
        timestamp: Optional[float] = None,
        reason: str = "",
        decision: str = "direct",
    ) -> dict:
        timestamp = float(timestamp if timestamp is not None else self.now_fn())
        with self._lock:
            sampled = self.daily.sample(
                identity_id,
                behavior=behavior,
                motion=motion,
                is_isolated=is_isolated,
                anomaly_tier=anomaly_tier,
                timestamp=timestamp,
                identity_confidence=identity_confidence,
                identity_reliable=identity_reliable,
            )

            # Baseline health is evaluated per monitoring day in ``finish_scan``.
            # Live frames only report baseline progress; they never compare a few
            # seconds/minutes of samples against the multi-day baseline.
            baseline = self.baselines.get(identity_id) or {}
            baseline_trusted = bool(baseline.get("trusted", False))
            baseline_status = baseline.get("baseline_status", "established" if baseline_trusted else "collecting")
            baseline_days_collected = int(baseline.get("clean_days", 0))
            baseline_required_days = int(baseline.get("required_days", self.baselines.min_days))
            # A completed day's verdict is historical context only. Live frames
            # are never an inspection trigger: physical inspection is decided
            # by the merged monitoring day in ``finish_scan``. A chicken that
            # was just detected therefore cannot inherit yesterday's anomaly.
            baseline_anomaly = False
            baseline_summary = ""
            baseline_classification = "Healthy" if baseline_trusted else "Establishing"
            baseline_reliability = {
                "trusted": baseline_trusted,
                "status": baseline_status,
                "clean_days": baseline_days_collected,
                "consecutive_days": int(baseline.get("consecutive_days", baseline_days_collected) or 0),
                "required_days": baseline_required_days,
            }
            if baseline_trusted:
                baseline_explanation = (
                    "Live behavior and movement are actively compared against this chicken's "
                    "learned baseline to detect anomalies."
                )
            else:
                consec = int(baseline_reliability.get("consecutive_days", baseline_days_collected) or 0)
                req_window = (
                    f"{self.baselines.min_day_sec / 3600.0:.1f}h"
                    if self.baselines.min_day_sec >= 3600.0
                    else f"{int(self.baselines.min_day_sec)}s"
                )
                baseline_explanation = (
                    f"Learning individual baseline ({consec}/{baseline_required_days} day(s)); "
                    f"at least {req_window} of monitoring needed per baseline day."
                )

            confidence_ok = identity_reliable and identity_confidence >= 0.50
            state = self.alerts.update(
                identity_id,
                tier=anomaly_tier,
                timestamp=timestamp,
                identity_confident=confidence_ok,
                data_sufficient=True,
                critical_immobility=critical_immobility,
                reason=reason,
            )
            self.alerts.sweep_missing(timestamp=timestamp)
            rec = self.identities.get(identity_id) or {}
            return {
                "identity_id": identity_id,
                "chicken_number": rec.get("chicken_number"),
                "identity_label": rec.get("label"),
                "assigned_color_name": rec.get("assigned_color_name"),
                "assigned_color_hex": rec.get("assigned_color_hex"),
                "visual_characteristics": rec.get("visual_characteristics") or {},
                "identity_status": "confirmed" if identity_reliable else "verifying",
                "identity_confidence": round(float(identity_confidence), 3),
                "identity_reliable": bool(identity_reliable),
                "baseline_status": baseline_status,
                "baseline_days_collected": baseline_days_collected,
                "baseline_required_days": baseline_required_days,
                "baseline_anomaly": baseline_anomaly,
                "baseline_summary": baseline_summary,
                "baseline_classification": baseline_classification,
                "baseline_reliability": baseline_reliability,
                "baseline_explanation": baseline_explanation,
                "alert_state": state.get("state", "Healthy"),
                "alert_active": RANK.get(state.get("state", "Healthy"), 0) > 0,
                "alert_since": state.get("since"),
                "data_sufficient": state.get("data_sufficient", True),
                "sampled": bool(sampled),
                "decision": decision,
            }

    def forget_display(self, display_id: int) -> None:
        """Called when the server recycles a tracker display slot."""
        with self._lock:
            try:
                self.identities.forget_display(display_id)
            except Exception:
                pass
            self._last_appearance.pop(int(display_id), None)

    def _maybe_persist(self, timestamp: float) -> None:
        if timestamp - self._last_persist < self.persist_interval_sec:
            return
        self._last_persist = timestamp
        self.flush()

    def flush(self) -> None:
        with self._lock:
            try:
                snapshot = self.daily.snapshot()
                if snapshot:
                    self._snapshot_store.save(snapshot)
            except Exception:
                pass
            try:
                self.alerts.save(force=True)
            except Exception:
                pass

    def reset_session(self) -> None:
        """Forget the live tracker bindings/scan but keep persisted history."""
        with self._lock:
            self.identities.clear_session_bindings()
            self._last_appearance.clear()
            self.daily.discard_day()
            self._current_scan = None
            self._session_store.save({"schema": 1, "active_scan": None})
            self._snapshot_store.save({})

    # --------------------------------------------------------------- color reid
    def detect_paint_color(self, crop) -> Optional[dict]:
        return self.color_detector.detect(crop)

    def get_color_reid_config(self) -> dict:
        return self.color_detector.get_config()

    def set_enabled_colors(self, colors: list[str]) -> dict:
        self.color_detector.set_enabled_colors(colors)
        return self.color_detector.get_config()

    def calibrate_paint_color(self, color_name: str, crop) -> Optional[dict]:
        return self.color_detector.calibrate_from_crop(color_name, crop)

    # -------------------------------------------------------------------- reads
    def get_identities(self) -> list:
        result = []
        for identity in self.identities.list_identities():
            identity_id = identity["identity_id"]
            baseline = self.baselines.get(identity_id) or {}
            combined = self.get_combined_summary(identity_id)
            result.append(
                {
                    "identity_id": identity_id,
                    "chicken_number": identity.get("chicken_number"),
                    "label": identity.get("label"),
                    "assigned_color_name": identity.get("assigned_color_name"),
                    "assigned_color_hex": identity.get("assigned_color_hex"),
                    "visual_characteristics": identity.get("visual_characteristics") or {},
                    "color_tag": identity.get("color_tag"),
                    "slot_id": identity.get("slot_id"),
                    "verified": identity.get("verified", False),
                    "reliable": bool(
                        identity.get("verified")
                        or (
                            int(identity.get("sample_count", 0)) >= 5
                            and float(identity.get("confidence", 0.0)) >= 0.60
                        )
                    ),
                    "sample_count": identity.get("sample_count", 0),
                    "confidence": identity.get("confidence", 0.0),
                    "last_seen": identity.get("last_seen", 0.0),
                    "baseline_clean_days": baseline.get("clean_days", 0),
                    "baseline_consecutive_days": baseline.get("consecutive_days", baseline.get("clean_days", 0)),
                    "baseline_required_days": baseline.get("required_days", self.baselines.min_days),
                    "baseline_status": baseline.get("baseline_status", "collecting"),
                    "baseline_trusted": bool(baseline.get("trusted", False)),
                    "combined_summary": combined,
                    "monitoring_days": (combined.get("monitoring_period") or {}).get("days", 0),
                    "classification": combined.get("classification", "Establishing"),
                    "reliability": combined.get("reliability", {}),
                    "explanation": combined.get("explanation", ""),
                }
            )
        return result

    def export_cloud_state(self) -> dict:
        """Export chicken profiles, baselines (including live scan behavior progress), and daily records for Firebase RTDB."""
        with self._lock:
            profiles = self.identities.export_profiles()
            baselines = self.baselines.export_baselines()
            snapshot = self.daily.snapshot() or {}
            snap_ids = snapshot.get("identities") or {}
            # Embed active scan behavior progress & lightweight profile metadata inside
            # each chicken's baseline record so Firebase /chicken_baselines records
            # ongoing monitoring behavior throughout every scan even while Days 1..5
            # are still collecting.
            all_ids = set(profiles.keys()) | set(baselines.keys()) | set(snap_ids.keys())
            for iid in all_ids:
                prof = profiles.get(iid) or {}
                snap_rec = snap_ids.get(iid)
                if iid not in baselines:
                    if not snap_rec and not prof:
                        continue
                    baselines[iid] = self.baselines._new_baseline(self.baselines.min_days)
                b_rec = baselines[iid]
                if prof:
                    b_rec["profile_meta"] = {
                        "identity_id": iid,
                        "chicken_number": prof.get("chicken_number") or prof.get("slot_id"),
                        "label": prof.get("label", ""),
                        "color_tag": prof.get("color_tag", ""),
                        "slot_id": prof.get("slot_id"),
                        "assigned_color_name": prof.get("assigned_color_name", ""),
                        "assigned_color_hex": prof.get("assigned_color_hex", ""),
                    }
                if isinstance(snap_rec, dict) and int(snap_rec.get("sample_count", 0) or 0) > 0:
                    snap_samples = max(1, int(snap_rec.get("sample_count", 0) or 0))
                    b_rec["active_day_behavior"] = {
                        "batch_id": snapshot.get("batch_id", ""),
                        "day_number": int(snapshot.get("day_number", 0) or 0),
                        "date_key": snapshot.get("date_key", ""),
                        "observed_sec": float(snap_rec.get("observed_sec", 0.0) or 0.0),
                        "sample_count": int(snap_rec.get("sample_count", 0) or 0),
                        "behavior_pct": dict(snap_rec.get("behavior_pct") or {}),
                        "eating_pct": round((int(snap_rec.get("eating_samples", 0) or 0) / snap_samples) * 100.0, 1),
                        "drinking_pct": round((int(snap_rec.get("drinking_samples", 0) or 0) / snap_samples) * 100.0, 1),
                        "eating_duration_sec": round(float(snap_rec.get("eating_duration_sec", 0.0) or 0.0), 1),
                        "drinking_duration_sec": round(float(snap_rec.get("drinking_duration_sec", 0.0) or 0.0), 1),
                        "eating_events": int(snap_rec.get("eating_events", 0) or 0),
                        "drinking_events": int(snap_rec.get("drinking_events", 0) or 0),
                        "active_pct": float(snap_rec.get("active_pct", 0.0) or 0.0),
                        "rest_lying_pct": float(snap_rec.get("rest_lying_pct", 0.0) or 0.0),
                        "avg_motion": float(snap_rec.get("avg_motion", 0.0) or 0.0),
                        "isolation_pct": float(snap_rec.get("isolation_pct", 0.0) or 0.0),
                        "inactivity_pct": float(snap_rec.get("inactivity_pct", 0.0) or 0.0),
                        "updated_at": float(snap_rec.get("last_seen", 0.0) or 0.0),
                    }
            return {
                "profiles": profiles,
                "baselines": baselines,
                "daily_records": self.get_daily_records(),
            }

    def import_cloud_state(self, payload: Optional[dict]) -> dict:
        """Restore persisted chicken profiles, baselines, and daily records from Firebase RTDB."""
        if not isinstance(payload, dict):
            return {"profiles": 0, "baselines": 0, "daily_records": 0}
        with self._lock:
            n_prof = self.identities.import_profiles(payload.get("profiles"))
            cloud_baselines = payload.get("baselines")
            # Fallback: if chicken_profiles was unavailable (e.g. HTTP 401), reconstruct
            # missing color profiles from profile_meta stored inside chicken_baselines.
            if isinstance(cloud_baselines, dict):
                fallback_profiles = {}
                for iid, b_rec in cloud_baselines.items():
                    if not isinstance(b_rec, dict) or self.identities.get(iid) is not None:
                        continue
                    meta = b_rec.get("profile_meta")
                    if isinstance(meta, dict) and (meta.get("color_tag") or str(iid).startswith("color_")):
                        fallback_profiles[iid] = {
                            "identity_id": iid,
                            "chicken_number": meta.get("chicken_number"),
                            "label": meta.get("label", ""),
                            "color_tag": meta.get("color_tag", ""),
                            "slot_id": meta.get("slot_id"),
                            "assigned_color_name": meta.get("assigned_color_name", ""),
                            "assigned_color_hex": meta.get("assigned_color_hex", ""),
                            "verified": True,
                            "sample_count": 1,
                            "confidence": 0.9,
                            "signature": {"vector": [0.0] * 12, "quality": 0.5},
                        }
                if fallback_profiles:
                    n_prof += self.identities.import_profiles(fallback_profiles)
            n_base = self.baselines.import_baselines(cloud_baselines)
            n_days = 0
            cloud_days = payload.get("daily_records")
            if isinstance(cloud_days, dict):
                for dk, rec in cloud_days.items():
                    if not isinstance(rec, dict):
                        continue
                    existing = self._daily_data["records"].get(dk)
                    if existing is None or len(rec.get("sessions", [])) > len(existing.get("sessions", [])):
                        self._daily_data["records"][dk] = copy.deepcopy(rec)
                        n_days += 1
                if n_days:
                    self._daily_store.save(self._daily_data)
            return {"profiles": n_prof, "baselines": n_base, "daily_records": n_days}

    def get_baselines(self) -> dict:
        return self.baselines.all()

    def get_live_baseline(self, identity_id: Optional[str]) -> dict:
        """Lightweight multi-day baseline for the live detection loop.

        The live engine may compare a bird's *current* behavior with its own
        established baseline, but the persisted health verdict is still only
        produced once per completed monitoring day in ``finish_scan``.
        """
        if not identity_id:
            return {
                "trusted": False,
                "baseline_status": "collecting",
                "clean_days": 0,
                "consecutive_days": 0,
                "required_days": self.baselines.min_days,
                "aggregate": {},
                "last_day_comparison": {},
                "min_day_sec": self.baselines.min_day_sec,
                "incomplete_days": 0,
            }
        return self.baselines.live_profile(identity_id)

    def get_alerts(self) -> list:
        return self.alerts.active_alerts()

    def get_daily_records(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._daily_data.get("records", {}))

    def get_status(self) -> dict:
        active = self.alerts.active_alerts()
        now = float(self.now_fn())
        review_after = float(os.environ.get("POULTRYSENSE_ALERT_REVIEW_SEC", str(24 * 3600)))
        for item in active:
            last_seen = float(item.get("last_seen", 0.0) or 0.0)
            item["review_required"] = bool(
                not item.get("data_sufficient", True)
                and last_seen > 0.0
                and (now - last_seen) >= review_after
            )
        identities = self.get_identities()
        for item in identities:
            item["baseline_insufficient"] = not bool(item.get("baseline_trusted", False))
            baseline = self.baselines.get(item.get("identity_id")) or {}
            item["baseline_days_used"] = int(baseline.get("clean_days", 0))
        return {
            "active_scan": copy.deepcopy(self._current_scan),
            "identities": identities,
            "active_alerts": active,
            "alert_counts": {
                state: sum(1 for item in active if item.get("state") == state)
                for state in ("Monitor", "Needs Attention", "Critical Alert")
            },
            "review_required_count": sum(1 for item in active if item.get("review_required")),
            "baseline_insufficient_count": sum(
                1 for item in identities if item.get("baseline_insufficient")
            ),
            "daily_record_count": len(self._daily_data.get("records", {})),
            "baseline_count": len(self.baselines.all()),
        }
