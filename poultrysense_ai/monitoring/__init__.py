"""Persistent monitoring subsystem: identity, daily stats, baselines, alerts."""

from .alerts import AlertStateMachine, STATES
from .baseline import BaselineManager
from .behavior_daily import DailyBehaviorAggregator
from .color_tag import BackPaintColorDetector
from .identity import IdentityRegistry
from .service import MonitoringService

__all__ = [
    "AlertStateMachine",
    "BackPaintColorDetector",
    "BaselineManager",
    "DailyBehaviorAggregator",
    "IdentityRegistry",
    "MonitoringService",
    "STATES",
]
