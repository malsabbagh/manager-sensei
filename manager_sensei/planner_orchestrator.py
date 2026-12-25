"""Deterministic Manager orchestrator for live 3-persona initiative planning (#118).

Coordinates Product -> Architect -> Tech Lead WITHOUT making a fourth model call:
- Classifies failures into:
  1. correctable stage errors -> targeted single-stage repair within shared
     ``PlannerBudget`` sending ONLY allowed projected inputs + bounded
     field-level ``repair_diagnostics`` (sanitized on every re-call);
  2. owner clarification holds (unresolved PM questions, Architect
     ``behavior_impact_questions``, Tech Lead ``integration_conflicts``) ->
     immediate hold (exit 3), ZERO downstream calls, structured interview;
  3. route/credential/budget/sanitizer failures -> fail-closed hold (exit 3),
     ZERO downstream calls, ZERO fallback.
- Compiles validated ``ProductBrief/v1`` + ``ArchitectureProposal/v1`` +
  ``DeliveryPlan/v1`` into a closed ``sensei.manager.initiative.plan/1.0``
  draft with ZERO granted approvals and ZERO journal/handoff side effects.
- Supports revision invalidation, partial replan, and **zero-call frozen replay**
  via ``prior_draft``.
"""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from .core import Refusal, require, sha
from .initiative_plan import (
    _baseline_plan,
    _make_limits,
    _make_obligation,
    _normalize_request,
    _policy_snapshot,
    _profile_set,
)
from .initiative_schema import (
    DEFAULT_INITIATIVE_LIMITS,
    KNOWN_INITIATIVE_PROFILES,
    PLAN_SCHEMA,
    effective_plan_digest,
    initiative_starts_enabled,
    revision_digest,
    validate_initiative_plan,
    with_computed_digests,
)
from .planner_contracts import (
    PLANNER_RUN_RECEIPT_SCHEMA,
    PLANNER_STAGES,
    PlannerBudget,
    build_planner_budget,
    resolve_stage_routes,
)
from .planner_methods import (
    STAGE_TO_PERSONA,
    mark_observed_methods,
    select_planner_persona_methods,
)
from .planner_projections import (
    project_architecture_input,
    project_delivery_input,
    project_product_input,
)
from .planner_stages import (
    run_architect_stage,
    run_product_stage,
    run_tech_lead_stage,
    source_requirement_digest,
    validate_architecture_proposal,
    validate_delivery_plan,
    validate_product_brief,
)
from .planner_transport import HttpStageTransport, StageTransport
from .privacy_sanitizer import SanitizerSession

PLANNER_DRAFT_SCHEMA = "sensei.manager.planner-draft/1.0"

_NON_REPAIRABLE_CODES = frozenset({
    "unavailable_route",
    "missing_credentials",
    "budget_exceeded",
    "sanitization_unavailable",
    "missing_required_method",
    "unqualified_method",
    "blocked_by_policy",
    "content_digest_mismatch",
    "context_bytes_exceeded",
    "provider_http_error",
    "provider_transport_error",
    "authority_escalation",
    "invented_approval",
    "fabricated_evidence_refused",
    "code_generation_refused",
    "off_domain_output",
    "cross_prd_artifact",
    "stale_upstream_artifact",
    "requirement_fidelity_violation",
})

_DEFAULT_ROLES = ("code", "review", "qa", "manager")


def _select_stage_methods(
    stage: str,
    *,
    method_pack: Path | str | None,
    persona_methods: dict[str, list[dict[str, Any]]] | None,
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]], dict[str, Any] | None]:
    persona = STAGE_TO_PERSONA[stage]
    requested = (persona_methods or {}).get(persona) or (persona_methods or {}).get(stage) or ()
    if not requested and method_pack is None:
        return None, [], None
    sel = select_planner_persona_methods(
        persona=persona,
        requested_methods=requested,
        pack_dir=method_pack,
    )
    selected = sel["selected"] if sel["selected"] else None
    return selected, list(sel["omitted"]), sel


def _method_selection_digest(selection: dict[str, Any] | None) -> str:
    if not isinstance(selection, dict):
        return sha({"selected": [], "omitted": []})
    return sha({
        "persona": selection.get("persona"),
        "selected": [
            {
                "skill_id": m.get("skill_id"),
                "version": m.get("version"),
                "content_sha256": m.get("content_sha256"),
                "qualification_sha256": m.get("qualification_sha256"),
            }
            for m in (selection.get("selected") or ())
        ],
    })


def _owner_decisions_for_stage(clarifications: dict[str, Any] | None, stage: str) -> list[dict[str, Any]]:
    if not isinstance(clarifications, dict):
        return []
    raw = clarifications.get("answers") or clarifications.get("decisions") or ()
    if isinstance(raw, dict):
        return [
            {"question_id": str(k), "answer": str(v), "scope": stage}
            for k, v in sorted(raw.items())
            if isinstance(v, str) and v.strip()
        ]
    out: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict):
            scope = item.get("scope")
            if scope is None or scope in ("all", stage):
                out.append(dict(item))
    return out


