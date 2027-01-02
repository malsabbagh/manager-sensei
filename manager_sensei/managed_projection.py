"""Managed local projection consumption for Manager impact & selective replanning (EN-M2 / #182).

Uses ``sensei_core.knowledge.managed.ManagedIndex`` lazily when Sensei Core is
installed and enabled, while preserving Manager's standalone ``plan_impact``
offline path when Core is absent or standalone.

Invariants:
- Snapshot/projection verification runs BEFORE planner route resolution or dispatch.
- Refresh invalidates ONLY affected pending stories and preserves admitted story
  identities and receipts.
- Missing mandatory peers or stale baselines hold cleanly without fetching peers
  or inferring coverage from absence.
- Advisory gateway follow-ups and impact reads NEVER grant authorization or
  schedule jobs.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .core import Refusal, sha
from .core_activation import (
    ManagerCoreOptions,
    resolve_manager_activation,
    summarize_impact_preview,
)
from .planner_impact import plan_impact


@dataclass(frozen=True)
class ManagedRepoPin:
    """One pinned local repository participating in a managed projection."""

    repo_id: str
    root: str | Path
    commit: str
    tree: str
    allowed_paths: tuple[str, ...]
    base_commit: str | None = None
    base_tree: str | None = None


@dataclass(frozen=True)
class ManagedProjectionRequest:
    """Explicit authorized scope for consuming a Core-managed projection in Manager."""

    trust_domain: str
    policy_digest: str
    role: str
    repos: tuple[ManagedRepoPin, ...]
    snapshot_raw: bytes
    grant: dict[str, Any]
    roots: dict[str, str]
    impact_request: dict[str, Any]
    cache_parent: str | Path | None = None
    workspace_root: str | Path | None = None
    no_cache: bool = False
    allow_refresh: bool = False
    revoked: bool = False
    require_complete: bool = True


def _load_managed_index():
    """Lazily import Core's managed index module; returns None if Core is absent or incompatible."""
    try:
        from sensei_core.knowledge.index import Grant
        from sensei_core.knowledge.managed import ManagedIndex, ManagedScope
    except Exception:
        return None
    return Grant, ManagedIndex, ManagedScope


def _verify_pins_match_grant(req: ManagedProjectionRequest) -> str | None:
    """Independently cross-check repository pins against the trusted grant before Core/impact use."""
    grant_repos = req.grant.get("repositories")
    if not isinstance(grant_repos, list) or not grant_repos:
        return "missing_grant_repositories"
    grant_by_id: dict[str, dict[str, Any]] = {}
    for row in grant_repos:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            return "invalid_grant_repository_entry"
        rid = row["id"]
        if rid in grant_by_id:
            return f"duplicate_grant_repository:{rid}"
        grant_by_id[rid] = row
    pin_by_id: dict[str, ManagedRepoPin] = {}
    for pin in req.repos:
        if pin.repo_id in pin_by_id:
            return f"duplicate_repository_pin:{pin.repo_id}"
        pin_by_id[pin.repo_id] = pin
    # Every mandatory repository in the grant must be present in the supplied pins & roots,
    # and neither pins nor roots may introduce ungranted repositories or divergent root paths.
    missing_peers = sorted(set(grant_by_id) - set(pin_by_id))
    if missing_peers:
        return f"missing_mandatory_peer:{','.join(missing_peers)}"
    extra_pins = sorted(set(pin_by_id) - set(grant_by_id))
    if extra_pins:
        return f"unexpected_repository_pin:{','.join(extra_pins)}"
    missing_roots = sorted(set(grant_by_id) - set(req.roots))
    if missing_roots:
        return f"missing_peer_root:{','.join(missing_roots)}"
    extra_roots = sorted(set(req.roots) - set(grant_by_id))
    if extra_roots:
        return f"unexpected_peer_root:{','.join(extra_roots)}"
    if req.grant.get("policy_digest") != req.policy_digest:
        return "policy_digest_mismatch"
    for repo_id, grow in grant_by_id.items():
        pin = pin_by_id[repo_id]
        try:
            pin_root = Path(pin.root).resolve()
            req_root = Path(req.roots[repo_id]).resolve()
        except (OSError, TypeError, ValueError):
            return f"pin_root_mismatch:{repo_id}"
        if pin_root != req_root:
            return f"pin_root_mismatch:{repo_id}"
        if pin.commit != grow.get("commit") or pin.tree != grow.get("tree"):
            return f"stale_repository_pin:{repo_id}"
        grant_paths = set(req.grant.get("paths", {}).get(repo_id, ()))
        if not set(pin.allowed_paths) <= grant_paths:
            return f"path_outside_grant:{repo_id}"
    return None


