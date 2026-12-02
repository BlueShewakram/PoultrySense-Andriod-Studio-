"""Atomic JSON persistence for the monitoring subsystem.

Every file is written to a temporary sibling, flushed to disk, then
atomically replaced. The previous version is kept as ``<name>.bak`` so a
crash or a truncated write can never destroy the last good state.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
from typing import Any, Callable


class JsonStore:
    """Small, thread-safe, crash-tolerant JSON document store."""

    def __init__(self, path: str, default_factory: Callable[[], Any] = dict):
        self.path = os.path.abspath(path)
        self._default_factory = default_factory
        self._lock = threading.RLock()

    @property
    def backup_path(self) -> str:
        return self.path + ".bak"

    def load(self) -> Any:
        """Load the document, falling back to the backup, then to a default.

        A corrupt primary file is never deleted: it is renamed with a
        ``.corrupt`` suffix so it can be inspected later.
        """
        with self._lock:
            for candidate in (self.path, self.backup_path):
                if not os.path.exists(candidate):
                    continue
                try:
                    with open(candidate, "r", encoding="utf-8") as handle:
                        data = json.load(handle)
                    if isinstance(data, dict):
                        return data
                except (OSError, ValueError, UnicodeDecodeError):
                    if candidate == self.path:
                        try:
                            os.replace(self.path, self.path + ".corrupt")
                        except OSError:
                            pass
                    continue
            return self._default_factory()

    def save(self, data: Any) -> None:
        with self._lock:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            tmp_path = self.path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            if os.path.exists(self.path):
                try:
                    shutil.copy2(self.path, self.backup_path)
                except OSError:
                    pass
            os.replace(tmp_path, self.path)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))
