"""Persistent alert state machine with hysteresis and recovery validation.

States use the project vocabulary: Healthy, Monitor, Needs Attention,
Critical Alert. An alert stays active while its qualifying anomaly persists.
Recovery steps down one level at a time and never happens on missing data or
an uncertain identity.
"""

from __future__ import annotations

import threading
import time
from typing import Optional

from .storage import JsonStore

STATES = ("Healthy", "Monitor", "Needs Attention", "Critical Alert")
RANK = {state: index for index, state in enumerate(STATES)}

TIER_TO_STATE = {
    "Normal": "Healthy",
    "Healthy": "Healthy",
    "Monitor": "Monitor",
    "Suspicious": "Needs Attention",
    "Needs Attention": "Needs Attention",
    "High Concern": "Critical Alert",
    "Critical Alert": "Critical Alert",
    "Critical": "Critical Alert",
}

DEFAULT_ENTER_SEC = {"Monitor": 10.0, "Needs Attention": 20.0, "Critical Alert": 30.0}
DEFAULT_RECOVER_SEC = {"Critical Alert": 60.0, "Needs Attention": 120.0, "Monitor": 180.0}


class AlertStateMachine:
    def __init__(
        self,
        store: JsonStore,
        *,
        enter_sec: Optional[dict] = None,
        recover_sec: Optional[dict] = None,
        stale_sec: float = 120.0,
        occlusion_grace_sec: float = 15.0,
        persist_interval_sec: float = 5.0,
        history_limit: int = 200,
    ):
        self.store = store
        self.enter_sec = dict(DEFAULT_ENTER_SEC)
        if enter_sec:
            self.enter_sec.update({key: float(value) for key, value in enter_sec.items()})
        self.recover_sec = dict(DEFAULT_RECOVER_SEC)
        if recover_sec:
            self.recover_sec.update({key: float(value) for key, value in recover_sec.items()})
        self.stale_sec = max(1.0, float(stale_sec))
        self.occlusion_grace_sec = max(1.0, float(occlusion_grace_sec))
        self.persist_interval_sec = max(0.0, float(persist_interval_sec))
        self.history_limit = max(10, int(history_limit))
        self._lock = threading.RLock()
        self._dirty = False
        self._last_save = 0.0
        self._data = {"schema": 1, "alerts": {}}
        self._load()

    def _load(self) -> None:
        data = self.store.load()
        if not isinstance(data, dict):
            data = {"schema": 1, "alerts": {}}
        data.setdefault("schema", 1)
        if not isinstance(data.get("alerts"), dict):
            data["alerts"] = {}
        self._data = data

    def save(self, *, force: bool = True) -> None:
        with self._lock:
            if not self._dirty and not force:
                return
            self.store.save(self._data)
            self._dirty = False
            self._last_save = time.time()

    def _maybe_save(self, timestamp: float) -> None:
        if timestamp - self._last_save >= self.persist_interval_sec:
            self.save(force=False)

    # ------------------------------------------------------------------- records
    @staticmethod
    def _new_record(identity_id: str, timestamp: float) -> dict:
        return {
            "identity_id": identity_id,
            "state": "Healthy",
            "since": timestamp,
            "updated_at": timestamp,
            "last_seen": timestamp,
            "last_tier": "Normal",
            "data_sufficient": True,
            "identity_confident": True,
            "critical": False,
            "pending_target": None,
            "pending_since": None,
            "recovery_target": None,
            "recovery_since": None,
            "history": [],
        }

    def get(self, identity_id: str) -> Optional[dict]:
        with self._lock:
            record = self._data["alerts"].get(identity_id)
            return dict(record) if record else None

    def all(self) -> dict:
        with self._lock:
            return {key: dict(value) for key, value in self._data["alerts"].items()}

    def active_alerts(self) -> list:
        with self._lock:
            return [
                dict(record)
                for record in self._data["alerts"].values()
                if RANK.get(record.get("state", "Healthy"), 0) > 0
            ]

    def history(self, identity_id: str, since: Optional[float] = None) -> list:
        record = self.get(identity_id)
        if not record:
            return []
        events = record.get("history", [])
        if since is None:
            return list(events)
        return [event for event in events if float(event.get("timestamp", 0.0)) >= float(since)]

    def transitions_since(self, since: float) -> dict:
        result = {}
        with self._lock:
            for identity_id, record in self._data["alerts"].items():
                events = [
                    dict(event)
                    for event in record.get("history", [])
                    if float(event.get("timestamp", 0.0)) >= float(since)
                    and event.get("from") != event.get("to")
                ]
                if events:
                    result[identity_id] = events
        return result

    # --------------------------------------------------------------------- update
    def update(
        self,
        identity_id: str,
        *,
        tier: str,
        timestamp: Optional[float] = None,
        identity_confident: bool = True,
        data_sufficient: bool = True,
        critical_immobility: bool = False,
        reason: str = "",
    ) -> dict:
        timestamp = float(timestamp if timestamp is not None else time.time())
        with self._lock:
            record = self._data["alerts"].get(identity_id)
            if record is None:
                record = self._new_record(identity_id, timestamp)
                self._data["alerts"][identity_id] = record
                self._dirty = True

            timestamp = max(timestamp, float(record.get("updated_at", timestamp)))
            record["updated_at"] = timestamp
            record["last_tier"] = tier

            if not data_sufficient:
                return self._mark_missing_locked(record, timestamp, reason or "data_insufficient")

            record["data_sufficient"] = True
            record["identity_confident"] = bool(identity_confident)
            record["last_seen"] = timestamp

            target_state = "Critical Alert" if critical_immobility else TIER_TO_STATE.get(tier, "Healthy")
            target_rank = RANK[target_state]
            current_state = record.get("state", "Healthy")
            current_rank = RANK.get(current_state, 0)

            if target_rank > current_rank:
                record["critical"] = bool(critical_immobility)
                record["recovery_target"] = None
                record["recovery_since"] = None
                delay = 0.0 if critical_immobility else float(self.enter_sec.get(target_state, 0.0))
                if record.get("pending_target") != target_state or record.get("pending_since") is None:
                    record["pending_target"] = target_state
                    record["pending_since"] = timestamp
                    self._dirty = True
                if timestamp - float(record["pending_since"]) >= delay:
                    self._transition_locked(
                        record,
                        target_state,
                        timestamp,
                        reason or f"enter:{target_state}",
                    )
            elif target_rank < current_rank:
                record["pending_target"] = None
                record["pending_since"] = None
                record["critical"] = False
                if not identity_confident:
                    record["recovery_target"] = None
                    record["recovery_since"] = None
                    self._maybe_save(timestamp)
                    return dict(record)

                step_target = STATES[max(0, current_rank - 1)]
                if record.get("recovery_target") != step_target or record.get("recovery_since") is None:
                    record["recovery_target"] = step_target
                    record["recovery_since"] = timestamp
                    self._dirty = True
                recover_delay = float(self.recover_sec.get(current_state, 0.0))
                if timestamp - float(record["recovery_since"]) >= recover_delay:
                    self._transition_locked(
                        record,
                        step_target,
                        timestamp,
                        reason or f"recover:{step_target}",
                    )
            else:
                # Anomaly persists at the current level: keep the alert active.
                record["pending_target"] = None
                record["pending_since"] = None
                record["recovery_target"] = None
                record["recovery_since"] = None
                record["critical"] = bool(critical_immobility)
                self._dirty = True

            self._maybe_save(timestamp)
            return dict(record)

    def _mark_missing_locked(self, record: dict, timestamp: float, reason: str) -> dict:
        if record.get("data_sufficient", True):
            record["data_sufficient"] = False
            record["recovery_target"] = None
            record["recovery_since"] = None
            self._append_history(record, timestamp, record.get("state", "Healthy"), record.get("state", "Healthy"), f"missing:{reason}")
            self._dirty = True
        record["updated_at"] = timestamp
        return dict(record)

    def mark_missing(self, identity_id: str, *, timestamp: Optional[float] = None, reason: str = "occlusion") -> Optional[dict]:
        timestamp = float(timestamp if timestamp is not None else time.time())
        with self._lock:
            record = self._data["alerts"].get(identity_id)
            if record is None:
                return None
            result = self._mark_missing_locked(record, timestamp, reason)
            self._maybe_save(timestamp)
            return result

    def sweep_missing(self, *, timestamp: Optional[float] = None, grace_sec: Optional[float] = None) -> list:
        """Mark identities not seen for ``grace_sec`` as occluded, without recovery."""
        timestamp = float(timestamp if timestamp is not None else time.time())
        grace = self.occlusion_grace_sec if grace_sec is None else float(grace_sec)
        marked = []
        with self._lock:
            for identity_id, record in self._data["alerts"].items():
                last_seen = float(record.get("last_seen", 0.0))
                if last_seen <= 0.0:
                    continue
                if timestamp - last_seen < grace:
                    continue
                if not record.get("data_sufficient", True):
                    continue
                self._mark_missing_locked(record, timestamp, "occlusion")
                marked.append(identity_id)
            if marked:
                self._maybe_save(timestamp)
        return marked

    def restore(self, *, now: Optional[float] = None) -> list:
        """Prepare loaded state after a restart.

        A record whose last observation is older than ``stale_sec`` keeps its
        state but is marked data-insufficient, so it cannot silently recover
        until fresh observations arrive.
        """
        now = float(now if now is not None else time.time())
        changed = []
        with self._lock:
            for identity_id, record in self._data["alerts"].items():
                last_seen = float(record.get("last_seen", 0.0))
                if last_seen and (now - last_seen) > self.stale_sec:
                    if record.get("data_sufficient", True):
                        record["data_sufficient"] = False
                        record["recovery_target"] = None
                        record["recovery_since"] = None
                        self._append_history(
                            record,
                            now,
                            record.get("state", "Healthy"),
                            record.get("state", "Healthy"),
                            "stale_after_restart",
                        )
                        self._dirty = True
                        changed.append(identity_id)
            if changed:
                self.save(force=True)
        return changed

    def _transition_locked(self, record: dict, new_state: str, timestamp: float, reason: str) -> None:
        previous = record.get("state", "Healthy")
        if previous == new_state:
            return
        record["state"] = new_state
        record["since"] = timestamp
        record["pending_target"] = None
        record["pending_since"] = None
        record["recovery_target"] = None
        record["recovery_since"] = None
        record["critical"] = bool(record.get("critical")) and new_state == "Critical Alert"
        self._append_history(record, timestamp, previous, new_state, reason)
        self._dirty = True
        self.save(force=True)

    def _append_history(self, record: dict, timestamp: float, previous: str, new_state: str, reason: str) -> None:
        history = record.setdefault("history", [])
        history.append(
            {
                "timestamp": round(float(timestamp), 3),
                "from": previous,
                "to": new_state,
                "state": new_state,
                "reason": reason,
            }
        )
        if len(history) > self.history_limit:
            del history[: len(history) - self.history_limit]
