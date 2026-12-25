"""Ledger observability (obs) — sidecar diagnostics for the recall path.

Public surface: ``ObsRecorder`` (adapter facade), ``RecallEvent``/``build_event``
(pure model), ``ObsStore`` (sqlite owner). No module here may import ``adapter``.
"""

from .api import ObsRecorder, obs_enabled
from .model import RecallEvent, build_event
from .store import ObsStore, resolve_obs_path

__all__ = [
    "ObsRecorder",
    "ObsStore",
    "RecallEvent",
    "build_event",
    "obs_enabled",
    "resolve_obs_path",
]
