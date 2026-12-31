"""Deterministic initiative planning, interviewing, rendering, child derivation, and supersede preview."""
from __future__ import annotations

import copy
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Protocol

from .core import (
    KEYED_CODE_PROFILE,
    MUSE_CODE_CRITERION,
    MUSE_CODE_PROFILE,
    TYPED_REVIEW_PROFILE,
    Refusal,
    behavior_digest,
    canonical,
    ident,
    native_required_evidence,
    now,
    require,
    sha,
    validate_native_plan,
)
from .initiative_fixtures import NOTES_CRITERIA, matches_notes_intake
from .local_sanitizer import LocalSanitizer
from .initiative_schema import (
    DEFAULT_INITIATIVE_LIMITS,
    KNOWN_INITIATIVE_PROFILES,
    PLAN_SCHEMA,
    effective_plan_digest,
    initiative_starts_enabled,
    profile_digest,
    with_computed_digests,
)

_DEFAULT_BASE_COMMIT = "0" * 40
_DEFAULT_ORACLE_REF = "tests/oracles/initiative.json"
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")

_NATIVE_PROFILES = {
    "qa": frozenset({"cli:qa-sensei"}),
    "code": frozenset({"cli:code-sensei", MUSE_CODE_PROFILE, KEYED_CODE_PROFILE}),
    "review": frozenset({
        "cli:review-sensei:fixture",
        "cli:review-sensei:local-ollama",
        "cli:review-sensei:deep-verification",
        TYPED_REVIEW_PROFILE,
    }),
    "manager": frozenset({"cli:manager-sensei"}),
}


