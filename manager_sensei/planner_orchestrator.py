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
import re
from pathlib import Path
from typing import Any

from .core import HEX, ID, Refusal, require, sha
from .initiative_plan import (
    _baseline_plan,
    _make_limits,
    _make_obligation,
    _model_plan_capacity,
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
    PlannerDispatchHold,
)
from .planner_methods import STAGE_TO_PERSONA
from .planner_projections import (
    project_advice_input,
    project_architecture_input,
    project_delivery_input,
    project_product_input,
    project_pinned_evidence,
)
from .planner_personas import (
    ADVICE_KIND,
    ResolvedPersonaStage,
    resolve_planning_workflow_for_transport,
)
from .planner_stages import (
    _IMPACT_PROMPT_CLAUSES,
    _check_no_prompt_override_or_approval,
    _has_unnegated_match,
    run_advice_stage,
    run_architect_stage,
    run_product_stage,
    run_tech_lead_stage,
    source_requirement_digest,
    validate_advice_output,
    validate_architecture_proposal,
    validate_delivery_plan,
    validate_product_brief,
)
from .planner_cli_transport import PlannerStageTransport
from .planner_transport import StageTransport
from .outbound_privacy import PRIVACY_REFUSAL, current_privacy, require_export_clean, require_saved_privacy
from .protected_planner import current_protected_scope, verify_protected_export
from .planner_evidence import EVIDENCE_REFUSAL, EvidenceRefusal, current_evidence, restore_evidence
from .planner_provider import PROVIDER_REFUSAL, ProviderRefusal, current_provider, require_saved_provider, route_request
from .privacy_sanitizer import SanitizerSession
from .workspace_planner_journal import PlannerAttemptJournal

PLANNER_DRAFT_SCHEMA = "sensei.manager.planner-draft/1.0"

_NON_REPAIRABLE_CODES = frozenset({
    "planner_attempt_uncertain",
    "planner_attempt_journal_invalid",
    "planner_attempt_context_mismatch",
    "unavailable_route",
    "missing_credentials",
    "budget_exceeded",
    "sanitization_unavailable",
    "missing_required_method",
    "unqualified_method",
    "blocked_by_policy",
    "content_digest_mismatch",
    "context_bytes_exceeded",
    "required_calls_reserved",
    "incomplete_stage_output",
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
    "contradictory_clarification",
    "invalid_clarification",
})

_OPTIONAL_ADVICE_NON_SKIPPABLE_CODES = frozenset({
    "planner_stage_prerequisite",
    "incomplete_stage_output",
    "provider_http_error",
    "provider_transport_error",
    "planner_attempt_uncertain",
    "planner_attempt_journal_invalid",
    "planner_attempt_context_mismatch",
    "authority_escalation",
    "invented_approval",
    "code_generation_refused",
    "fabricated_evidence_refused",
    "budget_exceeded",
    "missing_credentials",
    "sanitization_unavailable",
    "unavailable_route",
    "invalid_persona_overlay",
    "invalid_persona_graph",
    "unauthorized_persona_skill",
})

_DEFAULT_ROLES = ("code", "review", "qa", "manager")
_VALID_CLARIFICATION_SCOPES = frozenset({"product", "architect", "tech_lead", "all"})
_REQUIREMENT_DROP_RE = re.compile(
    r"(?i)\b(?:drop|remove|delete|omit|ignore|abandon|waive|skip|cancel)\s+"
    r"(?:the\s+|all\s+|any\s+)?(?:supplied\s+)?(?:requirements?|criteria|criterion|R\d+|C-R\d+)"
    r"(?!\s+(?:stub|stubs|mock|mocks|fixture|fixtures|duplicate|redundant|comment|comments|helper|helpers|test|tests|check|checks|log|logs|warning|warnings)\b)\b"
)
_OPEN_ITEM_SPECS: dict[str, tuple[str, str]] = {
    "product": ("unresolved_questions", "question_id"),
    "architect": ("behavior_impact_questions", "question_id"),
    "tech_lead": ("integration_conflicts", "conflict_id"),
}


def _method_selection_digests(stage: str, selection: dict[str, Any] | None) -> tuple[str, ...]:
    """Return the write digest first, then any compatible read-only v1 digest.

    Only a freshly resolved selection enters this function. Frozen stages carry
    a digest, never a selection. Before omission accounting a pack supplied an
    empty, persona-specific selection even to roles with no requests.
    """
    persona = STAGE_TO_PERSONA.get(stage)
    if selection is None:
        current = sha({"selected": [], "omitted": []})
        return (current, sha({"persona": persona, "selected": []})) if persona else (current,)

    require(
        persona is not None and isinstance(selection, dict) and selection.get("persona") == persona
        and isinstance(selection.get("selected"), list) and isinstance(selection.get("omitted"), list),
        "invalid_contract", f"Invalid method selection for {stage!r}.", 2,
    )
    keys = ("skill_id", "version", "content_sha256", "qualification_sha256")
    references = []
    for method in selection["selected"]:
        require(
            isinstance(method, dict) and method.get("persona") == persona
            and all(isinstance(method.get(k), str) and method[k].strip() for k in keys),
            "invalid_contract", f"Incomplete or mismatched method reference for {stage!r}.", 2,
        )
        references.append({key: method[key] for key in keys})
    omitted = []
    for item in selection["omitted"]:
        require(
            isinstance(item, dict)
            and all(isinstance(item.get(k), str) and item[k].strip() for k in ("skill_id", "reason")),
            "invalid_contract", f"Incomplete omission reference for {stage!r}.", 2,
        )
        omitted.append((item["skill_id"], item["reason"]))

    legacy = {"persona": persona, "selected": references}
    current = sha({**legacy, "omitted": sorted(omitted)})
    # A legacy digest cannot establish an omission reason.
    return (current,) if omitted else (current, sha(legacy))


def _extract_prior_open_ids(
    prior_draft: dict[str, Any] | None,
    *,
    extra_stages: tuple[str, ...] = (),
) -> tuple[bool, dict[str, set[str]]]:
    all_stages = tuple(PLANNER_STAGES) + tuple(s for s in extra_stages if s not in PLANNER_STAGES)
    open_ids: dict[str, set[str]] = {st: set() for st in all_stages}
    if not isinstance(prior_draft, dict) or prior_draft.get("schema") != PLANNER_DRAFT_SCHEMA:
        return False, open_ids
    stages = prior_draft.get("stages")
    if not isinstance(stages, dict):
        return False, open_ids
    specs: dict[str, tuple[str, str]] = dict(_OPEN_ITEM_SPECS)
    for sid in extra_stages:
        if sid not in specs:
            specs[sid] = ("questions", "question_id")
    for stage, (field_name, id_key) in specs.items():
        rec = stages.get(stage)
        if not isinstance(rec, dict):
            continue
        artifact = rec.get("artifact")
        if not isinstance(artifact, dict) or rec.get("artifact_sha256") != sha(artifact):
            continue
        for item in artifact.get(field_name) or ():
            if isinstance(item, dict) and item.get(id_key):
                open_ids[stage].add(str(item[id_key]))
    return True, open_ids