def _answered_question_ids(clarifications: dict[str, Any] | None) -> set[str]:
    if not isinstance(clarifications, dict):
        return set()
    raw = clarifications.get("answers") or clarifications.get("decisions") or ()
    if isinstance(raw, dict):
        return {str(k) for k, v in raw.items() if isinstance(v, str) and v.strip()}
    ids: set[str] = set()
    for item in raw:
        if isinstance(item, dict) and item.get("question_id") and item.get("answer"):
            ids.add(str(item["question_id"]))
    return ids


def _verify_prior_stage_record(
    prior_draft: dict[str, Any] | None,
    stage: str,
    *,
    expected_input_digest: str,
    expected_route: dict[str, str],
    expected_method_sha: str,
) -> dict[str, Any] | None:
    if not isinstance(prior_draft, dict) or prior_draft.get("schema") != PLANNER_DRAFT_SCHEMA:
        return None
    stages = prior_draft.get("stages")
    if not isinstance(stages, dict):
        return None
    rec = stages.get(stage)
    if not isinstance(rec, dict):
        return None
    artifact = rec.get("artifact")
    if not isinstance(artifact, dict):
        return None
    # Verify integrity against tampered artifacts or changed provenance.
    if rec.get("artifact_sha256") != sha(artifact):
        return None
    if rec.get("input_digest") != expected_input_digest:
        return None
    if rec.get("route") != expected_route:
        return None
    if rec.get("method_selection_sha256") != expected_method_sha:
        return None
    return rec


