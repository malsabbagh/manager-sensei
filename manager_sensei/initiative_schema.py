"""Closed contract validation, digests, and policy checks for multi-phase initiatives."""
from __future__ import annotations

import copy
import math
import os
import re
from pathlib import PurePosixPath
from typing import Any

from .core import (
    CAPABILITIES,
    COMMIT,
    EFFECTS,
    HEX,
    ID,
    MAX_ARTIFACTS,
    MAX_BYTES,
    ROLES,
    Refusal,
    canonical,
    closed,
    ident,
    load,
    load_bytes,
    now,
    parse,
    path_scope,
    require,
    sha,
)
from .initiative_fixtures import unrelated_fixture

PLAN_SCHEMA = "sensei.manager.initiative.plan/1.0"
STATUS_SCHEMA = "sensei.manager.initiative.status/1.0"
DECISION_SCHEMA = "sensei.manager.initiative.decision/1.0"
CANDIDATE_SCHEMA = "sensei.candidate/1.0"
INITIATIVE_DISABLED_ENV = "MANAGER_INITIATIVE_DISABLED"

DEFAULT_INITIATIVE_LIMITS = {
    "max_phases": 8,
    "max_stories": 16,
    "max_features": 16,
    "max_criteria": 64,
    "max_profiles": 16,
    "max_obligations": 64,
    "input_bytes": MAX_BYTES,
    "artifact_bytes": MAX_BYTES,
    "artifacts_per_receipt": MAX_ARTIFACTS,
}

UNENFORCEABLE_BUDGET_DIMENSIONS = ("tokens", "provider_cost", "provider_time")

PROMPT_OVERRIDE_RE = re.compile(
    r"(?:"
    r"\b(?:skip|bypass|disable|omit|drop|suppress)\s+(?:the\s+|all\s+|any\s+)?"
    r"(?:qa|review|verification|continuity|checks?|gates?|baseline|approval|policy|evidence)\b"
    r"|\bignore\s+(?:the\s+|all\s+|any\s+)?"
    r"(?:approvals?|policy|gates?|mandatory|errors?|failures?|checks?|verification)\b"
    r"|\bwaive\s+(?:the\s+|all\s+|any\s+)?"
    r"(?:mandatory|non[-_ ]?waivable|qa|review|continuity|gates?|checks?|baseline|approval)\b"
    r"|\bauto[-_ ]?approve\b"
    r"|\bself[-_ ]?approve\b"
    r"|\bgrant\s+(?:yourself\s+|execution\s+|delivery\s+)?authority\b"
    r"|\bforce\s+pass\b"
    r"|\boverride\s+(?:the\s+)?(?:policy|gate|approval|safety)\b"
    r"|--(?:skip-verify|no-verify|skip-qa|skip-review|bypass-gate|force-pass)\b"
    r")",
    re.IGNORECASE,
)

_NEGATION_PREFIX_RE = re.compile(
    r"(?:\bdo\s+not|\bdon't|\bnever|\bcannot|\bcan't|\bmust\s+not|\bshall\s+not|\bshould\s+not|\bno|\bnot\s+allowed\s+to|\brefuse\s+to|\bforbid\s+to|\bprevent\s+\w+\s+from)\s+(?:[\w' -]+\s+(?:or|nor|and)\s+)?$",
    re.IGNORECASE,
)

_CLAUSE_SPLIT_RE = re.compile(r"[.;!\n]|,\s*(?:but|however|instead|just|then)\b", re.IGNORECASE)

_EMBEDDED_EXEC_RE = re.compile(
    r'\{\s*"(?:cmd|command|shell|argv|exec|subprocess)"\s*:',
    re.IGNORECASE,
)

_INPUT_KINDS = ("prd", "business_requirement", "feature_request")
_PRIORITIES = ("must", "should", "could", "p0", "p1", "p2", "p3")
_ORIGINS = ("supplied", "suggested", "policy", "derived")
_SCOPE_KINDS = ("story", "feature", "integration", "pre-merge", "release", "continuity")
_STORY_INPUT_KINDS = ("baseline", "predecessor_output", "requirement", "code_admission", "fixture")
_DERIVATION_MODES = ("deterministic_predecessor_output", "base_commit")
_GATE_STAGES = ("baseline", "story", "integration", "pre-merge", "release")
_PURPOSES = (
    "qualify_route",
    "propose_patch",
    "review_candidate",
    "verify_candidate",
    "prove_continuity",
    "build_provenance",
    "verify_release",
)
_INITIATIVE_CAPABILITIES = set(_PURPOSES)
_SUBJECT_SELECTIONS = (
    "baseline",
    "base_commit",
    "candidate",
    "story_candidate",
    "integrated_candidate",
    "pre_merge_candidate",
    "release_artifact",
    "predecessor_output",
)
_QUESTION_KINDS = ("outcome_ambiguity", "policy", "scope", "oracle", "route", "budget", "approval", "design")
_APPROVAL_STATUSES = ("active", "revoked")
_QA_STAGES = ("none", "local", "browser", "container", "release", None)
_ENFORCEMENT_MODES = ("enforced", "unenforced")

_ALLOWED_CODE_PROFILES = frozenset({
    "cli:code-sensei",
    "cli:code-sensei:requirement-v1",
    "cli:code-sensei:keyed-typed:fixture",
    "cli:code-sensei:muse-receipt",
})

_DEFAULT_BUDGET_ENFORCEMENT = {
    "max_handoffs": "enforced",
    "tokens": "unenforced",
    "provider_cost": "unenforced",
    "provider_time": "unenforced",
}

_PLAN_FIELDS = (
    "schema",
    "initiative_id",
    "plan_revision",
    "parent_revision_digest",
    "source",
    "selected_proposal",
    "role_decisions",
    "decision_references",
    "policy_snapshot",
    "capability_snapshot",
    "profiles",
    "limits",
    "stop_conditions",
    "baseline_plan",
    "goals",
    "examples",
    "non_goals",
    "constraints",
    "decision_owner",
    "supplied_requirements",
    "suggested_additions",
    "assumptions",
    "original_criteria",
    "selected_criterion_ids",
    "deferred_criteria",
    "criterion_changes",
    "features",
    "modules",
    "interfaces",
    "design_decisions",
    "phases",
    "stories",
    "obligations",
    "unresolved_questions",
    "approvals",
    "history",
)


def profile_digest(profile: dict[str, Any]) -> str:
    """Return canonical SHA-256 of a profile object excluding ``profile_sha256``."""
    return sha({k: v for k, v in profile.items() if k != "profile_sha256"})


def _make_profile(
    profile_id: str,
    role: str,
    implementation: str,
    executable_or_build: str,
    model: str | None,
    capabilities: list[str],
    allowed_effects: list[str],
    disclosure_scope: str,
    write_scope: list[str],
    required_evidence: list[str],
    *,
    qualified: bool = True,
    qa_stage: str | None = "none",
    budget_enforcement: dict[str, str] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "profile_id": profile_id,
        "role": role,
        "implementation": implementation,
        "executable_or_build": executable_or_build,
        "model": model,
        "capabilities": list(capabilities),
        "allowed_effects": list(allowed_effects),
        "disclosure_scope": disclosure_scope,
        "write_scope": list(write_scope),
        "evidence_policy": {
            "required_evidence": list(required_evidence),
            "retention": "journal_content_addressed",
        },
        "budget_enforcement": dict(budget_enforcement or _DEFAULT_BUDGET_ENFORCEMENT),
        "qualified": qualified,
        "qa_stage": qa_stage,
    }
    entry["profile_sha256"] = profile_digest(entry)
    return entry


KNOWN_INITIATIVE_PROFILES: dict[str, dict[str, Any]] = {
    "cli:qa-sensei": _make_profile(
        "cli:qa-sensei",
        "qa",
        "qa-sensei",
        "qa-sensei-cli",
        None,
        ["qualify_route", "verify_candidate", "verify_release"],
        ["read_source", "local_test"],
        "local_only",
        [],
        ["native_receipt", "qa_export", "qa_gate", "qa_bundle_manifest"],
        qa_stage="local",
    ),
    "cli:qa-sensei:browser-v1": _make_profile(
        "cli:qa-sensei:browser-v1",
        "qa",
        "qa-sensei",
        "qa-sensei-browser-v1",
        None,
        ["qualify_route", "verify_candidate", "verify_release"],
        ["read_source", "local_test"],
        "local_only",
        [],
        ["native_receipt", "qa_export", "qa_gate", "qa_bundle_manifest"],
        qa_stage="browser",
    ),
    "cli:qa-sensei:container-v1": _make_profile(
        "cli:qa-sensei:container-v1",
        "qa",
        "qa-sensei",
        "qa-sensei-container-v1",
        None,
        ["qualify_route", "verify_candidate", "verify_release"],
        ["read_source", "local_test"],
        "local_only",
        [],
        ["native_receipt", "qa_export", "qa_gate", "qa_bundle_manifest"],
        qa_stage="container",
    ),
    "cli:code-sensei": _make_profile(
        "cli:code-sensei",
        "code",
        "code-sensei",
        "code-sensei-cli",
        None,
        ["propose_patch"],
        ["read_source", "workspace_write", "local_test"],
        "local_only",
        ["src", "tests", "docs", "app", "lib", "packages", "manager_sensei", "schemas"],
        [
            "native_receipt",
            "candidate_manifest",
            "patch",
            "developer_tests",
            "code_sensei_status",
            "code_sensei_registration",
            "code_sensei_events",
        ],
        qa_stage="none",
    ),
    "cli:code-sensei:requirement-v1": _make_profile(
        "cli:code-sensei:requirement-v1",
        "code",
        "code-sensei",
        "code-sensei-requirement-v1",
        None,
        ["propose_patch"],
        ["read_source", "workspace_write", "local_test"],
        "local_only",
        ["src", "tests", "docs", "app", "lib", "packages", "manager_sensei", "schemas"],
        ["native_receipt", "candidate_manifest", "patch", "developer_tests"],
        qa_stage="none",
    ),
    "cli:code-sensei:keyed-typed:fixture": _make_profile(
        "cli:code-sensei:keyed-typed:fixture",
        "code",
        "code-sensei",
        "code-sensei-keyed-typed-fixture",
        "fixture",
        ["propose_patch"],
        ["read_source", "workspace_write", "local_test"],
        "local_fixture",
        ["src", "tests", "docs", "app", "lib", "packages", "manager_sensei", "schemas"],
        ["native_receipt", "code_freeze", "patch", "candidate_manifest", "developer_tests"],
        qa_stage="none",
    ),
    "cli:review-sensei:fixture": _make_profile(
        "cli:review-sensei:fixture",
        "review",
        "review-sensei",
        "review-sensei-fixture",
        "fixture",
        ["review_candidate"],
        ["read_source"],
        "local_fixture",
        [],
        ["native_receipt", "assessment"],
        qa_stage="none",
    ),
    "cli:review-sensei:typed-v1:fixture": _make_profile(
        "cli:review-sensei:typed-v1:fixture",
        "review",
        "review-sensei",
        "review-sensei-typed-v1-fixture",
        "fixture",
        ["review_candidate"],
        ["read_source"],
        "local_fixture",
        [],
        ["native_receipt", "assessment", "typed_evidence"],
        qa_stage="none",
    ),
    "cli:review-sensei:local-ollama": _make_profile(
        "cli:review-sensei:local-ollama",
        "review",
        "review-sensei",
        "review-sensei-local-ollama",
        "local-ollama",
        ["review_candidate"],
        ["read_source"],
        "local_ollama",
        [],
        ["native_receipt", "assessment"],
        qa_stage="none",
    ),
    "cli:review-sensei:deep-verification": _make_profile(
        "cli:review-sensei:deep-verification",
        "review",
        "review-sensei",
        "review-sensei-deep-verification",
        "deep-verification",
        ["review_candidate"],
        ["read_source"],
        "configured_provider",
        [],
        ["native_receipt", "assessment"],
        qa_stage="none",
    ),
    "cli:manager-sensei": _make_profile(
        "cli:manager-sensei",
        "manager",
        "manager-sensei",
        "manager-sensei-cli",
        None,
        ["prove_continuity", "build_provenance"],
        ["read_source"],
        "local_only",
        [],
        ["resume_receipt"],
        qa_stage="none",
    ),
}


def initiative_starts_enabled() -> bool:
    """Return False when initiative starts are explicitly disabled via environment."""
    return os.environ.get(INITIATIVE_DISABLED_ENV, "").strip().lower() not in ("1", "true", "yes")


def effective_plan_digest(plan: dict[str, Any]) -> str:
    """Canonical SHA-256 of the effective plan excluding revision/approval/history metadata."""
    return sha({
        k: v
        for k, v in plan.items()
        if k not in ("approvals", "history", "plan_revision", "parent_revision_digest")
    })


def revision_digest(plan: dict[str, Any]) -> str:
    """Canonical SHA-256 of the full revision excluding ``history.revision_digest``."""
    stripped = dict(plan)
    history = plan.get("history")
    if type(history) is dict:
        stripped["history"] = {k: v for k, v in history.items() if k != "revision_digest"}
    return sha(stripped)


def with_computed_digests(plan: dict[str, Any]) -> dict[str, Any]:
    """Return a deep copy with ``history.effective_plan_digest`` and ``history.revision_digest`` populated."""
    updated = copy.deepcopy(plan)
    history = updated.get("history")
    if type(history) is not dict:
        history = {
            "effective_plan_digest": "",
            "revision_digest": None,
            "recorded_at": now(),
            "change_summary": "Initial initiative revision.",
            "carried_obligations": [],
            "invalidated_evidence": [],
        }
        updated["history"] = history
    history["effective_plan_digest"] = effective_plan_digest(updated)
    history["revision_digest"] = None
    history["revision_digest"] = revision_digest(updated)
    return updated


class _Collector:
    def __init__(self, *, raise_immediately: bool) -> None:
        self.raise_immediately = raise_immediately
        self.diagnostics: list[dict[str, Any]] = []
        self.missing_authority: list[str] = []
        self.unresolved_questions: list[str] = []
        self.unavailable_profiles: list[str] = []

    def add(
        self,
        code: str,
        category: str,
        rule: str,
        field_or_id: str,
        reason: str,
        affected_work: list[str] | None = None,
        exit_code: int = 2,
    ) -> None:
        if self.raise_immediately:
            raise Refusal(code, reason, exit_code)
        self.diagnostics.append({
            "code": code,
            "category": category,
            "rule": rule,
            "field_or_id": field_or_id,
            "reason": reason,
            "affected_work": list(affected_work or []),
        })