def _prepare_stage_clarifications(
    clarifications: dict[str, Any] | None,
    prior_draft: dict[str, Any] | None,
    *,
    extra_stages: tuple[str, ...] = (),
) -> tuple[dict[str, list[dict[str, str]]], list[dict[str, str]], bool]:
    """Normalize, validate, check contradictions/overrides, and stage-route owner clarifications."""
    all_stages = tuple(PLANNER_STAGES) + tuple(s for s in extra_stages if s not in PLANNER_STAGES)
    valid_scopes = _VALID_CLARIFICATION_SCOPES | frozenset(extra_stages)
    routed: dict[str, list[dict[str, str]]] = {st: [] for st in all_stages}
    if clarifications is None:
        return routed, [], False
    require(
        isinstance(clarifications, dict),
        "invalid_clarification",
        "Clarifications must be a JSON object.",
        2,
    )
    allowed_top = {"schema", "answers", "decisions"}
    extra_top = set(clarifications.keys()) - allowed_top
    require(
        not extra_top,
        "invalid_clarification",
        f"Unknown clarifications top-level key(s): {', '.join(sorted(extra_top))}.",
        2,
    )
    entries: list[dict[str, Any]] = []
    for bucket in ("answers", "decisions"):
        raw = clarifications.get(bucket)
        if raw is None:
            continue
        if isinstance(raw, dict):
            for k, v in sorted(raw.items()):
                qid = str(k).strip()
                require(bool(qid), "invalid_clarification", f"{bucket} keys must be nonempty question IDs.", 2)
                require(isinstance(v, str), "invalid_clarification", f"{bucket}.{qid} must be a string.", 2)
                if not v.strip():
                    continue
                entries.append({"question_id": qid, "answer": v.strip(), "scope": None})
        elif isinstance(raw, list):
            for idx, item in enumerate(raw):
                require(
                    isinstance(item, dict),
                    "invalid_clarification",
                    f"{bucket}[{idx}] must be a JSON object.",
                    2,
                )
                scope = item.get("scope")
                if scope is not None:
                    require(
                        isinstance(scope, str) and scope in valid_scopes,
                        "invalid_clarification",
                        f"{bucket}[{idx}].scope must be one of {sorted(valid_scopes)}.",
                        2,
                    )
                ans = item.get("answer")
                if ans is None:
                    continue
                require(
                    isinstance(ans, str),
                    "invalid_clarification",
                    f"{bucket}[{idx}].answer must be a string.",
                    2,
                )
                if not ans.strip():
                    continue
                qid = item.get("question_id")
                did = item.get("decision_id")
                clean_qid = qid.strip() if isinstance(qid, str) and qid.strip() else ""
                clean_did = did.strip() if isinstance(did, str) and did.strip() else ""
                require(
                    bool(clean_qid or clean_did),
                    "invalid_clarification",
                    f"{bucket}[{idx}] must include a nonempty question_id or decision_id.",
                    2,
                )
                clean: dict[str, Any] = {"answer": ans.strip(), "scope": scope}
                if clean_qid:
                    clean["question_id"] = clean_qid
                if clean_did:
                    clean["decision_id"] = clean_did
                owner = item.get("owner")
                if isinstance(owner, str) and owner.strip():
                    clean["owner"] = owner.strip()
                entries.append(clean)
        else:
            raise Refusal("invalid_clarification", f"clarifications.{bucket} must be an object or list.", 2)

    if not entries:
        return routed, [], False

    # Check policy overrides, requirement weakening, and contradictions before any LLM call.
    seen_qids: dict[str, str] = {}
    seen_dids: dict[str, str] = {}
    for entry in entries:
        _check_no_prompt_override_or_approval(entry, stage="clarification")
        answer = entry["answer"]
        require(
            not _has_unnegated_match(_REQUIREMENT_DROP_RE, answer),
            "contradictory_clarification",
            "Owner clarification attempts to drop, omit, or waive a supplied requirement or criterion.",
            3,
        )
        normalized_ans = " ".join(answer.split())
        if "question_id" in entry:
            qid = entry["question_id"]
            if qid in seen_qids and seen_qids[qid] != normalized_ans:
                raise Refusal(
                    "contradictory_clarification",
                    f"Conflicting owner answers provided for question_id {qid!r}.",
                    3,
                )
            seen_qids[qid] = normalized_ans
        if "decision_id" in entry:
            did = entry["decision_id"]
            if did in seen_dids and seen_dids[did] != normalized_ans:
                raise Refusal(
                    "contradictory_clarification",
                    f"Conflicting owner answers provided for decision_id {did!r}.",
                    3,
                )
            seen_dids[did] = normalized_ans

    has_prior, prior_open = _extract_prior_open_ids(prior_draft, extra_stages=extra_stages)
    untargeted: list[dict[str, str]] = []
    for entry in entries:
        scope = entry.get("scope")
        base = {k: str(v) for k, v in entry.items() if k != "scope" and isinstance(v, str)}
        if scope in all_stages:
            routed[scope].append({**base, "scope": scope})
        elif scope == "all":
            for st in all_stages:
                routed[st].append({**base, "scope": st})
        elif has_prior:
            qid = base.get("question_id")
            matched = [st for st in all_stages if qid and qid in prior_open[st]]
            if matched:
                for st in matched:
                    routed[st].append({**base, "scope": st})
            else:
                untargeted.append(base)
        else:
            for st in all_stages:
                routed[st].append({**base, "scope": st})

    for st in all_stages:
        deduped: list[dict[str, str]] = []
        seen_digests: set[str] = set()
        for entry in routed[st]:
            dig = sha(entry)
            if dig not in seen_digests:
                seen_digests.add(dig)
                deduped.append(entry)
        deduped.sort(key=lambda d: (d.get("question_id", ""), d.get("decision_id", ""), sha(d)))
        routed[st] = deduped
    return routed, untargeted, True


def _verify_prior_held_stage_without_matching_answer(
    prior_draft: dict[str, Any] | None,
    stage: str,
    *,
    stage_decisions: list[dict[str, str]],
    base_env_fn,
    expected_route: dict[str, str],
    expected_method_shas: tuple[str, ...],
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]] | None:
    """If prior stage is verified and held on open items with unchanged base input and no matching answer, reuse & hold.

    Lazily computes ``base_env_fn()`` only when a verified held stage record
    actually exists, and returns ``(rec, open_items, base_env)`` so the caller
    always re-validates the reused artifact against ``base_env``.
    """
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
    if rec.get("artifact_sha256") != sha(artifact):
        return None
    if rec.get("route") != expected_route:
        return None
    if rec.get("method_selection_sha256") not in expected_method_shas:
        return None
    field_name, id_key = _OPEN_ITEM_SPECS[stage]
    open_items = artifact.get(field_name) or []
    if not isinstance(open_items, list) or not open_items:
        return None
    open_ids = {str(it[id_key]) for it in open_items if isinstance(it, dict) and it.get(id_key)}
    stage_qids = {str(d["question_id"]) for d in stage_decisions if d.get("question_id")}
    if open_ids and stage_qids.isdisjoint(open_ids):
        base_env = base_env_fn()
        if rec.get("input_digest") != base_env["request_digest"]:
            return None
        return rec, list(open_items), base_env
    return None


def _build_decision_references(
    applied_owner_decisions: dict[str, list[dict[str, str]]] | None,
    *,
    default_owner: str,
) -> list[dict[str, str]]:
    if not applied_owner_decisions:
        return []
    refs: list[dict[str, str]] = []
    used_ids: set[str] = set()
    ordered_keys = list(PLANNER_STAGES) + sorted(
        k for k in applied_owner_decisions.keys() if k not in PLANNER_STAGES
    )
    for stage in ordered_keys:
        for entry in applied_owner_decisions.get(stage) or ():
            raw_did = entry.get("decision_id") or ""
            raw_qid = entry.get("question_id") or ""
            if raw_did and ID.fullmatch(raw_did) is not None and raw_did not in used_ids:
                did = raw_did
            else:
                slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw_qid or raw_did).strip("-._") or "q"
                base_did = f"DEC-{stage}-{slug}"[:120]
                did = base_did
                suffix = 2
                while did in used_ids:
                    did = f"{base_did[:112]}-{suffix}"
                    suffix += 1
            used_ids.add(did)
            label = raw_qid or raw_did or "decision"
            refs.append({
                "decision_id": did,
                "kind": "owner_clarification",
                "owner": entry.get("owner") or default_owner,
                "authority_ref": f"clarification:{stage}:{label}:{sha(entry)[:16]}",
                "scope": stage,
            })
    return refs


def _replay_digest(record: dict[str, Any]) -> str:
    # Artifact bytes have their own digest, checked independently below.
    return sha({k: v for k, v in record.items() if k not in ("artifact", "replay_sha256")})