def resolve_manager_projection(
    request: ManagedProjectionRequest,
    *,
    core_options: ManagerCoreOptions | None = None,
) -> tuple[dict[str, Any], int]:
    """Verify managed index scope, run Manager impact preflight, and return story disposition table.

    Never dispatches models, never schedules jobs, and never modifies admitted stories.
    """
    opts = core_options or ManagerCoreOptions(workflow="initiative", route_class="offline")
    activation = resolve_manager_activation(opts)
    if activation["status"] != "ready":
        return {
            "schema": "sensei.manager.managed-projection/1.0",
            "status": "hold",
            "reason_code": activation["reason_code"],
            "activation": activation,
            "managed_outcomes": {},
            "impact": None,
            "delivery_authorized": False,
            "effects_occurred": False,
        }, int(activation["exit_code"])

    pin_err = _verify_pins_match_grant(request)
    if pin_err is not None:
        return {
            "schema": "sensei.manager.managed-projection/1.0",
            "status": "hold",
            "reason_code": pin_err,
            "activation": activation,
            "managed_outcomes": {},
            "impact": None,
            "delivery_authorized": False,
            "effects_occurred": False,
        }, 3

    effective_mode = activation["effective_mode"]
    managed_outcomes: dict[str, dict[str, Any]] = {}

    if effective_mode in ("preview", "enabled"):
        core_managed = _load_managed_index()
        if core_managed is None:
            return {
                "schema": "sensei.manager.managed-projection/1.0",
                "status": "hold",
                "reason_code": "core_absent",
                "activation": activation,
                "managed_outcomes": {},
                "impact": None,
                "delivery_authorized": False,
                "effects_occurred": False,
            }, 1

        Grant, ManagedIndex, ManagedScope = core_managed
        mgr = ManagedIndex(
            cache_parent=request.cache_parent,
            workspace_root=request.workspace_root,
        )
        for pin in request.repos:
            scope = ManagedScope(
                repository=Path(pin.root),
                commit=pin.commit,
                tree=pin.tree,
                grant=Grant(
                    request.trust_domain,
                    pin.repo_id,
                    request.policy_digest,
                    tuple(pin.allowed_paths),
                ),
                role=request.role,
                revoked=request.revoked,
            )
            try:
                res = mgr.resolve(
                    scope,
                    preview=(effective_mode == "preview"),
                    no_cache=request.no_cache,
                    allow_refresh=request.allow_refresh,
                    base_commit=pin.base_commit,
                    base_tree=pin.base_tree,
                    require_complete=request.require_complete,
                )
            except Exception as exc:
                return {
                    "schema": "sensei.manager.managed-projection/1.0",
                    "status": "hold",
                    "reason_code": f"managed_index_refused:{type(exc).__name__}",
                    "activation": activation,
                    "managed_outcomes": managed_outcomes,
                    "impact": None,
                    "delivery_authorized": False,
                    "effects_occurred": False,
                }, 3

            managed_outcomes[pin.repo_id] = {
                "status": res.status,
                "outcome": res.outcome,
                "reason_code": res.reason_code,
                "cache_decision": res.cache_decision,
                "graph_digest": res.graph_digest,
                "facts_digest": res.facts_digest,
                "partition_key": res.partition_key,
                "effects_occurred": bool(res.effects_occurred),
            }
            if res.status != "ok":
                return {
                    "schema": "sensei.manager.managed-projection/1.0",
                    "status": "hold",
                    "reason_code": res.reason_code,
                    "managed_outcome": res.outcome,
                    "activation": activation,
                    "managed_outcomes": managed_outcomes,
                    "impact": None,
                    "delivery_authorized": False,
                    "effects_occurred": bool(res.effects_occurred),
                }, 3

    # Invoke Manager's independent native impact verification & selective story disposition.
    impact = plan_impact(
        request.snapshot_raw,
        grant=request.grant,
        roots=request.roots,
        request=request.impact_request,
    )
    summary = summarize_impact_preview(impact, activation=activation)
    out = {
        "schema": "sensei.manager.managed-projection/1.0",
        "mode": effective_mode,
        "status": "hold" if impact["status"] == "hold" else impact["status"],
        "reason_code": "impact_hold" if impact["status"] == "hold" else "ok",
        "activation": summary["activation"],
        "managed_outcomes": managed_outcomes,
        "story_table": summary["story_table"],
        "affected_stories": summary["affected_stories"],
        "retained_stories": summary["retained_stories"],
        "admitted_stories": summary["admitted_stories"],
        "unresolved_peers": summary["unresolved_peers"],
        "advisory_followups": summary["advisory_followups"],
        "proposed_batches": summary["proposed_batches"],
        "estimated_work": summary["estimated_work"],
        "impact": impact,
        "projection_binding_sha256": sha({
            "mode": effective_mode,
            "impact_revision_digest": impact.get("revision_digest"),
            "managed_outcomes": {
                k: {"outcome": v["outcome"], "graph_digest": v["graph_digest"], "facts_digest": v["facts_digest"]}
                for k, v in sorted(managed_outcomes.items())
            },
        }),
        "delivery_authorized": False,
        "effects_occurred": any(v.get("effects_occurred") for v in managed_outcomes.values()),
    }
    return out, 3 if impact["status"] == "hold" else 0


__all__ = [
    "ManagedProjectionRequest",
    "ManagedRepoPin",
    "resolve_manager_projection",
]