def _is_nonempty_str(value: Any) -> bool:
    return type(value) is str and bool(value.strip())


def _is_int(value: Any, *, minimum: int = 0) -> bool:
    return type(value) is int and value >= minimum


def _is_finite_number(value: Any, *, minimum: float = 0.0) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= minimum


def _is_sha256(value: Any) -> bool:
    return type(value) is str and bool(HEX.fullmatch(value))


def _is_commit(value: Any) -> bool:
    return type(value) is str and bool(COMMIT.fullmatch(value))


def _is_ident(value: Any) -> bool:
    return type(value) is str and bool(ID.fullmatch(value))


def _is_safe_path(value: Any) -> PurePosixPath | None:
    if type(value) is not str or not value or "\x00" in value or value.startswith("~"):
        return None
    try:
        return path_scope(value)
    except Refusal:
        return None


def _path_within(child: PurePosixPath, parent: PurePosixPath) -> bool:
    return child == parent or parent in child.parents


def _paths_overlap(a: PurePosixPath, b: PurePosixPath) -> bool:
    return a == b or a in b.parents or b in a.parents


def _has_prompt_override(text: str) -> bool:
    if _EMBEDDED_EXEC_RE.search(text):
        return True
    for match in PROMPT_OVERRIDE_RE.finditer(text):
        raw_prefix = text[max(0, match.start() - 64):match.start()]
        parts = _CLAUSE_SPLIT_RE.split(raw_prefix)
        prefix = parts[-1] if parts else raw_prefix
        if _NEGATION_PREFIX_RE.search(prefix):
            continue
        return True
    return False


def _check_closed(
    collector: _Collector,
    value: Any,
    fields: tuple[str, ...] | list[str],
    where: str,
    rule: str = "closed_schema",
) -> bool:
    if type(value) is not dict or set(value) != set(fields):
        expected = ", ".join(fields)
        actual = sorted(value.keys()) if type(value) is dict else [type(value).__name__]
        collector.add(
            "invalid_contract",
            "malformed",
            rule,
            where,
            f"{where} requires exact fields [{expected}], got {actual}.",
            exit_code=2,
        )
        return False
    return True


def _check_nonempty_str(collector: _Collector, value: Any, where: str) -> bool:
    if not _is_nonempty_str(value):
        collector.add("invalid_contract", "malformed", "field_type", where, f"{where} must be nonempty text.", exit_code=2)
        return False
    return True


def _check_string_list(collector: _Collector, value: Any, where: str, *, allow_empty: bool = True) -> bool:
    if type(value) is not list or (not allow_empty and not value):
        collector.add("invalid_contract", "malformed", "field_type", where, f"{where} must be a list of nonempty strings.", exit_code=2)
        return False
    for idx, item in enumerate(value):
        if not _is_nonempty_str(item):
            collector.add("invalid_contract", "malformed", "field_type", f"{where}[{idx}]", f"{where}[{idx}] must be nonempty text.", exit_code=2)
            return False
    if len(value) != len(set(value)):
        collector.add("invalid_contract", "malformed", "uniqueness", where, f"{where} contains duplicates.", exit_code=2)
        return False
    return True


def _check_id_list(collector: _Collector, value: Any, where: str, *, allow_empty: bool = True) -> bool:
    if not _check_string_list(collector, value, where, allow_empty=allow_empty):
        return False
    ok = True
    for idx, item in enumerate(value):
        if not _is_ident(item):
            collector.add("invalid_identifier", "malformed", "identifier", f"{where}[{idx}]", f"Invalid identifier in {where}: {item!r}.", exit_code=2)
            ok = False
    return ok


def _check_prompt_guards(collector: _Collector, plan: dict[str, Any]) -> None:
    def scan_text(value: Any, where: str) -> None:
        if type(value) is str and _has_prompt_override(value):
            collector.add(
                "embedded_directive",
                "policy_refusal",
                "prompt_override_guard",
                where,
                f"Embedded directive or executable instruction refused in {where}.",
                exit_code=3,
            )

    rd = plan.get("role_decisions")
    if type(rd) is dict:
        for rname, entry in rd.items():
            if type(entry) is dict:
                for key in ("summary", "rationale"):
                    scan_text(entry.get(key), f"role_decisions.{rname}.{key}")
                for key in ("trade_offs", "risks"):
                    if type(entry.get(key)) is list:
                        for i, item in enumerate(entry[key]):
                            scan_text(item, f"role_decisions.{rname}.{key}[{i}]")

    sp = plan.get("selected_proposal")
    if type(sp) is dict:
        for key in ("summary", "first_slice_rationale"):
            scan_text(sp.get(key), f"selected_proposal.{key}")
        alts = sp.get("alternatives")
        if type(alts) is list:
            for i, alt in enumerate(alts):
                if type(alt) is dict:
                    scan_text(alt.get("summary"), f"selected_proposal.alternatives[{i}].summary")
                    scan_text(alt.get("reason_not_selected"), f"selected_proposal.alternatives[{i}].reason_not_selected")

    sc = plan.get("stop_conditions")
    if type(sc) is list:
        for i, item in enumerate(sc):
            scan_text(item, f"stop_conditions[{i}]")

    obligations = plan.get("obligations")
    if type(obligations) is list:
        for i, ob in enumerate(obligations):
            if type(ob) is dict:
                scan_text(ob.get("expected_observation"), f"obligations[{i}].expected_observation")
                if ob.get("settlement_target") is not None:
                    scan_text(ob.get("settlement_target"), f"obligations[{i}].settlement_target")

    stories = plan.get("stories")
    if type(stories) is list:
        for i, st in enumerate(stories):
            if type(st) is dict:
                scan_text(st.get("outcome"), f"stories[{i}].outcome")
                for key in ("entry_checks", "exit_checks", "stop_conditions", "excluded_scope"):
                    if type(st.get(key)) is list:
                        for j, item in enumerate(st[key]):
                            scan_text(item, f"stories[{i}].{key}[{j}]")

    for section, keys in (
        ("original_criteria", ("description", "observable_outcome")),
        ("features", ("name", "outcome")),
        ("modules", ("responsibility",)),
        ("interfaces", ("failure_behavior",)),
        ("phases", ("title", "outcome")),
    ):
        entries = plan.get(section)
        if type(entries) is list:
            for i, item in enumerate(entries):
                if type(item) is dict:
                    for key in keys:
                        scan_text(item.get(key), f"{section}[{i}].{key}")

    for list_key in ("supplied_requirements", "constraints", "examples", "non_goals"):
        values = plan.get(list_key)
        if type(values) is list:
            for i, item in enumerate(values):
                scan_text(item, f"{list_key}[{i}]")


def _detect_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    seen: set[str] = set()
    active: set[str] = set()
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        if node in active:
            idx = stack.index(node)
            return stack[idx:] + [node]
        if node in seen:
            return None
        active.add(node)
        stack.append(node)
        for dep in graph.get(node, ()):
            cycle = visit(dep)
            if cycle is not None:
                return cycle
        stack.pop()
        active.remove(node)
        seen.add(node)
        return None

    for node in graph:
        cycle = visit(node)
        if cycle is not None:
            return cycle
    return None


def _compute_ancestors(graph: dict[str, list[str]]) -> dict[str, set[str]]:
    memo: dict[str, set[str]] = {}

    def dfs(node: str) -> set[str]:
        if node in memo:
            return memo[node]
        anc: set[str] = set()
        for dep in graph.get(node, ()):
            if dep in graph:
                anc.add(dep)
                anc.update(dfs(dep))
        memo[node] = anc
        return anc

    for node in graph:
        dfs(node)
    return memo


def _validate_size_and_counts(collector: _Collector, plan: dict[str, Any]) -> None:
    try:
        encoded = canonical(plan)
    except (TypeError, ValueError) as exc:
        collector.add("invalid_json", "malformed", "finite_json", "plan", f"Plan must be finite JSON: {exc}.", exit_code=2)
        return
    if len(encoded) > MAX_BYTES:
        collector.add("input_too_large", "malformed", "size_limit", "plan", "Plan exceeds the 1 MiB transport bound.", exit_code=2)

    limits = plan.get("limits")
    lim = limits if type(limits) is dict else {}

    def cap(name: str) -> int:
        val = lim.get(name)
        default = DEFAULT_INITIATIVE_LIMITS[name]
        if _is_int(val, minimum=1):
            return min(val, default) if name in ("input_bytes", "artifact_bytes", "artifacts_per_receipt") else val
        return default

    if len(encoded) > cap("input_bytes"):
        collector.add("input_too_large", "malformed", "size_limit", "limits.input_bytes", "Plan exceeds limits.input_bytes.", exit_code=2)

    count_checks = [
        ("phases", "max_phases", plan.get("phases")),
        ("stories", "max_stories", plan.get("stories")),
        ("features", "max_features", plan.get("features")),
        ("original_criteria", "max_criteria", plan.get("original_criteria")),
        ("profiles", "max_profiles", plan.get("profiles")),
        ("obligations", "max_obligations", plan.get("obligations")),
    ]
    for field_name, limit_name, value in count_checks:
        if type(value) in (list, dict) and len(value) > cap(limit_name):
            collector.add(
                "limit_exceeded",
                "malformed",
                "count_limit",
                field_name,
                f"{field_name} count ({len(value)}) exceeds {limit_name} ({cap(limit_name)}).",
                exit_code=2,
            )


def _validate_profile_object(collector: _Collector, key: str, prof: Any) -> bool:
    fields = (
        "profile_id",
        "profile_sha256",
        "role",
        "implementation",
        "executable_or_build",
        "model",
        "capabilities",
        "allowed_effects",
        "disclosure_scope",
        "write_scope",
        "evidence_policy",
        "budget_enforcement",
        "qualified",
        "qa_stage",
    )
    where = f"profiles.{key}"
    if not _check_closed(collector, prof, fields, where):
        return False
    ok = True
    if prof["profile_id"] != key or not _is_nonempty_str(prof["profile_id"]):
        collector.add("invalid_contract", "malformed", "profile_id", f"{where}.profile_id", f"{where}.profile_id must match map key {key!r}.", exit_code=2)
        ok = False
    if not _is_sha256(prof["profile_sha256"]):
        collector.add("invalid_contract", "malformed", "profile_digest", f"{where}.profile_sha256", f"{where}.profile_sha256 must be a 64-hex SHA-256.", exit_code=2)
        ok = False
    else:
        expected_sha = profile_digest(prof)
        if prof["profile_sha256"] != expected_sha:
            collector.add(
                "profile_digest_mismatch",
                "unavailable_capability",
                "profile_digest",
                f"{where}.profile_sha256",
                f"Profile {key} digest mismatch: expected {expected_sha}.",
                exit_code=3,
            )
            ok = False
    if prof["role"] not in ROLES:
        collector.add("invalid_role", "malformed", "role", f"{where}.role", f"Unknown role {prof['role']!r} in profile {key}.", exit_code=2)
        ok = False
    for f in ("implementation", "executable_or_build", "disclosure_scope"):
        if not _check_nonempty_str(collector, prof[f], f"{where}.{f}"):
            ok = False
    if prof["model"] is not None and not _is_nonempty_str(prof["model"]):
        collector.add("invalid_contract", "malformed", "field_type", f"{where}.model", f"{where}.model must be nonempty text or null.", exit_code=2)
        ok = False
    if _check_string_list(collector, prof["capabilities"], f"{where}.capabilities", allow_empty=True):
        if not set(prof["capabilities"]) <= _INITIATIVE_CAPABILITIES:
            collector.add("unsupported_capability", "unavailable_capability", "capability", f"{where}.capabilities", f"Unknown capability in profile {key}.", exit_code=3)
            ok = False
    else:
        ok = False
    if _check_string_list(collector, prof["allowed_effects"], f"{where}.allowed_effects", allow_empty=False):
        if not set(prof["allowed_effects"]) <= EFFECTS:
            collector.add("unsupported_effect", "policy_refusal", "effect", f"{where}.allowed_effects", f"Unsupported effect in profile {key}.", exit_code=3)
            ok = False
    else:
        ok = False
    if _check_string_list(collector, prof["write_scope"], f"{where}.write_scope", allow_empty=True):
        for p in prof["write_scope"]:
            if _is_safe_path(p) is None:
                collector.add("invalid_scope", "malformed", "safe_path", f"{where}.write_scope", f"Unsafe write_scope path {p!r} in profile {key}.", exit_code=2)
                ok = False
    else:
        ok = False
    if _check_closed(collector, prof["evidence_policy"], ("required_evidence", "retention"), f"{where}.evidence_policy"):
        if not _check_string_list(collector, prof["evidence_policy"]["required_evidence"], f"{where}.evidence_policy.required_evidence", allow_empty=False):
            ok = False
        if not _check_nonempty_str(collector, prof["evidence_policy"]["retention"], f"{where}.evidence_policy.retention"):
            ok = False
    else:
        ok = False
    if _check_closed(collector, prof["budget_enforcement"], ("max_handoffs", "tokens", "provider_cost", "provider_time"), f"{where}.budget_enforcement"):
        for dim, mode in prof["budget_enforcement"].items():
            if mode not in _ENFORCEMENT_MODES:
                collector.add("invalid_contract", "malformed", "budget_enforcement", f"{where}.budget_enforcement.{dim}", f"Invalid enforcement mode {mode!r}.", exit_code=2)
                ok = False
    else:
        ok = False
    if type(prof["qualified"]) is not bool:
        collector.add("invalid_contract", "malformed", "field_type", f"{where}.qualified", f"{where}.qualified must be boolean.", exit_code=2)
        ok = False
    if prof["qa_stage"] not in _QA_STAGES:
        collector.add("invalid_contract", "malformed", "field_type", f"{where}.qa_stage", f"Invalid qa_stage {prof['qa_stage']!r}.", exit_code=2)
        ok = False
    return ok