class ProposalSource(Protocol):
    """Protocol for local or model-backed initiative proposal generators."""

    def propose(
        self,
        request: dict[str, Any],
        *,
        trusted_profiles: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        ...


def _slug(value: str, fallback: str) -> str:
    cleaned = _SAFE_ID_RE.sub("-", value.strip()).strip("-_.")
    if not cleaned or not cleaned[0].isalnum():
        return fallback
    return cleaned[:96]


def _oracle_sha(seed: str) -> str:
    return sha({"oracle": seed})


def _profile_set(
    trusted_profiles: dict[str, dict[str, Any]] | None,
    needed_ids: tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    source = trusted_profiles if trusted_profiles is not None else KNOWN_INITIATIVE_PROFILES
    selected: dict[str, dict[str, Any]] = {}
    for pid in needed_ids:
        if pid in source:
            prof = copy.deepcopy(source[pid])
            prof["profile_sha256"] = prof.get("profile_sha256") or profile_digest(prof)
            selected[pid] = prof
        elif pid in KNOWN_INITIATIVE_PROFILES:
            prof = copy.deepcopy(KNOWN_INITIATIVE_PROFILES[pid])
            selected[pid] = prof
        else:
            raise Refusal("unavailable_route", f"Required profile {pid!r} is not available.", 3)
    return selected


class RequirementMappingRequired(Refusal):
    """An offline source needs an authored design before it can offer a plan."""

    def __init__(self, request: dict[str, Any], requirements: list[str], reason: str):
        super().__init__("requirement_mapping_required", reason, 3)
        self.interview = {
            key: request.get(key) for key in (
                "initiative_id", "input_kind", "goal", "requirement_ref", "repository", "base_commit",
                "decision_owner", "examples", "constraints", "non_goals",
            )
        }
        # Preserve every supplied line, including duplicates. Suggested identifiers
        # are local to this intake and confer no authority to implement anything.
        self.interview.update(
            request_sha256=sha(request), design_rationale=None, trade_off=None,
            integration_check=None, release_check=None,
            requirements=[
                {"requirement_id": f"R{i}", "text": text, "observable_outcome": None,
                 "responsibility": None, "output_name": None, "depends_on": [],
                 "write_paths": [], "independent_check": None}
                for i, text in enumerate(requirements, 1)
            ],
            questions=[
                reason,
                "Which observable outcome and independent check verify each requirement?",
                "Which stories own the modules, interfaces and allowed writes, and what must finish first?",
                "Which combined behavior and landing evidence must be verified separately?",
            ],
            next_action="Review the worksheet with the owner. Use --mapping for a bounded design or validate an explicit plan.",
        )


DEFAULT_MAX_HANDOFFS = 16


def planning_limits(request: dict[str, Any], *, single_story: bool = False) -> dict[str, Any]:
    """Resolve bounded plan fields, retaining the original top-level budget spellings."""
    defaults = {"max_handoffs": DEFAULT_MAX_HANDOFFS, "per_task_attempts": 1, **DEFAULT_INITIATIVE_LIMITS}
    authored = request.get("limits", {})
    require(type(authored) is dict and not authored.keys() - defaults.keys(), "invalid_budget",
            "limits must contain only supported planning and receipt bounds.")
    requested = dict(authored)
    sources = {key: "limits" if key in authored else "native_default" for key in defaults}
    for key in ("max_handoffs", "per_task_attempts"):
        if key in request:
            require(key not in authored or (type(request[key]) is type(authored[key]) and request[key] == authored[key]),
                    "invalid_budget", f"Conflicting {key} and limits.{key}.")
            requested[key] = request[key]
            sources[key] = "intake"
    for key, value in requested.items():
        if key == "max_handoffs" and value is None:
            continue  # Explicitly unbounded in the initiative plan contract.
        require(type(value) is int and value >= 1, "invalid_budget", f"limits.{key} must be a positive integer.")
        if key in ("input_bytes", "artifact_bytes", "artifacts_per_receipt"):
            require(value <= defaults[key], "invalid_budget",
                    f"limits.{key} exceeds the protocol maximum of {defaults[key]}.")
    effective = {**defaults, **requested}
    if single_story:
        effective["max_stories"] = 1
        sources["max_stories"] = "single_story"
    return {"requested": requested, "effective": effective, "defaults": defaults, "sources": sources}


def _model_plan_capacity(
    bounds: dict[str, Any], *, criteria: int, baseline: bool, release: bool,
) -> dict[str, Any]:
    """Count the cheapest valid single-story plan before spending on another stage."""
    # Each criterion needs a distinct independent check. Review and QA can
    # cover different criteria, but both roles must appear even for one.
    checks = max(2, criteria)
    obligations = checks + 2 + int(release)  # continuity and feature integration
    minimum = {
        "max_handoffs": obligations + 1 + int(baseline),  # implementation
        "max_profiles": 4,
        "max_obligations": obligations,
        "max_criteria": criteria + int(release),
    }
    insufficient = [
        key for key, count in minimum.items()
        if bounds["effective"][key] is not None and bounds["effective"][key] < count
    ]
    return {**bounds, "minimum": minimum, "insufficient": insufficient}


def _normalize_request(
    request: dict[str, Any], *, mapped: bool = False, model_plan: bool = False,
) -> dict[str, Any]:
    require(type(request) is dict, "invalid_contract", "Initiative request must be a JSON object.")
    input_kind = request.get("input_kind", "prd")
    require(
        input_kind in ("prd", "business_requirement", "feature_request"),
        "invalid_contract",
        f"Unsupported input_kind: {input_kind!r}.",
    )
    title = request.get("title") or request.get("goal") or "Initiative"
    require(type(title) is str and bool(title.strip()), "invalid_contract", "Request requires a nonempty title or goal.")
    goal = request.get("goal") or title
    require(type(goal) is str and bool(goal.strip()), "invalid_contract", "Request needs a textual goal.")
    initiative_id = _slug(str(request.get("initiative_id") or title.lower()), "init-plan")
    repository = str(request.get("repository") or "sensei/workspace")
    base_commit = str(request.get("base_commit") or _DEFAULT_BASE_COMMIT)
    decision_owner = str(request.get("decision_owner") or "initiative-owner")
    requirement_ref = str(request.get("requirement_ref") or f"docs/requirements/{initiative_id}.md")
    inputs = [request[k] for k in ("requirements", "requirement_text", "supplied_requirements") if k in request]
    raw_req = inputs[0] if inputs else [goal]
    supplied_requirements = [raw_req] if type(raw_req) is str else raw_req
    if (type(supplied_requirements) is not list or not supplied_requirements
            or any(type(x) is not str or not x.strip() for x in supplied_requirements)):
        raise RequirementMappingRequired(request, [], "Supply a nonempty requirement for each mandatory outcome.")
    if len(inputs) > 1 or len(set(supplied_requirements)) != len(supplied_requirements):
        raise RequirementMappingRequired(request, supplied_requirements, "Resolve duplicate or competing requirement inputs.")
    requirement_sha256 = str(
        request.get("requirement_sha256")
        or sha({"input_kind": input_kind, "ref": requirement_ref, "requirements": supplied_requirements})
    )
    slice_mode = request.get("slice_mode")
    if slice_mode is None:
        raw_features = request.get("features")
        raw_stories = request.get("stories")
        if (isinstance(raw_features, list) and len(raw_features) == 1) or (
            isinstance(raw_stories, list) and len(raw_stories) == 1
        ):
            slice_mode = "single_story"
        else:
            slice_mode = "multi_phase"
    require(slice_mode in ("single_story", "multi_story", "multi_phase"), "invalid_contract", "Unknown slice mode.")
    if mapped:
        require(slice_mode in ("multi_phase", "multi_story"), "invalid_contract", "A mapping needs a multi-story intake.")
    elif not model_plan and slice_mode != "single_story":
        if not matches_notes_intake(input_kind, [goal], supplied_requirements):
            raise RequirementMappingRequired(
                request, supplied_requirements,
                "The offline multi-story examples do not cover this request. Supply a requirement-to-story mapping.",
            )
        defers_search = input_kind == "business_requirement"
        ref = request.get("defer_decision_ref")
        if request.get("defer_search", False) is not defers_search or (
            defers_search and (type(ref) is not str or not ref.strip() or request.get("decision_owner") != "product-director")
        ):
            raise RequirementMappingRequired(request, supplied_requirements, "Provide the owner's explicit deferral decision.")
    elif slice_mode == "single_story" and (
        (not model_plan and len(supplied_requirements) != 1) or request.get("defer_search")
    ):
        raise RequirementMappingRequired(request, supplied_requirements, "Map each outcome and any deferral explicitly.")
    bounds = planning_limits(request, single_story=model_plan and slice_mode == "single_story")
    # Use the same UTF-8 canonical encoding as initiative plan validation.
    intake_size = len(canonical(request))
    input_limit = bounds["effective"]["input_bytes"]
    require(intake_size <= input_limit, "input_too_large",
            f"Initiative intake is {intake_size} bytes and exceeds limits.input_bytes ({input_limit}).")
    if model_plan:
        bounds = _model_plan_capacity(
            bounds, criteria=len(supplied_requirements),
            baseline=bool(request.get("baseline_required", True)),
            release=bool(request.get("release_check_required", slice_mode == "multi_phase")),
        )
    return {
        "input_kind": input_kind,
        "initiative_id": initiative_id,
        "title": title.strip(),
        "goal": goal.strip(),
        "repository": repository,
        "base_commit": base_commit,
        "decision_owner": decision_owner,
        "requirement_ref": requirement_ref,
        "requirement_sha256": requirement_sha256,
        "supplied_requirements": supplied_requirements,
        "suggested_additions": list(request.get("suggested_additions") or []),
        "assumptions": list(request.get("assumptions") or []),
        "examples": list(request.get("examples") or [f"Example flow for {title.strip()}"]),
        "non_goals": list(request.get("non_goals") or ["No unapproved deployment or publication."]),
        "constraints": list(request.get("constraints") or ["Preserve immutable revision and evidence history."]),
        "slice_mode": slice_mode,
        "allow_shared_single_story_check": bool(request.get("allow_shared_single_story_check", slice_mode == "single_story")),
        "defer_search": bool(request.get("defer_search", False)),
        "defer_decision_ref": request.get("defer_decision_ref"),
        "ambiguous_outcomes": list(request.get("ambiguous_outcomes") or []),
        "baseline_required": bool(request.get("baseline_required", True)),
        "baseline_exemption_reason": request.get("baseline_exemption_reason"),
        "release_check_required": bool(request.get("release_check_required", slice_mode == "multi_phase")),
        "hosted_review_required": bool(request.get("hosted_review_required", False)),
        "max_handoffs": bounds["effective"]["max_handoffs"],
        "per_task_attempts": bounds["effective"]["per_task_attempts"],
        "plan_limits": bounds,
        "code_profile": str(request.get("code_profile") or "cli:code-sensei"),
        "review_profile": str(request.get("review_profile") or "cli:review-sensei:fixture"),
        "qa_profile": str(request.get("qa_profile") or "cli:qa-sensei"),
        "manager_profile": str(request.get("manager_profile") or "cli:manager-sensei"),
        "oracle_ref": request.get("oracle_ref", _DEFAULT_ORACLE_REF),
        "oracle_sha256": request.get("oracle_sha256", _oracle_sha(initiative_id)),
        "missing_oracle": bool(request.get("missing_oracle", False)),
        "write_paths": list(request.get("write_paths") or ["src/app"]),
        "decision_references": list(request.get("decision_references") or []),
        "policy_id": _slug(str(request.get("policy_id") or "policy-default-v1"), "policy-default-v1"),
    }


def _policy_snapshot(norm: dict[str, Any]) -> dict[str, Any]:
    body = {
        "policy_id": norm["policy_id"],
        "baseline_required": norm["baseline_required"],
        "baseline_exemption_reason": None if norm["baseline_required"] else (norm["baseline_exemption_reason"] or "Exempted by request."),
        "hosted_review_required": norm["hosted_review_required"],
        "release_check_required": norm["release_check_required"],
        "require_independent_review": True,
        "require_independent_qa": True,
        "require_continuity": True,
        "allow_shared_single_story_check": norm["allow_shared_single_story_check"],
        "non_waivable_gates": ["independent_review", "independent_qa", "continuity"],
    }
    body["policy_sha256"] = sha(body)
    return body


def _role_decisions(owner: str, proposal_label: str) -> dict[str, dict[str, Any]]:
    return {
        "product": {
            "role": "product",
            "decision_owner": owner,
            "summary": f"Scope bounded for {proposal_label} with explicit deferrals.",
            "rationale": "Deliver the smallest verifiable outcome first while retaining full original criteria visibility.",
            "trade_offs": ["Defers non-blocking follow-up scope behind explicit decision references."],
            "risks": ["Unresolved outcome questions block admission until answered."],
        },
        "architect": {
            "role": "architect",
            "decision_owner": owner,
            "summary": f"Module boundaries and interfaces isolated for {proposal_label}.",
            "rationale": "Separate write scopes for unordered stories and enforce bidirectional feature/module/interface links.",
            "trade_offs": ["Explicit interface contracts add upfront specification cost."],
            "risks": ["Interface signature changes transitively invalidate dependent stories."],
        },
        "tech_lead": {
            "role": "tech_lead",
            "decision_owner": owner,
            "summary": f"Verification obligations bound to qualified profiles for {proposal_label}.",
            "rationale": "Every story carries independent Review, QA, and continuity checks with deterministic budgets.",
            "trade_offs": ["Unenforceable token, cost, and time caps are refused rather than silently ignored."],
            "risks": ["Route digest changes require plan revision and re-approval."],
        },
    }


def _baseline_plan(norm: dict[str, Any], qa_profile: dict[str, Any]) -> dict[str, Any] | None:
    if not norm["baseline_required"]:
        return None
    return {
        "obligation_id": "OB-baseline",
        "profile_id": qa_profile["profile_id"],
        "profile_sha256": qa_profile["profile_sha256"],
        "role": "qa",
        "capability": "qualify_route",
        "write_paths": [],
        "permitted_effects": ["read_source", "local_test"],
        "budget_handoffs": 1,
        "oracle_ref": None if norm["missing_oracle"] else norm["oracle_ref"],
        "oracle_sha256": None if norm["missing_oracle"] else norm["oracle_sha256"],
        "expected_observation": "Baseline route qualification passes against the clean base commit.",
        "check_id": "CHK-baseline",
    }


def _make_obligation(
    obligation_id: str,
    criterion_id: str,
    owning_scope: str,
    profile: dict[str, Any],
    purpose: str,
    gate_stage: str,
    expected_observation: str,
    check_id: str,
    subject_selection: str,
    oracle_ref: str | None,
    oracle_sha256: str | None,
    *,
    handoff_charge: int = 1,
    shared_scopes: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "obligation_id": obligation_id,
        "criterion_id": criterion_id,
        "owning_scope": owning_scope,
        "role": profile["role"],
        "producer": profile["implementation"],
        "purpose": purpose,
        "gate_stage": gate_stage,
        "expected_observation": expected_observation,
        "check_id": check_id,
        "profile_id": profile["profile_id"],
        "profile_sha256": profile["profile_sha256"],
        "oracle_ref": oracle_ref,
        "oracle_sha256": oracle_sha256,
        "subject_selection": subject_selection,
        "mandatory_evidence": list(profile["evidence_policy"]["required_evidence"]),
        "handoff_charge": handoff_charge,
        "settlement_target": f"journal:{owning_scope}:{purpose}",
        "shared_scopes": list(shared_scopes or []),
    }


def _ambiguity_questions(norm: dict[str, Any], default_scope: str) -> list[dict[str, Any]]:
    questions: list[dict[str, Any]] = []
    for idx, item in enumerate(norm["ambiguous_outcomes"], start=1):
        text = item if type(item) is str else str(item.get("question", "Clarify expected outcome."))
        scope = default_scope if type(item) is str else str(item.get("blocked_scope", default_scope))
        questions.append({
            "question_id": f"Q-ambig-{idx}",
            "question": text,
            "decision_owner": norm["decision_owner"],
            "blocked_scope": scope,
            "kind": "outcome_ambiguity",
            "resolved": False,
            "answer": None,
            "answer_ref": None,
        })
    return questions


def _make_limits(norm: dict[str, Any]) -> dict[str, Any]:
    return {
        **norm["plan_limits"]["effective"],
        "tokens": None,
        "provider_cost": None,
        "provider_time": None,
    }


def _build_single_story_plan(
    norm: dict[str, Any],
    *,
    trusted_profiles: dict[str, dict[str, Any]] | None,
    proposal_id: str,
    source_id: str,
    summary: str,
    rationale: str,
    alternatives: list[dict[str, str]],
) -> dict[str, Any]:
    needed = (norm["code_profile"], norm["review_profile"], norm["qa_profile"], norm["manager_profile"])
    profiles = _profile_set(trusted_profiles, needed)
    code_p = profiles[norm["code_profile"]]
    rev_p = profiles[norm["review_profile"]]
    qa_p = profiles[norm["qa_profile"]]
    mgr_p = profiles[norm["manager_profile"]]
    oref = None if norm["missing_oracle"] else norm["oracle_ref"]
    osha = None if norm["missing_oracle"] else norm["oracle_sha256"]
    shared = norm["allow_shared_single_story_check"]
    policy = _policy_snapshot(norm)

    original_criteria = [
        {
            "criterion_id": "C-fix",
            "description": norm["supplied_requirements"][0],
            "observable_outcome": norm["supplied_requirements"][0],
            "priority": "must",
            "origin": "supplied",
            "non_waivable": True,
            "scope_kind": "story",
        },
    ]
    selected_criterion_ids = ["C-fix"]
    deferred_criteria: list[dict[str, str]] = []
    decision_refs = list(norm["decision_references"])

    qa_shared = ["S1", "F-fix"] if shared else []
    obligations = [
        _make_obligation(
            "OB-S1-review",
            "C-fix",
            "S1",
            rev_p,
            "review_candidate",
            "story",
            "Independent Review accepts S1 patch.",
            "CHK-S1-review",
            "story_candidate",
            oref,
            osha,
        ),
        _make_obligation(
            "OB-S1-qa",
            "C-fix",
            "S1",
            qa_p,
            "verify_candidate",
            "integration" if shared else "story",
            "Independent QA verifies S1 fix outcome.",
            "CHK-S1-qa",
            "integrated_candidate" if shared else "story_candidate",
            oref,
            osha,
            shared_scopes=qa_shared,
        ),
        _make_obligation(
            "OB-S1-continuity",
            "C-fix",
            "S1",
            mgr_p,
            "prove_continuity",
            "story",
            "Manager proves continuity across Review and QA for S1.",
            "CHK-S1-continuity",
            "story_candidate",
            oref,
            osha,
        ),
    ]
    if not shared:
        obligations.append(
            _make_obligation(
                "OB-F-fix-integration",
                "C-fix",
                "F-fix",
                qa_p,
                "verify_candidate",
                "integration",
                "Integrated QA verifies F-fix end-to-end.",
                "CHK-F-fix-int",
                "integrated_candidate",
                oref,
                osha,
            )
        )
    if norm["release_check_required"]:
        obligations.append(
            _make_obligation(
                "OB-release-fix",
                "C-fix",
                "F-fix",
                qa_p,
                "verify_release",
                "release",
                "Release verification passes for F-fix.",
                "CHK-release-fix",
                "release_artifact",
                oref,
                osha,
            )
        )

    plan: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "initiative_id": norm["initiative_id"],
        "plan_revision": 1,
        "parent_revision_digest": None,
        "source": {
            "input_kind": norm["input_kind"],
            "requirement_ref": norm["requirement_ref"],
            "requirement_sha256": norm["requirement_sha256"],
            "repository": norm["repository"],
            "base_commit": norm["base_commit"],
            "input_digests": {"requirement": norm["requirement_sha256"]},
        },
        "selected_proposal": {
            "proposal_id": proposal_id,
            "source_kind": "deterministic_local",
            "source_id": source_id,
            "summary": summary,
            "first_slice_rationale": rationale,
            "alternatives": alternatives,
        },
        "role_decisions": _role_decisions(norm["decision_owner"], proposal_id),
        "decision_references": decision_refs,
        "policy_snapshot": policy,
        "capability_snapshot": {
            "schema_versions": {"initiative": PLAN_SCHEMA, "native_plan": "sensei.manager.plan/1.0"},
            "limits": dict(DEFAULT_INITIATIVE_LIMITS),
            "qualified_profiles": sorted(pid for pid, p in profiles.items() if p["qualified"]),
            "starts_enabled": initiative_starts_enabled(),
        },
        "profiles": profiles,
        "limits": _make_limits(norm),
        "stop_conditions": [
            "Stop if baseline qualification fails.",
            "Stop if independent Review or QA reports a blocker.",
            "Stop if any unresolved question remains unanswered at admission.",
        ],
        "baseline_plan": _baseline_plan(norm, qa_p),
        "goals": [norm["goal"]],
        "examples": norm["examples"],
        "non_goals": norm["non_goals"],
        "constraints": norm["constraints"],
        "decision_owner": norm["decision_owner"],
        "supplied_requirements": norm["supplied_requirements"],
        "suggested_additions": norm["suggested_additions"],
        "assumptions": norm["assumptions"],
        "original_criteria": original_criteria,
        "selected_criterion_ids": selected_criterion_ids,
        "deferred_criteria": deferred_criteria,
        "criterion_changes": [],
        "features": [
            {
                "feature_id": "F-fix",
                "name": norm["title"],
                "outcome": norm["goal"],
                "criterion_ids": ["C-fix"],
                "module_ids": ["M-fix"],
                "interface_ids": [],
                "decision_ids": ["DD-fix"],
                "integrated_check_required": True,
            }
        ],
        "modules": [
            {
                "module_id": "M-fix",
                "responsibility": f"Implements single-story fix for {norm['title']}.",
                "feature_ids": ["F-fix"],
                "interface_ids": [],
                "owned_paths": norm["write_paths"],
            }
        ],
        "interfaces": [],
        "design_decisions": [
            {
                "decision_id": "DD-fix",
                "title": "Single-story focused slice",
                "rationale": rationale,
                "trade_offs": ["Minimal blast radius; follow-up changes require a new revision."],
                "feature_ids": ["F-fix"],
                "module_ids": ["M-fix"],
                "interface_ids": [],
            }
        ],
        "phases": [
            {
                "phase_id": "P1",
                "title": "Single-story fix",
                "order": 1,
                "outcome": norm["goal"],
                "predecessor_phase_ids": [],
                "feature_ids": ["F-fix"],
                "story_ids": ["S1"],
                "entry_checks": ["Baseline route qualified." if norm["baseline_required"] else "Baseline exemption recorded."],
                "exit_checks": ["C-fix verified across Review, QA, and continuity."],
            }
        ],
        "stories": [
            {
                "story_id": "S1",
                "phase_id": "P1",
                "story_revision": 1,
                "outcome": norm["goal"],
                "owner": norm["decision_owner"],
                "predecessor_story_ids": [],
                "feature_ids": ["F-fix"],
                "module_ids": ["M-fix"],
                "interface_ids": [],
                "criterion_ids": ["C-fix"],
                "entry_checks": ["Approved plan and clean base commit."],
                "exit_checks": ["Independent Review, QA, and continuity passed for S1."],
                "inputs": [
                    {
                        "kind": "baseline",
                        "ref": norm["requirement_ref"],
                        "predecessor_story_id": None,
                        "output_name": None,
                    }
                ],
                "expected_outputs": ["fix-candidate-v1"],
                "write_paths": norm["write_paths"],
                "permitted_effects": ["read_source", "workspace_write", "local_test"],
                "excluded_scope": norm["non_goals"],
                "route_profile_id": code_p["profile_id"],
                "route_profile_sha256": code_p["profile_sha256"],
                "max_attempts": norm["per_task_attempts"],
                "handoff_charge_plan": [
                    {
                        "operation": "implement-S1",
                        "role": "code",
                        "capability": "propose_patch",
                        "profile_id": code_p["profile_id"],
                        "charged_handoffs": 1,
                    }
                ],
                "stop_conditions": ["Stop on Review or QA failure."],
                "derivation_rule": {
                    "mode": "base_commit",
                    "predecessor_story_id": None,
                    "output_name": None,
                    "require_explicit_child_approval": False,
                },
            }
        ],
        "obligations": obligations,
        "unresolved_questions": _ambiguity_questions(norm, "S1"),
        "approvals": {
            "behavior": None,
            "implementation": None,
            "baseline": None,
            "child_approvals": {},
        },
        "history": {
            "effective_plan_digest": "0" * 64,
            "revision_digest": None,
            "recorded_at": now(),
            "change_summary": f"Initial single-story plan generated by {source_id}.",
            "carried_obligations": [],
            "invalidated_evidence": [],
        },
    }
    return with_computed_digests(plan)


def _build_multi_phase_plan(
    norm: dict[str, Any],
    *,
    trusted_profiles: dict[str, dict[str, Any]] | None,
    proposal_id: str,
    source_id: str,
    summary: str,
    rationale: str,
    alternatives: list[dict[str, str]],
    reverse_phase_note: str | None = None,
) -> dict[str, Any]:
    needed = (norm["code_profile"], norm["review_profile"], norm["qa_profile"], norm["manager_profile"])
    profiles = _profile_set(trusted_profiles, needed)
    code_p = profiles[norm["code_profile"]]
    rev_p = profiles[norm["review_profile"]]
    qa_p = profiles[norm["qa_profile"]]
    mgr_p = profiles[norm["manager_profile"]]
    oref = None if norm["missing_oracle"] else norm["oracle_ref"]
    osha = None if norm["missing_oracle"] else norm["oracle_sha256"]
    policy = _policy_snapshot(norm)

    original_criteria = copy.deepcopy(NOTES_CRITERIA)
    if norm["input_kind"] == "business_requirement":
        # The business request supplies an outcome, not these four design details.
        for criterion in original_criteria:
            criterion["origin"] = "derived"
    else:
        for criterion, text in zip(original_criteria, norm["supplied_requirements"], strict=True):
            criterion["description"] = text
    selected_criterion_ids = ["C-store", "C-save", "C-restart", "C-landed"]
    deferred_criteria: list[dict[str, str]] = []
    decision_refs = list(norm["decision_references"])

    if norm["defer_search"]:
        original_criteria.append({
            "criterion_id": "C-search",
            "description": "Full-text search across saved records.",
            "observable_outcome": "Search returns matching saved records within latency budget.",
            "priority": "could",
            "origin": "supplied",
            "non_waivable": False,
            "scope_kind": "feature",
        })
        deferred_criteria.append({
            "criterion_id": "C-search",
            "reason": "Deferred beyond initial save slice by owner decision.",
            "scope": "phase_3_search",
            "decision_ref": norm["defer_decision_ref"],
            "owner": norm["decision_owner"],
        })
        decision_refs.append({
            "decision_id": "DEC-defer-search",
            "kind": "deferral",
            "owner": norm["decision_owner"],
            "authority_ref": norm["defer_decision_ref"],
            "scope": "C-search",
        })

    obligations = [
        _make_obligation("OB-S1-review", "C-store", "S1", rev_p, "review_candidate", "story", "Independent Review accepts S1 storage patch.", "CHK-S1-review", "story_candidate", oref, osha),
        _make_obligation("OB-S1-qa", "C-store", "S1", qa_p, "verify_candidate", "story", "Independent QA verifies C-store persistence.", "CHK-S1-qa", "story_candidate", oref, osha),
        _make_obligation("OB-S1-continuity", "C-store", "S1", mgr_p, "prove_continuity", "story", "Manager proves continuity for S1.", "CHK-S1-continuity", "story_candidate", oref, osha),
        _make_obligation("OB-S2-review", "C-save", "S2", rev_p, "review_candidate", "story", "Independent Review accepts S2 save flow patch.", "CHK-S2-review", "story_candidate", oref, osha),
        _make_obligation("OB-S2-qa", "C-save", "S2", qa_p, "verify_candidate", "story", "Independent QA verifies C-save flow.", "CHK-S2-qa", "story_candidate", oref, osha),
        _make_obligation("OB-S2-continuity", "C-save", "S2", mgr_p, "prove_continuity", "story", "Manager proves continuity for S2.", "CHK-S2-continuity", "story_candidate", oref, osha),
        _make_obligation("OB-F-save-save-int", "C-save", "F-save", qa_p, "verify_candidate", "integration", "Integrated QA verifies C-save across browser, service, and storage.", "CHK-F-save-save-int", "integrated_candidate", oref, osha),
        _make_obligation("OB-F-save-restart-int", "C-restart", "F-save", qa_p, "verify_candidate", "integration", "Integrated QA verifies C-restart across full restart.", "CHK-F-save-restart-int", "integrated_candidate", oref, osha),
    ]
    if norm["release_check_required"]:
        obligations.append(
            _make_obligation("OB-release-landed", "C-landed", "F-save", qa_p, "verify_release", "release", "Release verification confirms C-landed.", "CHK-release-landed", "release_artifact", oref, osha)
        )
    else:
        obligations.append(
            _make_obligation("OB-F-save-landed-int", "C-landed", "F-save", qa_p, "verify_candidate", "pre-merge", "Pre-merge check confirms C-landed.", "CHK-F-save-landed", "pre_merge_candidate", oref, osha)
        )

    p2_outcome = reverse_phase_note or f"Deliver browser and service save flow integrated with storage for {norm['title']}."
    req_paths = list(norm["write_paths"])
    if req_paths == ["src/app"]:
        storage_paths, service_paths, browser_paths = ["src/storage"], ["src/service"], ["src/browser"]
    else:
        base_root = req_paths[0].rstrip("/")
        storage_paths = [f"{base_root}/storage"]
        service_paths = [f"{base_root}/service"]
        browser_paths = [f"{base_root}/browser"]
    plan: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "initiative_id": norm["initiative_id"],
        "plan_revision": 1,
        "parent_revision_digest": None,
        "source": {
            "input_kind": norm["input_kind"],
            "requirement_ref": norm["requirement_ref"],
            "requirement_sha256": norm["requirement_sha256"],
            "repository": norm["repository"],
            "base_commit": norm["base_commit"],
            "input_digests": {"requirement": norm["requirement_sha256"]},
        },
        "selected_proposal": {
            "proposal_id": proposal_id,
            "source_kind": "deterministic_local",
            "source_id": source_id,
            "summary": summary,
            "first_slice_rationale": rationale,
            "alternatives": alternatives,
        },
        "role_decisions": _role_decisions(norm["decision_owner"], proposal_id),
        "decision_references": decision_refs,
        "policy_snapshot": policy,
        "capability_snapshot": {
            "schema_versions": {"initiative": PLAN_SCHEMA, "native_plan": "sensei.manager.plan/1.0"},
            "limits": dict(DEFAULT_INITIATIVE_LIMITS),
            "qualified_profiles": sorted(pid for pid, p in profiles.items() if p["qualified"]),
            "starts_enabled": initiative_starts_enabled(),
        },
        "profiles": profiles,
        "limits": _make_limits(norm),
        "stop_conditions": [
            "Stop if baseline qualification fails.",
            "Stop if independent Review or QA reports a blocker.",
            "Stop if any unresolved question remains unanswered at admission.",
            "Stop if a dependent story lacks a verified predecessor output.",
        ],
        "baseline_plan": _baseline_plan(norm, qa_p),
        "goals": [norm["goal"]],
        "examples": norm["examples"],
        "non_goals": norm["non_goals"],
        "constraints": norm["constraints"],
        "decision_owner": norm["decision_owner"],
        "supplied_requirements": norm["supplied_requirements"],
        "suggested_additions": norm["suggested_additions"],
        "assumptions": norm["assumptions"],
        "original_criteria": original_criteria,
        "selected_criterion_ids": selected_criterion_ids,
        "deferred_criteria": deferred_criteria,
        "criterion_changes": [],
        "features": [
            {
                "feature_id": "F-save",
                "name": "Persistent Save Flow",
                "outcome": "Users save records through browser, service, and storage with restart durability.",
                "criterion_ids": ["C-save", "C-restart", "C-landed"],
                "module_ids": ["M-browser", "M-service", "M-storage"],
                "interface_ids": ["I-save-api", "I-storage-rw"],
                "decision_ids": ["DD-save-storage", "DD-save-api"],
                "integrated_check_required": True,
            },
            {
                "feature_id": "F-audit",
                "name": "Storage Audit Integrity",
                "outcome": "Shared storage module enforces deterministic record integrity.",
                "criterion_ids": ["C-store"],
                "module_ids": ["M-storage"],
                "interface_ids": ["I-storage-rw"],
                "decision_ids": ["DD-save-storage"],
                "integrated_check_required": False,
            },
        ],
        "modules": [
            {
                "module_id": "M-browser",
                "responsibility": "Browser UI controls for submitting and displaying saved records.",
                "feature_ids": ["F-save"],
                "interface_ids": ["I-save-api"],
                "owned_paths": browser_paths,
            },
            {
                "module_id": "M-service",
                "responsibility": "Service API orchestrating validation and storage persistence.",
                "feature_ids": ["F-save"],
                "interface_ids": ["I-save-api", "I-storage-rw"],
                "owned_paths": service_paths,
            },
            {
                "module_id": "M-storage",
                "responsibility": "Shared durable storage module used by save and audit features.",
                "feature_ids": ["F-save", "F-audit"],
                "interface_ids": ["I-storage-rw"],
                "owned_paths": storage_paths,
            },
        ],
        "interfaces": [
            {
                "interface_id": "I-save-api",
                "producer_module_id": "M-service",
                "consumer_module_ids": ["M-browser"],
                "feature_ids": ["F-save"],
                "inputs": ["save_request_payload"],
                "outputs": ["saved_record_receipt"],
                "failure_behavior": "Return structured validation or storage error without partial state.",
            },
            {
                "interface_id": "I-storage-rw",
                "producer_module_id": "M-storage",
                "consumer_module_ids": ["M-service"],
                "feature_ids": ["F-save", "F-audit"],
                "inputs": ["record_write_command", "record_read_key"],
                "outputs": ["persisted_record", "integrity_digest"],
                "failure_behavior": "Fail closed with durable rollback on write failure.",
            },
        ],
        "design_decisions": [
            {
                "decision_id": "DD-save-storage",
                "title": "Shared durable storage module",
                "rationale": "Centralize persistence and audit digest verification in M-storage.",
                "trade_offs": ["Schema changes require re-running both F-save and F-audit checks."],
                "feature_ids": ["F-save", "F-audit"],
                "module_ids": ["M-storage"],
                "interface_ids": ["I-storage-rw"],
            },
            {
                "decision_id": "DD-save-api",
                "title": "Versioned save API boundary",
                "rationale": "Decouple browser UI from storage internals via I-save-api.",
                "trade_offs": ["Additional serialization boundary between browser and service."],
                "feature_ids": ["F-save"],
                "module_ids": ["M-browser", "M-service"],
                "interface_ids": ["I-save-api"],
            },
        ],
        "phases": [
            {
                "phase_id": "P1",
                "title": "Storage foundation",
                "order": 1,
                "outcome": "Deliver and verify durable storage module and I-storage-rw contract.",
                "predecessor_phase_ids": [],
                "feature_ids": ["F-audit", "F-save"],
                "story_ids": ["S1"],
                "entry_checks": ["Baseline route qualified." if norm["baseline_required"] else "Baseline exemption recorded."],
                "exit_checks": ["C-store verified via Review, QA, and continuity."],
            },
            {
                "phase_id": "P2",
                "title": "Save API and browser flow",
                "order": 2,
                "outcome": p2_outcome,
                "predecessor_phase_ids": ["P1"],
                "feature_ids": ["F-save"],
                "story_ids": ["S2"],
                "entry_checks": ["S1 passed and storage-schema-v1 output verified."],
                "exit_checks": ["C-save, C-restart, and C-landed verified."],
            },
        ],
        "stories": [
            {
                "story_id": "S1",
                "phase_id": "P1",
                "story_revision": 1,
                "outcome": "Implement durable storage module satisfying C-store.",
                "owner": norm["decision_owner"],
                "predecessor_story_ids": [],
                "feature_ids": ["F-save", "F-audit"],
                "module_ids": ["M-storage"],
                "interface_ids": ["I-storage-rw"],
                "criterion_ids": ["C-store"],
                "entry_checks": ["Clean base commit and approved plan."],
                "exit_checks": ["Independent Review, QA, and continuity passed for S1."],
                "inputs": [
                    {
                        "kind": "baseline",
                        "ref": norm["requirement_ref"],
                        "predecessor_story_id": None,
                        "output_name": None,
                    }
                ],
                "expected_outputs": ["storage-schema-v1"],
                "write_paths": storage_paths,
                "permitted_effects": ["read_source", "workspace_write", "local_test"],
                "excluded_scope": ["No browser UI edits in S1."],
                "route_profile_id": code_p["profile_id"],
                "route_profile_sha256": code_p["profile_sha256"],
                "max_attempts": norm["per_task_attempts"],
                "handoff_charge_plan": [
                    {
                        "operation": "implement-S1",
                        "role": "code",
                        "capability": "propose_patch",
                        "profile_id": code_p["profile_id"],
                        "charged_handoffs": 1,
                    }
                ],
                "stop_conditions": ["Stop on storage integrity test failure."],
                "derivation_rule": {
                    "mode": "base_commit",
                    "predecessor_story_id": None,
                    "output_name": None,
                    "require_explicit_child_approval": False,
                },
            },
            {
                "story_id": "S2",
                "phase_id": "P2",
                "story_revision": 1,
                "outcome": "Implement browser and service save flow satisfying C-save.",
                "owner": norm["decision_owner"],
                "predecessor_story_ids": ["S1"],
                "feature_ids": ["F-save"],
                "module_ids": ["M-browser", "M-service"],
                "interface_ids": ["I-save-api", "I-storage-rw"],
                "criterion_ids": ["C-save"],
                "entry_checks": ["S1 storage-schema-v1 output verified."],
                "exit_checks": ["Independent Review, QA, and continuity passed for S2."],
                "inputs": [
                    {
                        "kind": "predecessor_output",
                        "ref": "S1:storage-schema-v1",
                        "predecessor_story_id": "S1",
                        "output_name": "storage-schema-v1",
                    }
                ],
                "expected_outputs": ["save-flow-v1"],
                "write_paths": browser_paths + service_paths,
                "permitted_effects": ["read_source", "workspace_write", "local_test"],
                "excluded_scope": ["No direct storage mutations outside I-storage-rw."],
                "route_profile_id": code_p["profile_id"],
                "route_profile_sha256": code_p["profile_sha256"],
                "max_attempts": norm["per_task_attempts"],
                "handoff_charge_plan": [
                    {
                        "operation": "implement-S2",
                        "role": "code",
                        "capability": "propose_patch",
                        "profile_id": code_p["profile_id"],
                        "charged_handoffs": 1,
                    }
                ],
                "stop_conditions": ["Stop if I-save-api contract or restart check fails."],
                "derivation_rule": {
                    "mode": "deterministic_predecessor_output",
                    "predecessor_story_id": "S1",
                    "output_name": "storage-schema-v1",
                    "require_explicit_child_approval": False,
                },
            },
        ],
        "obligations": obligations,
        "unresolved_questions": _ambiguity_questions(norm, "F-save"),
        "approvals": {
            "behavior": None,
            "implementation": None,
            "baseline": None,
            "child_approvals": {},
        },
        "history": {
            "effective_plan_digest": "0" * 64,
            "revision_digest": None,
            "recorded_at": now(),
            "change_summary": f"Initial multi-phase plan generated by {source_id}.",
            "carried_obligations": [],
            "invalidated_evidence": [],
        },
    }
    return with_computed_digests(plan)


