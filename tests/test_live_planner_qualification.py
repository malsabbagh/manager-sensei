"""Discoverable unittest entrypoint for #119 deterministic planner qualification checks."""
from __future__ import annotations

try:
    from .qualify_live_planner import LivePlannerQualificationTests
except ImportError:
    from qualify_live_planner import LivePlannerQualificationTests

__all__ = ["LivePlannerQualificationTests"]
