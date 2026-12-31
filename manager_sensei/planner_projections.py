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
    ADVICE_INPUT_SCHEMA,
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
    expected_schema: str | None = None,
    allow_custom_stage: bool = False,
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
    validate_stage_input_envelope(
        envelope,
        expected_stage=stage,
        expected_schema=expected_schema,
        allow_custom_stage=allow_custom_stage,
    )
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
            "code": str(item.get("code") or "validation_error"),
            "field_or_id": str(item.get("field_or_id") or ""),
            "reason": str(item.get("reason") or ""),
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
    if "selected_story_scopes" in norm_request:
        payload["selected_criterion_ids"] = sorted({
            cid for story in norm_request["selected_story_scopes"] for cid in story["criterion_ids"]
        })
    if "plan_limits" in norm_request:
        payload["plan_limits"] = dict(norm_request["plan_limits"]["effective"])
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


def project_pinned_evidence(pinned_evidence) -> list[dict[str, str]]:
    """Treat supplied evidence units as required. Never drop invalid or oversized context."""
    require(isinstance(pinned_evidence, (list, tuple)), "invalid_contract", "Expected a list of pinned evidence.")
    require(len(pinned_evidence) <= MAX_PINNED_EVIDENCE_ITEMS, "budget_exceeded",
            f"Received {len(pinned_evidence)} pinned evidence items, maximum {MAX_PINNED_EVIDENCE_ITEMS}.", 3)
    entries, size = [], 0
    for index, item in enumerate(pinned_evidence, 1):
        require(isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip()
                and isinstance(item.get("excerpt"), str) and item["excerpt"].strip(),
                "invalid_contract", f"Pinned evidence {index} requires a path and a complete excerpt.")
        path, excerpt = item["path"].strip(), item["excerpt"]
        entry = {
            "path": path, "excerpt": excerpt,
            "sha256": str(item.get("sha256") or sha({"path": path, "excerpt": excerpt})),
        }
        size += len(canonical(entry))
        require(size <= MAX_PINNED_EVIDENCE_BYTES, "budget_exceeded",
                f"Pinned evidence needs {size} bytes through item {index}, maximum {MAX_PINNED_EVIDENCE_BYTES}.", 3)
        entries.append(entry)
    return entries


