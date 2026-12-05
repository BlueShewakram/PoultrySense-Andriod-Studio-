"""Orchestrates identity, daily aggregation, baselines, and alert persistence.

The server only calls ``start_scan``, ``observe`` and ``finish_scan``. Every
public method is defensive: a monitoring failure must never stop the video
loop or break ``/scan/stop``.
"""

from __future__ import annotations

import copy
import os
import threading
import time
from typing import Optional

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
        self.baselines = BaselineManager(JsonStore(os.path.join(self.data_dir, "baselines.json")))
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
                "started_at": float(active.get("started_at", self.now_fn())),
                "duration_hours": float(active.get("duration_hours", 4.0) or 4.0),
                "resumed": True,
            }
            self.daily.start_day(
                self._current_scan["batch_id"],
                self._current_scan["day_number"],
                started_at=self._current_scan["started_at"],
                duration_hours=self._current_scan["duration_hours"],
            )
            snapshot = self._snapshot_store.load()
            if isinstance(snapshot, dict) and snapshot.get("identities") is not None:
                restored = copy.deepcopy(snapshot)
                restored["batch_id"] = self._current_scan["batch_id"]
                restored["day_number"] = self._current_scan["day_number"]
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
    ) -> dict:
        timestamp = float(timestamp if timestamp is not None else self.now_fn())
        with self._lock:
            self.identities.clear_session_bindings()
            self._last_appearance.clear()
            self._current_scan = {
                "batch_id": str(batch_id or "batch_default"),
                "day_number": int(day_number or 1),
                "started_at": timestamp,
                "duration_hours": float(duration_hours or 4.0),
                "resumed": False,
            }
            self.daily.start_day(
                self._current_scan["batch_id"],
                self._current_scan["day_number"],
                started_at=timestamp,
                duration_hours=self._current_scan["duration_hours"],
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
            existing_day = self._daily_data["records"].get(day_key) if day_key else None
            if isinstance(existing_day, dict) and existing_day.get("day_key") == day_key:
                day = self._merge_day_records(existing_day, session_day)
            else:
                day = copy.deepcopy(session_day)
                if day_key:
                    day["sessions"] = [self._session_summary_entry(session_day, 1)]

            baseline_updates = {}
            for identity_id, record in day.get("identities", {}).items():
                baseline_record = dict(record)
                baseline_record.update(
                    {
                        "day_key": day.get("day_key", ""),
                        "batch_id": day.get("batch_id", ""),
                        "day_number": day.get("day_number", 0),
                        "ended_at": day.get("ended_at", timestamp),
                    }
                )
                comparison = self.baselines.compare(identity_id, baseline_record)
                day_status = self._effective_day_status(record, comparison)
                baseline_record["day_status"] = day_status
                update = self.baselines.add_day(identity_id, baseline_record)
                record["baseline_comparison"] = comparison
                record["day_status"] = day_status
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

            merged_identities[identity_id] = {
                "identity_id": identity_id,
                "first_seen": min(float(prev.get("first_seen", rec.get("first_seen", 0.0))), float(rec.get("first_seen", 0.0))),
                "last_seen": max(float(prev.get("last_seen", 0.0)), float(rec.get("last_seen", 0.0))),
                "observed_sec": observed_sec,
                "coverage": round(coverage, 3),
                "coverage_valid": coverage >= self.daily.min_coverage,
                "sample_count": total_samples,
                "behavior_pct": behavior_pct,
                "active_pct": round(behavior_pct.get("walk", 0.0) + behavior_pct.get("peck", 0.0), 1),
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
                "anomaly_counts": merged_counts,
                "anomaly_duration_sec": round(
                    float(prev.get("anomaly_duration_sec", 0.0)) + float(rec.get("anomaly_duration_sec", 0.0)), 1
                ),
                "monitor_duration_sec": round(
                    float(prev.get("monitor_duration_sec", 0.0)) + float(rec.get("monitor_duration_sec", 0.0)), 1
                ),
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
        if comparison.get("ready") and comparison.get("verdict") in ("Needs Attention", "Monitor"):
            return comparison["verdict"]
        if final_state == "Monitor":
            return "Monitor"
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
                color_tag = det.get("paint_color")
                color_conf = float(det.get("paint_confidence", 0.0) or 0.0)
                if color_tag is None and crop is not None:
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
                        "identity_confidence": 0.0,
                        "identity_reliable": False,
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
            return {
                "identity_id": identity_id,
                "identity_label": (self.identities.get(identity_id) or {}).get("label"),
                "identity_confidence": round(float(identity_confidence), 3),
                "identity_reliable": bool(identity_reliable),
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
            baseline = self.baselines.get(identity["identity_id"]) or {}
            result.append(
                {
                    "identity_id": identity["identity_id"],
                    "label": identity.get("label"),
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
                    "baseline_trusted": bool(baseline.get("trusted", False)),
                }
            )
        return result

    def get_baselines(self) -> dict:
        return self.baselines.all()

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
