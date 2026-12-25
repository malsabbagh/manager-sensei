"""Strict allowlisted context projections for planner stages (#113).

Each builder constructs a closed ``sensei.manager.<stage>-input/1.0`` envelope
containing ONLY the declared fields required for that persona call. Unused
intake keys, chat history, prior prompts, raw model responses, unselected
upstream fields, and unrelated source material never cross a stage boundary.
"""
from __future__ import annotations

import copy
from typing import Any

from .core import canonical, require, sha
from .planner_contracts import (
    ARCHITECTURE_INPUT_SCHEMA,
    DELIVERY_INPUT_SCHEMA,
    PRODUCT_INPUT_SCHEMA,
    validate_stage_input_envelope,
)

MAX_PINNED_EVIDENCE_BYTES = 32768
MAX_PINNED_EVIDENCE_ITEMS = 8


def _build_envelope(
    *,
    schema: str,
    stage: str,
    repo: str,
    base_commit: str,
    upstream: list[dict[str, str]],
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[str], str]:
    subject = {"repo": repo, "base": base_commit, "head": None}
    request_digest = sha({
        "schema": schema,
        "stage": stage,
        "subject": subject,
        "upstream": upstream,
        "payload": payload,
    })
    envelope = {
        "schema": schema,
        "stage": stage,
        "subject": subject,
        "request_digest": request_digest,
        "upstream": upstream,
        "payload": payload,
    }
    validate_stage_input_envelope(envelope, expected_stage=stage)
    projected_fields = sorted(payload.keys())
    projection_digest = sha(payload)
    return envelope, projected_fields, projection_digest


def _clean_repair_diagnostics(repair_diagnostics: list[dict[str, Any]] | None) -> list[dict[str, str]] | None:
    if repair_diagnostics is None:
        return None
    cleaned: list[dict[str, str]] = []
    for item in repair_diagnostics:
        if not isinstance(item, dict):
            continue
        cleaned.append({
            "code": str(item.get("code") or "validation_error")[:80],
            "field_or_id": str(item.get("field_or_id") or "")[:128],
            "reason": str(item.get("reason") or "")[:400],
        })
    return cleaned