class DeterministicProposalSource:
    """Local deterministic planner supporting PRD, business requirement, and feature request inputs."""

    source_id = "deterministic-planner-v1"
    manages_local_projection: bool = True

    def propose(
        self,
        request: dict[str, Any],
        *,
        trusted_profiles: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        norm = _normalize_request(request)
        if norm["slice_mode"] == "single_story":
            return _build_single_story_plan(
                norm,
                trusted_profiles=trusted_profiles,
                proposal_id="prop-primary-single",
                source_id=self.source_id,
                summary=f"Single-story fix plan for {norm['title']}.",
                rationale="Smallest isolated change set with full mandatory Review, QA, and continuity checks.",
                alternatives=[
                    {
                        "proposal_id": "prop-alt-multiphase",
                        "summary": "Split fix into storage and API phases.",
                        "reason_not_selected": "Unnecessary phase overhead for a single-story fix.",
                    }
                ],
            )
        return _build_multi_phase_plan(
            norm,
            trusted_profiles=trusted_profiles,
            proposal_id="prop-primary-multiphase",
            source_id=self.source_id,
            summary=f"Two-phase persistent save initiative plan for {norm['title']}.",
            rationale="Deliver durable storage foundation (P1/S1) before browser/service save integration (P2/S2).",
            alternatives=[
                {
                    "proposal_id": "prop-alt-monolith",
                    "summary": "Implement browser, service, and storage in one combined story.",
                    "reason_not_selected": "Reduces isolation and prevents incremental verification of I-storage-rw.",
                }
            ],
        )


class AlternateDraftProposalSource:
    """Zero-provider alternate planner producing a distinct valid proposal through the same interface."""

    source_id = "alternate-draft-planner-v1"
    manages_local_projection: bool = True

    def propose(
        self,
        request: dict[str, Any],
        *,
        trusted_profiles: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        norm = _normalize_request(request)
        if norm["slice_mode"] == "single_story":
            plan = _build_single_story_plan(
                norm,
                trusted_profiles=trusted_profiles,
                proposal_id="prop-alternate-single",
                source_id=self.source_id,
                summary=f"Alternate single-story verification-first draft for {norm['title']}.",
                rationale="Emphasizes contract-first regression isolation before modifying implementation scope.",
                alternatives=[
                    {
                        "proposal_id": "prop-primary-single",
                        "summary": "Direct minimal single-story fix slice.",
                        "reason_not_selected": "Alternate draft records explicit regression-first grouping rationale.",
                    }
                ],
            )
            plan["assumptions"] = list(dict.fromkeys([*plan["assumptions"], "Alternate draft evaluated locally without provider calls."]))
            return with_computed_digests(plan)

        plan = _build_multi_phase_plan(
            norm,
            trusted_profiles=trusted_profiles,
            proposal_id="prop-alternate-contract-first",
            source_id=self.source_id,
            summary=f"Alternate contract-first two-phase plan for {norm['title']}.",
            rationale="Stabilize shared storage contract and audit trail in phase 1, then integrate browser/service flows with explicit consumer verification in phase 2.",
            alternatives=[
                {
                    "proposal_id": "prop-primary-multiphase",
                    "summary": "Standard two-phase bottom-up plan.",
                    "reason_not_selected": "Alternate draft foregrounds contract-first sequencing and consumer boundary checks.",
                }
            ],
            reverse_phase_note="Integrate API and browser consumers strictly against frozen I-storage-rw output.",
        )
        plan["phases"][0]["title"] = "Contract-first storage and audit phase"
        plan["phases"][1]["title"] = "Consumer integration phase"
        plan["assumptions"] = list(dict.fromkeys([*plan["assumptions"], "Alternate draft evaluated locally without provider calls."]))
        return with_computed_digests(plan)


def build_initiative_plan(
    request: dict[str, Any],
    *,
    source: ProposalSource | None = None,
    trusted_profiles: dict[str, dict[str, Any]] | None = None,
    sanitizer: LocalSanitizer | None = None,
) -> dict[str, Any]:
    """Normalize a request, invoke the proposal source, and return the plan with computed digests."""
    planner = source if source is not None else DeterministicProposalSource()
    from .outbound_privacy import PrivacyRefusal, current_privacy

    if current_privacy() is not None:
        from .initiative_mapping import MappedProposalSource
        from .planner_orchestrator import ModelProposalSource

        if type(planner) not in (
            DeterministicProposalSource, AlternateDraftProposalSource, MappedProposalSource, ModelProposalSource,
        ):
            raise PrivacyRefusal()
    # Only exact classes that explicitly declare manages_local_projection = True
    # in their own body skip outer projection; untrusted subclasses do not inherit it.
    if type(planner).__dict__.get("manages_local_projection") is True:
        proposal_request = request
    else:
        # A custom source may perform inference. Project its input locally while
        # keeping the original request with the owning caller for source identity.
        privacy = sanitizer if sanitizer is not None else LocalSanitizer()
        proposal_request, _, _ = privacy.project(request)
    plan = planner.propose(proposal_request, trusted_profiles=trusted_profiles)
    return with_computed_digests(plan)


def interview_initiative(
    plan: dict[str, Any],
    *,
    previous_answers: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return remaining unresolved questions while preserving already answered entries."""
    prev = previous_answers or {}
    unresolved: list[dict[str, Any]] = []
    answered_preserved: list[dict[str, Any]] = []
    blocked_scopes: list[str] = []
    decision_owners: list[str] = []

    for q in plan.get("unresolved_questions", ()):
        qid = q["question_id"]
        if q.get("resolved"):
            answered_preserved.append(copy.deepcopy(q))
        elif qid in prev and prev[qid].get("answer") and prev[qid].get("answer_ref"):
            merged = copy.deepcopy(q)
            merged["resolved"] = True
            merged["answer"] = str(prev[qid]["answer"])
            merged["answer_ref"] = str(prev[qid]["answer_ref"])
            answered_preserved.append(merged)
        else:
            unresolved.append(copy.deepcopy(q))
            if q["blocked_scope"] not in blocked_scopes:
                blocked_scopes.append(q["blocked_scope"])
            if q["decision_owner"] not in decision_owners:
                decision_owners.append(q["decision_owner"])

    eff = effective_plan_digest(plan)
    lines = [
        f"# Interview: {plan['initiative_id']}",
        f"- Effective digest: `{eff}`",
        f"- Unresolved questions: {len(unresolved)}",
        f"- Preserved answers: {len(answered_preserved)}",
    ]
    if unresolved:
        lines.append("\n## Open Questions")
        for q in unresolved:
            lines.append(f"- `{q['question_id']}` ({q['kind']}, owner: {q['decision_owner']}, blocks: {q['blocked_scope']}): {q['question']}")
    return {
        "initiative_id": plan["initiative_id"],
        "effective_plan_digest": eff,
        "unresolved_questions": unresolved,
        "answered_preserved": answered_preserved,
        "blocked_scopes": blocked_scopes,
        "decision_owners": decision_owners,
        "summary_markdown": "\n".join(lines),
    }


def render_summary_markdown(plan: dict[str, Any], *, status: dict[str, Any] | None = None) -> str:
    """Render a concise operator-facing Markdown summary of an initiative plan."""
    eff = effective_plan_digest(plan)
    sp = plan["selected_proposal"]
    deferred_map = {d["criterion_id"]: d for d in plan.get("deferred_criteria", ())}
    selected_set = set(plan.get("selected_criterion_ids", ()))

    lines = [
        f"# Initiative `{plan['initiative_id']}` (rev {plan['plan_revision']})",
        "",
        f"- Effective plan digest: `{eff}`",
        f"- Selected proposal: `{sp['proposal_id']}` ({sp['source_kind']} / `{sp['source_id']}`)",
        f"- First slice rationale: {sp['first_slice_rationale']}",
    ]
    if status is not None:
        lines.append(f"- Current state: `{status.get('state')}`")

    lines.extend(["", "## Alternatives"])
    if sp["alternatives"]:
        for alt in sp["alternatives"]:
            lines.append(f"- `{alt['proposal_id']}`: {alt['summary']} — Not selected: {alt['reason_not_selected']}")
    else:
        lines.append("- None recorded.")

    lines.extend(["", "## Blocking Decisions & Approvals"])
    approvals = plan.get("approvals", {})
    for kind in ("behavior", "implementation", "baseline"):
        entry = approvals.get(kind)
        if entry is None:
            lines.append(f"- `{kind}`: pending")
        else:
            lines.append(f"- `{kind}`: `{entry['status']}` (`{entry['authority_ref']}`)")

    lines.extend(["", "## Phases & Stories"])
    story_by_id = {s["story_id"]: s for s in plan.get("stories", ())}
    for phase in sorted(plan.get("phases", ()), key=lambda p: p["order"]):
        deps = ", ".join(phase["predecessor_phase_ids"]) or "none"
        lines.append(f"- `{phase['phase_id']}` (order {phase['order']}, deps: {deps}): {phase['title']}")
        for sid in phase["story_ids"]:
            st = story_by_id.get(sid)
            if st is None:
                continue
            sdeps = ", ".join(st["predecessor_story_ids"]) or "none"
            lines.append(f"  - `{sid}` rev {st['story_revision']} (deps: {sdeps}, route: `{st['route_profile_id']}`): {st['outcome']}")

    lines.extend([
        "",
        "## Criterion Coverage",
        "| Criterion | Status | Owner | Decision / Notes |",
        "| --- | --- | --- | --- |",
    ])
    for crit in plan.get("original_criteria", ()):
        cid = crit["criterion_id"]
        if cid in selected_set:
            lines.append(f"| `{cid}` | selected | {plan['decision_owner']} | {crit['observable_outcome']} |")
        elif cid in deferred_map:
            dc = deferred_map[cid]
            lines.append(f"| `{cid}` | deferred | {dc['owner']} | `{dc['decision_ref']}`: {dc['reason']} |")
        else:
            lines.append(f"| `{cid}` | omitted | {plan['decision_owner']} | Missing coverage |")

    lines.extend(["", "## Unresolved Questions"])
    open_qs = [q for q in plan.get("unresolved_questions", ()) if not q.get("resolved")]
    if open_qs:
        for q in open_qs:
            lines.append(f"- `{q['question_id']}` ({q['kind']}, owner: {q['decision_owner']}, blocks: {q['blocked_scope']}): {q['question']}")
    else:
        lines.append("- None.")

    return "\n".join(lines) + "\n"


def write_render_exclusive(
    path: str | Path,
    content: str | bytes,
    *,
    protected_paths: tuple[str | Path, ...] | list[str | Path] = (),
) -> Path:
    """Write rendered output exclusively, refusing existing files, symlinks, or protected paths."""
    target = Path(path)
    if target.is_symlink():
        raise Refusal("output_exists", f"Refusing to overwrite symlink: {target}.", 3)
    if target.exists():
        raise Refusal("output_exists", f"Refusing to overwrite existing file: {target}.", 3)

    norm_target = os.path.normpath(os.path.abspath(str(target)))
    real_parent = os.path.realpath(str(target.parent))
    real_target = os.path.join(real_parent, target.name)
    resolved_target = Path(real_target)
    for protected in protected_paths:
        p = Path(protected)
        norm_p = os.path.normpath(os.path.abspath(str(p)))
        real_p = os.path.realpath(str(p))
        if norm_target == norm_p or real_target == real_p or str(resolved_target) == real_p:
            raise Refusal("protected_path", f"Refusing to write to protected path: {target}.", 3)

    data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    if target.parent.is_symlink():
        raise Refusal("unsafe_path", f"Refusing to follow symlinked parent directory: {target.parent}.", 3)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(target, "xb") as stream:
            stream.write(data)
    except FileExistsError as exc:
        raise Refusal("output_exists", f"Refusing to overwrite existing file: {target}.", 3) from exc
    return target


def _story_route_entry(prof: dict[str, Any], role: str) -> dict[str, Any]:
    pid = prof["profile_id"]
    if pid not in _NATIVE_PROFILES[role]:
        raise Refusal(
            "unrepresentable_native_route",
            f"Profile {pid!r} for role {role!r} cannot be represented in sensei.manager.plan/1.0.",
            3,
        )
    return {
        "profile_ref": pid,
        "available": bool(prof["qualified"]),
        "capabilities": list(prof["capabilities"]),
        "reason": f"Bound from initiative profile {pid} ({prof['profile_sha256'][:12]}).",
    }


def _local_story_source_verified(repository: str, commit: str, ancestor: str | None) -> bool:
    """Verify an exact commit and, when required, its predecessor's input in local Git."""
    search = os.pathsep.join(entry for entry in os.get_exec_path() if os.path.isabs(entry))
    git = shutil.which("git", path=search)
    if git is None:
        return False
    # Keep standard host paths available to the installed Git launcher.
    platform_vars = (
        "HOME", "TMPDIR", "TMP", "TEMP", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE",
        "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "PROGRAMDATA", "PROGRAMFILES",
        "PROGRAMFILES(X86)", "PROGRAMW6432", "COMSPEC", "PATHEXT",
    )
    env = {key: os.environ[key] for key in platform_vars if key in os.environ}
    env.update(
        PATH=search,
        GIT_ALLOW_PROTOCOL="",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_GRAFT_FILE=os.devnull,
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
    )
    try:
        checkout = Path(repository).resolve(strict=True)
        command = [git, "--no-optional-locks", "-C", checkout]
        options = dict(env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL, timeout=5, check=False)
        result = subprocess.run(
            [*command, "rev-parse", "--show-toplevel", "--verify", f"{commit}^{{commit}}"], **options,
        )
        root, separator, resolved_commit = result.stdout.removesuffix(b"\n").rpartition(b"\n")
        if result.returncode != 0 or not separator or resolved_commit != commit.encode("ascii"):
            return False
        git_root = Path(os.fsdecode(root))
        if not git_root.is_absolute() or not git_root.samefile(checkout):
            return False
        if ancestor is not None and ancestor != commit:
            result = subprocess.run([*command, "rev-parse", "--verify", f"{ancestor}^{{commit}}"], **options)
            if result.returncode != 0 or result.stdout != ancestor.encode("ascii") + b"\n":
                return False
            return subprocess.run([*command, "merge-base", "--is-ancestor", ancestor, commit], **options).returncode == 0
        return True
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        return False


def derive_story_native_plan(
    plan: dict[str, Any],
    story_id: str,
    resolved_base_commit: str,
    *,
    code_admission_sha256: str | None = None,
) -> dict[str, Any]:
    """Build a child plan for review. Initiative advancement verifies predecessor receipts."""
    return _derive_story_native_plan(plan, story_id, resolved_base_commit, code_admission_sha256=code_admission_sha256)


def _derive_story_native_plan(
    plan: dict[str, Any],
    story_id: str,
    resolved_base_commit: str,
    *,
    predecessor_source: tuple[str, str] | None = None,
    code_admission_sha256: str | None = None,
) -> dict[str, Any]:
    """Derive a child plan from the parent base or journal-verified predecessor source."""
    story_map = {s["story_id"]: s for s in plan["stories"]}
    require(story_id in story_map, "unknown_story", f"Unknown story_id: {story_id!r}.", 2)
    story = story_map[story_id]
    crit_map = {c["criterion_id"]: c for c in plan["original_criteria"]}
    profiles = plan["profiles"]
    parent_eff = effective_plan_digest(plan)

    workflow_id = f"{plan['initiative_id']}-{story_id}-rev{story['story_revision']}"
    ident(workflow_id, "derived workflow_id")

    code_pid = story["route_profile_id"]
    require(code_pid in profiles, "unavailable_route", f"Story {story_id} profile {code_pid!r} missing.", 3)
    code_prof = profiles[code_pid]

    story_obs = [
        ob
        for ob in plan["obligations"]
        if ob["owning_scope"] == story_id or story_id in ob.get("shared_scopes", ())
    ]
    review_ob = next((ob for ob in story_obs if ob["role"] == "review" and ob["purpose"] == "review_candidate"), None)
    qa_ob = next((ob for ob in story_obs if ob["role"] == "qa" and ob["purpose"] == "verify_candidate"), None)
    cont_ob = next((ob for ob in story_obs if ob["role"] == "manager" and ob["purpose"] == "prove_continuity"), None)
    require(review_ob is not None and qa_ob is not None and cont_ob is not None, "missing_independent_gate", f"Story {story_id} lacks mandatory Review/QA/continuity obligations.", 3)

    review_prof = profiles[review_ob["profile_id"]]
    qa_prof = profiles[qa_ob["profile_id"]]
    mgr_prof = profiles[cont_ob["profile_id"]]

    routes = {
        "code": _story_route_entry(code_prof, "code"),
        "review": _story_route_entry(review_prof, "review"),
        "qa": _story_route_entry(qa_prof, "qa"),
        "manager": _story_route_entry(mgr_prof, "manager"),
    }

    product_ids = list(story["criterion_ids"])
    acceptance = {cid: crit_map[cid]["observable_outcome"] for cid in product_ids}
    acceptance["continuity"] = f"Verified continuity across independent Review and QA for {story_id}."

    implement_inputs = ["baseline"]
    if code_pid == KEYED_CODE_PROFILE:
        require(
            code_admission_sha256 is not None and len(code_admission_sha256) == 64,
            "missing_code_admission",
            "Keyed Code profile requires a 64-hex code_admission_sha256.",
            3,
        )
        require(
            routes["review"]["profile_ref"] == TYPED_REVIEW_PROFILE,
            "unrepresentable_native_route",
            "Keyed Code profile requires typed fixture review route.",
            3,
        )
        implement_inputs.append(f"code-admission:{code_admission_sha256}")

    implement_acceptance = list(product_ids)
    if code_pid == MUSE_CODE_PROFILE:
        acceptance[MUSE_CODE_CRITERION] = f"Verified implementation provenance for {story_id}."
        implement_acceptance = [MUSE_CODE_CRITERION]

    non_goals = list(dict.fromkeys([*plan["non_goals"], *story["excluded_scope"]])) or ["No unapproved scope changes."]
    max_attempts = story["max_attempts"]
    handoff_total = sum(h["charged_handoffs"] for h in story["handoff_charge_plan"]) + sum(ob["handoff_charge"] for ob in story_obs)
    if plan["baseline_plan"] is not None:
        handoff_total += plan["baseline_plan"]["budget_handoffs"]

    child_plan: dict[str, Any] = {
        "schema": "sensei.manager.plan/1.0",
        "workflow_id": workflow_id,
        "behavior": {
            "goal": story["outcome"],
            "examples": list(plan["examples"]),
            "acceptance": acceptance,
            "non_goals": non_goals,
            "decision_owner": story["owner"],
        },
        "source": {
            "repository": plan["source"]["repository"],
            "base_commit": resolved_base_commit,
        },
        "limits": {
            "max_handoffs": handoff_total if handoff_total > 0 else None,
            "repair_limit": 0,
        },
        "routes": routes,
        "approvals": {
            "behavior": None,
            "implementation": None,
        },
        "tasks": [
            {
                "task_id": "qualify",
                "outcome": f"Qualify baseline route for {story_id}.",
                "role": "qa",
                "dependencies": [],
                "inputs": ["baseline"],
                "acceptance": list(product_ids),
                "permitted_effects": ["read_source", "local_test"],
                "write_paths": [],
                "max_attempts": max_attempts,
                "required_capabilities": ["qualify_route"],
                "required_evidence": sorted(native_required_evidence("qa", routes["qa"]["profile_ref"])),
                "mandatory": True,
            },
            {
                "task_id": "implement",
                "outcome": story["outcome"],
                "role": "code",
                "dependencies": ["qualify"],
                "inputs": implement_inputs,
                "acceptance": implement_acceptance,
                "permitted_effects": list(story["permitted_effects"]),
                "write_paths": list(story["write_paths"]),
                "max_attempts": max_attempts,
                "required_capabilities": ["propose_patch"],
                "required_evidence": sorted(native_required_evidence("code", routes["code"]["profile_ref"])),
                "mandatory": True,
            },
            {
                "task_id": "review",
                "outcome": f"Independent review of {story_id} candidate.",
                "role": "review",
                "dependencies": ["implement"],
                "inputs": ["candidate"],
                "acceptance": list(product_ids),
                "permitted_effects": ["read_source"],
                "write_paths": [],
                "max_attempts": max_attempts,
                "required_capabilities": ["review_candidate"],
                "required_evidence": sorted(native_required_evidence("review", routes["review"]["profile_ref"])),
                "mandatory": True,
            },
            {
                "task_id": "qa",
                "outcome": f"Independent QA verification of {story_id} candidate.",
                "role": "qa",
                "dependencies": ["implement"],
                "inputs": ["candidate"],
                "acceptance": list(product_ids),
                "permitted_effects": ["read_source", "local_test"],
                "write_paths": [],
                "max_attempts": max_attempts,
                "required_capabilities": ["verify_candidate"],
                "required_evidence": sorted(native_required_evidence("qa", routes["qa"]["profile_ref"])),
                "mandatory": True,
            },
            {
                "task_id": "continuity",
                "outcome": f"Prove continuity across Review and QA for {story_id}.",
                "role": "manager",
                "dependencies": ["review", "qa"],
                "inputs": ["candidate"],
                "acceptance": ["continuity"],
                "permitted_effects": ["read_source"],
                "write_paths": [],
                "max_attempts": max_attempts,
                "required_capabilities": ["prove_continuity"],
                "required_evidence": sorted(native_required_evidence("manager", routes["manager"]["profile_ref"])),
                "mandatory": True,
            },
        ],
    }

    validate_native_plan(child_plan)
    child_digest = behavior_digest(child_plan)
    result = {
        "eligible": False,
        "story_id": story_id,
        "story_revision": story["story_revision"],
        "resolved_base_commit": resolved_base_commit,
        "child_behavior_digest": child_digest,
        "parent_effective_digest": parent_eff,
        "authority_source": None,
        "child_plan": child_plan,
        "reason": "missing_child_approval",
        "requires_fresh_child_approval": True,
    }

    approvals = plan["approvals"]
    child_approvals = approvals.get("child_approvals", {})
    if story_id in child_approvals:
        ca = child_approvals[story_id]
        require(
            ca["resolved_base_commit"] == resolved_base_commit,
            "stale_approval",
            f"Child approval for {story_id} binds a different resolved_base_commit.",
            3,
        )
        require(
            ca["child_behavior_digest"] == child_digest,
            "stale_approval",
            f"Child approval for {story_id} does not match derived child behavior digest.",
            3,
        )
        cb, ci = ca.get("behavior"), ca.get("implementation")
        if cb is None or ci is None:
            return result
        require(cb["status"] == "active" and ci["status"] == "active", "revoked_approval", f"Child approval for {story_id} is revoked.", 3)
        require(cb["digest"] == child_digest and ci["digest"] == child_digest, "stale_approval", f"Child approval digest mismatch for {story_id}.", 3)
        require(_local_story_source_verified(plan["source"]["repository"], resolved_base_commit, None),
                "unverified_source_commit", "The exact story base must exist in the initiative's Git checkout.", 3)
        child_plan["approvals"] = {
            "behavior": {"digest": child_digest, "authority_ref": cb["authority_ref"]},
            "implementation": {"digest": child_digest, "authority_ref": ci["authority_ref"]},
        }
        validate_native_plan(child_plan)
        return dict(result, eligible=True, authority_source="explicit_child_approval",
                    reason="explicit_child_approval_verified", requires_fresh_child_approval=False)

    pb, pi = approvals.get("behavior"), approvals.get("implementation")
    if (
        pb is not None
        and pi is not None
        and pb.get("status") == "active"
        and pi.get("status") == "active"
        and pb.get("digest") == parent_eff
        and pi.get("digest") == parent_eff
        and pb.get("allow_deterministic_derivation") is True
        and pi.get("allow_deterministic_derivation") is True
        and not story["derivation_rule"].get("require_explicit_child_approval", False)
    ):
        approved_base = plan["source"]["base_commit"]
        predecessor_base = None
        if story["derivation_rule"]["mode"] == "deterministic_predecessor_output":
            if predecessor_source is None:
                return dict(result, reason="missing_predecessor_output", requires_fresh_child_approval=False)
            approved_base, predecessor_base = predecessor_source
        if resolved_base_commit == approved_base:
            require(_local_story_source_verified(plan["source"]["repository"], resolved_base_commit, predecessor_base),
                    "unverified_source_commit", "Git could not verify the exact story base and its approved lineage.", 3)
            child_plan["approvals"] = {
                "behavior": {"digest": child_digest, "authority_ref": f"{pb['authority_ref']}:derived:{story_id}"},
                "implementation": {"digest": child_digest, "authority_ref": f"{pi['authority_ref']}:derived:{story_id}"},
            }
            validate_native_plan(child_plan)
            return dict(result, eligible=True, authority_source="deterministic_parent_derivation",
                        reason="derived_from_active_parent_approval", requires_fresh_child_approval=False)

    return result


def preview_supersede(
    plan: dict[str, Any],
    change_request: dict[str, Any],
    *,
    existing_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute blast radius, invalidations, preserved evidence, approvals to rebind, and remaining allowances."""
    state = existing_state or {}
    affected_stories: set[str] = set(change_request.get("story_ids", ()))
    affected_features: set[str] = set(change_request.get("feature_ids", ()))
    affected_interfaces: set[str] = set(change_request.get("interface_ids", ()))
    affected_criteria: set[str] = set(change_request.get("criterion_ids", ()))
    affected_obligations: set[str] = set(change_request.get("obligation_ids", ()))

    stories_by_id = {s["story_id"]: s for s in plan.get("stories", ())}
    interfaces_by_id = {i["interface_id"]: i for i in plan.get("interfaces", ())}
    features_by_id = {f["feature_id"]: f for f in plan.get("features", ())}
    obligations_by_id = {o["obligation_id"]: o for o in plan.get("obligations", ())}

    base_commit_changed = (
        change_request.get("base_commit") is not None
        and change_request["base_commit"] != plan["source"]["base_commit"]
    )
    policy_changed = (
        change_request.get("policy_sha256") is not None
        and change_request["policy_sha256"] != plan["policy_snapshot"]["policy_sha256"]
    )
    oracle_sha_changes: dict[str, str] = dict(change_request.get("oracle_sha256_changes", ()))
    if change_request.get("oracle_sha256") is not None:
        new_osha = change_request["oracle_sha256"]
        for oid, ob in obligations_by_id.items():
            if ob.get("oracle_sha256") != new_osha:
                affected_obligations.add(oid)
    for oid, new_osha in oracle_sha_changes.items():
        if oid in obligations_by_id and obligations_by_id[oid].get("oracle_sha256") != new_osha:
            affected_obligations.add(oid)

    if base_commit_changed or policy_changed:
        affected_stories.update(stories_by_id.keys())
        affected_features.update(features_by_id.keys())
        affected_obligations.update(obligations_by_id.keys())

    # Expand from affected interfaces to producer/consumer modules' stories and features
    for iid in list(affected_interfaces):
        iface = interfaces_by_id.get(iid)
        if not iface:
            continue
        affected_features.update(iface.get("feature_ids", ()))
        modules = {iface["producer_module_id"], *iface.get("consumer_module_ids", ())}
        for sid, st in stories_by_id.items():
            if iid in st.get("interface_ids", ()) or (set(st.get("module_ids", ())) & modules):
                affected_stories.add(sid)

    # Expand from affected features to stories and criteria
    for fid in list(affected_features):
        feat = features_by_id.get(fid)
        if feat:
            affected_criteria.update(feat.get("criterion_ids", ()))
        for sid, st in stories_by_id.items():
            if fid in st.get("feature_ids", ()):
                affected_stories.add(sid)

    # Expand from affected criteria to owning stories & obligations
    for cid in list(affected_criteria):
        for sid, st in stories_by_id.items():
            if cid in st.get("criterion_ids", ()):
                affected_stories.add(sid)
        for oid, ob in obligations_by_id.items():
            if ob["criterion_id"] == cid:
                affected_obligations.add(oid)

    # Transitive closure over story predecessor_story_ids
    changed = True
    while changed:
        changed = False
        for sid, st in stories_by_id.items():
            if sid in affected_stories:
                continue
            if set(st.get("predecessor_story_ids", ())) & affected_stories:
                affected_stories.add(sid)
                changed = True

    for sid in affected_stories:
        st = stories_by_id.get(sid)
        if st:
            affected_features.update(st.get("feature_ids", ()))
            affected_criteria.update(st.get("criterion_ids", ()))
            affected_interfaces.update(st.get("interface_ids", ()))

    for oid, ob in obligations_by_id.items():
        scopes = {ob["owning_scope"]} | set(ob.get("shared_scopes", ()))
        if (scopes & affected_stories) or (scopes & affected_features) or ob["criterion_id"] in affected_criteria:
            affected_obligations.add(oid)

    all_obligations = set(obligations_by_id.keys())
    carried_obligations = sorted(all_obligations - affected_obligations)

    existing_evidence: dict[str, Any] = dict(state.get("evidence_by_obligation", ()))
    invalidated_evidence = sorted(oid for oid in affected_obligations if oid in existing_evidence)
    preserved_evidence = sorted(oid for oid in carried_obligations if oid in existing_evidence)

    approvals_to_rebind: list[str] = []
    if affected_stories or affected_features or affected_interfaces or affected_criteria or affected_obligations or base_commit_changed or policy_changed:
        approvals_to_rebind.extend(["approvals.behavior", "approvals.implementation"])
    if base_commit_changed or policy_changed:
        approvals_to_rebind.append("approvals.baseline")
    for sid in sorted(affected_stories):
        if sid in plan.get("approvals", {}).get("child_approvals", {}):
            approvals_to_rebind.append(f"approvals.child_approvals.{sid}")

    # Carry forward prior usage and preserve unknown usage without refilling or zeroing.
    max_h = change_request.get("max_handoffs", plan["limits"].get("max_handoffs"))
    unknown_usage = bool(state.get("unknown_usage", False))
    prior_used = state.get("used_handoffs")
    prior_reserved = state.get("reserved_handoffs", 0)
    if type(prior_reserved) is not int or prior_reserved < 0:
        unknown_usage = True
        prior_reserved = 0
    if prior_used is None:
        if "used_handoffs" in state:
            unknown_usage = True
            remaining = None
        else:
            prior_used = 0
            remaining = None if (max_h is None or unknown_usage) else max(0, max_h - prior_used - prior_reserved)
    elif type(prior_used) is not int or prior_used < 0:
        unknown_usage = True
        prior_used = None
        remaining = None
    else:
        remaining = None if (max_h is None or unknown_usage) else max(0, max_h - prior_used - prior_reserved)

    return {
        "initiative_id": plan["initiative_id"],
        "base_effective_digest": effective_plan_digest(plan),
        "affected_story_ids": sorted(affected_stories),
        "affected_feature_ids": sorted(affected_features),
        "affected_interface_ids": sorted(affected_interfaces),
        "affected_criterion_ids": sorted(affected_criteria),
        "affected_obligation_ids": sorted(affected_obligations),
        "carried_obligations": carried_obligations,
        "preserved_evidence": preserved_evidence,
        "invalidated_evidence": invalidated_evidence,
        "approvals_to_rebind": approvals_to_rebind,
        "remaining_allowances": {
            "max_handoffs": max_h,
            "used_handoffs": prior_used,
            "reserved_handoffs": prior_reserved,
            "remaining_handoffs": remaining,
            "unknown_usage": unknown_usage,
        },
        "base_commit_changed": base_commit_changed,
        "policy_changed": policy_changed,
    }


__all__ = [
    "AlternateDraftProposalSource",
    "DeterministicProposalSource",
    "ModelProposalSource",
    "ProposalSource",
    "build_initiative_plan",
    "derive_story_native_plan",
    "interview_initiative",
    "preview_supersede",
    "render_summary_markdown",
    "write_render_exclusive",
]


def __getattr__(name: str):
    if name == "ModelProposalSource":
        from .planner_orchestrator import ModelProposalSource
        return ModelProposalSource
    raise AttributeError(name)