def _has_replay_evidence(record: dict[str, Any], *, optional: bool) -> bool:
    if record.get("replay_sha256") != _replay_digest(record):
        return False
    # A changed live input can invalidate a downstream stage. A missing
    # historical binding must never be mistaken for that permission to send.
    if not isinstance(record.get("input_digest"), str) or not HEX.fullmatch(record["input_digest"]):
        return False
    if record.get("status") == "optional_skipped":
        reason = record.get("reason")
        return (optional and record.get("finish_reason") == "optional_skipped"
                and isinstance(reason, str) and bool(reason) and reason not in _OPTIONAL_ADVICE_NON_SKIPPABLE_CODES)
    return (
        record.get("finish_reason") in ("stop", "not_reported")
        and type(record.get("attempt")) is int and record["attempt"] > 0
        and all(isinstance(record.get(key), str) and HEX.fullmatch(record[key])
                for key in ("request_sha256", "response_sha256", "projected_fields_digest"))
        and isinstance(record.get("artifact"), dict)
        and record.get("artifact_sha256") == sha(record["artifact"])
    )


def _verify_prior_stage_record(
    prior_draft: dict[str, Any] | None,
    stage: str,
    *,
    expected_input_digest: str,
    expected_route: dict[str, str],
    expected_method_shas: tuple[str, ...],
    expected_profile_sha: str,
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
    if rec.get("method_selection_sha256") not in expected_method_shas:
        return None
    if rec.get("profile_sha256") != expected_profile_sha:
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
    applied_owner_decisions: dict[str, list[dict[str, str]]] | None = None,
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
            "title": arch["summary"],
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

    input_digests = {
        "requirement": norm["requirement_sha256"],
        "product_brief": stage_digests["product"],
        "architecture_proposal": stage_digests["architect"],
        "delivery_plan": stage_digests["tech_lead"],
    }
    has_applied_decisions = bool(
        applied_owner_decisions
        and any(bool(v) for v in applied_owner_decisions.values())
    )
    if has_applied_decisions:
        input_digests["owner_decisions"] = sha(applied_owner_decisions)

    source = {
        "input_kind": norm["input_kind"],
        "requirement_ref": norm["requirement_ref"],
        "requirement_sha256": norm["requirement_sha256"],
        "repository": norm["repository"],
        "base_commit": norm["base_commit"],
        "input_digests": input_digests,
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
        "decision_references": _build_decision_references(
            applied_owner_decisions,
            default_owner=norm["decision_owner"],
        ),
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
    invocation_route: dict[str, Any] | None = None,
    persona_overlay: dict[str, Any] | Path | str | None = None,
    inline_prompts: dict[str, str] | None = None,
    method_pack: Path | str | None = None,
    persona_methods: dict[str, list[dict[str, Any]]] | None = None,
    clarifications: dict[str, Any] | None = None,
    prior_draft: dict[str, Any] | None = None,
    pinned_evidence: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    max_repairs_per_stage: int | None = None,
    replan_changed_stages: bool = False,
    resume_stage: str | None = None,
    attempt_journal: PlannerAttemptJournal | None = None,
    impact_input: dict[str, Any] | None = None,
    core_options: Any = None,
    managed_projection: Any = None,
) -> tuple[dict[str, Any], int]:
    """Run the validated persona planning workflow with repair, clarification holds, selective replan, and zero-call replay."""
    prior_activation_mode = (
        prior_draft.get("activation_mode")
        if isinstance(prior_draft, dict) and isinstance(prior_draft.get("activation_mode"), str)
        else None
    )
    resolved_activation: dict[str, Any] | None = None
    effective_core_opts: Any = core_options
    if core_options is not None or prior_activation_mode == "enabled" or managed_projection is not None:
        from dataclasses import replace as _dc_replace
        from .core_activation import ManagerCoreOptions, resolve_manager_activation, summarize_impact_preview

        if managed_projection is not None and core_options is None and prior_activation_mode != "enabled":
            return {
                "schema": "sensei.manager.managed-projection/1.0",
                "status": "refused",
                "reason_code": "managed_projection_requires_core_mode",
                "remediation": "Supply core_options resolving to preview or enabled mode when passing managed_projection.",
                "plan": None,
                "calls_made": 0,
                "delivery_authorized": False,
                "effects_occurred": False,
            }, 2

        opts = core_options if core_options is not None else ManagerCoreOptions(
            core_mode="standalone",
            workflow="initiative",
            route_class="api",
        )
        if prior_activation_mode == "enabled":
            opts = _dc_replace(opts, admitted_mode="enabled")
        effective_core_opts = opts
        resolved_activation = resolve_manager_activation(opts)
        if resolved_activation["status"] != "ready":
            return resolved_activation, int(resolved_activation["exit_code"])
        if managed_projection is not None and resolved_activation["effective_mode"] == "standalone":
            return {
                "schema": "sensei.manager.managed-projection/1.0",
                "status": "refused",
                "reason_code": "managed_projection_requires_core_mode",
                "remediation": "Managed projections require preview or enabled Core mode, not standalone.",
                "activation": resolved_activation,
                "plan": None,
                "calls_made": 0,
                "delivery_authorized": False,
                "effects_occurred": False,
            }, 2
        if resolved_activation["effective_mode"] == "preview":
            from .planner_impact import plan_impact, validate_native_scope

            norm_prev = _normalize_request(request, model_plan=True)
            if managed_projection is not None:
                from .managed_projection import resolve_manager_projection

                proj_out, proj_code = resolve_manager_projection(managed_projection, core_options=opts)
                if proj_out.get("impact") is not None and proj_out["impact"].get("status") == "ready":
                    validate_native_scope(proj_out["impact"], norm_prev)
                return proj_out, proj_code
            if impact_input is not None:
                prev_impact = plan_impact(**impact_input)
                if prev_impact["status"] == "ready":
                    validate_native_scope(prev_impact, norm_prev)
                return summarize_impact_preview(prev_impact, activation=resolved_activation, norm_request=norm_prev), (
                    3 if prev_impact["status"] == "hold" else 0
                )
            return {
                "schema": "sensei.manager.core-preview/1.0",
                "mode": "preview",
                "status": "ready",
                "activation": resolved_activation,
                "plan": None,
                "calls_made": 0,
                "delivery_authorized": False,
                "effects_occurred": False,
            }, 0

    protected = current_protected_scope()
    if protected is not None:
        protected.verify_request_identity(request)
    scoped = current_evidence()
    if scoped is not None and (impact_input is not None or current_privacy() is None):
        raise EvidenceRefusal()
    saved_evidence = attempt_journal.doc.get("checkpoint_evidence") if attempt_journal is not None else None
    if attempt_journal is not None and any(
        "checkpoint_intent" in row for row in attempt_journal.doc["attempts"].values()
    ) and saved_evidence is None:
        raise EvidenceRefusal()
    impact = restore_evidence(prior_draft, saved_evidence)
    prior_stages_input = (prior_draft or {}).get("stages") if isinstance(prior_draft, dict) else None
    prior_impact = isinstance(prior_draft, dict) and (
        "impact_binding" in prior_draft or (isinstance(prior_stages_input, dict) and any(
            isinstance(row, dict) and "impact_sha256" in row for row in prior_stages_input.values()))
    )
    require(not prior_impact or impact_input is not None or managed_projection is not None or impact is not None, "impact_input_required",
            "Recheck the required impact inputs before replaying this draft.", 3)
    managed_proj_meta: dict[str, Any] | None = None
    if managed_projection is not None:
        from .managed_projection import resolve_manager_projection

        proj_out, proj_code = resolve_manager_projection(managed_projection, core_options=effective_core_opts)
        if proj_out.get("impact") is None:
            return {
                "valid": False, "plan": None, "impact": None, "projection": proj_out,
                "receipt": {"schema": PLANNER_RUN_RECEIPT_SCHEMA, "status": "impact_hold",
                            "reason": proj_out.get("reason_code"), "calls_made": 0, "delivery_authorized": False},
                "diagnostics": [],
            }, proj_code
        impact = proj_out["impact"]
        managed_proj_meta = {
            "mode": proj_out.get("mode"),
            "managed_outcomes": proj_out.get("managed_outcomes", {}),
            "projection_binding_sha256": proj_out.get("projection_binding_sha256"),
        }
    elif impact_input is not None:
        from .planner_impact import plan_impact

        require(attempt_journal is None and resume_stage is None, "impact_entrypoint_unsupported",
                "Use the standalone initiative planner for this impact proposal.", 3)
        impact = plan_impact(**impact_input)
    if impact is not None:
        from .planner_impact import validate_native_delivery, validate_native_scope

        if impact["status"] != "ready":
            hold_out = {
                "valid": False, "plan": None, "impact": impact,
                "receipt": {"schema": PLANNER_RUN_RECEIPT_SCHEMA, "status": "impact_hold",
                            "calls_made": 0, "delivery_authorized": False},
                "diagnostics": [],
            }
            if protected is not None:
                verify_protected_export(hold_out["receipt"], destination="manager:planner-receipt")
            return hold_out, 3
        norm_with_impact = _normalize_request(request, model_plan=True)
        validate_native_scope(impact, norm_with_impact)
        norm_with_impact["selected_story_scopes"] = [
            {"story_id": sid, "write_paths": [edit["path"] for edit in story["edits"]],
             "criterion_ids": story["obligations"], "predecessor_story_ids": story["predecessors"]}
            for sid, story in impact["stories"].items() if story["status"] == "ready"
        ]
        if scoped is not None and attempt_journal is not None:
            attempt_journal.doc["checkpoint_evidence"] = copy.deepcopy(scoped.record)
    available_profiles = trusted_profiles if trusted_profiles is not None else KNOWN_INITIATIVE_PROFILES
    if max_repairs_per_stage is not None:
        invocation_route = {**(invocation_route or {}), "max_retries": max_repairs_per_stage}
    provider = current_provider()
    if provider is not None and current_privacy() is None:
        raise ProviderRefusal()
    workflow, guidance_by_stage = resolve_planning_workflow_for_transport(
        planner_config,
        persona_overlay=persona_overlay,
        inline_prompts=inline_prompts,
        method_pack=method_pack,
        persona_methods=persona_methods,
        env=env,
        require_credentials=(transport is None and provider is None),
        invocation_route=invocation_route,
    )
    require(
        resume_stage is None or resume_stage == "compile" or resume_stage in workflow.stage_ids,
        "stage_mismatch",
        "The selected planner stage is not in the bound recipe.",
        3,
    )
    pinned_evidence = project_pinned_evidence(pinned_evidence)
    routes = workflow.routes_map()
    budget = workflow.budget
    privacy = current_privacy()
    active_transport: StageTransport = PlannerStageTransport(env=env) if transport is None else transport
    if protected is not None:
        for st in workflow.stages:
            protected.verify_route_for_stage(st.stage_id, st.route, active_transport)
    if provider is not None:
        for route in routes.values():
            if route.cli_profile is not None and (route.provider != "gemini-cli"
                                                   or route.cli_profile.live_admission != "admitted"):
                raise ProviderRefusal()
            provider.confirm(route_request(route, budget, provider.extras))
    if privacy is not None and pinned_evidence:
        privacy.access("manager:pinned-evidence", tuple(item["path"] for item in pinned_evidence))
    if prior_draft is not None:
        require_saved_privacy(prior_draft)
        require_saved_provider(prior_draft)
        require_export_clean(prior_draft, destination="manager:planner-cache")
    if attempt_journal is not None:
        require("compile" not in workflow.stage_ids, "invalid_persona_graph",
                "The planner workspace reserves 'compile' for deterministic compilation.", 3)
        attempt_journal.bind_workflow(sha({
            "stages": [
                [st.stage_id, st.profile_sha256, st.route.protocol, st.route.endpoint,
                 st.route.timeout_seconds, st.route.api_key_env]
                for st in workflow.stages
            ],
            "budget": budget.policy(),
            "methods": {
                st.stage_id: _method_selection_digests(st.stage_id, selection)[0]
                for st in workflow.stages if (selection := st.method_selection) is not None
            },
            "pinned_evidence_sha256": sha(pinned_evidence),
            **({
                "checkpoint_evidence_sha256": scoped.record["digest"],
                "selected_story_scopes_sha256": sha(norm_with_impact["selected_story_scopes"]),
            } if scoped is not None else {}),
            **({"provider_binding_sha256": provider.binding} if provider is not None else {}),
            "non_repairable_refusals": sorted(_NON_REPAIRABLE_CODES),
            "non_skippable_advice_refusals": sorted(_OPTIONAL_ADVICE_NON_SKIPPABLE_CODES),
            **({"outbound_privacy_sha256": privacy.binding} if privacy is not None else {}),
        }), budget)
    norm = norm_with_impact if impact is not None else _normalize_request(request, model_plan=True)

    def check_capacity(bounds: dict[str, Any], *, after_product: bool = False) -> None:
        if not bounds["insufficient"]:
            return
        details = ", ".join(
            f"{key}={bounds['effective'][key]} ({bounds['sources'][key]}, minimum {bounds['minimum'][key]})"
            for key in bounds["insufficient"]
        )
        refusal = Refusal("budget_exceeded", f"Insufficient plan capacity before dispatch: {details}.", 3)
        if after_product:
            hold = PlannerDispatchHold(refusal, stage="product", budget=budget)
            hold.receipt["plan_limits"] = bounds
            raise hold
        raise refusal

    check_capacity(norm["plan_limits"])
    intake_limits_sha = sha(norm["plan_limits"]["effective"])
    # Normalize requirements to strings list if dict form was supplied.
    norm_reqs = list(norm["supplied_requirements"])
    norm["requirements"] = norm_reqs
    if "write_paths" not in norm:
        norm["write_paths"] = list(request.get("write_paths") or ())
    if not norm.get("oracle_sha256"):
        norm["oracle_sha256"] = sha({"oracle": norm.get("oracle_ref") or "initiative"})

    sanitizer = privacy.native if privacy is not None else SanitizerSession()
    advice_stage_ids = tuple(st.stage_id for st in workflow.stages if st.kind == ADVICE_KIND)
    stage_decisions, untargeted_clarifications, has_clarifications = _prepare_stage_clarifications(
        clarifications, prior_draft, extra_stages=advice_stage_ids
    )
    src_sha = source_requirement_digest(norm)

    stage_artifacts: dict[str, dict[str, Any]] = {}
    stage_records: dict[str, dict[str, Any]] = {}
    stage_receipts: list[dict[str, Any]] = []
    reused_stages: list[str] = []
    executed_stages: list[str] = []
    invalidated_stages: set[str] = set()
    policy_snap = _policy_snapshot(norm)

    def _effective_prompt_kwargs(st: ResolvedPersonaStage) -> dict[str, Any]:
        return {
            "system_prompt_override": st.prompt_text if st.prompt_source != "builtin" else None,
            "prompt_version_override": st.prompt_version,
            "prompt_source": st.prompt_source,
            "profile_sha256": st.profile_sha256,
        }

    def _stage_bindings(st: ResolvedPersonaStage) -> dict[str, Any]:
        record = {
            "stage": st.stage_id, "profile_sha256": st.profile_sha256,
            "route": st.route.public_summary(), "execution_sha256": st.route.execution_sha256(budget),
            "intake_limits_sha256": intake_limits_sha, "prompt_source": st.prompt_source,
            "prompt_version": st.prompt_version, "prompt_sha256": st.prompt_sha256,
            **({"outbound_privacy_sha256": privacy.binding} if privacy is not None else {}),
            **({"provider_binding_sha256": provider.binding} if provider is not None else {}),
            **({"checkpoint_evidence_sha256": scoped.record["digest"]} if scoped is not None else {}),
        }

        if impact is not None and st.stage_id in PLANNER_STAGES:
            record["impact_sha256"] = sha({
                "prompt_clause": _IMPACT_PROMPT_CLAUSES[st.stage_id],
                "story_digests": {
                    sid: story["persona_digests"][st.stage_id]
                    for sid, story in impact["stories"].items() if story["status"] == "ready"
                },
            })
        return record

    def _matches_stage(st: ResolvedPersonaStage, prior: Any) -> bool:
        if not isinstance(prior, dict) or not _has_replay_evidence(prior, optional=st.optional):
            return False
        if any(key not in prior or prior[key] != value for key, value in _stage_bindings(st).items()):
            return False
        if prior.get("status") == "optional_skipped":
            return True
        return prior.get("method_selection_sha256") in _method_selection_digests(st.stage_id, st.method_selection)

    def _stage_record(
        st: ResolvedPersonaStage, record: dict[str, Any], receipt: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        record.update(_stage_bindings(st))
        if receipt is not None:
            for field in ("finish_reason", "request_sha256", "response_sha256", "projected_fields_digest", "attempt"):
                record[field] = receipt[field]
        else:
            record["finish_reason"] = "optional_skipped"
        record["replay_sha256"] = _replay_digest(record)
        return record

    def _upstream_advice_for(consumer: str, artifacts: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        return [artifacts[advisor.stage_id] for advisor in workflow.advisors_for(consumer)
                if advisor.stage_id in artifacts]

    def _project_input(st: ResolvedPersonaStage, artifacts: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Use the same materialized inputs for capacity planning and actual replay."""
        sid = st.stage_id
        decisions = stage_decisions[sid]
        if st.kind == ADVICE_KIND:
            return project_advice_input(sid, st.reads, norm, artifacts, pinned_evidence=pinned_evidence,
                                        owner_decisions=decisions)[0]
        if sid == "product":
            return project_product_input(norm, owner_decisions=decisions)[0]
        advice = _upstream_advice_for(sid, artifacts)
        if sid == "architect":
            return project_architecture_input(norm, artifacts["product"], pinned_evidence=pinned_evidence,
                                              owner_decisions=decisions, upstream_advice=advice)[0]
        return project_delivery_input(norm, artifacts["product"], artifacts["architect"],
                                      available_profiles=available_profiles, policy_snapshot=policy_snap,
                                      owner_decisions=decisions, upstream_advice=advice)[0]

    def _run_with_repair(stage: str, invoke_fn) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        require(
            resume_stage is None or stage == resume_stage,
            "planner_stage_prerequisite",
            f"The selected stage requires an eligible saved result for {stage!r}; use unfiltered resume.",
            3,
        )
        budget.reserved_calls = _required_after(index)
        diagnostics: list[dict[str, Any]] | None = None
        last_exc: Refusal | None = None
        retries = routes[stage].operations(budget)["max_retries"]["effective"]
        for attempt in range(1, retries + 2):
            try:
                if attempt_journal is None:
                    return invoke_fn(attempt=attempt, repair_diagnostics=diagnostics)
                return attempt_journal.invoke(
                    stage, attempt, budget,
                    lambda: invoke_fn(attempt=attempt, repair_diagnostics=diagnostics),
                )
            except Refusal as exc:
                last_exc = exc
                if exc.code in (PRIVACY_REFUSAL, PROVIDER_REFUSAL, EVIDENCE_REFUSAL) or exc.code in _NON_REPAIRABLE_CODES or attempt > retries:
                    if attempt_journal is not None:
                        attempt_journal.assert_terminal_stage(stage)
                    if budget.calls_used:
                        raise PlannerDispatchHold(exc, stage=stage, budget=budget) from exc
                    raise
                diagnostics = [{
                    "code": exc.code,
                    "field_or_id": stage,
                    "reason": exc.message,
                }]
        assert last_exc is not None
        raise last_exc

    def _executed_routes() -> dict[str, Any]:
        # One selected route per actual stage; existing stage receipts retain
        # normalized usage and requested/observed identity for every attempt.
        return {
            st.stage_id: {"stage": st.route.routing_stage or st.stage_id,
                          **st.route.public_summary(), **st.route.options.public_summary(),
                          "sources": dict(st.route.route_sources),
                          "operations": st.route.operations(budget),
                          **({"discarded_route_options": dict(st.route.discarded_route_options)}
                             if st.route.discarded_route_options else {})}
            for st in workflow.stages if st.stage_id in executed_stages
        }

    def _hold_for_clarification(
        stage: str,
        questions: list[dict[str, Any]],
        *,
        extra_diagnostics: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], int]:
        diagnostics = [{
            "code": "needs_owner_clarification",
            "category": "policy_refusal",
            "rule": stage,
            "field_or_id": stage,
            "reason": f"Owner clarification required before proceeding past {stage!r}.",
            "affected_work": [stage],
        }]
        if extra_diagnostics:
            diagnostics.extend(extra_diagnostics)
        draft = {
            "schema": PLANNER_DRAFT_SCHEMA,
            "source_requirement_sha256": src_sha,
            "stages": stage_records,
            "held_at_stage": stage,
            "pending_stages": [sid for sid in workflow.stage_ids if sid not in stage_records],
            "compiled_plan": None,
            "effective_plan_digest": None,
        }
        if impact is not None:
            draft["impact_binding"] = impact["binding"]
        if scoped is not None:
            draft["checkpoint_evidence"] = copy.deepcopy(scoped.record)
        receipt = {
            "schema": PLANNER_RUN_RECEIPT_SCHEMA,
            "status": "needs_owner_clarification",
            "held_at_stage": stage,
            "reused_stages": reused_stages,
            "executed_stages": executed_stages,
            "calls_made": budget.calls_used,
            "budget": budget.snapshot(),
            "plan_limits": norm["plan_limits"],
            "stage_receipts": stage_receipts,
            "executed_routes": _executed_routes(),
            "delivery_authorized": False,
        }
        if workflow.overlay_used:
            draft["recipe_id"] = workflow.recipe_id
            draft["overlay_sha256"] = workflow.overlay_sha256
            draft["ordered_stages"] = list(workflow.stage_ids)
            receipt["recipe_id"] = workflow.recipe_id
            receipt["overlay_sha256"] = workflow.overlay_sha256
            receipt["ordered_stages"] = list(workflow.stage_ids)
        interview_doc = {
            "stage": stage,
            "source_requirement_sha256": src_sha,
            "questions": questions,
            "next_action": "Supply owner answers via --clarifications and re-run to continue from the affected stage.",
        }
        if protected is not None:
            verify_protected_export(draft, destination="manager:planner-draft")
            verify_protected_export(receipt, destination="manager:planner-receipt")
            verify_protected_export(interview_doc, destination="manager:planner-interview")
        return {
            "valid": False,
            "plan": None,
            "effective_plan_digest": None,
            "revision_digest": None,
            "draft": draft,
            "receipt": receipt,
            "interview": interview_doc,
            "diagnostics": diagnostics,
        }, 3

    def _untargeted_hold_diagnostics(
        stage: str,
        open_items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if not has_clarifications and not untargeted_clarifications:
            return []
        _, id_key = _OPEN_ITEM_SPECS[stage]
        open_ids = {str(it[id_key]) for it in open_items if isinstance(it, dict) and it.get(id_key)}
        relevant_unmatched: list[str] = []
        for entry in untargeted_clarifications:
            relevant_unmatched.append(str(entry.get("question_id") or entry.get("decision_id") or "unknown"))
        for entry in stage_decisions[stage]:
            qid = str(entry.get("question_id") or "")
            if qid and qid not in open_ids:
                relevant_unmatched.append(qid)
        for other_stage in PLANNER_STAGES:
            if other_stage == stage:
                continue
            for entry in stage_decisions[other_stage]:
                qid = str(entry.get("question_id") or "")
                if qid and qid in open_ids:
                    relevant_unmatched.append(f"{qid} (scoped to {other_stage})")
        if not relevant_unmatched:
            return []
        unique_ids = ", ".join(dict.fromkeys(relevant_unmatched))
        return [{
            "code": "untargeted_clarification",
            "category": "policy_refusal",
            "rule": stage,
            "field_or_id": stage,
            "reason": (
                f"Supplied clarification(s) [{unique_ids}] did not target any open question or "
                f"conflict at stage {stage!r}."
            ),
            "affected_work": [stage],
        }]

    # --- Execute ordered stages from validated effective workflow ---
    brief: dict[str, Any] | None = None
    arch: dict[str, Any] | None = None
    delivery: dict[str, Any] | None = None

    selected_persona = resume_stage not in (None, "compile")
    stages_to_visit = workflow.stages
    if selected_persona:
        needed = {resume_stage}
        for st in reversed(workflow.stages):
            if st.stage_id in needed:
                needed.update(st.dependencies)
        stages_to_visit = tuple(st for st in workflow.stages if st.stage_id in needed)
    # Answers change the stage input only. Changing a saved execution profile
    # still needs an explicit replan or a resume targeting that stage.
    require(prior_draft is None or (
        isinstance(prior_draft, dict) and prior_draft.get("schema") == PLANNER_DRAFT_SCHEMA
        and isinstance(prior_draft.get("stages"), dict)
    ), "invalid_contract", "Expected a frozen planner draft with a stage map.")
    prior_stages = (prior_draft or {}).get("stages", {})
    completed = prior_draft is not None and (
        prior_draft.get("compiled_plan") is not None or prior_draft.get("effective_plan_digest") is not None
    )
    # Partial drafts identify unvisited stages explicitly. Never infer that
    # a missing record permits a new send, including on an older draft.
    pending = (prior_draft or {}).get("pending_stages", [])
    pending_ids = set(pending) if isinstance(pending, list) and all(isinstance(s, str) for s in pending) else set()
    reached = set(prior_stages)
    held_at = (prior_draft or {}).get("held_at_stage")
    if isinstance(held_at, str):
        reached.add(held_at)
    for st in reversed(workflow.stages):
        if st.stage_id in reached:
            reached.update(st.dependencies)
    stale = set()
    for st in stages_to_visit:
        if prior_draft is None or (not completed and st.stage_id in pending_ids and st.stage_id not in reached):
            continue
        prior = prior_stages.get(st.stage_id)
        if not _matches_stage(st, prior):
            require(replan_changed_stages or resume_stage == st.stage_id,
                    "planner_replay_context_changed",
                    f"Stage {st.stage_id!r} has changed execution settings or incomplete replay evidence. "
                    "Review the settings and use --replan-changed-stages to allow new calls.", 3)
            stale.add(st.stage_id)
    if stale:
        prior_stages = {s: row for s, row in prior_stages.items() if s not in stale}
        prior_draft = {**prior_draft, "stages": prior_stages}

    def _required_after(index: int) -> int:
        # Each new send must preserve capacity for downstream mandatory work.
        # Journal replays return before dispatch and consume no second charge.
        changed = set(invalidated_stages)
        projected = dict(stage_artifacts)
        required = 0
        for future in stages_to_visit[index + 1:]:
            saved = prior_stages.get(future.stage_id)
            if (not changed.intersection(future.dependencies) and _matches_stage(future, saved)
                    and saved.get("input_digest") == _project_input(future, projected)["request_digest"]):
                if saved.get("status") != "optional_skipped":
                    projected[future.stage_id] = saved["artifact"]
                continue
            changed.add(future.stage_id)
            required += int(not future.optional)
        return required

    for index, st in enumerate(stages_to_visit):
        sid = st.stage_id
        budget.optional_stage = st.optional
        upstream_changed = any(dep in invalidated_stages for dep in st.dependencies)
        route_summary = st.route.public_summary()
        expected_prof_sha = st.profile_sha256

        if st.kind == ADVICE_KIND:
            adv_owner_decisions = stage_decisions.get(sid, [])
            adv_env = _project_input(st, stage_artifacts)
            adv_method_shas = _method_selection_digests(sid, None)
            adv_prior = None if upstream_changed else _verify_prior_stage_record(
                prior_draft, sid,
                expected_input_digest=adv_env["request_digest"],
                expected_route=route_summary,
                expected_method_shas=adv_method_shas,
                expected_profile_sha=expected_prof_sha,
            )
            prev_advice = ((prior_draft or {}).get("stages") or {}).get(sid)
            if (
                st.optional and not upstream_changed and isinstance(prev_advice, dict)
                and prev_advice.get("status") == "optional_skipped"
                and isinstance(prev_advice.get("input_digest"), str)
                and prev_advice["input_digest"] == adv_env["request_digest"]
                and prev_advice.get("route") == route_summary
                and prev_advice.get("profile_sha256") == expected_prof_sha
            ):
                stage_records[sid] = copy.deepcopy(prev_advice)
                stage_receipts.append({
                    "stage": sid, "status": "optional_skipped", "reason": prev_advice["reason"],
                    "profile_sha256": st.profile_sha256, "route": route_summary,
                    "received_rejections": prev_advice.get("received_rejections", 0),
                })
                reused_stages.append(sid)
                continue
            if adv_prior is not None:
                adv_art = copy.deepcopy(adv_prior["artifact"])
                validate_advice_output(adv_art, adv_env, stage_id=sid, expected_source_sha=src_sha)
                stage_records[sid] = adv_prior
                stage_artifacts[sid] = adv_art
                reused_stages.append(sid)
                if adv_art["questions"]:
                    return _hold_for_clarification(sid, adv_art["questions"], extra_diagnostics=_untargeted_hold_diagnostics(sid, adv_art["questions"]))
            else:
                invalidated_stages.add(sid)
                try:
                    adv_art, adv_rcpt, _ = _run_with_repair(
                        sid,
                        lambda attempt, repair_diagnostics, _st=st, _dec=adv_owner_decisions: run_advice_stage(
                            stage_id=_st.stage_id,
                            reads=_st.reads,
                            norm_request=norm,
                            upstream_artifacts=stage_artifacts,
                            route=_st.route,
                            budget=budget,
                            sanitizer=sanitizer,
                            transport=active_transport,
                            operation_id=f"plan:{norm['initiative_id']}:{_st.stage_id}:a{attempt}",
                            attempt=attempt,
                            system_prompt=_st.prompt_text,
                            prompt_version=_st.prompt_version,
                            prompt_source=_st.prompt_source,
                            profile_sha256=_st.profile_sha256,
                            pinned_evidence=pinned_evidence,
                            owner_decisions=_dec,
                            repair_diagnostics=repair_diagnostics,
                        ),
                    )
                    stage_receipts.append(adv_rcpt)
                    executed_stages.append(sid)
                    stage_records[sid] = _stage_record(st, {
                        "artifact": adv_art,
                        "artifact_sha256": sha(adv_art),
                        "input_digest": adv_env["request_digest"],
                        "method_selection_sha256": adv_method_shas[0],
                    }, adv_rcpt)
                    stage_artifacts[sid] = adv_art
                    if adv_art["questions"]:
                        return _hold_for_clarification(sid, adv_art["questions"])
                except Refusal as exc:
                    if (st.optional and exc.code not in (PRIVACY_REFUSAL, PROVIDER_REFUSAL, EVIDENCE_REFUSAL)
                            and exc.code not in _OPTIONAL_ADVICE_NON_SKIPPABLE_CODES):
                        rejected = attempt_journal.confirmed_rejections(sid) if attempt_journal else 0
                        stage_records[sid] = _stage_record(st, {
                            "status": "optional_skipped",
                            "reason": exc.code,
                            "received_rejections": rejected,
                            "input_digest": adv_env["request_digest"],
                        })
                        stage_receipts.append({
                            "stage": sid,
                            "status": "optional_skipped",
                            "reason": exc.code,
                            "received_rejections": rejected,
                            "profile_sha256": st.profile_sha256,
                            "route": route_summary,
                        })
                        continue
                    raise
            continue

        selection = st.method_selection
        method_shas = _method_selection_digests(sid, selection)
        methods = guidance_by_stage.get(sid)
        omitted = (selection or {}).get("omitted", [])

        if sid == "product":
            pm_owner_decisions = stage_decisions["product"]
            pm_env = _project_input(st, stage_artifacts)
            pm_held = None if upstream_changed else _verify_prior_held_stage_without_matching_answer(
                prior_draft, "product",
                stage_decisions=pm_owner_decisions,
                base_env_fn=(lambda: pm_env if not pm_owner_decisions else project_product_input(norm, owner_decisions=())[0]),
                expected_route=route_summary,
                expected_method_shas=method_shas,
            )
            if pm_held is not None:
                pm_rec, open_pm_qs, pm_base_env = pm_held
                if pm_rec.get("profile_sha256") == expected_prof_sha:
                    validate_product_brief(copy.deepcopy(pm_rec["artifact"]), pm_base_env, expected_source_sha=src_sha)
                    stage_records["product"] = pm_rec
                    reused_stages.append("product")
                    return _hold_for_clarification("product", open_pm_qs, extra_diagnostics=_untargeted_hold_diagnostics("product", open_pm_qs))
            pm_prior = None if upstream_changed else _verify_prior_stage_record(
                prior_draft, "product",
                expected_input_digest=pm_env["request_digest"],
                expected_route=route_summary,
                expected_method_shas=method_shas,
                expected_profile_sha=expected_prof_sha,
            )
            if pm_prior is not None:
                brief = copy.deepcopy(pm_prior["artifact"])
                validate_product_brief(brief, pm_env, expected_source_sha=src_sha)
                stage_records["product"] = pm_prior
                reused_stages.append("product")
            else:
                invalidated_stages.add("product")
                brief, pm_rcpt, _ = _run_with_repair(
                    "product",
                    lambda attempt, repair_diagnostics, _st=st: run_product_stage(
                        norm,
                        route=_st.route,
                        budget=budget,
                        sanitizer=sanitizer,
                        transport=active_transport,
                        operation_id=f"plan:{norm['initiative_id']}:product:a{attempt}",
                        attempt=attempt,
                        owner_decisions=pm_owner_decisions,
                        method_guidance=methods,
                        omitted_methods=omitted,
                        repair_diagnostics=repair_diagnostics,
                        **_effective_prompt_kwargs(_st),
                    ),
                )
                stage_receipts.append(pm_rcpt)
                executed_stages.append("product")
                stage_records["product"] = _stage_record(st, {
                    "artifact": brief,
                    "artifact_sha256": sha(brief),
                    "input_digest": pm_env["request_digest"],
                    "method_selection_sha256": method_shas[0],
                }, pm_rcpt)
            stage_artifacts["product"] = brief
            if brief["unresolved_questions"]:
                return _hold_for_clarification("product", brief["unresolved_questions"])
            # A completed brief can add mandatory checks beyond the input floor.
            norm["plan_limits"] = _model_plan_capacity(
                norm["plan_limits"], criteria=len(brief["criteria"]),
                baseline=norm["baseline_required"], release=norm["release_check_required"],
            )
            check_capacity(norm["plan_limits"], after_product=True)

        elif sid == "architect":
            require(brief is not None, "missing_required_stage", "Stage 'product' must run before 'architect'.", 3)
            arch_advice = _upstream_advice_for("architect", stage_artifacts)
            arch_owner_decisions = stage_decisions["architect"]
            arch_env = _project_input(st, stage_artifacts)
            arch_held = None if upstream_changed else _verify_prior_held_stage_without_matching_answer(
                prior_draft, "architect",
                stage_decisions=arch_owner_decisions,
                base_env_fn=(
                    lambda: arch_env
                    if not arch_owner_decisions
                    else project_architecture_input(norm, brief, pinned_evidence=pinned_evidence, owner_decisions=(), upstream_advice=arch_advice)[0]
                ),
                expected_route=route_summary,
                expected_method_shas=method_shas,
            )
            if arch_held is not None:
                arch_rec, open_arch_qs, arch_base_env = arch_held
                if arch_rec.get("profile_sha256") == expected_prof_sha:
                    validate_architecture_proposal(copy.deepcopy(arch_rec["artifact"]), arch_base_env, expected_source_sha=src_sha, expected_pm_digest=sha(brief))
                    stage_records["architect"] = arch_rec
                    reused_stages.append("architect")
                    return _hold_for_clarification("architect", open_arch_qs, extra_diagnostics=_untargeted_hold_diagnostics("architect", open_arch_qs))
            arch_prior = None if upstream_changed else _verify_prior_stage_record(
                prior_draft, "architect",
                expected_input_digest=arch_env["request_digest"],
                expected_route=route_summary,
                expected_method_shas=method_shas,
                expected_profile_sha=expected_prof_sha,
            )
            if arch_prior is not None:
                arch = copy.deepcopy(arch_prior["artifact"])
                validate_architecture_proposal(arch, arch_env, expected_source_sha=src_sha, expected_pm_digest=sha(brief))
                stage_records["architect"] = arch_prior
                reused_stages.append("architect")
            else:
                invalidated_stages.add("architect")
                arch, arch_rcpt, _ = _run_with_repair(
                    "architect",
                    lambda attempt, repair_diagnostics, _st=st: run_architect_stage(
                        norm, brief,
                        route=_st.route,
                        budget=budget,
                        sanitizer=sanitizer,
                        transport=active_transport,
                        operation_id=f"plan:{norm['initiative_id']}:architect:a{attempt}",
                        attempt=attempt,
                        pinned_evidence=pinned_evidence,
                        owner_decisions=arch_owner_decisions,
                        upstream_advice=arch_advice,
                        method_guidance=methods,
                        omitted_methods=omitted,
                        repair_diagnostics=repair_diagnostics,
                        **_effective_prompt_kwargs(_st),
                    ),
                )
                stage_receipts.append(arch_rcpt)
                executed_stages.append("architect")
                stage_records["architect"] = _stage_record(st, {
                    "artifact": arch,
                    "artifact_sha256": sha(arch),
                    "input_digest": arch_env["request_digest"],
                    "method_selection_sha256": method_shas[0],
                }, arch_rcpt)
            stage_artifacts["architect"] = arch
            if arch["behavior_impact_questions"]:
                return _hold_for_clarification("architect", arch["behavior_impact_questions"])

        elif sid == "tech_lead":
            require(brief is not None and arch is not None, "missing_required_stage", "Stages 'product' and 'architect' must run before 'tech_lead'.", 3)
            tl_advice = _upstream_advice_for("tech_lead", stage_artifacts)
            tl_owner_decisions = stage_decisions["tech_lead"]
            tl_env = _project_input(st, stage_artifacts)
            tl_held = None if upstream_changed else _verify_prior_held_stage_without_matching_answer(
                prior_draft, "tech_lead",
                stage_decisions=tl_owner_decisions,
                base_env_fn=(
                    lambda: tl_env
                    if not tl_owner_decisions
                    else project_delivery_input(
                        norm, brief, arch,
                        available_profiles=available_profiles,
                        policy_snapshot=policy_snap,
                        owner_decisions=(),
                        upstream_advice=tl_advice,
                    )[0]
                ),
                expected_route=route_summary,
                expected_method_shas=method_shas,
            )
            if tl_held is not None:
                tl_rec, open_tl_conflicts, tl_base_env = tl_held
                if tl_rec.get("profile_sha256") == expected_prof_sha:
                    validate_delivery_plan(copy.deepcopy(tl_rec["artifact"]), tl_base_env, expected_source_sha=src_sha, expected_arch_digest=sha(arch))
                    stage_records["tech_lead"] = tl_rec
                    reused_stages.append("tech_lead")
                    return _hold_for_clarification("tech_lead", open_tl_conflicts, extra_diagnostics=_untargeted_hold_diagnostics("tech_lead", open_tl_conflicts))
            tl_prior = None if upstream_changed else _verify_prior_stage_record(
                prior_draft, "tech_lead",
                expected_input_digest=tl_env["request_digest"],
                expected_route=route_summary,
                expected_method_shas=method_shas,
                expected_profile_sha=expected_prof_sha,
            )
            if tl_prior is not None:
                delivery = copy.deepcopy(tl_prior["artifact"])
                validate_delivery_plan(delivery, tl_env, expected_source_sha=src_sha, expected_arch_digest=sha(arch))
                stage_records["tech_lead"] = tl_prior
                reused_stages.append("tech_lead")
            else:
                invalidated_stages.add("tech_lead")
                delivery, tl_rcpt, _ = _run_with_repair(
                    "tech_lead",
                    lambda attempt, repair_diagnostics, _st=st: run_tech_lead_stage(
                        norm, brief, arch,
                        available_profiles=available_profiles,
                        route=_st.route,
                        budget=budget,
                        sanitizer=sanitizer,
                        transport=active_transport,
                        operation_id=f"plan:{norm['initiative_id']}:tech_lead:a{attempt}",
                        attempt=attempt,
                        policy_snapshot=policy_snap,
                        owner_decisions=tl_owner_decisions,
                        upstream_advice=tl_advice,
                        method_guidance=methods,
                        omitted_methods=omitted,
                        repair_diagnostics=repair_diagnostics,
                        **_effective_prompt_kwargs(_st),
                    ),
                )
                stage_receipts.append(tl_rcpt)
                executed_stages.append("tech_lead")
                stage_records["tech_lead"] = _stage_record(st, {
                    "artifact": delivery,
                    "artifact_sha256": sha(delivery),
                    "input_digest": tl_env["request_digest"],
                    "method_selection_sha256": method_shas[0],
                }, tl_rcpt)
            stage_artifacts["tech_lead"] = delivery
            if delivery["integration_conflicts"]:
                return _hold_for_clarification("tech_lead", delivery["integration_conflicts"])

    if selected_persona:
        # Keep other retained artifacts as candidates for later validation. The
        # ordinary resume rechecks their exact input/route/profile before reuse.
        retained = {}
        invalidated = set(invalidated_stages)
        for st in workflow.stages:
            if st.stage_id in stage_records:
                continue
            prior = prior_stages.get(st.stage_id)
            if not _matches_stage(st, prior) or any(dep in invalidated for dep in st.dependencies):
                invalidated.add(st.stage_id)
                continue
            retained[st.stage_id] = prior
            if prior.get("status") == "optional_skipped":
                stage_receipts.append({
                    "stage": st.stage_id, "status": "optional_skipped", "reason": prior["reason"],
                    "profile_sha256": st.profile_sha256, "route": st.route.public_summary(),
                    "received_rejections": prior.get("received_rejections", 0),
                    "carried_forward": True,
                })
        # Carried receipts describe durable past effects, not calls in this resume.
        stage_receipts.sort(key=lambda row: workflow.stage_ids.index(row["stage"]))
        draft = {
            "schema": PLANNER_DRAFT_SCHEMA,
            "source_requirement_sha256": src_sha,
            "stages": {**retained, **stage_records},
            "pending_stages": [sid for sid in workflow.stage_ids if sid not in retained and sid not in stage_records],
            "compiled_plan": None,
            "effective_plan_digest": None,
        }
        if scoped is not None:
            draft["checkpoint_evidence"] = copy.deepcopy(scoped.record)
            draft["impact_binding"] = impact["binding"]
        status = "replayed"
        if executed_stages:
            status = "stage_completed"
        elif resume_stage not in reused_stages:
            status = "stage_skipped"
        receipt = {
            "schema": PLANNER_RUN_RECEIPT_SCHEMA,
            "status": status,
            "reused_stages": reused_stages,
            "executed_stages": executed_stages,
            "calls_made": budget.calls_used,
            "budget": budget.snapshot(),
            "plan_limits": norm["plan_limits"],
            "stage_receipts": stage_receipts,
            "executed_routes": _executed_routes(),
            "delivery_authorized": False,
        }
        if workflow.overlay_used:
            for doc in (draft, receipt):
                doc.update(
                    recipe_id=workflow.recipe_id,
                    overlay_sha256=workflow.overlay_sha256,
                    ordered_stages=list(workflow.stage_ids),
                )
        if protected is not None:
            verify_protected_export(draft, destination="manager:planner-draft")
            verify_protected_export(receipt, destination="manager:planner-receipt")
        return {
            "valid": False,
            "plan": None,
            "effective_plan_digest": None,
            "revision_digest": None,
            "draft": draft,
            "receipt": receipt,
            "diagnostics": [],
        }, 0

    require(
        brief is not None and arch is not None and delivery is not None,
        "missing_required_stage",
        "Required planning stages (product, architect, tech_lead) did not all complete.",
        3,
    )

    # Zero-call frozen replay re-derives the deterministic compilation and checks
    # exact digest parity so a hand-edited compiled_plan can never pass as valid.
    if impact is not None:
        retained_delivery = prior_stages_input.get("tech_lead") if isinstance(prior_stages_input, dict) else None
        retained = (retained_delivery["artifact"] if isinstance(retained_delivery, dict)
                    and _has_replay_evidence(retained_delivery, optional=False) else None)
        try:
            validate_native_delivery(impact, delivery, retained)
        except Refusal as exc:
            if budget.calls_used:
                raise PlannerDispatchHold(exc, stage="tech_lead", budget=budget) from exc
            raise
    compiled_plan = _compile_initiative_plan(
        norm,
        brief,
        arch,
        delivery,
        trusted_profiles=available_profiles,
        stage_routes={k: routes[k] for k in PLANNER_STAGES},
        stage_digests={k: stage_records[k]["artifact_sha256"] for k in PLANNER_STAGES},
        applied_owner_decisions=stage_decisions,
    )
    all_reused = len(reused_stages) == len(workflow.stages) and not executed_stages
    if (
        all_reused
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
    if impact is not None:
        draft["impact_binding"] = impact["binding"]
    if scoped is not None:
        draft["checkpoint_evidence"] = copy.deepcopy(scoped.record)
    if resolved_activation is not None and resolved_activation["effective_mode"] == "enabled":
        draft["activation_mode"] = "enabled"
        if resolved_activation.get("capability_digest"):
            draft["core_capability_digest"] = resolved_activation["capability_digest"]
    receipt = {
        "schema": PLANNER_RUN_RECEIPT_SCHEMA,
        "status": ("replayed" if all_reused else "ok") if valid else "invalid",
        "reused_stages": reused_stages,
        "executed_stages": executed_stages,
        "calls_made": budget.calls_used,
        "budget": budget.snapshot(),
        "plan_limits": norm["plan_limits"],
        "stage_receipts": stage_receipts,
        "executed_routes": _executed_routes(),
        "effective_plan_digest": eff_digest if valid else None,
        "delivery_authorized": False,
        **({"activation": {
            "effective_mode": resolved_activation["effective_mode"],
            "core_version": resolved_activation.get("core_version"),
            "capability_digest": resolved_activation.get("capability_digest"),
        }} if resolved_activation is not None and resolved_activation["effective_mode"] == "enabled" else {}),
        **({"managed_projection": managed_proj_meta} if managed_proj_meta is not None else {}),
    }
    if workflow.overlay_used:
        draft["recipe_id"] = workflow.recipe_id
        draft["overlay_sha256"] = workflow.overlay_sha256
        draft["ordered_stages"] = list(workflow.stage_ids)
        receipt["recipe_id"] = workflow.recipe_id
        receipt["overlay_sha256"] = workflow.overlay_sha256
        receipt["ordered_stages"] = list(workflow.stage_ids)
    if protected is not None:
        if valid:
            verify_protected_export(plan, destination="manager:planner-plan")
        verify_protected_export(draft, destination="manager:planner-draft")
        verify_protected_export(receipt, destination="manager:planner-receipt")
    return {
        "valid": valid,
        "plan": plan if valid else None,
        "effective_plan_digest": eff_digest if valid else None,
        "revision_digest": rev_digest if valid else None,
        "draft": draft,
        "receipt": receipt,
        "diagnostics": diag.get("diagnostics", []),
        **({"impact": impact} if impact is not None else {}),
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
        persona_overlay: dict[str, Any] | Path | str | None = None,
        inline_prompts: dict[str, str] | None = None,
        method_pack: Path | str | None = None,
        persona_methods: dict[str, list[dict[str, Any]]] | None = None,
        clarifications: dict[str, Any] | None = None,
        prior_draft: dict[str, Any] | None = None,
        pinned_evidence: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    ) -> None:
        self._planner_config = planner_config
        self._transport = transport
        self._env = env
        self._persona_overlay = persona_overlay
        self._inline_prompts = inline_prompts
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
            persona_overlay=self._persona_overlay,
            inline_prompts=self._inline_prompts,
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
