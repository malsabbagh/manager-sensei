"""Reviewed, finite examples for the offline multi-phase proposal sources.

Match the supplied requirement text and goal, never a keyword or repository
name. Keep the old, single-paragraph Notes plan readable as an explicit plan.
"""
from __future__ import annotations

from typing import Any

_PRD_GOAL = "I can save a note, see confirmation and reopen the same note after both a page reload and an application restart."
_PRD_REQUIREMENTS = [
    "Persist notes via a durable storage adapter (C-store).",
    "Save a note through the browser, show Saved confirmation and survive reload (C-save).",
    "Reopen the saved note in a fresh browser context after replacing the app process (C-restart).",
    "Repeat the full journey against a separately built landed artifact (C-landed)."
]

_BUSINESS_GOAL = "Operators retain saved notes across reloads and restarts in Phase 1; keyword search is explicitly deferred."
_BUSINESS_REQUIREMENTS = [
    "Persist notes across reloads and restarts.",
    "Record keyword search (C-search) as an authorized deferral owned by product-director."
]

NOTES_CRITERIA = [
    {
        "criterion_id": "C-store",
        "description": "Storage module persists and audits saved records deterministically.",
        "observable_outcome": "Saved records survive write/read cycles with integrity digest.",
        "priority": "must",
        "origin": "supplied",
        "non_waivable": True,
        "scope_kind": "story",
    },
    {
        "criterion_id": "C-save",
        "description": "Save flow connects browser and service modules to storage interface.",
        "observable_outcome": "Submitting save persists record via I-save-api and I-storage-rw.",
        "priority": "must",
        "origin": "supplied",
        "non_waivable": True,
        "scope_kind": "story",
    },
    {
        "criterion_id": "C-restart",
        "description": "Saved records remain available across full service restart.",
        "observable_outcome": "Integrated check confirms saved record is returned after restart.",
        "priority": "must",
        "origin": "supplied",
        "non_waivable": True,
        "scope_kind": "integration",
    },
    {
        "criterion_id": "C-landed",
        "description": "Release verification confirms landed save feature integrity.",
        "observable_outcome": "Release verification passes on the landed candidate.",
        "priority": "must",
        "origin": "supplied",
        "non_waivable": True,
        "scope_kind": "release",
    },
]


def matches_notes_intake(kind: str, goals: list[str], requirements: list[str], *, legacy: bool = False) -> bool:
    if kind == "prd" and goals == [_PRD_GOAL]:
        return requirements == _PRD_REQUIREMENTS or (legacy and requirements == [_PRD_GOAL])
    return kind == "business_requirement" and goals == [_BUSINESS_GOAL] and requirements == _BUSINESS_REQUIREMENTS


def unrelated_fixture(plan: dict[str, Any], criteria: dict[str, dict[str, Any]]) -> bool:
    """Detect previously materialized example criteria under an unrelated intake."""
    if not all(c["criterion_id"] in criteria for c in NOTES_CRITERIA):
        return False
    proposal = plan["selected_proposal"]
    built_in = isinstance(proposal, dict) and proposal.get("source_id") in (
        "deterministic-planner-v1", "alternate-draft-planner-v1",
    )
    descriptions = [criteria[c["criterion_id"]].get("description") for c in NOTES_CRITERIA]
    copied = descriptions in (_PRD_REQUIREMENTS, [c["description"] for c in NOTES_CRITERIA])
    source = plan["source"]
    return (built_in or copied) and isinstance(source, dict) and not matches_notes_intake(
        source.get("input_kind"), plan["goals"], plan["supplied_requirements"], legacy=True,
    )
