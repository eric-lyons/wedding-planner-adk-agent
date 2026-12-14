"""Wedding Planner ADK multi-agent package."""

from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = ["agent", "app", "root_agent"]


def __getattr__(name: str) -> Any:
    """Lazily expose root_agent, app, and agent module to avoid circular imports."""
    if name in {"agent", "app", "root_agent"}:
        agent_module = import_module(".agent", __name__)
        if name == "agent":
            return agent_module
        return getattr(agent_module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
