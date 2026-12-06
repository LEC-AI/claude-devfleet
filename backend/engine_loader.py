"""Centralized DevFleet dispatch-engine loader.

Selects the active engine from ``DEVFLEET_ENGINE``:
  - ``sdk`` (default): Claude Code Python SDK (``sdk_engine``), falling back to ``cli``
  - ``cli``: Claude CLI subprocess dispatcher (``dispatcher``)
  - ``agy``: Google Antigravity CLI engine (``agy_engine``)
"""
from __future__ import annotations

import os
from types import ModuleType


def get_engine_name() -> str:
    raw = os.environ.get("DEVFLEET_ENGINE", "sdk").strip().lower()
    if raw in ("agy", "antigravity"):
        return "agy"
    if raw == "cli":
        return "cli"
    return "sdk"


def get_engine() -> tuple[str, ModuleType]:
    """Return ``(resolved_engine_name, engine_module)``."""
    name = get_engine_name()
    if name == "agy":
        import agy_engine
        return "agy", agy_engine
    if name == "cli":
        import dispatcher
        return "cli", dispatcher
    try:
        import sdk_engine
        return "sdk", sdk_engine
    except ImportError:
        import dispatcher
        return "cli (sdk_engine import failed)", dispatcher