def project_architecture_input(
    norm_request: dict[str, Any],
    product_brief: dict[str, Any],
    *,
    pinned_evidence: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    owner_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    upstream_advice: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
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

    bounded_ev = project_pinned_evidence(pinned_evidence)

    payload: dict[str, Any] = {
        "goal": str(norm_request.get("goal") or ""),
        "constraints": [str(x) for x in (norm_request.get("constraints") or ())],
        "non_goals": [str(x) for x in (product_brief.get("non_goals") or norm_request.get("non_goals") or ())],
        "selected_outcomes": selected_outcomes,
        "selected_criteria": selected_criteria,
        "owner_decisions": _clean_owner_decisions(owner_decisions),
        "pinned_evidence": bounded_ev,
    }
    if "selected_story_scopes" in norm_request:
        payload["selected_write_paths"] = sorted({
            path for story in norm_request["selected_story_scopes"] for path in story["write_paths"]
        })
    if "plan_limits" in norm_request:
        payload["plan_limits"] = dict(norm_request["plan_limits"]["effective"])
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
    if upstream_advice:
        clean_adv = _clean_upstream_advice(upstream_advice)
        if clean_adv:
            payload["upstream_advice"] = clean_adv
            for adv in upstream_advice:
                if isinstance(adv, dict) and adv.get("stage_id"):
                    upstream.append({
                        "artifact_id": f"advice:{adv['stage_id']}",
                        "artifact_digest": sha(adv),
                        "projection_digest": sha(_advice_projection(adv)),
                    })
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
    upstream_advice: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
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
    if "selected_story_scopes" in norm_request:
        payload["selected_story_scopes"] = copy.deepcopy(norm_request["selected_story_scopes"])
    if "plan_limits" in norm_request:
        payload["plan_limits"] = dict(norm_request["plan_limits"]["effective"])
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
    if upstream_advice:
        clean_adv = _clean_upstream_advice(upstream_advice)
        if clean_adv:
            payload["upstream_advice"] = clean_adv
            for adv in upstream_advice:
                if isinstance(adv, dict) and adv.get("stage_id"):
                    upstream.append({
                        "artifact_id": f"advice:{adv['stage_id']}",
                        "artifact_digest": sha(adv),
                        "projection_digest": sha(_advice_projection(adv)),
                    })
    return _build_envelope(
        schema=DELIVERY_INPUT_SCHEMA,
        stage="tech_lead",
        repo=repo,
        base_commit=base_commit,
        upstream=upstream,
        payload=payload,
    )


def _advice_projection(adv: dict[str, Any]) -> dict[str, Any]:
    return {
        "stage_id": str(adv.get("stage_id") or ""),
        "summary": str(adv.get("summary") or ""),
        "notes": [str(x) for x in (adv.get("notes") or ())],
        "risks": [str(x) for x in (adv.get("risks") or ())],
        "constraints": [str(x) for x in (adv.get("constraints") or ())],
        "integration_considerations": [str(x) for x in (adv.get("integration_considerations") or ())],
        "limitations": [str(x) for x in (adv.get("limitations") or ())],
    }


def _clean_upstream_advice(upstream_advice: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    return [_advice_projection(adv) for adv in upstream_advice if isinstance(adv, dict) and adv.get("stage_id")]


def project_advice_input(
    stage_id: str,
    reads: tuple[str, ...] | list[str],
    norm_request: dict[str, Any],
    upstream_artifacts: dict[str, dict[str, Any]],
    *,
    pinned_evidence: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    owner_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    repair_diagnostics: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[str], str]:
    """Project ONLY the declared named typed ports into ``sensei.manager.advice-input/1.0``.

    Undeclared fields and upstream artifacts are strictly excluded from ``payload``.
    """
    repo = str(norm_request["repository"])
    base_commit = str(norm_request["base_commit"])
    brief = upstream_artifacts.get("product") or {}
    arch = upstream_artifacts.get("architect") or {}

    payload: dict[str, Any] = {}
    product_proj: dict[str, Any] = {}
    arch_proj: dict[str, Any] = {}

    for port in reads:
        if port == "request.requirements":
            payload["requirements"] = _clean_requirements(norm_request)
        elif port == "request.goal":
            payload["goal"] = str(norm_request.get("goal") or "")
        elif port == "request.constraints":
            payload["constraints"] = [str(x) for x in (norm_request.get("constraints") or ())]
        elif port == "request.non_goals":
            payload["non_goals"] = [str(x) for x in (norm_request.get("non_goals") or ())]
        elif port == "request.owner_decisions":
            payload["owner_decisions"] = _clean_owner_decisions(owner_decisions)
        elif port == "request.pinned_evidence":
            payload["pinned_evidence"] = project_pinned_evidence(pinned_evidence)
        elif port == "product.outcomes":
            val = copy.deepcopy(list(brief.get("outcomes") or ()))
            payload["outcomes"] = val
            product_proj["outcomes"] = val
        elif port == "product.criteria":
            val = copy.deepcopy(list(brief.get("criteria") or ()))
            payload["criteria"] = val
            product_proj["criteria"] = val
        elif port == "product.assumptions":
            val = [str(x) for x in (brief.get("assumptions") or ())]
            payload["assumptions"] = val
            product_proj["assumptions"] = val
        elif port == "product.questions":
            val = copy.deepcopy(list(brief.get("unresolved_questions") or ()))
            payload["product_questions"] = val
            product_proj["unresolved_questions"] = val
        elif port == "architect.modules":
            val = copy.deepcopy(list(arch.get("modules") or ()))
            payload["modules"] = val
            arch_proj["modules"] = val
        elif port == "architect.interfaces":
            val = copy.deepcopy(list(arch.get("interfaces") or ()))
            payload["interfaces"] = val
            arch_proj["interfaces"] = val
        elif port == "architect.dependencies":
            val = copy.deepcopy(list(arch.get("dependencies") or ()))
            payload["dependencies"] = val
            arch_proj["dependencies"] = val
        elif port == "architect.integration_obligations":
            val = copy.deepcopy(list(arch.get("integration_obligations") or ()))
            payload["integration_obligations"] = val
            arch_proj["integration_obligations"] = val
        elif port == "architect.tradeoffs":
            val = [str(x) for x in (arch.get("trade_offs") or ())]
            payload["tradeoffs"] = val
            arch_proj["trade_offs"] = val
        elif port == "architect.questions":
            val = copy.deepcopy(list(arch.get("behavior_impact_questions") or ()))
            payload["architect_questions"] = val
            arch_proj["behavior_impact_questions"] = val

    upstream_refs: list[dict[str, str]] = []
    if product_proj:
        upstream_refs.append({
            "artifact_id": "product_brief",
            "artifact_digest": sha(brief),
            "projection_digest": sha(product_proj),
        })
    if arch_proj:
        upstream_refs.append({
            "artifact_id": "architecture_proposal",
            "artifact_digest": sha(arch),
            "projection_digest": sha(arch_proj),
        })

    if owner_decisions and "owner_decisions" not in payload:
        payload["owner_decisions"] = _clean_owner_decisions(owner_decisions)
    diag = _clean_repair_diagnostics(repair_diagnostics)
    if diag is not None:
        payload["repair_diagnostics"] = diag

    return _build_envelope(
        schema=ADVICE_INPUT_SCHEMA,
        stage=stage_id,
        repo=repo,
        base_commit=base_commit,
        upstream=upstream_refs,
        payload=payload,
        expected_schema=ADVICE_INPUT_SCHEMA,
        allow_custom_stage=True,
    )


__all__ = [
    "MAX_PINNED_EVIDENCE_BYTES",
    "MAX_PINNED_EVIDENCE_ITEMS",
    "project_advice_input",
    "project_architecture_input",
    "project_delivery_input",
    "project_product_input",
    "project_pinned_evidence",
]


def project_story_impact(story, facts, policies, retry, known_symbols):
    """Project a story's verified evidence into locally reviewable persona inputs."""
    buckets = {key: [] for key in ("interfaces", "reverse_callers", "tests", "adrs", "advisories")}
    by_kind = {"symbol": "interfaces", "call": "reverse_callers", "import": "reverse_callers",
               "test": "tests", "rule": "adrs", "hint": "advisories"}
    peers = set()
    for fact in sorted(facts, key=lambda row: row["id"]):
        entry = {key: fact[key] for key in ("id", "kind", "repo", "path", "subject")}
        entry["target"] = fact["target"] if fact["target"] in known_symbols else ""
        buckets[by_kind[fact["kind"]]].append(entry)
        if fact["kind"] != "hint":
            peers.add(fact["repo"])
    refs = {key: [fact["id"] for fact in values] for key, values in buckets.items() if key != "advisories"}
    product = {"story_id": story["story_id"], "obligations": story["obligations"]}
    architect = product | {"interfaces": story["interfaces"], "evidence": refs,
                           "policy_digests": policies, "retry": retry,
                           "assumptions": story["assumptions"]}
    delivery = architect | {"edits": story["edits"], "predecessors": story["predecessors"]}
    return buckets | {"affected_repositories": sorted(peers),
                      "persona_digests": {"product": sha(product), "architect": sha(architect),
                                          "tech_lead": sha(delivery)}}