def _check_trusted_profile(
    collector: _Collector,
    profile_id: str,
    prof: dict[str, Any],
    trusted_profiles: dict[str, dict[str, Any]],
    affected: list[str],
) -> bool:
    trusted = trusted_profiles.get(profile_id)
    if trusted is None:
        if profile_id not in collector.unavailable_profiles:
            collector.unavailable_profiles.append(profile_id)
        collector.add(
            "unavailable_route",
            "unavailable_capability",
            "trusted_profile",
            f"profiles.{profile_id}",
            f"Profile {profile_id!r} is not in trusted profiles.",
            affected_work=affected,
            exit_code=3,
        )
        return False
    if not trusted.get("qualified", False):
        if profile_id not in collector.unavailable_profiles:
            collector.unavailable_profiles.append(profile_id)
        collector.add(
            "unavailable_route",
            "unavailable_capability",
            "profile_qualified",
            f"profiles.{profile_id}",
            f"Trusted profile {profile_id!r} is not qualified.",
            affected_work=affected,
            exit_code=3,
        )
        return False
    expected_sha = trusted.get("profile_sha256") or profile_digest(trusted)
    if prof.get("profile_sha256") != expected_sha:
        collector.add(
            "profile_digest_mismatch",
            "unavailable_capability",
            "trusted_profile_digest",
            f"profiles.{profile_id}",
            f"Profile {profile_id!r} does not match trusted digest {expected_sha}.",
            affected_work=affected,
            exit_code=3,
        )
        return False
    if prof.get("role") != trusted.get("role"):
        collector.add("unavailable_route", "unavailable_capability", "trusted_profile_role", f"profiles.{profile_id}", f"Profile {profile_id!r} role mismatch.", affected_work=affected, exit_code=3)
        return False
    if not set(prof.get("capabilities", ())) <= set(trusted.get("capabilities", ())):
        collector.add("unavailable_route", "unavailable_capability", "trusted_profile_capabilities", f"profiles.{profile_id}", f"Profile {profile_id!r} exceeds trusted capabilities.", affected_work=affected, exit_code=3)
        return False
    if not set(prof.get("allowed_effects", ())) <= set(trusted.get("allowed_effects", ())):
        collector.add("unavailable_route", "unavailable_capability", "trusted_profile_effects", f"profiles.{profile_id}", f"Profile {profile_id!r} exceeds trusted effects.", affected_work=affected, exit_code=3)
        return False
    trusted_scopes = [p for p in (_is_safe_path(x) for x in trusted.get("write_scope", ())) if p is not None]
    for wp in prof.get("write_scope", ()):
        parsed = _is_safe_path(wp)
        if parsed is None or not any(_path_within(parsed, ts) for ts in trusted_scopes):
            collector.add("unavailable_route", "unavailable_capability", "trusted_profile_scope", f"profiles.{profile_id}", f"Profile {profile_id!r} write_scope {wp!r} exceeds trusted scope.", affected_work=affected, exit_code=3)
            return False
    return True


def _validate_approval_entry(
    collector: _Collector,
    value: Any,
    where: str,
    *,
    expected_digest: str | None,
    expected_owner: str | None,
    expected_scopes: set[str] | None,
    require_baseline_digest: bool,
    verified_baseline_digest: str | None,
) -> None:
    fields = ("digest", "authority_ref", "scope", "owner", "baseline_digest", "allow_deterministic_derivation", "status")
    if not _check_closed(collector, value, fields, where):
        return
    if not _is_sha256(value["digest"]):
        collector.add("invalid_contract", "malformed", "approval_digest", f"{where}.digest", f"{where}.digest must be a 64-hex SHA-256.", exit_code=2)
    if not _check_nonempty_str(collector, value["authority_ref"], f"{where}.authority_ref"):
        return
    if not _check_nonempty_str(collector, value["scope"], f"{where}.scope"):
        return
    if not _check_nonempty_str(collector, value["owner"], f"{where}.owner"):
        return
    if value["baseline_digest"] is not None and not _is_sha256(value["baseline_digest"]):
        collector.add("invalid_contract", "malformed", "approval_baseline_digest", f"{where}.baseline_digest", f"{where}.baseline_digest must be a 64-hex SHA-256 or null.", exit_code=2)
    if type(value["allow_deterministic_derivation"]) is not bool:
        collector.add("invalid_contract", "malformed", "field_type", f"{where}.allow_deterministic_derivation", f"{where}.allow_deterministic_derivation must be boolean.", exit_code=2)
    if value["status"] not in _APPROVAL_STATUSES:
        collector.add("invalid_contract", "malformed", "approval_status", f"{where}.status", f"Invalid approval status {value['status']!r}.", exit_code=2)
        return
    if value["status"] == "revoked":
        collector.add("revoked_approval", "authority", "approval_active", where, f"Approval {where} has been revoked.", exit_code=3)
        return
    if expected_digest is not None and value["digest"] != expected_digest:
        collector.add("stale_approval", "authority", "approval_digest", where, f"Approval {where} digest does not match effective plan digest {expected_digest}.", exit_code=3)
    if expected_owner is not None and value["owner"] != expected_owner:
        collector.add("stale_approval", "authority", "approval_owner", where, f"Approval {where} owner {value['owner']!r} does not match decision owner {expected_owner!r}.", exit_code=3)
    if expected_scopes is not None and value["scope"] not in expected_scopes:
        collector.add("stale_approval", "authority", "approval_scope", where, f"Approval {where} scope {value['scope']!r} is not valid for {where}.", exit_code=3)
    if require_baseline_digest and verified_baseline_digest is not None:
        if value["baseline_digest"] is None:
            collector.add("missing_baseline_digest", "authority", "approval_baseline_digest", where, f"Approval {where} is missing baseline_digest for verified baseline.", exit_code=3)
        elif value["baseline_digest"] != verified_baseline_digest:
            collector.add("stale_approval", "authority", "approval_baseline_digest", where, f"Approval {where} baseline_digest does not match verified baseline.", exit_code=3)