def _compile_initiative_plan(
    norm: dict[str, Any],
    brief: dict[str, Any],
    arch: dict[str, Any],
    delivery: dict[str, Any],
    *,
    trusted_profiles: dict[str, dict[str, Any]] | None,
    stage_routes: dict[str, Any],
    stage_digests: dict[str, str],
) -> dict[str, Any]:
    policy = _policy_snapshot(norm)
    needed_ids = tuple(
        dict.fromkeys([
            *(norm.get(r + "_profile") for r in _DEFAULT_ROLES if norm.get(r + "_profile")),
            *(s["route_profile_id"] for s in delivery["stories"]),
            *(chk["profile_id"] for s in delivery["stories"] for chk in s["independent_checks"]),
            *(chk["profile_id"] for chk in delivery["integration_checks"]),
            *(chk["profile_id"] for chk in delivery["release_checks"]),
        ])
    )
    profiles = _profile_set(trusted_profiles, needed_ids)

    def _first_profile_for_role(role: str) -> dict[str, Any]:
        pref = norm.get(role + "_profile")
        if pref and pref in profiles:
            return profiles[pref]
        for prof in profiles.values():
            if prof.get("role") == role:
                return prof
        raise Refusal("unavailable_route", f"No qualified profile available for role {role!r}.", 3)

    qa_prof = _first_profile_for_role("qa")
    review_prof = _first_profile_for_role("review")
    manager_prof = _first_profile_for_role("manager")

    criteria: list[dict[str, Any]] = []
    for c in brief["criteria"]:
        origin = "suggested" if c["origin"] == "inferred" else c["origin"]
        criteria.append({
            "criterion_id": c["criterion_id"],
            "description": c["observable_outcome"],
            "observable_outcome": c["observable_outcome"],
            "priority": c["priority"],
            "origin": origin,
            "non_waivable": c["priority"] in ("must", "p0"),
            "scope_kind": "story",
        })

    # Map features, modules, interfaces with bidirectional consistency required by initiative_schema.
    all_feature_ids = [f["feature_id"] for f in delivery["features"]]
    mod_feature_ids: dict[str, set[str]] = {m["module_id"]: set() for m in arch["modules"]}
    mod_iface_ids: dict[str, set[str]] = {m["module_id"]: set() for m in arch["modules"]}
    iface_feature_ids: dict[str, set[str]] = {i["interface_id"]: set() for i in arch["interfaces"]}
    feat_mod_ids: dict[str, set[str]] = {fid: set() for fid in all_feature_ids}
    feat_iface_ids: dict[str, set[str]] = {fid: set() for fid in all_feature_ids}
    story_iface_ids: dict[str, set[str]] = {s["story_id"]: set() for s in delivery["stories"]}

    for st in delivery["stories"]:
        for fid in st["feature_ids"]:
            for mid in st["module_ids"]:
                mod_feature_ids[mid].add(fid)
                feat_mod_ids[fid].add(mid)

    for iface in arch["interfaces"]:
        iid = iface["interface_id"]
        prod = iface["producer_module_id"]
        mod_iface_ids[prod].add(iid)
        for cons in iface["consumer_module_ids"]:
            mod_iface_ids[cons].add(iid)
            for fid in mod_feature_ids.get(cons, ()) | mod_feature_ids.get(prod, ()):
                iface_feature_ids[iid].add(fid)
                feat_iface_ids[fid].add(iid)
        for st in delivery["stories"]:
            if prod in st["module_ids"] or set(iface["consumer_module_ids"]) & set(st["module_ids"]):
                story_iface_ids[st["story_id"]].add(iid)
        if not iface_feature_ids[iid] and all_feature_ids:
            iface_feature_ids[iid].add(all_feature_ids[0])
            feat_iface_ids[all_feature_ids[0]].add(iid)

    for m in arch["modules"]:
        mid = m["module_id"]
        if not mod_feature_ids[mid] and all_feature_ids:
            mod_feature_ids[mid].add(all_feature_ids[0])
            feat_mod_ids[all_feature_ids[0]].add(mid)

    modules = [
        {
            "module_id": m["module_id"],
            "responsibility": m["responsibility"],
            "feature_ids": sorted(mod_feature_ids[m["module_id"]]),
            "interface_ids": sorted(mod_iface_ids[m["module_id"]]),
            "owned_paths": list(m["allowed_paths"]),
        }
        for m in arch["modules"]
    ]

    mod_desc_by_id = {m["module_id"]: m["responsibility"] for m in arch["modules"]}
    interfaces = [
        {
            "interface_id": iface["interface_id"],
            "producer_module_id": iface["producer_module_id"],
            "consumer_module_ids": list(iface["consumer_module_ids"]),
            "feature_ids": sorted(iface_feature_ids[iface["interface_id"]]),
            "inputs": [mod_desc_by_id[iface["producer_module_id"]]],
            "outputs": [iface["artifact_name"]],
            "failure_behavior": f"Hold downstream consumers until {iface['artifact_name']} is verified.",
        }
        for iface in arch["interfaces"]
    ]

    design_decisions = [
        {
            "decision_id": "DD-planner-arch",
            "title": arch["summary"][:120],
            "rationale": arch["rationale"],
            "trade_offs": list(arch["trade_offs"]) or ["Explicit module boundaries specified upfront."],
            "feature_ids": list(all_feature_ids),
            "module_ids": [m["module_id"] for m in modules],
            "interface_ids": [i["interface_id"] for i in interfaces],
        }
    ]

    features = [
        {
            "feature_id": f["feature_id"],
            "name": f["name"],
            "outcome": f["outcome"],
            "criterion_ids": list(f["criterion_ids"]),
            "module_ids": sorted(feat_mod_ids[f["feature_id"]]),
            "interface_ids": sorted(feat_iface_ids[f["feature_id"]]),
            "decision_ids": ["DD-planner-arch"],
            "integrated_check_required": True,
        }
        for f in delivery["features"]
    ]

    # Phases with deterministic ordering and story membership.
    story_ids_by_phase: dict[str, list[str]] = {p["phase_id"]: [] for p in delivery["phases"]}
    feat_ids_by_phase: dict[str, set[str]] = {p["phase_id"]: set() for p in delivery["phases"]}
    story_phase = {s["story_id"]: s["phase_id"] for s in delivery["stories"]}
    for st in delivery["stories"]:
        story_ids_by_phase[st["phase_id"]].append(st["story_id"])
        feat_ids_by_phase[st["phase_id"]].update(st["feature_ids"])

    phases: list[dict[str, Any]] = []
    for idx, ph in enumerate(delivery["phases"], 1):
        pid = ph["phase_id"]
        pred_phases = sorted({
            story_phase[pred]
            for sid in story_ids_by_phase[pid]
            for s in delivery["stories"] if s["story_id"] == sid
            for pred in s["predecessor_story_ids"]
            if story_phase[pred] != pid
        })
        phases.append({
            "phase_id": pid,
            "title": ph["title"],
            "order": idx,
            "outcome": ph["goal"],
            "predecessor_phase_ids": pred_phases,
            "feature_ids": sorted(feat_ids_by_phase[pid]) or [all_feature_ids[0]],
            "story_ids": story_ids_by_phase[pid],
            "entry_checks": ["Check qualified baseline and approvals."],
            "exit_checks": [f"All mandatory checks pass for phase {pid}."],
        })

    stories: list[dict[str, Any]] = []
    obligations: list[dict[str, Any]] = []
    oracle_ref = norm["oracle_ref"]
    oracle_sha = norm["oracle_sha256"]

    for st in delivery["stories"]:
        sid = st["story_id"]
        code_prof = profiles[st["route_profile_id"]]
        preds = list(st["predecessor_story_ids"])
        pred_sid = preds[0] if preds else None
        pred_out = st["predecessor_outputs"][0] if st["predecessor_outputs"] else None
        inputs = (
            [
                {
                    "kind": "predecessor_output",
                    "ref": f"{preds[0]}:{pred_out or 'output'}",
                    "predecessor_story_id": preds[0],
                    "output_name": pred_out,
                }
            ]
            if preds
            else [{"kind": "baseline", "ref": norm["requirement_ref"], "predecessor_story_id": None, "output_name": None}]
        )
        stories.append({
            "story_id": sid,
            "phase_id": st["phase_id"],
            "story_revision": 1,
            "owner": norm["decision_owner"],
            "outcome": st["outcome"],
            "predecessor_story_ids": preds,
            "module_ids": list(st["module_ids"]),
            "feature_ids": list(st["feature_ids"]),
            "interface_ids": sorted(story_iface_ids[sid]),
            "criterion_ids": list(st["criterion_ids"]),
            "entry_checks": [f"Verify prerequisites for {sid}."],
            "exit_checks": [f"Independent Review, QA, and continuity checks pass for {sid}."],
            "expected_outputs": list(st["named_outputs"]) or [f"{sid}-output"],
            "inputs": inputs,
            "write_paths": list(st["write_paths"]),
            "excluded_scope": list(norm["non_goals"]),
            "permitted_effects": ["read_source", "workspace_write", "local_test"],
            "route_profile_id": code_prof["profile_id"],
            "route_profile_sha256": code_prof["profile_sha256"],
            "max_attempts": norm["per_task_attempts"],
            "handoff_charge_plan": [{
                "operation": f"implement-{sid}",
                "role": "code",
                "capability": "propose_patch",
                "profile_id": code_prof["profile_id"],
                "charged_handoffs": 1,
            }],
            "stop_conditions": ["Hold on failed evidence, unavailable input, or uncertain effects."],
            "derivation_rule": {
                "mode": "deterministic_predecessor_output" if (pred_sid and pred_out) else "base_commit",
                "predecessor_story_id": pred_sid if pred_out else None,
                "output_name": pred_out,
                "require_explicit_child_approval": bool(preds),
            },
        })

        # Deduplicate per-story obligations: reuse role='review' / role='qa' entries
        # from independent_checks so we do not double-charge review/qa handoffs.
        first_cid = st["criterion_ids"][0]
        has_review_chk = False
        has_qa_chk = False
        seen_qa_cids: set[str] = set()
        seen_review_cids: set[str] = set()
        for chk in st["independent_checks"]:
            chk_prof = profiles[chk["profile_id"]]
            role = chk["role"]
            cid = chk["criterion_id"]
            if role == "review":
                if cid in seen_review_cids:
                    continue
                seen_review_cids.add(cid)
                has_review_chk = True
                purpose = "review_candidate"
            else:
                if cid in seen_qa_cids:
                    continue
                seen_qa_cids.add(cid)
                has_qa_chk = True
                purpose = "verify_candidate"
            obligations.append(_make_obligation(
                f"OB-{sid}-{chk['check_id']}", cid, sid, chk_prof, purpose, "story",
                chk["expected_observation"], chk["check_id"], "story_candidate", oracle_ref, oracle_sha,
            ))
        if not has_review_chk:
            obligations.append(_make_obligation(
                f"OB-{sid}-review", first_cid, sid, review_prof, "review_candidate", "story",
                f"Independently assess {sid} against {', '.join(st['criterion_ids'])}.",
                f"CHK-{sid}-review", "story_candidate", oracle_ref, oracle_sha,
            ))
        if not has_qa_chk:
            obligations.append(_make_obligation(
                f"OB-{sid}-qa", first_cid, sid, qa_prof, "verify_candidate", "story",
                f"Independently verify {sid} outcomes.", f"CHK-{sid}-qa", "story_candidate", oracle_ref, oracle_sha,
            ))
        obligations.append(_make_obligation(
            f"OB-{sid}-continuity", first_cid, sid, manager_prof, "prove_continuity", "story",
            f"Verify input/output identity continuity for {sid}.",
            f"CHK-{sid}-continuity", "story_candidate", oracle_ref, oracle_sha,
        ))

    # Emit minimal exact integration obligations: key dedup on (feature_id, criterion_id)
    # so multi-criterion checks never double-charge the same feature/criterion pair.
    integrated_features: set[str] = set()
    integrated_pairs: set[tuple[str, str]] = set()
    integrated_cids: set[str] = set()
    feat_cids_map = {f["feature_id"]: list(f.get("criterion_ids") or ()) for f in delivery["features"]}
    for ichk in delivery["integration_checks"]:
        ip = profiles[ichk["profile_id"]]
        chk_cids = list(ichk["criterion_ids"])
        cid = chk_cids[0] if chk_cids else criteria[0]["criterion_id"]
        target_fid = next(
            (fid for fid in all_feature_ids if fid not in integrated_features and set(chk_cids) & set(feat_cids_map.get(fid, ()))),
            next((fid for fid in all_feature_ids if set(chk_cids) & set(feat_cids_map.get(fid, ()))), all_feature_ids[0]),
        )
        if (target_fid, cid) in integrated_pairs:
            continue
        obligations.append(_make_obligation(
            f"OB-{ichk['check_id']}", cid, target_fid, ip,
            "verify_candidate" if ichk["role"] == "qa" else "review_candidate",
            "integration", ichk["expected_observation"], ichk["check_id"],
            "integrated_candidate", oracle_ref, oracle_sha,
        ))
        integrated_features.add(target_fid)
        integrated_pairs.add((target_fid, cid))
        integrated_cids.add(cid)

    for fid in all_feature_ids:
        if fid in integrated_features:
            continue
        f_cids = feat_cids_map.get(fid) or [criteria[0]["criterion_id"]]
        obligations.append(_make_obligation(
            f"OB-int-{fid}", f_cids[0], fid, qa_prof, "verify_candidate", "integration",
            f"Verify feature {fid} on the integrated candidate.",
            f"CHK-int-{fid}", "integrated_candidate", oracle_ref, oracle_sha,
        ))
        integrated_features.add(fid)
        integrated_pairs.add((fid, f_cids[0]))
        integrated_cids.add(f_cids[0])

    # Ensure every cross-story criterion has an integration obligation.
    stories_per_feature: dict[str, int] = {
        fid: sum(1 for st in delivery["stories"] if fid in st["feature_ids"])
        for fid in all_feature_ids
    }
    for c in criteria:
        cid = c["criterion_id"]
        if cid in integrated_cids:
            continue
        owning_features = [fid for fid in all_feature_ids if cid in feat_cids_map.get(fid, ())]
        story_refs = sum(1 for st in delivery["stories"] if cid in st["criterion_ids"])
        is_cross_story = any(stories_per_feature.get(fid, 0) >= 2 for fid in owning_features) or story_refs >= 2
        if is_cross_story:
            target_fid = owning_features[0] if owning_features else all_feature_ids[0]
            obligations.append(_make_obligation(
                f"OB-int-{target_fid}-{cid}", cid, target_fid, qa_prof, "verify_candidate", "integration",
                f"Verify cross-story criterion {cid} on the integrated candidate.",
                f"CHK-int-{target_fid}-{cid}", "integrated_candidate", oracle_ref, oracle_sha,
            ))
            integrated_cids.add(cid)

    if policy["release_check_required"]:
        rel_cid = "C-release"
        criteria.append({
            "criterion_id": rel_cid,
            "description": "Verify the separate landed build.",
            "observable_outcome": "Landed artifact passes independent release verification.",
            "priority": "must",
            "origin": "policy",
            "non_waivable": True,
            "scope_kind": "release",
        })
        rel_chk = delivery["release_checks"][0] if delivery["release_checks"] else None
        rel_prof = profiles[rel_chk["profile_id"]] if rel_chk else qa_prof
        rel_obs = rel_chk["expected_observation"] if rel_chk else "Verify separate landed artifact."
        obligations.append(_make_obligation(
            "OB-release", rel_cid, all_feature_ids[0], rel_prof, "verify_release",
            "release", rel_obs, "CHK-release", "release_artifact", oracle_ref, oracle_sha,
        ))

    source = {
        "input_kind": norm["input_kind"],
        "requirement_ref": norm["requirement_ref"],
        "requirement_sha256": norm["requirement_sha256"],
        "repository": norm["repository"],
        "base_commit": norm["base_commit"],
        "input_digests": {
            "requirement": norm["requirement_sha256"],
            "product_brief": stage_digests["product"],
            "architecture_proposal": stage_digests["architect"],
            "delivery_plan": stage_digests["tech_lead"],
        },
    }

    role_decisions = {
        "product": {
            "role": "product",
            "decision_owner": norm["decision_owner"],
            "summary": brief["desired_outcome"],
            "rationale": brief["decision_summary"],
            "trade_offs": list(brief["assumptions"]),
            "risks": [],
        },
        "architect": {
            "role": "architect",
            "decision_owner": norm["decision_owner"],
            "summary": arch["summary"],
            "rationale": arch["rationale"],
            "trade_offs": list(arch["trade_offs"]),
            "risks": list(arch["risks"]),
        },
        "tech_lead": {
            "role": "tech_lead",
            "decision_owner": norm["decision_owner"],
            "summary": delivery["summary"],
            "rationale": delivery["rationale"],
            "trade_offs": list(delivery["trade_offs"]),
            "risks": list(delivery["risks"]),
        },
    }

    plan = {
        "schema": PLAN_SCHEMA,
        "initiative_id": norm["initiative_id"],
        "plan_revision": 1,
        "parent_revision_digest": None,
        "source": source,
        "selected_proposal": {
            "proposal_id": f"model-{norm['initiative_id'][:48]}",
            "source_kind": "model_persona_planner",
            "source_id": (
                f"product:{stage_routes['product'].model};"
                f"architect:{stage_routes['architect'].model};"
                f"tech_lead:{stage_routes['tech_lead'].model}"
            ),
            "summary": delivery["summary"],
            "first_slice_rationale": delivery["rationale"],
            "alternatives": [],
        },
        "role_decisions": role_decisions,
        "decision_references": [],
        "policy_snapshot": policy,
        "capability_snapshot": {
            "schema_versions": {"initiative": PLAN_SCHEMA, "native_plan": "sensei.manager.plan/1.0"},
            "limits": dict(DEFAULT_INITIATIVE_LIMITS),
            "qualified_profiles": sorted(profiles.keys()),
            "starts_enabled": initiative_starts_enabled(),
        },
        "profiles": profiles,
        "limits": _make_limits(norm),
        "baseline_plan": _baseline_plan(norm, qa_prof),
        "stop_conditions": ["Stop on missing approvals, failed checks, uncertain effects, or exhausted limits."],
        "goals": [norm["goal"]],
        "examples": list(norm["examples"]),
        "non_goals": list(brief["non_goals"]),
        "constraints": list(norm["constraints"]),
        "decision_owner": norm["decision_owner"],
        "supplied_requirements": list(norm["supplied_requirements"]),
        "suggested_additions": [],
        "assumptions": list(brief["assumptions"]),
        "original_criteria": criteria,
        "selected_criterion_ids": [c["criterion_id"] for c in criteria],
        "deferred_criteria": [],
        "criterion_changes": [],
        "features": features,
        "modules": modules,
        "interfaces": interfaces,
        "design_decisions": design_decisions,
        "phases": phases,
        "stories": stories,
        "obligations": obligations,
        "unresolved_questions": [],
        "approvals": {"behavior": None, "implementation": None, "baseline": None, "child_approvals": {}},
        "history": {
            "recorded_at": "1970-01-01T00:00:00Z",
            "change_summary": "Initial draft compiled by deterministic Manager orchestrator from 3 persona stages.",
            "invalidated_evidence": [],
            "carried_obligations": [],
        },
    }
    return with_computed_digests(plan)