def _clean_owner_decisions(owner_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in owner_decisions:
        if not isinstance(item, dict):
            continue
        entry: dict[str, str] = {}
        for key in ("question_id", "decision_id", "owner", "answer", "scope"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                entry[key] = val.strip()
        if entry:
            out.append(entry)
    return out


def _clean_requirements(norm_request: dict[str, Any]) -> list[dict[str, str]]:
    raw = norm_request.get("requirements") or ()
    rows: list[dict[str, str]] = []
    for idx, item in enumerate(raw, 1):
        if isinstance(item, dict):
            rid = str(item.get("requirement_id") or f"R{idx}").strip()
            text = str(item.get("text") or "")
        else:
            rid = f"R{idx}"
            text = str(item)
        require(bool(rid) and bool(text.strip()), "invalid_contract", f"Requirement {rid!r} must have nonempty text.", 2)
        rows.append({"requirement_id": rid, "text": text})
    require(bool(rows), "invalid_contract", "At least one requirement is required for product planning.", 2)
    return rows


def project_product_input(
    norm_request: dict[str, Any],
    *,
    owner_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    repair_diagnostics: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[str], str]:
    """Project authoritative intake fields only into ``sensei.manager.product-input/1.0``."""
    repo = str(norm_request["repository"])
    base_commit = str(norm_request["base_commit"])
    payload: dict[str, Any] = {
        "input_kind": str(norm_request.get("input_kind") or "prd"),
        "title": str(norm_request.get("title") or norm_request.get("goal") or ""),
        "goal": str(norm_request.get("goal") or ""),
        "requirement_ref": str(norm_request.get("requirement_ref") or ""),
        "requirements": _clean_requirements(norm_request),
        "examples": [str(x) for x in (norm_request.get("examples") or ())],
        "constraints": [str(x) for x in (norm_request.get("constraints") or ())],
        "non_goals": [str(x) for x in (norm_request.get("non_goals") or ())],
        "decision_owner": str(norm_request.get("decision_owner") or ""),
        "owner_decisions": _clean_owner_decisions(owner_decisions),
    }
    diag = _clean_repair_diagnostics(repair_diagnostics)
    if diag is not None:
        payload["repair_diagnostics"] = diag
    return _build_envelope(
        schema=PRODUCT_INPUT_SCHEMA,
        stage="product",
        repo=repo,
        base_commit=base_commit,
        upstream=[],
        payload=payload,
    )


def project_architecture_input(
    norm_request: dict[str, Any],
    product_brief: dict[str, Any],
    *,
    pinned_evidence: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    owner_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    repair_diagnostics: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[str], str]:
    """Project selected PM outcomes/criteria + bounded evidence into ``architecture-input/1.0``.

    Deliberately excludes PM ``assumptions``, ``unresolved_questions``,
    ``decision_summary``, raw responses, prompts, and conversation history.
    """
    repo = str(norm_request["repository"])
    base_commit = str(norm_request["base_commit"])

    selected_outcomes = [
        {
            "outcome_id": str(o["outcome_id"]),
            "requirement_ids": [str(r) for r in o.get("requirement_ids", ())],
            "statement": str(o["statement"]),
        }
        for o in (product_brief.get("outcomes") or ())
        if isinstance(o, dict) and o.get("outcome_id") and o.get("statement")
    ]
    selected_criteria = [
        {
            "criterion_id": str(c["criterion_id"]),
            "requirement_id": str(c["requirement_id"]),
            "observable_outcome": str(c["observable_outcome"]),
            "priority": str(c.get("priority") or "must"),
            "origin": str(c.get("origin") or "supplied"),
        }
        for c in (product_brief.get("criteria") or ())
        if isinstance(c, dict) and c.get("criterion_id") and c.get("observable_outcome")
    ]

    bounded_ev: list[dict[str, str]] = []
    used_bytes = 0
    for item in pinned_evidence:
        require(len(bounded_ev) < MAX_PINNED_EVIDENCE_ITEMS, "budget_exceeded", f"Too many pinned evidence items (max {MAX_PINNED_EVIDENCE_ITEMS}).", 3)
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        excerpt = str(item.get("excerpt") or "")
        if not path or not excerpt:
            continue
        entry = {
            "path": path,
            "sha256": str(item.get("sha256") or sha({"path": path, "excerpt": excerpt})),
            "excerpt": excerpt,
        }
        size = len(canonical(entry))
        require(used_bytes + size <= MAX_PINNED_EVIDENCE_BYTES, "budget_exceeded", f"Pinned evidence exceeds {MAX_PINNED_EVIDENCE_BYTES} bytes.", 3)
        bounded_ev.append(entry)
        used_bytes += size

    payload: dict[str, Any] = {
        "goal": str(norm_request.get("goal") or ""),
        "constraints": [str(x) for x in (norm_request.get("constraints") or ())],
        "non_goals": [str(x) for x in (product_brief.get("non_goals") or norm_request.get("non_goals") or ())],
        "selected_outcomes": selected_outcomes,
        "selected_criteria": selected_criteria,
        "owner_decisions": _clean_owner_decisions(owner_decisions),
        "pinned_evidence": bounded_ev,
    }
    diag = _clean_repair_diagnostics(repair_diagnostics)
    if diag is not None:
        payload["repair_diagnostics"] = diag

    pm_proj_digest = sha({
        "selected_outcomes": selected_outcomes,
        "selected_criteria": selected_criteria,
        "non_goals": payload["non_goals"],
    })
    upstream = [{
        "artifact_id": "product_brief",
        "artifact_digest": sha(product_brief),
        "projection_digest": pm_proj_digest,
    }]
    return _build_envelope(
        schema=ARCHITECTURE_INPUT_SCHEMA,
        stage="architect",
        repo=repo,
        base_commit=base_commit,
        upstream=upstream,
        payload=payload,
    )


def _clean_profiles(available_profiles: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for pid in sorted(available_profiles.keys()):
        prof = available_profiles[pid]
        if not isinstance(prof, dict):
            continue
        ev_pol = prof.get("evidence_policy") if isinstance(prof.get("evidence_policy"), dict) else {}
        rows.append({
            "profile_id": str(prof.get("profile_id") or pid),
            "role": str(prof.get("role") or ""),
            "qualified": bool(prof.get("qualified", False)),
            "qa_stage": prof.get("qa_stage"),
            "capabilities": [str(c) for c in (prof.get("capabilities") or ())],
            "required_evidence": [str(e) for e in (ev_pol.get("required_evidence") or ())],
        })
    return rows


def project_delivery_input(
    norm_request: dict[str, Any],
    product_brief: dict[str, Any],
    architecture_proposal: dict[str, Any],
    *,
    available_profiles: dict[str, dict[str, Any]],
    policy_snapshot: dict[str, Any] | None = None,
    owner_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    repair_diagnostics: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[str], str]:
    """Project selected PM criteria + selected Architecture contracts + profiles into ``delivery-input/1.0``.

    Deliberately excludes full PM/Architect artifacts, assumptions, rationales,
    trade-offs, risks, raw responses, prompts, and conversation history.
    """
    repo = str(norm_request["repository"])
    base_commit = str(norm_request["base_commit"])

    selected_criteria = [
        {
            "criterion_id": str(c["criterion_id"]),
            "requirement_id": str(c["requirement_id"]),
            "observable_outcome": str(c["observable_outcome"]),
            "priority": str(c.get("priority") or "must"),
        }
        for c in (product_brief.get("criteria") or ())
        if isinstance(c, dict) and c.get("criterion_id") and c.get("observable_outcome")
    ]
    modules = [
        {
            "module_id": str(m["module_id"]),
            "name": str(m.get("name") or m["module_id"]),
            "responsibility": str(m.get("responsibility") or ""),
            "allowed_paths": [str(p) for p in (m.get("allowed_paths") or ())],
            "criterion_ids": [str(c) for c in (m.get("criterion_ids") or ())],
        }
        for m in (architecture_proposal.get("modules") or ())
        if isinstance(m, dict) and m.get("module_id")
    ]
    interfaces = [
        {
            "interface_id": str(i["interface_id"]),
            "producer_module_id": str(i.get("producer_module_id") or ""),
            "consumer_module_ids": [str(c) for c in (i.get("consumer_module_ids") or ())],
            "artifact_name": str(i.get("artifact_name") or ""),
        }
        for i in (architecture_proposal.get("interfaces") or ())
        if isinstance(i, dict) and i.get("interface_id")
    ]
    dependencies = [
        copy.deepcopy(d)
        for d in (architecture_proposal.get("dependencies") or ())
        if isinstance(d, dict)
    ]
    integration_obligations = [
        copy.deepcopy(o)
        for o in (architecture_proposal.get("integration_obligations") or ())
        if isinstance(o, dict)
    ]
    pol = policy_snapshot if isinstance(policy_snapshot, dict) else {}
    policy_constraints = {
        "baseline_required": bool(pol.get("baseline_required", norm_request.get("baseline_required", True))),
        "release_check_required": bool(pol.get("release_check_required", norm_request.get("release_check_required", False))),
        "hosted_review_required": bool(pol.get("hosted_review_required", norm_request.get("hosted_review_required", False))),
    }
    payload: dict[str, Any] = {
        "selected_criteria": selected_criteria,
        "modules": modules,
        "interfaces": interfaces,
        "dependencies": dependencies,
        "integration_obligations": integration_obligations,
        "allowed_write_paths": [str(p) for p in (norm_request.get("write_paths") or ())],
        "policy_constraints": policy_constraints,
        "available_profiles": _clean_profiles(available_profiles),
        "owner_decisions": _clean_owner_decisions(owner_decisions),
    }
    diag = _clean_repair_diagnostics(repair_diagnostics)
    if diag is not None:
        payload["repair_diagnostics"] = diag

    upstream = [
        {
            "artifact_id": "product_brief",
            "artifact_digest": sha(product_brief),
            "projection_digest": sha({"selected_criteria": selected_criteria}),
        },
        {
            "artifact_id": "architecture_proposal",
            "artifact_digest": sha(architecture_proposal),
            "projection_digest": sha({
                "modules": modules,
                "interfaces": interfaces,
                "dependencies": dependencies,
                "integration_obligations": integration_obligations,
            }),
        },
    ]
    return _build_envelope(
        schema=DELIVERY_INPUT_SCHEMA,
        stage="tech_lead",
        repo=repo,
        base_commit=base_commit,
        upstream=upstream,
        payload=payload,
    )


__all__ = [
    "MAX_PINNED_EVIDENCE_BYTES",
    "MAX_PINNED_EVIDENCE_ITEMS",
    "project_architecture_input",
    "project_delivery_input",
    "project_product_input",
]