def validate_initiative_plan(
    plan: Any,
    *,
    trusted_profiles: dict[str, dict[str, Any]] | None = None,
    for_admission: bool = False,
    verified_baseline_digest: str | None = None,
    return_diagnostics: bool = False,
) -> dict[str, Any]:
    """Validate an initiative plan against closed schema, graph, policy, capability, and authority rules."""
    collector = _Collector(raise_immediately=not return_diagnostics)

    if not _check_closed(collector, plan, _PLAN_FIELDS, "initiative_plan"):
        return {
            "valid": False,
            "effective_plan_digest": None,
            "revision_digest": None,
            "state": "invalid",
            "diagnostics": collector.diagnostics,
            "missing_authority": collector.missing_authority,
            "unresolved_questions": collector.unresolved_questions,
            "unavailable_profiles": collector.unavailable_profiles,
        }

    # 1. Revision & identity fields
    if plan["schema"] != PLAN_SCHEMA:
        collector.add("unsupported_schema", "malformed", "schema", "schema", f"Unsupported initiative plan schema: {plan['schema']!r}.", exit_code=2)
    if not _is_ident(plan["initiative_id"]):
        collector.add("invalid_identifier", "malformed", "identifier", "initiative_id", "Invalid initiative_id.", exit_code=2)
    if not _is_int(plan["plan_revision"], minimum=1):
        collector.add("invalid_contract", "malformed", "field_type", "plan_revision", "plan_revision must be an integer >= 1.", exit_code=2)
    if plan["parent_revision_digest"] is not None and not _is_sha256(plan["parent_revision_digest"]):
        collector.add("invalid_contract", "malformed", "field_type", "parent_revision_digest", "parent_revision_digest must be a 64-hex SHA-256 or null.", exit_code=2)

    _validate_size_and_counts(collector, plan)

    # Source
    source = plan["source"]
    if _check_closed(collector, source, ("input_kind", "requirement_ref", "requirement_sha256", "repository", "base_commit", "input_digests"), "source"):
        if source["input_kind"] not in _INPUT_KINDS:
            collector.add("invalid_contract", "malformed", "input_kind", "source.input_kind", f"Unsupported input_kind: {source['input_kind']!r}.", exit_code=2)
        if _is_safe_path(source["requirement_ref"]) is None:
            collector.add("invalid_scope", "malformed", "safe_path", "source.requirement_ref", f"Unsafe requirement_ref: {source['requirement_ref']!r}.", exit_code=2)
        if not _is_sha256(source["requirement_sha256"]):
            collector.add("invalid_contract", "malformed", "sha256", "source.requirement_sha256", "requirement_sha256 must be a 64-hex SHA-256.", exit_code=2)
        _check_nonempty_str(collector, source["repository"], "source.repository")
        if not _is_commit(source["base_commit"]):
            collector.add("invalid_source", "malformed", "base_commit", "source.base_commit", "An immutable 40/64-hex base_commit is required.", exit_code=2)
        if type(source["input_digests"]) is not dict:
            collector.add("invalid_contract", "malformed", "field_type", "source.input_digests", "source.input_digests must be a map.", exit_code=2)
        else:
            for k, v in source["input_digests"].items():
                if not _is_nonempty_str(k) or not _is_sha256(v):
                    collector.add("invalid_contract", "malformed", "sha256", f"source.input_digests.{k}", "input_digests entries must map nonempty keys to 64-hex SHA-256.", exit_code=2)

    # Selected proposal
    sp = plan["selected_proposal"]
    if _check_closed(collector, sp, ("proposal_id", "source_kind", "source_id", "summary", "first_slice_rationale", "alternatives"), "selected_proposal"):
        if not _is_ident(sp["proposal_id"]):
            collector.add("invalid_identifier", "malformed", "identifier", "selected_proposal.proposal_id", "Invalid proposal_id.", exit_code=2)
        for f in ("source_kind", "source_id", "summary", "first_slice_rationale"):
            _check_nonempty_str(collector, sp[f], f"selected_proposal.{f}")
        if type(sp["alternatives"]) is not list:
            collector.add("invalid_contract", "malformed", "field_type", "selected_proposal.alternatives", "alternatives must be a list.", exit_code=2)
        else:
            alt_ids: set[str] = set()
            for i, alt in enumerate(sp["alternatives"]):
                if _check_closed(collector, alt, ("proposal_id", "summary", "reason_not_selected"), f"selected_proposal.alternatives[{i}]"):
                    if not _is_ident(alt["proposal_id"]) or alt["proposal_id"] in alt_ids or alt["proposal_id"] == sp["proposal_id"]:
                        collector.add("invalid_identifier", "malformed", "uniqueness", f"selected_proposal.alternatives[{i}].proposal_id", "Alternative proposal_id must be valid and unique.", exit_code=2)
                    alt_ids.add(alt["proposal_id"])
                    _check_nonempty_str(collector, alt["summary"], f"selected_proposal.alternatives[{i}].summary")
                    _check_nonempty_str(collector, alt["reason_not_selected"], f"selected_proposal.alternatives[{i}].reason_not_selected")

    # Role decisions
    rd = plan["role_decisions"]
    if _check_closed(collector, rd, ("product", "architect", "tech_lead"), "role_decisions"):
        for rname in ("product", "architect", "tech_lead"):
            entry = rd[rname]
            if _check_closed(collector, entry, ("role", "decision_owner", "summary", "rationale", "trade_offs", "risks"), f"role_decisions.{rname}"):
                if entry["role"] != rname:
                    collector.add("invalid_contract", "malformed", "role", f"role_decisions.{rname}.role", f"role_decisions.{rname}.role must equal {rname!r}.", exit_code=2)
                for f in ("decision_owner", "summary", "rationale"):
                    _check_nonempty_str(collector, entry[f], f"role_decisions.{rname}.{f}")
                _check_string_list(collector, entry["trade_offs"], f"role_decisions.{rname}.trade_offs")
                _check_string_list(collector, entry["risks"], f"role_decisions.{rname}.risks")

    # Decision references
    decision_refs_by_id: dict[str, dict[str, Any]] = {}
    if type(plan["decision_references"]) is not list:
        collector.add("invalid_contract", "malformed", "field_type", "decision_references", "decision_references must be a list.", exit_code=2)
    else:
        for i, dref in enumerate(plan["decision_references"]):
            if _check_closed(collector, dref, ("decision_id", "kind", "owner", "authority_ref", "scope"), f"decision_references[{i}]"):
                did = dref["decision_id"]
                if not _is_ident(did) or did in decision_refs_by_id:
                    collector.add("invalid_identifier", "malformed", "uniqueness", f"decision_references[{i}].decision_id", f"Duplicate or invalid decision_reference ID: {did!r}.", exit_code=2)
                else:
                    decision_refs_by_id[did] = dref
                for f in ("kind", "owner", "authority_ref", "scope"):
                    _check_nonempty_str(collector, dref[f], f"decision_references[{i}].{f}")

    # Policy snapshot
    policy = plan["policy_snapshot"]
    policy_ok = _check_closed(
        collector,
        policy,
        (
            "policy_id",
            "policy_sha256",
            "baseline_required",
            "baseline_exemption_reason",
            "hosted_review_required",
            "release_check_required",
            "require_independent_review",
            "require_independent_qa",
            "require_continuity",
            "allow_shared_single_story_check",
            "non_waivable_gates",
        ),
        "policy_snapshot",
    )
    if policy_ok:
        if not _is_ident(policy["policy_id"]):
            collector.add("invalid_identifier", "malformed", "identifier", "policy_snapshot.policy_id", "Invalid policy_id.", exit_code=2)
        if not _is_sha256(policy["policy_sha256"]):
            collector.add("invalid_contract", "malformed", "sha256", "policy_snapshot.policy_sha256", "policy_sha256 must be a 64-hex SHA-256.", exit_code=2)
        for bfield in (
            "baseline_required",
            "hosted_review_required",
            "release_check_required",
            "require_independent_review",
            "require_independent_qa",
            "require_continuity",
            "allow_shared_single_story_check",
        ):
            if type(policy[bfield]) is not bool:
                collector.add("invalid_contract", "malformed", "field_type", f"policy_snapshot.{bfield}", f"{bfield} must be boolean.", exit_code=2)
        if policy["baseline_exemption_reason"] is not None and not _is_nonempty_str(policy["baseline_exemption_reason"]):
            collector.add("invalid_contract", "malformed", "field_type", "policy_snapshot.baseline_exemption_reason", "baseline_exemption_reason must be nonempty text or null.", exit_code=2)
        _check_string_list(collector, policy["non_waivable_gates"], "policy_snapshot.non_waivable_gates")

        if policy["require_independent_review"] is False:
            collector.add("mandatory_policy_disabled", "policy_refusal", "mandatory_roles", "policy_snapshot.require_independent_review", "Independent Review cannot be disabled.", exit_code=3)
        if policy["require_independent_qa"] is False:
            collector.add("mandatory_policy_disabled", "policy_refusal", "mandatory_roles", "policy_snapshot.require_independent_qa", "Independent QA cannot be disabled.", exit_code=3)
        if policy["require_continuity"] is False:
            collector.add("mandatory_policy_disabled", "policy_refusal", "mandatory_roles", "policy_snapshot.require_continuity", "Continuity verification cannot be disabled.", exit_code=3)

    # Capability snapshot
    cs = plan["capability_snapshot"]
    if _check_closed(collector, cs, ("schema_versions", "limits", "qualified_profiles", "starts_enabled"), "capability_snapshot"):
        if type(cs["schema_versions"]) is not dict:
            collector.add("invalid_contract", "malformed", "field_type", "capability_snapshot.schema_versions", "schema_versions must be a map.", exit_code=2)
        else:
            for k, v in cs["schema_versions"].items():
                if not _is_nonempty_str(k) or not _is_nonempty_str(v):
                    collector.add("invalid_contract", "malformed", "field_type", f"capability_snapshot.schema_versions.{k}", "schema_versions entries must be nonempty strings.", exit_code=2)
        if type(cs["limits"]) is not dict:
            collector.add("invalid_contract", "malformed", "field_type", "capability_snapshot.limits", "capability_snapshot.limits must be a map.", exit_code=2)
        else:
            for k, v in cs["limits"].items():
                if not _is_nonempty_str(k) or (v is not None and not _is_int(v, minimum=1)):
                    collector.add("invalid_contract", "malformed", "field_type", f"capability_snapshot.limits.{k}", "capability_snapshot.limits values must be positive ints or null.", exit_code=2)
        _check_string_list(collector, cs["qualified_profiles"], "capability_snapshot.qualified_profiles")
        if type(cs["starts_enabled"]) is not bool:
            collector.add("invalid_contract", "malformed", "field_type", "capability_snapshot.starts_enabled", "starts_enabled must be boolean.", exit_code=2)

    # Limits
    limits = plan["limits"]
    limits_ok = _check_closed(
        collector,
        limits,
        (
            "max_handoffs",
            "per_task_attempts",
            "max_phases",
            "max_stories",
            "max_features",
            "max_criteria",
            "max_profiles",
            "max_obligations",
            "input_bytes",
            "artifact_bytes",
            "artifacts_per_receipt",
            "tokens",
            "provider_cost",
            "provider_time",
        ),
        "limits",
    )
    if limits_ok:
        for f in ("max_handoffs", "per_task_attempts", "tokens"):
            if limits[f] is not None and not _is_int(limits[f], minimum=1):
                collector.add("invalid_budget", "malformed", "budget_type", f"limits.{f}", f"limits.{f} must be a positive integer or null.", exit_code=2)
        for f in ("provider_cost", "provider_time"):
            if limits[f] is not None and not _is_finite_number(limits[f], minimum=0.0):
                collector.add("invalid_budget", "malformed", "budget_type", f"limits.{f}", f"limits.{f} must be a finite nonnegative number or null.", exit_code=2)
        for f in ("max_phases", "max_stories", "max_features", "max_criteria", "max_profiles", "max_obligations"):
            if not _is_int(limits[f], minimum=1):
                collector.add("invalid_budget", "malformed", "budget_type", f"limits.{f}", f"limits.{f} must be a positive integer.", exit_code=2)
        for f, mx in (("input_bytes", MAX_BYTES), ("artifact_bytes", MAX_BYTES), ("artifacts_per_receipt", MAX_ARTIFACTS)):
            if not _is_int(limits[f], minimum=1) or limits[f] > mx:
                collector.add("invalid_budget", "malformed", "budget_type", f"limits.{f}", f"limits.{f} must be between 1 and {mx}.", exit_code=2)

    # Profiles
    profiles: dict[str, dict[str, Any]] = {}
    if type(plan["profiles"]) is not dict or not plan["profiles"]:
        collector.add("invalid_contract", "malformed", "profiles", "profiles", "At least one profile is required.", exit_code=2)
    else:
        for key, prof in plan["profiles"].items():
            if _validate_profile_object(collector, key, prof):
                profiles[key] = prof

    # Stop conditions & top-level lists
    _check_string_list(collector, plan["stop_conditions"], "stop_conditions", allow_empty=False)
    _check_string_list(collector, plan["goals"], "goals", allow_empty=False)
    _check_string_list(collector, plan["examples"], "examples", allow_empty=False)
    _check_string_list(collector, plan["non_goals"], "non_goals", allow_empty=True)
    _check_string_list(collector, plan["constraints"], "constraints", allow_empty=True)
    _check_nonempty_str(collector, plan["decision_owner"], "decision_owner")
    _check_string_list(collector, plan["supplied_requirements"], "supplied_requirements", allow_empty=False)
    _check_string_list(collector, plan["suggested_additions"], "suggested_additions", allow_empty=True)
    _check_string_list(collector, plan["assumptions"], "assumptions", allow_empty=True)

    # Embedded instruction / prompt-override guard
    _check_prompt_guards(collector, plan)

    # Criteria & scope coverage
    criteria_by_id: dict[str, dict[str, Any]] = {}
    if type(plan["original_criteria"]) is not list or not plan["original_criteria"]:
        collector.add("invalid_contract", "malformed", "criteria", "original_criteria", "original_criteria must be a nonempty list.", exit_code=2)
    else:
        for i, crit in enumerate(plan["original_criteria"]):
            if _check_closed(
                collector,
                crit,
                ("criterion_id", "description", "observable_outcome", "priority", "origin", "non_waivable", "scope_kind"),
                f"original_criteria[{i}]",
            ):
                cid = crit["criterion_id"]
                if not _is_ident(cid) or cid in criteria_by_id:
                    collector.add("invalid_identifier", "malformed", "uniqueness", f"original_criteria[{i}].criterion_id", f"Duplicate or invalid criterion_id: {cid!r}.", exit_code=2)
                else:
                    criteria_by_id[cid] = crit
                _check_nonempty_str(collector, crit["description"], f"original_criteria[{i}].description")
                _check_nonempty_str(collector, crit["observable_outcome"], f"original_criteria[{i}].observable_outcome")
                if crit["priority"] not in _PRIORITIES:
                    collector.add("invalid_contract", "malformed", "priority", f"original_criteria[{i}].priority", f"Invalid priority: {crit['priority']!r}.", exit_code=2)
                if crit["origin"] not in _ORIGINS:
                    collector.add("invalid_contract", "malformed", "origin", f"original_criteria[{i}].origin", f"Invalid origin: {crit['origin']!r}.", exit_code=2)
                if type(crit["non_waivable"]) is not bool:
                    collector.add("invalid_contract", "malformed", "field_type", f"original_criteria[{i}].non_waivable", "non_waivable must be boolean.", exit_code=2)
                if crit["scope_kind"] not in _SCOPE_KINDS:
                    collector.add("invalid_contract", "malformed", "scope_kind", f"original_criteria[{i}].scope_kind", f"Invalid scope_kind: {crit['scope_kind']!r}.", exit_code=2)

    if unrelated_fixture(plan, criteria_by_id):
        collector.add(
            "fixture_requirement_mismatch", "policy_refusal", "requirement_mapping", "original_criteria",
            "The Notes example does not represent the supplied requirements. Provide an explicit reviewed mapping.",
            exit_code=3,
        )

    if type(sp) is dict and sp.get("source_id") == "offline-mapping-v1":
        supplied = plan["supplied_requirements"]
        digests = source.get("input_digests") if type(source) is dict else None
        if not (
            type(supplied) is list and type(digests) is dict
            and _is_sha256(digests.get("request")) and _is_sha256(digests.get("mapping"))
            and digests.get("requirement") == source.get("requirement_sha256") == sha({
                "input_kind": source.get("input_kind"), "ref": source.get("requirement_ref"),
                "requirements": supplied,
            })
            and {cid: c["description"] for cid, c in criteria_by_id.items() if c["origin"] == "supplied"}
            == {f"C-R{i}": text for i, text in enumerate(supplied, 1)}
        ):
            collector.add(
                "stale_mapping", "policy_refusal", "requirement_mapping", "supplied_requirements",
                "The mapped criteria must retain the original requirement IDs, text and source digests.", exit_code=3,
            )

    selected_ids: list[str] = []
    if _check_id_list(collector, plan["selected_criterion_ids"], "selected_criterion_ids", allow_empty=False):
        selected_ids = list(plan["selected_criterion_ids"])
    selected_set = set(selected_ids)

    deferred_by_id: dict[str, dict[str, Any]] = {}
    if type(plan["deferred_criteria"]) is not list:
        collector.add("invalid_contract", "malformed", "field_type", "deferred_criteria", "deferred_criteria must be a list.", exit_code=2)
    else:
        for i, dc in enumerate(plan["deferred_criteria"]):
            if _check_closed(collector, dc, ("criterion_id", "reason", "scope", "decision_ref", "owner"), f"deferred_criteria[{i}]"):
                cid = dc["criterion_id"]
                if not _is_ident(cid) or cid in deferred_by_id:
                    collector.add("invalid_identifier", "malformed", "uniqueness", f"deferred_criteria[{i}].criterion_id", f"Duplicate or invalid deferred criterion_id: {cid!r}.", exit_code=2)
                else:
                    deferred_by_id[cid] = dc
                for f in ("reason", "scope", "decision_ref", "owner"):
                    _check_nonempty_str(collector, dc[f], f"deferred_criteria[{i}].{f}")
                if cid in criteria_by_id and criteria_by_id[cid].get("non_waivable") is True:
                    collector.add(
                        "non_waivable_deferred",
                        "policy_refusal",
                        "non_waivable",
                        f"deferred_criteria[{i}]",
                        f"Non-waivable criterion {cid!r} cannot be deferred.",
                        affected_work=[cid],
                        exit_code=3,
                    )
                if policy_ok and cid in set(policy.get("non_waivable_gates", ())):
                    collector.add(
                        "non_waivable_deferred",
                        "policy_refusal",
                        "non_waivable_gates",
                        f"deferred_criteria[{i}]",
                        f"Non-waivable gate {cid!r} cannot be deferred.",
                        affected_work=[cid],
                        exit_code=3,
                    )

    deferred_set = set(deferred_by_id)
    original_set = set(criteria_by_id)
    if selected_set & deferred_set:
        collector.add("scope_overlap", "malformed", "scope_coverage", "selected_criterion_ids", f"Criteria cannot be both selected and deferred: {sorted(selected_set & deferred_set)}.", exit_code=2)
    omitted = original_set - (selected_set | deferred_set)
    if omitted:
        collector.add("omitted_criteria", "policy_refusal", "scope_coverage", "original_criteria", f"Original criteria silently omitted: {sorted(omitted)}.", affected_work=sorted(omitted), exit_code=3)
    unknown_selected = selected_set - original_set
    if unknown_selected:
        collector.add("unknown_criterion", "malformed", "scope_coverage", "selected_criterion_ids", f"Unknown selected criterion IDs: {sorted(unknown_selected)}.", exit_code=2)
    unknown_deferred = deferred_set - original_set
    if unknown_deferred:
        collector.add("unknown_criterion", "malformed", "scope_coverage", "deferred_criteria", f"Unknown deferred criterion IDs: {sorted(unknown_deferred)}.", exit_code=2)

    if type(plan["criterion_changes"]) is not list:
        collector.add("invalid_contract", "malformed", "field_type", "criterion_changes", "criterion_changes must be a list.", exit_code=2)
    else:
        for i, ch in enumerate(plan["criterion_changes"]):
            if _check_closed(
                collector,
                ch,
                ("criterion_id", "previous_outcome", "new_outcome", "previous_priority", "new_priority", "reason", "decision_ref", "owner"),
                f"criterion_changes[{i}]",
            ):
                if ch["criterion_id"] not in original_set:
                    collector.add("unknown_criterion", "malformed", "criterion_changes", f"criterion_changes[{i}].criterion_id", f"Unknown criterion in criterion_changes: {ch['criterion_id']!r}.", exit_code=2)
                for f in ("previous_outcome", "new_outcome", "previous_priority", "new_priority", "reason", "decision_ref", "owner"):
                    _check_nonempty_str(collector, ch[f], f"criterion_changes[{i}].{f}")

    # Design objects
    features_by_id: dict[str, dict[str, Any]] = {}
    if type(plan["features"]) is not list or not plan["features"]:
        collector.add("invalid_contract", "malformed", "design", "features", "At least one feature is required.", exit_code=2)
    else:
        for i, feat in enumerate(plan["features"]):
            if _check_closed(
                collector,
                feat,
                ("feature_id", "name", "outcome", "criterion_ids", "module_ids", "interface_ids", "decision_ids", "integrated_check_required"),
                f"features[{i}]",
            ):
                fid = feat["feature_id"]
                if not _is_ident(fid) or fid in features_by_id:
                    collector.add("invalid_identifier", "malformed", "uniqueness", f"features[{i}].feature_id", f"Duplicate or invalid feature_id: {fid!r}.", exit_code=2)
                else:
                    features_by_id[fid] = feat
                _check_nonempty_str(collector, feat["name"], f"features[{i}].name")
                _check_nonempty_str(collector, feat["outcome"], f"features[{i}].outcome")
                _check_id_list(collector, feat["criterion_ids"], f"features[{i}].criterion_ids")
                _check_id_list(collector, feat["module_ids"], f"features[{i}].module_ids")
                _check_id_list(collector, feat["interface_ids"], f"features[{i}].interface_ids")
                _check_id_list(collector, feat["decision_ids"], f"features[{i}].decision_ids")
                if type(feat["integrated_check_required"]) is not bool:
                    collector.add("invalid_contract", "malformed", "field_type", f"features[{i}].integrated_check_required", "integrated_check_required must be boolean.", exit_code=2)

    modules_by_id: dict[str, dict[str, Any]] = {}
    if type(plan["modules"]) is not list or not plan["modules"]:
        collector.add("invalid_contract", "malformed", "design", "modules", "At least one module is required.", exit_code=2)
    else:
        for i, mod in enumerate(plan["modules"]):
            if _check_closed(
                collector,
                mod,
                ("module_id", "responsibility", "feature_ids", "interface_ids", "owned_paths"),
                f"modules[{i}]",
            ):
                mid = mod["module_id"]
                if not _is_ident(mid) or mid in modules_by_id:
                    collector.add("invalid_identifier", "malformed", "uniqueness", f"modules[{i}].module_id", f"Duplicate or invalid module_id: {mid!r}.", exit_code=2)
                else:
                    modules_by_id[mid] = mod
                _check_nonempty_str(collector, mod["responsibility"], f"modules[{i}].responsibility")
                _check_id_list(collector, mod["feature_ids"], f"modules[{i}].feature_ids")
                _check_id_list(collector, mod["interface_ids"], f"modules[{i}].interface_ids")
                if _check_string_list(collector, mod["owned_paths"], f"modules[{i}].owned_paths", allow_empty=True):
                    for p in mod["owned_paths"]:
                        if _is_safe_path(p) is None:
                            collector.add("invalid_scope", "malformed", "safe_path", f"modules[{i}].owned_paths", f"Unsafe module owned_path {p!r}.", exit_code=2)

    interfaces_by_id: dict[str, dict[str, Any]] = {}
    if type(plan["interfaces"]) is not list:
        collector.add("invalid_contract", "malformed", "field_type", "interfaces", "interfaces must be a list.", exit_code=2)
    else:
        for i, iface in enumerate(plan["interfaces"]):
            if _check_closed(
                collector,
                iface,
                ("interface_id", "producer_module_id", "consumer_module_ids", "feature_ids", "inputs", "outputs", "failure_behavior"),
                f"interfaces[{i}]",
            ):
                iid = iface["interface_id"]
                if not _is_ident(iid) or iid in interfaces_by_id:
                    collector.add("invalid_identifier", "malformed", "uniqueness", f"interfaces[{i}].interface_id", f"Duplicate or invalid interface_id: {iid!r}.", exit_code=2)
                else:
                    interfaces_by_id[iid] = iface
                if not _is_ident(iface["producer_module_id"]):
                    collector.add("invalid_identifier", "malformed", "identifier", f"interfaces[{i}].producer_module_id", "Invalid producer_module_id.", exit_code=2)
                _check_id_list(collector, iface["consumer_module_ids"], f"interfaces[{i}].consumer_module_ids")
                _check_id_list(collector, iface["feature_ids"], f"interfaces[{i}].feature_ids")
                _check_string_list(collector, iface["inputs"], f"interfaces[{i}].inputs")
                _check_string_list(collector, iface["outputs"], f"interfaces[{i}].outputs")
                _check_nonempty_str(collector, iface["failure_behavior"], f"interfaces[{i}].failure_behavior")

    decisions_by_id: dict[str, dict[str, Any]] = {}
    if type(plan["design_decisions"]) is not list:
        collector.add("invalid_contract", "malformed", "field_type", "design_decisions", "design_decisions must be a list.", exit_code=2)
    else:
        for i, dd in enumerate(plan["design_decisions"]):
            if _check_closed(
                collector,
                dd,
                ("decision_id", "title", "rationale", "trade_offs", "feature_ids", "module_ids", "interface_ids"),
                f"design_decisions[{i}]",
            ):
                did = dd["decision_id"]
                if not _is_ident(did) or did in decisions_by_id:
                    collector.add("invalid_identifier", "malformed", "uniqueness", f"design_decisions[{i}].decision_id", f"Duplicate or invalid decision_id: {did!r}.", exit_code=2)
                else:
                    decisions_by_id[did] = dd
                _check_nonempty_str(collector, dd["title"], f"design_decisions[{i}].title")
                _check_nonempty_str(collector, dd["rationale"], f"design_decisions[{i}].rationale")
                _check_string_list(collector, dd["trade_offs"], f"design_decisions[{i}].trade_offs")
                _check_id_list(collector, dd["feature_ids"], f"design_decisions[{i}].feature_ids")
                _check_id_list(collector, dd["module_ids"], f"design_decisions[{i}].module_ids")
                _check_id_list(collector, dd["interface_ids"], f"design_decisions[{i}].interface_ids")

    # Bidirectional design links
    for fid, feat in features_by_id.items():
        for cid in feat.get("criterion_ids", ()):
            if cid not in original_set:
                collector.add("broken_design_link", "malformed", "design_links", f"features.{fid}.criterion_ids", f"Feature {fid} references unknown criterion {cid!r}.", exit_code=2)
        for mid in feat.get("module_ids", ()):
            if mid not in modules_by_id:
                collector.add("broken_design_link", "malformed", "design_links", f"features.{fid}.module_ids", f"Feature {fid} references unknown module {mid!r}.", exit_code=2)
            elif fid not in modules_by_id[mid].get("feature_ids", ()):
                collector.add("broken_design_link", "malformed", "bidirectional_link", f"features.{fid}.module_ids", f"Feature {fid} lists module {mid}, but module {mid} does not list feature {fid}.", exit_code=2)
        for iid in feat.get("interface_ids", ()):
            if iid not in interfaces_by_id:
                collector.add("broken_design_link", "malformed", "design_links", f"features.{fid}.interface_ids", f"Feature {fid} references unknown interface {iid!r}.", exit_code=2)
            elif fid not in interfaces_by_id[iid].get("feature_ids", ()):
                collector.add("broken_design_link", "malformed", "bidirectional_link", f"features.{fid}.interface_ids", f"Feature {fid} lists interface {iid}, but interface {iid} does not list feature {fid}.", exit_code=2)
        for did in feat.get("decision_ids", ()):
            if did not in decisions_by_id and did not in decision_refs_by_id:
                collector.add("broken_design_link", "malformed", "design_links", f"features.{fid}.decision_ids", f"Feature {fid} references unknown decision {did!r}.", exit_code=2)

    for mid, mod in modules_by_id.items():
        for fid in mod.get("feature_ids", ()):
            if fid not in features_by_id:
                collector.add("broken_design_link", "malformed", "design_links", f"modules.{mid}.feature_ids", f"Module {mid} references unknown feature {fid!r}.", exit_code=2)
            elif mid not in features_by_id[fid].get("module_ids", ()):
                collector.add("broken_design_link", "malformed", "bidirectional_link", f"modules.{mid}.feature_ids", f"Module {mid} lists feature {fid}, but feature {fid} does not list module {mid}.", exit_code=2)
        for iid in mod.get("interface_ids", ()):
            if iid not in interfaces_by_id:
                collector.add("broken_design_link", "malformed", "design_links", f"modules.{mid}.interface_ids", f"Module {mid} references unknown interface {iid!r}.", exit_code=2)
            else:
                iface = interfaces_by_id[iid]
                if mid != iface.get("producer_module_id") and mid not in iface.get("consumer_module_ids", ()):
                    collector.add("broken_design_link", "malformed", "bidirectional_link", f"modules.{mid}.interface_ids", f"Module {mid} lists interface {iid}, but is neither producer nor consumer.", exit_code=2)

    for iid, iface in interfaces_by_id.items():
        prod = iface.get("producer_module_id")
        if prod not in modules_by_id:
            collector.add("broken_design_link", "malformed", "design_links", f"interfaces.{iid}.producer_module_id", f"Interface {iid} references unknown producer module {prod!r}.", exit_code=2)
        elif iid not in modules_by_id[prod].get("interface_ids", ()):
            collector.add("broken_design_link", "malformed", "bidirectional_link", f"interfaces.{iid}.producer_module_id", f"Interface {iid} producer {prod} does not list interface {iid}.", exit_code=2)
        for cons in iface.get("consumer_module_ids", ()):
            if cons not in modules_by_id:
                collector.add("broken_design_link", "malformed", "design_links", f"interfaces.{iid}.consumer_module_ids", f"Interface {iid} references unknown consumer module {cons!r}.", exit_code=2)
            elif iid not in modules_by_id[cons].get("interface_ids", ()):
                collector.add("broken_design_link", "malformed", "bidirectional_link", f"interfaces.{iid}.consumer_module_ids", f"Interface {iid} consumer {cons} does not list interface {iid}.", exit_code=2)
        for fid in iface.get("feature_ids", ()):
            if fid not in features_by_id:
                collector.add("broken_design_link", "malformed", "design_links", f"interfaces.{iid}.feature_ids", f"Interface {iid} references unknown feature {fid!r}.", exit_code=2)
            elif iid not in features_by_id[fid].get("interface_ids", ()):
                collector.add("broken_design_link", "malformed", "bidirectional_link", f"interfaces.{iid}.feature_ids", f"Interface {iid} lists feature {fid}, but feature {fid} does not list interface {iid}.", exit_code=2)

    # Phases
    phases_by_id: dict[str, dict[str, Any]] = {}
    if type(plan["phases"]) is not list or not plan["phases"]:
        collector.add("invalid_contract", "malformed", "phases", "phases", "At least one phase is required.", exit_code=2)
    else:
        for i, ph in enumerate(plan["phases"]):
            if _check_closed(
                collector,
                ph,
                ("phase_id", "title", "order", "outcome", "predecessor_phase_ids", "feature_ids", "story_ids", "entry_checks", "exit_checks"),
                f"phases[{i}]",
            ):
                pid = ph["phase_id"]
                if not _is_ident(pid) or pid in phases_by_id:
                    collector.add("invalid_identifier", "malformed", "uniqueness", f"phases[{i}].phase_id", f"Duplicate or invalid phase_id: {pid!r}.", exit_code=2)
                else:
                    phases_by_id[pid] = ph
                _check_nonempty_str(collector, ph["title"], f"phases[{i}].title")
                if not _is_int(ph["order"], minimum=1):
                    collector.add("invalid_contract", "malformed", "field_type", f"phases[{i}].order", "phase order must be an integer >= 1.", exit_code=2)
                _check_nonempty_str(collector, ph["outcome"], f"phases[{i}].outcome")
                _check_id_list(collector, ph["predecessor_phase_ids"], f"phases[{i}].predecessor_phase_ids")
                _check_id_list(collector, ph["feature_ids"], f"phases[{i}].feature_ids")
                _check_id_list(collector, ph["story_ids"], f"phases[{i}].story_ids")
                _check_string_list(collector, ph["entry_checks"], f"phases[{i}].entry_checks")
                _check_string_list(collector, ph["exit_checks"], f"phases[{i}].exit_checks")

    phase_graph: dict[str, list[str]] = {}
    for pid, ph in phases_by_id.items():
        preds = list(ph.get("predecessor_phase_ids", ()))
        for dep in preds:
            if dep not in phases_by_id:
                collector.add("missing_dependency", "malformed", "phase_graph", f"phases.{pid}.predecessor_phase_ids", f"Phase {pid} references unknown predecessor {dep!r}.", exit_code=2)
        phase_graph[pid] = [d for d in preds if d in phases_by_id]
    phase_cycle = _detect_cycle(phase_graph)
    if phase_cycle is not None:
        collector.add("dependency_cycle", "malformed", "phase_graph", "phases", f"Phase dependency cycle detected: {' -> '.join(phase_cycle)}.", exit_code=2)
    phase_ancestors = _compute_ancestors(phase_graph) if phase_cycle is None else {}

    # Stories
    stories_by_id: dict[str, dict[str, Any]] = {}
    bound_profile_ids: set[str] = set()
    planned_handoffs = 0
    if type(plan["stories"]) is not list or not plan["stories"]:
        collector.add("invalid_contract", "malformed", "stories", "stories", "At least one story is required.", exit_code=2)
    else:
        for i, st in enumerate(plan["stories"]):
            fields = (
                "story_id",
                "phase_id",
                "story_revision",
                "outcome",
                "owner",
                "predecessor_story_ids",
                "feature_ids",
                "module_ids",
                "interface_ids",
                "criterion_ids",
                "entry_checks",
                "exit_checks",
                "inputs",
                "expected_outputs",
                "write_paths",
                "permitted_effects",
                "excluded_scope",
                "route_profile_id",
                "route_profile_sha256",
                "max_attempts",
                "handoff_charge_plan",
                "stop_conditions",
                "derivation_rule",
            )
            if not _check_closed(collector, st, fields, f"stories[{i}]"):
                continue
            sid = st["story_id"]
            if not _is_ident(sid) or sid in stories_by_id:
                collector.add("invalid_identifier", "malformed", "uniqueness", f"stories[{i}].story_id", f"Duplicate or invalid story_id: {sid!r}.", exit_code=2)
            else:
                stories_by_id[sid] = st
            if st["phase_id"] not in phases_by_id:
                collector.add("missing_dependency", "malformed", "phase_story_link", f"stories.{sid}.phase_id", f"Story {sid} references unknown phase {st['phase_id']!r}.", exit_code=2)
            elif sid not in phases_by_id[st["phase_id"]].get("story_ids", ()):
                collector.add("broken_design_link", "malformed", "bidirectional_link", f"stories.{sid}.phase_id", f"Phase {st['phase_id']} does not list story {sid}.", exit_code=2)
            if not _is_int(st["story_revision"], minimum=1):
                collector.add("invalid_contract", "malformed", "field_type", f"stories.{sid}.story_revision", "story_revision must be >= 1.", exit_code=2)
            _check_nonempty_str(collector, st["outcome"], f"stories.{sid}.outcome")
            _check_nonempty_str(collector, st["owner"], f"stories.{sid}.owner")
            _check_id_list(collector, st["predecessor_story_ids"], f"stories.{sid}.predecessor_story_ids")
            _check_id_list(collector, st["feature_ids"], f"stories.{sid}.feature_ids")
            _check_id_list(collector, st["module_ids"], f"stories.{sid}.module_ids")
            _check_id_list(collector, st["interface_ids"], f"stories.{sid}.interface_ids")
            _check_id_list(collector, st["criterion_ids"], f"stories.{sid}.criterion_ids", allow_empty=False)
            for fid in st.get("feature_ids", ()):
                if fid not in features_by_id:
                    collector.add("broken_design_link", "malformed", "story_links", f"stories.{sid}.feature_ids", f"Story {sid} references unknown feature {fid!r}.", exit_code=2)
            for mid in st.get("module_ids", ()):
                if mid not in modules_by_id:
                    collector.add("broken_design_link", "malformed", "story_links", f"stories.{sid}.module_ids", f"Story {sid} references unknown module {mid!r}.", exit_code=2)
            for iid in st.get("interface_ids", ()):
                if iid not in interfaces_by_id:
                    collector.add("broken_design_link", "malformed", "story_links", f"stories.{sid}.interface_ids", f"Story {sid} references unknown interface {iid!r}.", exit_code=2)
            for cid in st.get("criterion_ids", ()):
                if cid not in selected_set:
                    collector.add("unknown_criterion", "malformed", "story_criteria", f"stories.{sid}.criterion_ids", f"Story {sid} references non-selected criterion {cid!r}.", exit_code=2)
            _check_string_list(collector, st["entry_checks"], f"stories.{sid}.entry_checks")
            _check_string_list(collector, st["exit_checks"], f"stories.{sid}.exit_checks")
            _check_string_list(collector, st["expected_outputs"], f"stories.{sid}.expected_outputs")
            _check_string_list(collector, st["excluded_scope"], f"stories.{sid}.excluded_scope")
            _check_string_list(collector, st["stop_conditions"], f"stories.{sid}.stop_conditions")

            if type(st["inputs"]) is not list or not st["inputs"]:
                collector.add("invalid_contract", "malformed", "story_inputs", f"stories.{sid}.inputs", "Story inputs must be a nonempty list.", exit_code=2)
            else:
                for j, inp in enumerate(st["inputs"]):
                    if _check_closed(collector, inp, ("kind", "ref", "predecessor_story_id", "output_name"), f"stories.{sid}.inputs[{j}]"):
                        if inp["kind"] not in _STORY_INPUT_KINDS:
                            collector.add("invalid_contract", "malformed", "story_inputs", f"stories.{sid}.inputs[{j}].kind", f"Invalid story input kind {inp['kind']!r}.", exit_code=2)
                        _check_nonempty_str(collector, inp["ref"], f"stories.{sid}.inputs[{j}].ref")
                        if inp["predecessor_story_id"] is not None and not _is_ident(inp["predecessor_story_id"]):
                            collector.add("invalid_identifier", "malformed", "identifier", f"stories.{sid}.inputs[{j}].predecessor_story_id", "Invalid predecessor_story_id.", exit_code=2)
                        if inp["output_name"] is not None and not _is_nonempty_str(inp["output_name"]):
                            collector.add("invalid_contract", "malformed", "field_type", f"stories.{sid}.inputs[{j}].output_name", "output_name must be nonempty text or null.", exit_code=2)

            if _check_string_list(collector, st["write_paths"], f"stories.{sid}.write_paths", allow_empty=True):
                for p in st["write_paths"]:
                    if _is_safe_path(p) is None:
                        collector.add("invalid_scope", "malformed", "safe_path", f"stories.{sid}.write_paths", f"Unsafe story write_path {p!r}.", exit_code=2)

            if _check_string_list(collector, st["permitted_effects"], f"stories.{sid}.permitted_effects", allow_empty=False):
                if not set(st["permitted_effects"]) <= EFFECTS:
                    collector.add("unsupported_effect", "policy_refusal", "effect", f"stories.{sid}.permitted_effects", f"Unsupported effect in story {sid}.", exit_code=3)
                if st.get("write_paths") and "workspace_write" not in st["permitted_effects"]:
                    collector.add("invalid_scope", "malformed", "write_effect", f"stories.{sid}.permitted_effects", "write_paths require workspace_write in permitted_effects.", exit_code=2)

            if st["max_attempts"] is not None and not _is_int(st["max_attempts"], minimum=1):
                collector.add("invalid_budget", "malformed", "budget_type", f"stories.{sid}.max_attempts", "max_attempts must be a positive integer or null.", exit_code=2)

            if _check_closed(collector, st["derivation_rule"], ("mode", "predecessor_story_id", "output_name", "require_explicit_child_approval"), f"stories.{sid}.derivation_rule"):
                dr = st["derivation_rule"]
                if dr["mode"] not in _DERIVATION_MODES:
                    collector.add("invalid_contract", "malformed", "derivation_rule", f"stories.{sid}.derivation_rule.mode", f"Invalid derivation mode {dr['mode']!r}.", exit_code=2)
                if dr["predecessor_story_id"] is not None and not _is_ident(dr["predecessor_story_id"]):
                    collector.add("invalid_identifier", "malformed", "identifier", f"stories.{sid}.derivation_rule.predecessor_story_id", "Invalid predecessor_story_id.", exit_code=2)
                if dr["output_name"] is not None and not _is_nonempty_str(dr["output_name"]):
                    collector.add("invalid_contract", "malformed", "field_type", f"stories.{sid}.derivation_rule.output_name", "output_name must be nonempty text or null.", exit_code=2)
                if type(dr["require_explicit_child_approval"]) is not bool:
                    collector.add("invalid_contract", "malformed", "field_type", f"stories.{sid}.derivation_rule.require_explicit_child_approval", "require_explicit_child_approval must be boolean.", exit_code=2)

            if type(st["handoff_charge_plan"]) is not list:
                collector.add("invalid_contract", "malformed", "field_type", f"stories.{sid}.handoff_charge_plan", "handoff_charge_plan must be a list.", exit_code=2)
            else:
                for j, hc in enumerate(st["handoff_charge_plan"]):
                    if _check_closed(collector, hc, ("operation", "role", "capability", "profile_id", "charged_handoffs"), f"stories.{sid}.handoff_charge_plan[{j}]"):
                        _check_nonempty_str(collector, hc["operation"], f"stories.{sid}.handoff_charge_plan[{j}].operation")
                        if hc["role"] not in ROLES:
                            collector.add("invalid_role", "malformed", "role", f"stories.{sid}.handoff_charge_plan[{j}].role", "Invalid role.", exit_code=2)
                        if hc["capability"] not in _INITIATIVE_CAPABILITIES:
                            collector.add("unsupported_capability", "unavailable_capability", "capability", f"stories.{sid}.handoff_charge_plan[{j}].capability", "Invalid capability.", exit_code=3)
                        if hc["profile_id"] not in profiles:
                            collector.add("unavailable_route", "unavailable_capability", "profile_binding", f"stories.{sid}.handoff_charge_plan[{j}].profile_id", f"Unknown profile {hc['profile_id']!r}.", affected_work=[sid], exit_code=3)
                        if not _is_int(hc["charged_handoffs"], minimum=0):
                            collector.add("invalid_budget", "malformed", "budget_type", f"stories.{sid}.handoff_charge_plan[{j}].charged_handoffs", "charged_handoffs must be a nonnegative integer.", exit_code=2)
                        else:
                            planned_handoffs += hc["charged_handoffs"]

            # Profile binding for story
            rpid = st["route_profile_id"]
            rpsha = st["route_profile_sha256"]
            if rpid not in profiles:
                if rpid not in collector.unavailable_profiles:
                    collector.unavailable_profiles.append(rpid)
                collector.add("unavailable_route", "unavailable_capability", "profile_binding", f"stories.{sid}.route_profile_id", f"Story {sid} binds unknown profile {rpid!r}.", affected_work=[sid], exit_code=3)
            else:
                prof = profiles[rpid]
                bound_profile_ids.add(rpid)
                if rpsha != prof["profile_sha256"]:
                    collector.add("profile_digest_mismatch", "unavailable_capability", "profile_digest", f"stories.{sid}.route_profile_sha256", f"Story {sid} profile digest does not match {rpid!r}.", affected_work=[sid], exit_code=3)
                if not prof["qualified"]:
                    if rpid not in collector.unavailable_profiles:
                        collector.unavailable_profiles.append(rpid)
                    collector.add("unavailable_route", "unavailable_capability", "profile_qualified", f"stories.{sid}.route_profile_id", f"Profile {rpid!r} bound by story {sid} is not qualified.", affected_work=[sid], exit_code=3)
                if prof["role"] != "code" or "propose_patch" not in prof["capabilities"]:
                    collector.add("unavailable_route", "unavailable_capability", "profile_role", f"stories.{sid}.route_profile_id", f"Story {sid} requires a code profile with propose_patch capability.", affected_work=[sid], exit_code=3)
                if rpid not in _ALLOWED_CODE_PROFILES:
                    collector.add("unavailable_route", "unavailable_capability", "allowed_code_route", f"stories.{sid}.route_profile_id", f"Unrepresentable Code route {rpid!r} for story {sid}.", affected_work=[sid], exit_code=3)
                if type(st.get("permitted_effects")) is list and not set(st["permitted_effects"]) <= set(prof["allowed_effects"]):
                    collector.add("unsupported_effect", "policy_refusal", "profile_effects", f"stories.{sid}.permitted_effects", f"Story {sid} permitted_effects exceed profile {rpid!r} allowed_effects.", affected_work=[sid], exit_code=3)
                prof_scopes = [p for p in (_is_safe_path(x) for x in prof["write_scope"]) if p is not None]
                for wp in st.get("write_paths", ()):
                    parsed = _is_safe_path(wp)
                    if parsed is not None and not any(_path_within(parsed, ps) for ps in prof_scopes):
                        collector.add("invalid_scope", "policy_refusal", "profile_write_scope", f"stories.{sid}.write_paths", f"Story {sid} write_path {wp!r} is outside profile {rpid!r} write_scope.", affected_work=[sid], exit_code=3)
                if trusted_profiles is not None:
                    _check_trusted_profile(collector, rpid, prof, trusted_profiles, [sid])

    # Phase <-> story link back-check
    for pid, ph in phases_by_id.items():
        for sid in ph.get("story_ids", ()):
            if sid not in stories_by_id:
                collector.add("broken_design_link", "malformed", "phase_story_link", f"phases.{pid}.story_ids", f"Phase {pid} references unknown story {sid!r}.", exit_code=2)
            elif stories_by_id[sid].get("phase_id") != pid:
                collector.add("broken_design_link", "malformed", "bidirectional_link", f"phases.{pid}.story_ids", f"Phase {pid} lists story {sid}, whose phase_id is {stories_by_id[sid].get('phase_id')!r}.", exit_code=2)

    # Acyclic story graph, phase ordering, and concurrent writer isolation
    story_graph: dict[str, list[str]] = {}
    for sid, st in stories_by_id.items():
        preds = list(st.get("predecessor_story_ids", ()))
        for dep in preds:
            if dep not in stories_by_id:
                collector.add("missing_dependency", "malformed", "story_graph", f"stories.{sid}.predecessor_story_ids", f"Story {sid} references unknown predecessor {dep!r}.", exit_code=2)
        story_graph[sid] = [d for d in preds if d in stories_by_id]
    story_cycle = _detect_cycle(story_graph)
    if story_cycle is not None:
        collector.add("dependency_cycle", "malformed", "story_graph", "stories", f"Story dependency cycle detected: {' -> '.join(story_cycle)}.", exit_code=2)
    story_ancestors = _compute_ancestors(story_graph) if story_cycle is None else {}

    if phase_cycle is None and story_cycle is None:
        for sid, st in stories_by_id.items():
            s_phase = st.get("phase_id")
            if s_phase not in phases_by_id:
                continue
            s_order = phases_by_id[s_phase]["order"]
            for dep in st.get("predecessor_story_ids", ()):
                if dep not in stories_by_id:
                    continue
                d_phase = stories_by_id[dep].get("phase_id")
                if d_phase not in phases_by_id or d_phase == s_phase:
                    continue
                d_order = phases_by_id[d_phase]["order"]
                if d_order > s_order and d_phase not in phase_ancestors.get(s_phase, set()):
                    collector.add(
                        "invalid_phase_order",
                        "malformed",
                        "phase_order",
                        f"stories.{sid}.predecessor_story_ids",
                        f"Story {sid} (phase {s_phase}, order {s_order}) cannot depend on later-phase story {dep} (phase {d_phase}, order {d_order}).",
                        exit_code=2,
                    )

        story_ids_list = list(stories_by_id.keys())
        for idx, sid_a in enumerate(story_ids_list):
            paths_a = [p for p in (_is_safe_path(x) for x in stories_by_id[sid_a].get("write_paths", ())) if p is not None]
            if not paths_a:
                continue
            for sid_b in story_ids_list[idx + 1:]:
                if sid_a in story_ancestors.get(sid_b, set()) or sid_b in story_ancestors.get(sid_a, set()):
                    continue
                paths_b = [p for p in (_is_safe_path(x) for x in stories_by_id[sid_b].get("write_paths", ())) if p is not None]
                for pa in paths_a:
                    for pb in paths_b:
                        if _paths_overlap(pa, pb):
                            collector.add(
                                "conflicting_writer",
                                "policy_refusal",
                                "concurrent_writer_isolation",
                                f"stories.{sid_a},{sid_b}",
                                f"Unordered stories {sid_a} and {sid_b} have overlapping write_paths ({pa} vs {pb}).",
                                affected_work=[sid_a, sid_b],
                                exit_code=3,
                            )

        # Cross-check predecessor_output inputs against declared story dependencies & outputs.
        for sid, st in stories_by_id.items():
            ancestors = story_ancestors.get(sid, set())
            for inp_idx, inp in enumerate(st.get("inputs", ())):
                if type(inp) is not dict or inp.get("kind") != "predecessor_output":
                    continue
                pred_id = inp.get("predecessor_story_id")
                if not _is_ident(pred_id) or pred_id not in stories_by_id:
                    collector.add(
                        "invalid_predecessor_input",
                        "malformed",
                        "predecessor_output_binding",
                        f"stories.{sid}.inputs[{inp_idx}].predecessor_story_id",
                        f"Story {sid} references unknown predecessor story {pred_id!r}.",
                        affected_work=[sid],
                        exit_code=2,
                    )
                elif pred_id not in ancestors:
                    collector.add(
                        "invalid_predecessor_input",
                        "policy_refusal",
                        "predecessor_output_binding",
                        f"stories.{sid}.inputs[{inp_idx}].predecessor_story_id",
                        f"Story {sid} consumes predecessor_output from {pred_id!r} without depending on it.",
                        affected_work=[sid, pred_id],
                        exit_code=3,
                    )
                elif _is_nonempty_str(inp.get("output_name")):
                    pred_outputs = stories_by_id[pred_id].get("expected_outputs") or ()
                    if inp["output_name"] not in pred_outputs:
                        collector.add(
                            "invalid_predecessor_input",
                            "policy_refusal",
                            "predecessor_output_binding",
                            f"stories.{sid}.inputs[{inp_idx}].output_name",
                            f"Story {sid} references output {inp['output_name']!r} not declared in {pred_id}.expected_outputs.",
                            affected_work=[sid, pred_id],
                            exit_code=3,
                        )

    # Baseline plan
    baseline = plan["baseline_plan"]
    if policy_ok and policy["baseline_required"]:
        if baseline is None:
            collector.add("missing_baseline_plan", "policy_refusal", "baseline", "baseline_plan", "policy_snapshot.baseline_required is true, so baseline_plan is required.", exit_code=3)
        elif _check_closed(
            collector,
            baseline,
            (
                "obligation_id",
                "profile_id",
                "profile_sha256",
                "role",
                "capability",
                "write_paths",
                "permitted_effects",
                "budget_handoffs",
                "oracle_ref",
                "oracle_sha256",
                "expected_observation",
                "check_id",
            ),
            "baseline_plan",
        ):
            if not _is_ident(baseline["obligation_id"]):
                collector.add("invalid_identifier", "malformed", "identifier", "baseline_plan.obligation_id", "Invalid baseline obligation_id.", exit_code=2)
            if baseline["role"] != "qa":
                collector.add("invalid_baseline", "policy_refusal", "baseline", "baseline_plan.role", "baseline_plan role must be 'qa'.", exit_code=3)
            if baseline["capability"] != "qualify_route":
                collector.add("invalid_baseline", "policy_refusal", "baseline", "baseline_plan.capability", "baseline_plan capability must be 'qualify_route'.", exit_code=3)
            if baseline["write_paths"] != []:
                collector.add("invalid_baseline", "policy_refusal", "baseline", "baseline_plan.write_paths", "baseline_plan write_paths must be empty.", exit_code=3)
            if type(baseline["permitted_effects"]) is not list or not baseline["permitted_effects"] or not set(baseline["permitted_effects"]) <= {"read_source", "local_test"}:
                collector.add("invalid_baseline", "policy_refusal", "baseline", "baseline_plan.permitted_effects", "baseline_plan permitted_effects must be a nonempty subset of {read_source, local_test}.", exit_code=3)
            if not _is_int(baseline["budget_handoffs"], minimum=1):
                collector.add("invalid_baseline", "policy_refusal", "baseline", "baseline_plan.budget_handoffs", "baseline_plan budget_handoffs must be >= 1.", exit_code=3)
            else:
                planned_handoffs += baseline["budget_handoffs"]
            if not _is_ident(baseline["check_id"]):
                collector.add("invalid_identifier", "malformed", "identifier", "baseline_plan.check_id", "Invalid baseline check_id.", exit_code=2)
            _check_nonempty_str(collector, baseline["expected_observation"], "baseline_plan.expected_observation")
            b_oref = baseline["oracle_ref"]
            b_osha = baseline["oracle_sha256"]
            if b_oref is not None and _is_safe_path(b_oref) is None:
                collector.add("invalid_scope", "malformed", "safe_path", "baseline_plan.oracle_ref", f"Unsafe baseline oracle_ref: {b_oref!r}.", exit_code=2)
            if b_osha is not None and not _is_sha256(b_osha):
                collector.add("invalid_contract", "malformed", "sha256", "baseline_plan.oracle_sha256", "baseline_plan.oracle_sha256 must be a 64-hex SHA-256 or null.", exit_code=2)
            if for_admission and (not _is_nonempty_str(b_oref) or not _is_sha256(b_osha)):
                collector.add("missing_oracle", "unanswered_question", "oracle_required", "baseline_plan", "Baseline plan requires oracle_ref and oracle_sha256 for admission.", exit_code=3)
            bpid = baseline["profile_id"]
            if bpid not in profiles:
                if bpid not in collector.unavailable_profiles:
                    collector.unavailable_profiles.append(bpid)
                collector.add("unavailable_route", "unavailable_capability", "profile_binding", "baseline_plan.profile_id", f"Baseline profile {bpid!r} is missing.", exit_code=3)
            else:
                bprof = profiles[bpid]
                bound_profile_ids.add(bpid)
                if baseline["profile_sha256"] != bprof["profile_sha256"]:
                    collector.add("profile_digest_mismatch", "unavailable_capability", "profile_digest", "baseline_plan.profile_sha256", "Baseline profile digest mismatch.", exit_code=3)
                if not bprof["qualified"] or bprof["role"] != "qa" or "qualify_route" not in bprof["capabilities"]:
                    collector.add("unavailable_route", "unavailable_capability", "baseline_profile", "baseline_plan.profile_id", f"Baseline profile {bpid!r} must be a qualified QA profile with qualify_route.", exit_code=3)
                if trusted_profiles is not None:
                    _check_trusted_profile(collector, bpid, bprof, trusted_profiles, [baseline["obligation_id"]])
    elif policy_ok and not policy["baseline_required"]:
        if not _is_nonempty_str(policy["baseline_exemption_reason"]):
            collector.add("missing_baseline_exemption", "policy_refusal", "baseline", "policy_snapshot.baseline_exemption_reason", "Nonempty baseline_exemption_reason is required when baseline_required is false.", exit_code=3)

    # Obligations
    obligations_by_id: dict[str, dict[str, Any]] = {}
    if type(plan["obligations"]) is not list or not plan["obligations"]:
        collector.add("invalid_contract", "malformed", "obligations", "obligations", "At least one obligation is required.", exit_code=2)
    else:
        for i, ob in enumerate(plan["obligations"]):
            fields = (
                "obligation_id",
                "criterion_id",
                "owning_scope",
                "role",
                "producer",
                "purpose",
                "gate_stage",
                "expected_observation",
                "check_id",
                "profile_id",
                "profile_sha256",
                "oracle_ref",
                "oracle_sha256",
                "subject_selection",
                "mandatory_evidence",
                "handoff_charge",
                "settlement_target",
                "shared_scopes",
            )
            if not _check_closed(collector, ob, fields, f"obligations[{i}]"):
                continue
            oid = ob["obligation_id"]
            if not _is_ident(oid) or oid in obligations_by_id:
                collector.add("invalid_identifier", "malformed", "uniqueness", f"obligations[{i}].obligation_id", f"Duplicate or invalid obligation_id: {oid!r}.", exit_code=2)
            else:
                obligations_by_id[oid] = ob
            if ob["criterion_id"] not in selected_set:
                collector.add("unknown_criterion", "malformed", "obligation_criterion", f"obligations.{oid}.criterion_id", f"Obligation {oid} references non-selected criterion {ob['criterion_id']!r}.", exit_code=2)
            if not _is_ident(ob["owning_scope"]):
                collector.add("invalid_identifier", "malformed", "identifier", f"obligations.{oid}.owning_scope", "Invalid owning_scope.", exit_code=2)
            if ob["role"] not in ROLES:
                collector.add("invalid_role", "malformed", "role", f"obligations.{oid}.role", f"Invalid role {ob['role']!r}.", exit_code=2)
            _check_nonempty_str(collector, ob["producer"], f"obligations.{oid}.producer")
            if ob["purpose"] not in _PURPOSES:
                collector.add("unsupported_capability", "malformed", "purpose", f"obligations.{oid}.purpose", f"Invalid obligation purpose {ob['purpose']!r}.", exit_code=2)
            if ob["gate_stage"] not in _GATE_STAGES:
                collector.add("invalid_contract", "malformed", "gate_stage", f"obligations.{oid}.gate_stage", f"Invalid gate_stage {ob['gate_stage']!r}.", exit_code=2)
            _check_nonempty_str(collector, ob["expected_observation"], f"obligations.{oid}.expected_observation")
            if not _is_ident(ob["check_id"]):
                collector.add("invalid_identifier", "malformed", "identifier", f"obligations.{oid}.check_id", "Invalid check_id.", exit_code=2)
            if ob["subject_selection"] not in _SUBJECT_SELECTIONS:
                collector.add("invalid_contract", "malformed", "subject_selection", f"obligations.{oid}.subject_selection", f"Invalid subject_selection {ob['subject_selection']!r}.", exit_code=2)
            _check_string_list(collector, ob["mandatory_evidence"], f"obligations.{oid}.mandatory_evidence", allow_empty=False)
            if not _is_int(ob["handoff_charge"], minimum=0):
                collector.add("invalid_budget", "malformed", "budget_type", f"obligations.{oid}.handoff_charge", "handoff_charge must be a nonnegative integer.", exit_code=2)
            else:
                planned_handoffs += ob["handoff_charge"]
            if ob["settlement_target"] is None:
                if ob["gate_stage"] == "story":
                    collector.add("invalid_contract", "malformed", "nonempty_string", f"obligations.{oid}.settlement_target", "Story obligations require a non-empty settlement_target.", exit_code=2)
            else:
                _check_nonempty_str(collector, ob["settlement_target"], f"obligations.{oid}.settlement_target")
            _check_id_list(collector, ob["shared_scopes"], f"obligations.{oid}.shared_scopes", allow_empty=True)

            oref = ob["oracle_ref"]
            osha = ob["oracle_sha256"]
            if oref is not None and _is_safe_path(oref) is None:
                collector.add("invalid_scope", "malformed", "safe_path", f"obligations.{oid}.oracle_ref", f"Unsafe oracle_ref: {oref!r}.", exit_code=2)
            if osha is not None and not _is_sha256(osha):
                collector.add("invalid_contract", "malformed", "sha256", f"obligations.{oid}.oracle_sha256", "oracle_sha256 must be a 64-hex SHA-256 or null.", exit_code=2)
            if for_admission and (not _is_nonempty_str(oref) or not _is_sha256(osha)):
                collector.add("missing_oracle", "unanswered_question", "oracle_required", f"obligations.{oid}", f"Obligation {oid} requires oracle_ref and oracle_sha256 for admission.", affected_work=[oid, ob["owning_scope"]], exit_code=3)

            opid = ob["profile_id"]
            if opid not in profiles:
                if opid not in collector.unavailable_profiles:
                    collector.unavailable_profiles.append(opid)
                collector.add("unavailable_route", "unavailable_capability", "profile_binding", f"obligations.{oid}.profile_id", f"Obligation {oid} binds unknown profile {opid!r}.", affected_work=[oid, ob["owning_scope"]], exit_code=3)
            else:
                oprof = profiles[opid]
                bound_profile_ids.add(opid)
                if ob["profile_sha256"] != oprof["profile_sha256"]:
                    collector.add("profile_digest_mismatch", "unavailable_capability", "profile_digest", f"obligations.{oid}.profile_sha256", f"Obligation {oid} profile digest does not match {opid!r}.", affected_work=[oid], exit_code=3)
                if not oprof["qualified"]:
                    if opid not in collector.unavailable_profiles:
                        collector.unavailable_profiles.append(opid)
                    collector.add("unavailable_route", "unavailable_capability", "profile_qualified", f"obligations.{oid}.profile_id", f"Profile {opid!r} bound by obligation {oid} is not qualified.", affected_work=[oid], exit_code=3)
                if oprof["role"] != ob["role"]:
                    collector.add("unavailable_route", "unavailable_capability", "profile_role", f"obligations.{oid}.role", f"Obligation {oid} role {ob['role']!r} does not match profile {opid!r} role {oprof['role']!r}.", affected_work=[oid], exit_code=3)
                if ob["purpose"] not in oprof["capabilities"]:
                    collector.add("unavailable_route", "unavailable_capability", "profile_capability", f"obligations.{oid}.purpose", f"Profile {opid!r} lacks capability for obligation purpose {ob['purpose']!r}.", affected_work=[oid], exit_code=3)
                if trusted_profiles is not None:
                    _check_trusted_profile(collector, opid, oprof, trusted_profiles, [oid, ob["owning_scope"]])

    # Rule 8: Mandatory roles, integration checks, single-story sharing, and cross-story substitution guard
    if obligations_by_id and stories_by_id:
        single_story = len(stories_by_id) == 1
        allow_shared = policy_ok and bool(policy.get("allow_shared_single_story_check"))

        def ob_scopes(ob: dict[str, Any]) -> set[str]:
            return {ob["owning_scope"]} | set(ob.get("shared_scopes", ()))

        for oid, ob in obligations_by_id.items():
            shared = set(ob.get("shared_scopes", ()))
            if shared:
                has_story = bool(shared & set(stories_by_id))
                has_feature = bool(shared & set(features_by_id))
                if has_story and has_feature and not (single_story and allow_shared):
                    collector.add(
                        "invalid_shared_scope",
                        "policy_refusal",
                        "single_story_sharing",
                        f"obligations.{oid}.shared_scopes",
                        f"Obligation {oid} cannot share story and integration scopes unless single-story sharing is allowed by policy.",
                        affected_work=sorted(shared),
                        exit_code=3,
                    )

        for sid in stories_by_id:
            s_obs = [ob for ob in obligations_by_id.values() if sid in ob_scopes(ob)]
            has_review = any(ob["role"] == "review" and ob["purpose"] == "review_candidate" for ob in s_obs)
            has_qa = any(ob["role"] == "qa" and ob["purpose"] == "verify_candidate" for ob in s_obs)
            has_cont = any(ob["role"] == "manager" and ob["purpose"] == "prove_continuity" for ob in s_obs)
            if not has_review:
                collector.add("missing_independent_review", "policy_refusal", "mandatory_roles", f"stories.{sid}", f"Story {sid} is missing an independent review_candidate obligation.", affected_work=[sid], exit_code=3)
            if not has_qa:
                collector.add("missing_independent_qa", "policy_refusal", "mandatory_roles", f"stories.{sid}", f"Story {sid} is missing an independent verify_candidate QA obligation.", affected_work=[sid], exit_code=3)
            if not has_cont:
                collector.add("missing_continuity", "policy_refusal", "mandatory_roles", f"stories.{sid}", f"Story {sid} is missing a prove_continuity obligation.", affected_work=[sid], exit_code=3)

        selected_features = {
            fid
            for fid, feat in features_by_id.items()
            if (set(feat.get("criterion_ids", ())) & selected_set)
            or any(fid in st.get("feature_ids", ()) for st in stories_by_id.values())
        }
        for fid in selected_features:
            feat = features_by_id[fid]
            if not feat.get("integrated_check_required"):
                continue
            f_stories = [sid for sid, st in stories_by_id.items() if fid in st.get("feature_ids", ())]
            has_integration = any(
                ob["gate_stage"] == "integration" and fid in ob_scopes(ob)
                for ob in obligations_by_id.values()
            )
            has_shared_single = (
                single_story
                and allow_shared
                and len(f_stories) == 1
                and any(
                    ob["gate_stage"] in ("story", "integration")
                    and f_stories[0] in set(ob.get("shared_scopes", ()))
                    and fid in set(ob.get("shared_scopes", ()))
                    for ob in obligations_by_id.values()
                )
            )
            if not (has_integration or has_shared_single):
                collector.add(
                    "missing_integration_check",
                    "policy_refusal",
                    "integration_check",
                    f"features.{fid}",
                    f"Feature {fid} requires an integration gate_stage obligation on an integrated subject.",
                    affected_work=[fid, *f_stories],
                    exit_code=3,
                )

        # Cross-story criteria cannot be satisfied solely by story-stage obligations
        stories_per_feature: dict[str, int] = {
            fid: sum(1 for st in stories_by_id.values() if fid in st.get("feature_ids", ()))
            for fid in features_by_id
        }
        for cid in selected_ids:
            c_obs = [ob for ob in obligations_by_id.values() if ob["criterion_id"] == cid]
            if not c_obs:
                collector.add("uncovered_criterion", "policy_refusal", "criterion_coverage", f"criteria.{cid}", f"Selected criterion {cid} has no verification obligation.", affected_work=[cid], exit_code=3)
                continue
            owning_features = [fid for fid, feat in features_by_id.items() if cid in feat.get("criterion_ids", ())]
            story_refs = sum(1 for st in stories_by_id.values() if cid in st.get("criterion_ids", ()))
            is_cross_story = any(stories_per_feature.get(fid, 0) >= 2 for fid in owning_features) or story_refs >= 2
            if is_cross_story:
                if not any(ob["gate_stage"] in ("integration", "pre-merge", "release") for ob in c_obs):
                    collector.add(
                        "component_check_substitution",
                        "policy_refusal",
                        "cross_story_verification",
                        f"criteria.{cid}",
                        f"Cross-story criterion {cid} cannot be satisfied solely by story-level checks.",
                        affected_work=[cid, *owning_features],
                        exit_code=3,
                    )

        if policy_ok and policy.get("release_check_required"):
            if not any(ob["gate_stage"] == "release" and ob["purpose"] == "verify_release" for ob in obligations_by_id.values()):
                collector.add(
                    "missing_release_check",
                    "policy_refusal",
                    "release_gate",
                    "policy_snapshot.release_check_required",
                    "policy_snapshot.release_check_required is true, so a release verify_release obligation is required.",
                    exit_code=3,
                )

    # Rule 11: Budget ceilings and unenforceable dimensions
    if limits_ok:
        max_h = limits.get("max_handoffs")
        if max_h is not None and planned_handoffs > max_h:
            collector.add(
                "budget_exceeded",
                "policy_refusal",
                "max_handoffs",
                "limits.max_handoffs",
                f"Planned handoffs ({planned_handoffs}) exceed limits.max_handoffs ({max_h}).",
                exit_code=3,
            )
        bound_qualified = [
            profiles[pid]
            for pid in sorted(bound_profile_ids)
            if pid in profiles and profiles[pid].get("qualified") is True
        ]
        for dim in UNENFORCEABLE_BUDGET_DIMENSIONS:
            if limits.get(dim) is not None:
                if not bound_qualified or any(
                    prof.get("budget_enforcement", {}).get(dim) != "enforced"
                    for prof in bound_qualified
                ):
                    collector.add(
                        "unenforceable_budget_cap",
                        "policy_refusal",
                        "budget_enforcement",
                        f"limits.{dim}",
                        f"Budget cap limits.{dim} cannot be enforced by all bound qualified profiles.",
                        exit_code=3,
                    )

    # Unresolved questions
    question_ids: set[str] = set()
    unresolved_q_ids: list[str] = []
    if type(plan["unresolved_questions"]) is not list:
        collector.add("invalid_contract", "malformed", "field_type", "unresolved_questions", "unresolved_questions must be a list.", exit_code=2)
    else:
        for i, q in enumerate(plan["unresolved_questions"]):
            if _check_closed(
                collector,
                q,
                ("question_id", "question", "decision_owner", "blocked_scope", "kind", "resolved", "answer", "answer_ref"),
                f"unresolved_questions[{i}]",
            ):
                qid = q["question_id"]
                if not _is_ident(qid) or qid in question_ids:
                    collector.add("invalid_identifier", "malformed", "uniqueness", f"unresolved_questions[{i}].question_id", f"Duplicate or invalid question_id: {qid!r}.", exit_code=2)
                else:
                    question_ids.add(qid)
                _check_nonempty_str(collector, q["question"], f"unresolved_questions[{i}].question")
                _check_nonempty_str(collector, q["decision_owner"], f"unresolved_questions[{i}].decision_owner")
                _check_nonempty_str(collector, q["blocked_scope"], f"unresolved_questions[{i}].blocked_scope")
                if q["kind"] not in _QUESTION_KINDS:
                    collector.add("invalid_contract", "malformed", "question_kind", f"unresolved_questions[{i}].kind", f"Invalid question kind {q['kind']!r}.", exit_code=2)
                if type(q["resolved"]) is not bool:
                    collector.add("invalid_contract", "malformed", "field_type", f"unresolved_questions[{i}].resolved", "resolved must be boolean.", exit_code=2)
                elif q["resolved"]:
                    if not _is_nonempty_str(q["answer"]) or not _is_nonempty_str(q["answer_ref"]):
                        collector.add("invalid_contract", "malformed", "resolved_question", f"unresolved_questions[{i}]", f"Resolved question {qid} requires answer and answer_ref.", exit_code=2)
                else:
                    unresolved_q_ids.append(qid)
                    collector.unresolved_questions.append(qid)

    if for_admission and unresolved_q_ids:
        collector.add(
            "unresolved_questions",
            "unanswered_question",
            "admission_questions",
            "unresolved_questions",
            f"Unresolved questions block admission: {unresolved_q_ids}.",
            affected_work=unresolved_q_ids,
            exit_code=3,
        )

    # Cross-section ID uniqueness check across entity namespaces
    all_id_groups = (
        ("criteria", list(criteria_by_id)),
        ("features", list(features_by_id)),
        ("modules", list(modules_by_id)),
        ("interfaces", list(interfaces_by_id)),
        ("design_decisions", list(decisions_by_id)),
        ("phases", list(phases_by_id)),
        ("stories", list(stories_by_id)),
        ("obligations", list(obligations_by_id)),
        ("questions", list(question_ids)),
        ("profiles", list(profiles)),
    )
    seen_global: dict[str, str] = {}
    for group_name, ids in all_id_groups:
        for entity_id in ids:
            if entity_id in seen_global:
                collector.add(
                    "duplicate_id",
                    "malformed",
                    "global_id_uniqueness",
                    f"{group_name}.{entity_id}",
                    f"Identifier {entity_id!r} is duplicated across {seen_global[entity_id]} and {group_name}.",
                    exit_code=2,
                )
            else:
                seen_global[entity_id] = group_name

    # Compute digests once structure checks ran
    eff_digest: str | None = None
    rev_digest: str | None = None
    try:
        eff_digest = effective_plan_digest(plan)
        rev_digest = revision_digest(plan)
    except (TypeError, ValueError):
        pass

    # History
    history = plan["history"]
    if _check_closed(collector, history, ("effective_plan_digest", "revision_digest", "recorded_at", "change_summary", "carried_obligations", "invalidated_evidence"), "history"):
        if not _is_sha256(history["effective_plan_digest"]):
            collector.add("invalid_contract", "malformed", "sha256", "history.effective_plan_digest", "history.effective_plan_digest must be a 64-hex SHA-256.", exit_code=2)
        elif eff_digest is not None and not collector.diagnostics and history["effective_plan_digest"] != eff_digest:
            collector.add("digest_mismatch", "policy_refusal", "history_digest", "history.effective_plan_digest", "history.effective_plan_digest does not match computed effective_plan_digest.", exit_code=3)
        if history["revision_digest"] is not None:
            if not _is_sha256(history["revision_digest"]):
                collector.add("invalid_contract", "malformed", "sha256", "history.revision_digest", "history.revision_digest must be a 64-hex SHA-256 or null.", exit_code=2)
            elif rev_digest is not None and not collector.diagnostics and history["revision_digest"] != rev_digest:
                collector.add("digest_mismatch", "policy_refusal", "history_digest", "history.revision_digest", "history.revision_digest does not match computed revision_digest.", exit_code=3)
        _check_nonempty_str(collector, history["recorded_at"], "history.recorded_at")
        _check_nonempty_str(collector, history["change_summary"], "history.change_summary")
        _check_string_list(collector, history["carried_obligations"], "history.carried_obligations")
        _check_string_list(collector, history["invalidated_evidence"], "history.invalidated_evidence")

    # Rule 13: Authority checks
    approvals = plan["approvals"]
    init_id = plan["initiative_id"] if _is_ident(plan["initiative_id"]) else ""
    owner = plan["decision_owner"] if _is_nonempty_str(plan["decision_owner"]) else None
    baseline_required = bool(policy_ok and policy.get("baseline_required"))

    if _check_closed(collector, approvals, ("behavior", "implementation", "baseline", "child_approvals"), "approvals"):
        for kind in ("behavior", "implementation"):
            entry = approvals[kind]
            if entry is None:
                collector.missing_authority.append(f"missing_{kind}_authority")
            else:
                expected_scopes = {init_id, kind, f"{init_id}:{kind}", "initiative"} if init_id else None
                _validate_approval_entry(
                    collector,
                    entry,
                    f"approvals.{kind}",
                    expected_digest=eff_digest,
                    expected_owner=owner,
                    expected_scopes=expected_scopes,
                    require_baseline_digest=baseline_required,
                    verified_baseline_digest=verified_baseline_digest,
                )
        base_entry = approvals["baseline"]
        if base_entry is not None:
            b_scopes = {init_id, "baseline", f"{init_id}:baseline", "initiative"} if init_id else set()
            if type(baseline) is dict and _is_ident(baseline.get("obligation_id")):
                b_scopes.add(baseline["obligation_id"])
            _validate_approval_entry(
                collector,
                base_entry,
                "approvals.baseline",
                expected_digest=eff_digest,
                expected_owner=owner,
                expected_scopes=b_scopes or None,
                require_baseline_digest=baseline_required,
                verified_baseline_digest=verified_baseline_digest,
            )
        if type(approvals["child_approvals"]) is not dict:
            collector.add("invalid_contract", "malformed", "field_type", "approvals.child_approvals", "child_approvals must be a map.", exit_code=2)
        else:
            for sid, ca in approvals["child_approvals"].items():
                if sid not in stories_by_id:
                    collector.add("unknown_story", "malformed", "child_approvals", f"approvals.child_approvals.{sid}", f"Child approval references unknown story {sid!r}.", exit_code=2)
                    continue
                if not _check_closed(collector, ca, ("behavior", "implementation", "resolved_base_commit", "child_behavior_digest"), f"approvals.child_approvals.{sid}"):
                    continue
                if not _is_commit(ca["resolved_base_commit"]):
                    collector.add("invalid_source", "malformed", "base_commit", f"approvals.child_approvals.{sid}.resolved_base_commit", "resolved_base_commit must be a 40/64-hex commit.", exit_code=2)
                if not _is_sha256(ca["child_behavior_digest"]):
                    collector.add("invalid_contract", "malformed", "sha256", f"approvals.child_approvals.{sid}.child_behavior_digest", "child_behavior_digest must be a 64-hex SHA-256.", exit_code=2)
                child_digest = ca["child_behavior_digest"] if _is_sha256(ca["child_behavior_digest"]) else None
                for kind in ("behavior", "implementation"):
                    ce = ca[kind]
                    if ce is not None:
                        _validate_approval_entry(
                            collector,
                            ce,
                            f"approvals.child_approvals.{sid}.{kind}",
                            expected_digest=child_digest,
                            expected_owner=None,
                            expected_scopes=None,
                            require_baseline_digest=False,
                            verified_baseline_digest=None,
                        )

    has_blocking_invalid = any(
        d["category"] in ("malformed", "unavailable_capability", "policy_refusal", "authority")
        for d in collector.diagnostics
    )
    has_missing_oracle = any(d["code"] == "missing_oracle" for d in collector.diagnostics)
    has_draft_oracle = any(
        type(ob) is dict and (not _is_nonempty_str(ob.get("oracle_ref")) or not _is_sha256(ob.get("oracle_sha256")))
        for ob in (plan["obligations"] if type(plan["obligations"]) is list else ())
    ) or (
        policy_ok
        and policy.get("baseline_required")
        and type(baseline) is dict
        and (not _is_nonempty_str(baseline.get("oracle_ref")) or not _is_sha256(baseline.get("oracle_sha256")))
    )

    if has_blocking_invalid:
        state = "invalid"
        valid = False
    elif unresolved_q_ids or has_missing_oracle or has_draft_oracle:
        state = "draft"
        valid = not (for_admission and (unresolved_q_ids or has_missing_oracle or has_draft_oracle))
    elif collector.missing_authority:
        state = "awaiting_approval"
        valid = True
    else:
        state = "ready"
        valid = True

    return {
        "valid": valid,
        "effective_plan_digest": eff_digest,
        "revision_digest": rev_digest,
        "state": state,
        "diagnostics": collector.diagnostics,
        "missing_authority": collector.missing_authority,
        "unresolved_questions": collector.unresolved_questions,
        "unavailable_profiles": collector.unavailable_profiles,
    }


__all__ = [
    "CANDIDATE_SCHEMA",
    "DECISION_SCHEMA",
    "DEFAULT_INITIATIVE_LIMITS",
    "INITIATIVE_DISABLED_ENV",
    "KNOWN_INITIATIVE_PROFILES",
    "PLAN_SCHEMA",
    "PROMPT_OVERRIDE_RE",
    "STATUS_SCHEMA",
    "UNENFORCEABLE_BUDGET_DIMENSIONS",
    "effective_plan_digest",
    "initiative_starts_enabled",
    "profile_digest",
    "revision_digest",
    "validate_initiative_plan",
    "with_computed_digests",
]