def run_model_planner(
    request: dict[str, Any],
    *,
    planner_config: dict[str, Any],
    trusted_profiles: dict[str, dict[str, Any]] | None = None,
    transport: StageTransport | None = None,
    env: dict[str, str] | None = None,
    method_pack: Path | str | None = None,
    persona_methods: dict[str, list[dict[str, Any]]] | None = None,
    clarifications: dict[str, Any] | None = None,
    prior_draft: dict[str, Any] | None = None,
    pinned_evidence: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    max_repairs_per_stage: int = 1,
) -> tuple[dict[str, Any], int]:
    """Run the 3-persona planner with targeted repair, clarification holds, partial replan, and zero-call replay."""
    available_profiles = trusted_profiles if trusted_profiles is not None else KNOWN_INITIATIVE_PROFILES
    routes = resolve_stage_routes(planner_config, env=env, require_credentials=(transport is None))
    budget: PlannerBudget = build_planner_budget(planner_config)
    norm = _normalize_request(request, mapped=True)
    # Normalize requirements to strings list if dict form was supplied.
    norm_reqs = list(norm["supplied_requirements"])
    norm["requirements"] = norm_reqs
    if "write_paths" not in norm:
        norm["write_paths"] = list(request.get("write_paths") or ())
    if not norm.get("oracle_sha256"):
        norm["oracle_sha256"] = sha({"oracle": norm.get("oracle_ref") or "initiative"})

    sanitizer = SanitizerSession()
    active_transport: StageTransport = HttpStageTransport(env=env) if transport is None else transport
    answered_ids = _answered_question_ids(clarifications)
    src_sha = source_requirement_digest(norm)

    stage_artifacts: dict[str, dict[str, Any]] = {}
    stage_records: dict[str, dict[str, Any]] = {}
    stage_receipts: list[dict[str, Any]] = []
    reused_stages: list[str] = []
    executed_stages: list[str] = []
    invalidated = False

    def _run_with_repair(stage: str, invoke_fn) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        diagnostics: list[dict[str, Any]] | None = None
        last_exc: Refusal | None = None
        for attempt in range(1, max_repairs_per_stage + 2):
            try:
                return invoke_fn(attempt=attempt, repair_diagnostics=diagnostics)
            except Refusal as exc:
                last_exc = exc
                if exc.code in _NON_REPAIRABLE_CODES or attempt > max_repairs_per_stage:
                    raise
                diagnostics = [{
                    "code": exc.code,
                    "field_or_id": stage,
                    "reason": exc.message,
                }]
        assert last_exc is not None
        raise last_exc

    def _hold_for_clarification(stage: str, questions: list[dict[str, Any]]) -> tuple[dict[str, Any], int]:
        draft = {
            "schema": PLANNER_DRAFT_SCHEMA,
            "source_requirement_sha256": src_sha,
            "stages": stage_records,
            "compiled_plan": None,
            "effective_plan_digest": None,
        }
        receipt = {
            "schema": PLANNER_RUN_RECEIPT_SCHEMA,
            "status": "needs_owner_clarification",
            "held_at_stage": stage,
            "reused_stages": reused_stages,
            "executed_stages": executed_stages,
            "calls_made": budget.calls_used,
            "budget": budget.snapshot(),
            "stage_receipts": stage_receipts,
            "delivery_authorized": False,
        }
        return {
            "valid": False,
            "plan": None,
            "effective_plan_digest": None,
            "revision_digest": None,
            "draft": draft,
            "receipt": receipt,
            "interview": {
                "stage": stage,
                "source_requirement_sha256": src_sha,
                "questions": questions,
                "next_action": "Supply owner answers via --clarifications and re-run to continue from the affected stage.",
            },
            "diagnostics": [{
                "code": "needs_owner_clarification",
                "category": "policy_refusal",
                "rule": stage,
                "field_or_id": stage,
                "reason": f"Owner clarification required before proceeding past {stage!r}.",
                "affected_work": [stage],
            }],
        }, 3

    # --- Stage 1: Product ---
    pm_methods, pm_omitted, pm_sel = _select_stage_methods("product", method_pack=method_pack, persona_methods=persona_methods)
    pm_owner_decisions = _owner_decisions_for_stage(clarifications, "product")
    pm_env, _pm_fields, _pm_pd = project_product_input(norm, owner_decisions=pm_owner_decisions)
    pm_prior = None if invalidated else _verify_prior_stage_record(
        prior_draft, "product",
        expected_input_digest=pm_env["request_digest"],
        expected_route=routes["product"].public_summary(),
        expected_method_sha=_method_selection_digest(pm_sel),
    )
    if pm_prior is not None:
        brief = copy.deepcopy(pm_prior["artifact"])
        validate_product_brief(brief, pm_env, expected_source_sha=src_sha)
        stage_records["product"] = pm_prior
        reused_stages.append("product")
    else:
        invalidated = True
        brief, pm_rcpt, _ = _run_with_repair(
            "product",
            lambda attempt, repair_diagnostics: run_product_stage(
                norm,
                route=routes["product"],
                budget=budget,
                sanitizer=sanitizer,
                transport=active_transport,
                operation_id=f"plan:{norm['initiative_id']}:product:a{attempt}",
                attempt=attempt,
                owner_decisions=pm_owner_decisions,
                method_guidance=pm_methods,
                omitted_methods=pm_omitted,
                repair_diagnostics=repair_diagnostics,
            ),
        )
        stage_receipts.append(pm_rcpt)
        executed_stages.append("product")
        stage_records["product"] = {
            "artifact": brief,
            "artifact_sha256": sha(brief),
            "input_digest": pm_env["request_digest"],
            "route": routes["product"].public_summary(),
            "method_selection_sha256": _method_selection_digest(pm_sel),
        }
    stage_artifacts["product"] = brief

    open_pm_qs = [q for q in brief["unresolved_questions"] if q["question_id"] not in answered_ids]
    if open_pm_qs:
        return _hold_for_clarification("product", open_pm_qs)

    # --- Stage 2: Architect ---
    arch_methods, arch_omitted, arch_sel = _select_stage_methods("architect", method_pack=method_pack, persona_methods=persona_methods)
    arch_owner_decisions = _owner_decisions_for_stage(clarifications, "architect")
    arch_env, _arch_fields, _arch_pd = project_architecture_input(
        norm, brief, pinned_evidence=pinned_evidence, owner_decisions=arch_owner_decisions,
    )
    arch_prior = None if invalidated else _verify_prior_stage_record(
        prior_draft, "architect",
        expected_input_digest=arch_env["request_digest"],
        expected_route=routes["architect"].public_summary(),
        expected_method_sha=_method_selection_digest(arch_sel),
    )
    if arch_prior is not None:
        arch = copy.deepcopy(arch_prior["artifact"])
        validate_architecture_proposal(arch, arch_env, expected_source_sha=src_sha, expected_pm_digest=sha(brief))
        stage_records["architect"] = arch_prior
        reused_stages.append("architect")
    else:
        invalidated = True
        arch, arch_rcpt, _ = _run_with_repair(
            "architect",
            lambda attempt, repair_diagnostics: run_architect_stage(
                norm, brief,
                route=routes["architect"],
                budget=budget,
                sanitizer=sanitizer,
                transport=active_transport,
                operation_id=f"plan:{norm['initiative_id']}:architect:a{attempt}",
                attempt=attempt,
                pinned_evidence=pinned_evidence,
                owner_decisions=arch_owner_decisions,
                method_guidance=arch_methods,
                omitted_methods=arch_omitted,
                repair_diagnostics=repair_diagnostics,
            ),
        )
        stage_receipts.append(arch_rcpt)
        executed_stages.append("architect")
        stage_records["architect"] = {
            "artifact": arch,
            "artifact_sha256": sha(arch),
            "input_digest": arch_env["request_digest"],
            "route": routes["architect"].public_summary(),
            "method_selection_sha256": _method_selection_digest(arch_sel),
        }
    stage_artifacts["architect"] = arch

    open_arch_qs = [q for q in arch["behavior_impact_questions"] if q["question_id"] not in answered_ids]
    if open_arch_qs:
        return _hold_for_clarification("architect", open_arch_qs)

    # --- Stage 3: Tech Lead ---
    tl_methods, tl_omitted, tl_sel = _select_stage_methods("tech_lead", method_pack=method_pack, persona_methods=persona_methods)
    policy_snap = _policy_snapshot(norm)
    tl_env, _tl_fields, _tl_pd = project_delivery_input(
        norm, brief, arch, available_profiles=available_profiles, policy_snapshot=policy_snap,
    )
    tl_prior = None if invalidated else _verify_prior_stage_record(
        prior_draft, "tech_lead",
        expected_input_digest=tl_env["request_digest"],
        expected_route=routes["tech_lead"].public_summary(),
        expected_method_sha=_method_selection_digest(tl_sel),
    )
    if tl_prior is not None:
        delivery = copy.deepcopy(tl_prior["artifact"])
        validate_delivery_plan(delivery, tl_env, expected_source_sha=src_sha, expected_arch_digest=sha(arch))
        stage_records["tech_lead"] = tl_prior
        reused_stages.append("tech_lead")
    else:
        invalidated = True
        delivery, tl_rcpt, _ = _run_with_repair(
            "tech_lead",
            lambda attempt, repair_diagnostics: run_tech_lead_stage(
                norm, brief, arch,
                available_profiles=available_profiles,
                route=routes["tech_lead"],
                budget=budget,
                sanitizer=sanitizer,
                transport=active_transport,
                operation_id=f"plan:{norm['initiative_id']}:tech_lead:a{attempt}",
                attempt=attempt,
                policy_snapshot=policy_snap,
                method_guidance=tl_methods,
                omitted_methods=tl_omitted,
                repair_diagnostics=repair_diagnostics,
            ),
        )
        stage_receipts.append(tl_rcpt)
        executed_stages.append("tech_lead")
        stage_records["tech_lead"] = {
            "artifact": delivery,
            "artifact_sha256": sha(delivery),
            "input_digest": tl_env["request_digest"],
            "route": routes["tech_lead"].public_summary(),
            "method_selection_sha256": _method_selection_digest(tl_sel),
        }
    stage_artifacts["tech_lead"] = delivery

    open_tl_conflicts = [c for c in delivery["integration_conflicts"] if c["conflict_id"] not in answered_ids]
    if open_tl_conflicts:
        return _hold_for_clarification("tech_lead", open_tl_conflicts)

    # Zero-call frozen replay re-derives the deterministic compilation and checks
    # exact digest parity so a hand-edited compiled_plan can never pass as valid.
    compiled_plan = _compile_initiative_plan(
        norm,
        brief,
        arch,
        delivery,
        trusted_profiles=available_profiles,
        stage_routes=routes,
        stage_digests={k: stage_records[k]["artifact_sha256"] for k in PLANNER_STAGES},
    )
    if (
        len(reused_stages) == 3
        and isinstance(prior_draft, dict)
        and isinstance(prior_draft.get("compiled_plan"), dict)
    ):
        prior_compiled = prior_draft["compiled_plan"]
        expected_eff = effective_plan_digest(compiled_plan)
        prior_eff = effective_plan_digest(prior_compiled)
        require(
            prior_eff == expected_eff and sha(prior_compiled) == sha(compiled_plan),
            "stale_compiled_plan",
            "Prior draft compiled_plan does not match deterministic compilation of its verified stages.",
            3,
        )
        plan = copy.deepcopy(prior_compiled)
    else:
        plan = compiled_plan

    diag = validate_initiative_plan(
        plan,
        trusted_profiles=available_profiles,
        for_admission=False,
        return_diagnostics=True,
    )
    valid = bool(diag.get("valid"))
    eff_digest = diag.get("effective_plan_digest") or effective_plan_digest(plan)
    rev_digest = diag.get("revision_digest") or revision_digest(plan)

    draft = {
        "schema": PLANNER_DRAFT_SCHEMA,
        "source_requirement_sha256": src_sha,
        "stages": stage_records,
        "compiled_plan": plan if valid else None,
        "effective_plan_digest": eff_digest if valid else None,
    }
    receipt = {
        "schema": PLANNER_RUN_RECEIPT_SCHEMA,
        "status": ("replayed" if len(reused_stages) == 3 else "ok") if valid else "invalid",
        "reused_stages": reused_stages,
        "executed_stages": executed_stages,
        "calls_made": budget.calls_used,
        "budget": budget.snapshot(),
        "stage_receipts": stage_receipts,
        "effective_plan_digest": eff_digest if valid else None,
        "delivery_authorized": False,
    }
    return {
        "valid": valid,
        "plan": plan if valid else None,
        "effective_plan_digest": eff_digest if valid else None,
        "revision_digest": rev_digest if valid else None,
        "draft": draft,
        "receipt": receipt,
        "diagnostics": diag.get("diagnostics", []),
    }, 0 if valid else 3


class ModelProposalSource:
    """``ProposalSource`` adapter backed by the deterministic 3-persona planner."""

    source_id = "model-persona-planner-v1"
    manages_local_projection: bool = True

    def __init__(
        self,
        planner_config: dict[str, Any],
        *,
        transport: StageTransport | None = None,
        env: dict[str, str] | None = None,
        method_pack: Path | str | None = None,
        persona_methods: dict[str, list[dict[str, Any]]] | None = None,
        clarifications: dict[str, Any] | None = None,
        prior_draft: dict[str, Any] | None = None,
        pinned_evidence: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    ) -> None:
        self._planner_config = planner_config
        self._transport = transport
        self._env = env
        self._method_pack = method_pack
        self._persona_methods = persona_methods
        self._clarifications = clarifications
        self._prior_draft = prior_draft
        self._pinned_evidence = pinned_evidence
        self.last_result: dict[str, Any] | None = None

    def propose(
        self,
        request: dict[str, Any],
        *,
        trusted_profiles: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        res, code = run_model_planner(
            request,
            planner_config=self._planner_config,
            trusted_profiles=trusted_profiles,
            transport=self._transport,
            env=self._env,
            method_pack=self._method_pack,
            persona_methods=self._persona_methods,
            clarifications=self._clarifications,
            prior_draft=self._prior_draft,
            pinned_evidence=self._pinned_evidence,
        )
        self.last_result = res
        if code != 0 or not isinstance(res.get("plan"), dict):
            raise Refusal(
                "model_plan_held",
                "Model planner did not produce a valid plan; inspect last_result diagnostics/interview.",
                3,
            )
        return res["plan"]


__all__ = [
    "PLANNER_DRAFT_SCHEMA",
    "ModelProposalSource",
    "run_model_planner",
]
