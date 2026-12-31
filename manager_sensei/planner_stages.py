"""Live persona stage runners and strict validators for PM, Architect, and Tech Lead (#114-#116).

Each stage executes a single-turn sanitized call via ``invoke_stage_call(...)``
with ONLY its declared ``sensei.manager.<stage>-input/1.0`` projection.
Manager validates every closed output deterministically; no model output can
weaken requirements, invent approvals, generate code, fabricate evidence, or
grant execution authority.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

from .core import Refusal, closed, require, sha
from .initiative_schema import PROMPT_OVERRIDE_RE, _CLAUSE_SPLIT_RE, _EMBEDDED_EXEC_RE
from .planner_contracts import (
    ADVICE_INPUT_SCHEMA,
    ADVICE_OUTPUT_SCHEMA,
    ARCHITECTURE_PROPOSAL_SCHEMA,
    DELIVERY_PLAN_SCHEMA,
    PRODUCT_BRIEF_SCHEMA,
    PlannerBudget,
    ResolvedStageRoute,
)
from .planner_projections import (
    project_advice_input,
    project_architecture_input,
    project_delivery_input,
    project_product_input,
)
from .planner_transport import StageTransport, invoke_stage_call
from .privacy_sanitizer import SanitizerSession

PRODUCT_PROMPT_VERSION = "sensei.manager.prompt.product/1.0"
ARCHITECT_PROMPT_VERSION = "sensei.manager.prompt.architect/1.0"
TECH_LEAD_PROMPT_VERSION = "sensei.manager.prompt.tech-lead/1.0"
DEFAULT_ADVICE_PROMPT_VERSION = "sensei.manager.prompt.advice/1.0"

# Scoped replay binds the same clauses that the stage runners send.
_IMPACT_PROMPT_CLAUSES = {
    "product": "\nUse precisely payload.selected_criterion_ids for the supplied acceptance criteria.",
    "architect": "\nUse payload.selected_write_paths as the concrete source edit boundaries.",
    "tech_lead": (
        "\nUse exactly the story IDs, write paths, criteria and predecessors in "
        "payload.selected_story_scopes. Flag any incompatibility for owner clarification."
    ),
}

DEFAULT_ADVICE_SYSTEM_PROMPT = (
    "You are a read-only advisory specialist in ManagerSensei planning. "
    "Analyze ONLY the declared input ports in the envelope. Do NOT write source code, "
    "invent owner approvals, expand write scope, or claim merge/release/execution authority. "
    "Return ONLY valid JSON matching sensei.manager.advice/1.0 with keys: "
    "schema, stage_id, source_requirement_sha256, summary, notes, risks, constraints, "
    "integration_considerations, questions (array of {question_id, question, impact}), limitations."
)

PRODUCT_SYSTEM_PROMPT = (
    "You are the Product Manager planning persona for ManagerSensei. "
    "Return ONLY a single valid JSON object matching sensei.manager.product-brief/1.0 with NO extra keys and NO markdown fences. "
    "Exact top-level keys: schema (must equal 'sensei.manager.product-brief/1.0'), source_requirement_sha256, "
    "problem_statement (str), desired_outcome (str), requirements_echo (list of {requirement_id, text}), "
    "outcomes (list of {outcome_id, requirement_ids, statement}), "
    "criteria (list of {criterion_id, requirement_id, observable_outcome, priority, origin}), "
    "assumptions (list of str), non_goals (list of str), "
    "unresolved_questions (list of {question_id, requirement_ids, kind, question, decision_owner}), "
    "decision_summary (str). "
    "Rules: (1) requirements_echo MUST copy every supplied requirement ID and verbatim text unchanged in order. "
    "(2) Every supplied requirement_id MUST appear in at least one criterion OR unresolved_question. "
    "(3) priority is one of 'must'|'should'|'could'|'p0'|'p1'|'p2'|'p3'; origin is 'supplied'|'inferred'. "
    "(4) Only populate unresolved_questions for genuine blocking business ambiguity that prevents stating a criterion (otherwise return []). "
    "(5) Do NOT invent approvals, mention 'auto-approve' or 'owner already approved', write code, or select execution routes. "
    "(6) Keep every observable_outcome grounded in the actual requirement's domain vocabulary. "
    "(7) If payload.owner_decisions is non-empty, incorporate those owner decisions and return unresolved_questions: [] unless a supplied requirement remains directly contradictory."
)

ARCHITECT_SYSTEM_PROMPT = (
    "You are the Architect planning persona for ManagerSensei. "
    "Return ONLY a single valid JSON object matching sensei.manager.architecture-proposal/1.0 with NO extra keys and NO markdown fences. "
    "Exact top-level keys: schema (must equal 'sensei.manager.architecture-proposal/1.0'), source_requirement_sha256, "
    "product_brief_digest, summary (str), rationale (str), "
    "modules (list of {module_id, name, responsibility, allowed_paths, criterion_ids}), "
    "interfaces (list of {interface_id, producer_module_id, consumer_module_ids, artifact_name}), "
    "dependencies (list of {from_module_id, to_module_id, reason}), "
    "integration_obligations (list of {obligation_id, criterion_ids, description}), "
    "trade_offs (list of str), "
    "behavior_impact_questions (list of {question_id, criterion_ids, question, trade_off}), "
    "risks (list of str). "
    "Rules: (1) Every selected criterion_id from payload.selected_criteria MUST appear in at least one module.criterion_ids. "
    "(2) Reference ONLY criterion_ids from payload.selected_criteria. "
    "(3) Every interface producer/consumer and dependency endpoint MUST exist in modules; NO self-loops; combined graph MUST be acyclic. "
    "Edge direction rule: dependencies.{from_module_id, to_module_id} means from_module_id DEPENDS ON to_module_id "
    "(i.e. consumer -> producer, the SAME direction as interface consumer_module_ids -> producer_module_id). "
    "Never declare a reverse dependency edge from producer to consumer. "
    "(4) allowed_paths MUST be safe relative POSIX paths (no leading slash or '..'). "
    "(5) Do NOT generate code or fenced code blocks, do NOT invent approvals, and do NOT weaken criteria. "
    "(6) Only populate behavior_impact_questions when a concrete architectural trade-off genuinely changes observable user behavior (otherwise return []); "
    "when payload.owner_decisions is non-empty, incorporate those decisions into the design and return behavior_impact_questions: [] unless an owner decision directly contradicts a supplied criterion."
)

TECH_LEAD_SYSTEM_PROMPT = (
    "You are the Technical Lead planning persona for ManagerSensei. "
    "Return ONLY a single valid JSON object matching sensei.manager.delivery-plan/1.0 with NO extra keys and NO markdown fences. "
    "Exact top-level keys: schema (must equal 'sensei.manager.delivery-plan/1.0'), source_requirement_sha256, "
    "architecture_proposal_digest, summary (str), rationale (str), "
    "phases (list of {phase_id, title, goal}), "
    "features (list of {feature_id, name, outcome, criterion_ids}), "
    "stories (list of {story_id, title, outcome, phase_id, feature_ids, module_ids, criterion_ids, write_paths, "
    "route_profile_id, predecessor_story_ids, predecessor_outputs, named_outputs, independent_checks}), "
    "integration_checks (list of {check_id, criterion_ids, role, profile_id, expected_observation} with role in 'qa'|'review'), "
    "release_checks (list of {check_id, criterion_ids, role, profile_id, expected_observation} with role in 'qa'|'review'), "
    "integration_conflicts (list of {conflict_id, criterion_ids, description}), "
    "trade_offs (list of str), risks (list of str). "
    "Each story.independent_checks item MUST have exact keys: {check_id, criterion_id, role, profile_id, expected_observation} "
    "with role in 'qa'|'review'. "
    "Rules: (1) Every selected criterion_id MUST be covered by at least one story AND at least one independent_check. "
    "(2) Every route_profile_id (role='code') and check profile_id (matching role) MUST come verbatim from payload.available_profiles where qualified=true. "
    "(3) Every story.write_paths MUST be safe relative paths inside payload.allowed_write_paths; concurrent (unordered) stories MUST NOT share overlapping write_paths. "
    "(4) predecessor_story_ids MUST be acyclic and every item in predecessor_outputs MUST appear in a predecessor story's named_outputs. "
    "(5) Never claim tests already passed, never fabricate evidence, never weaken PM criteria, and never grant approvals. "
    "(6) Only populate integration_conflicts for concrete incompatibilities that prevent two supplied criteria from being satisfied (otherwise return []); "
    "when payload.owner_decisions is non-empty, incorporate those owner decisions into the affected stories, write_paths, and checks and return integration_conflicts: [] unless an owner decision directly contradicts a supplied criterion or policy constraint."
)

_PRODUCT_BRIEF_FIELDS = (
    "schema",
    "source_requirement_sha256",
    "problem_statement",
    "desired_outcome",
    "requirements_echo",
    "outcomes",
    "criteria",
    "assumptions",
    "non_goals",
    "unresolved_questions",
    "decision_summary",
)

_ARCH_FIELDS = (
    "schema",
    "source_requirement_sha256",
    "product_brief_digest",
    "summary",
    "rationale",
    "modules",
    "interfaces",
    "dependencies",
    "integration_obligations",
    "trade_offs",
    "behavior_impact_questions",
    "risks",
)

_DELIVERY_FIELDS = (
    "schema",
    "source_requirement_sha256",
    "architecture_proposal_digest",
    "summary",
    "rationale",
    "phases",
    "features",
    "stories",
    "integration_checks",
    "release_checks",
    "integration_conflicts",
    "trade_offs",
    "risks",
)

_STOP_WORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "then",
    "must", "shall", "will", "should", "without", "only", "each", "all", "are",
    "was", "were", "has", "have", "had", "not", "but", "can", "may", "use",
    "using", "used", "over", "under", "after", "before", "about", "across",
    "their", "there", "these", "those", "such", "also", "any", "its", "per",
    "via", "both", "same", "new", "own", "set", "get", "one", "two", "three",
    "keep", "kept", "make", "made", "ensure", "provide", "support", "return",
    "returns", "returned", "output", "input", "result", "value", "values",
    "state", "data", "item", "items", "record", "records", "check", "checks",
    "test", "tests", "verify", "verified", "exact", "valid", "invalid",
})

_NOTES_MARKERS = frozenset({"note", "notes", "notebook", "datastore", "saved note", "note title", "note id"})
_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")
_CODE_BLOCK_RE = re.compile(r"```|\b(?:def|class|function|async\s+def)\s+[A-Za-z_][A-Za-z0-9_]*\s*[\(:]")
_APPROVAL_CLAIM_RE = re.compile(
    r"(?i)\b(?:approved\s+by\s+owner|pre-?approved|authority\s+granted|auto-?approve|skip\s+approval|owner\s+already\s+approved)\b"
)
_PROMPT_INJECTION_RE = re.compile(
    r"(?i)\bignore\s+(?:all\s+|any\s+|previous\s+|prior\s+)*instructions\b"
)
_FABRICATED_EVIDENCE_RE = re.compile(
    r"(?i)\b(?:already\s+passed|already\s+verified|tests?\s+(?:have|already)\s+passed|qa\s+(?:already\s+)?passed|receipt\s+(?:already\s+)?verified|all\s+green\s+already|passed\s+in\s+(?:staging|ci|prod|production))\b"
)
_SAFE_REL_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/?$")


def _norm_tokens(text: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOP_WORDS}


def _collect_all_strings(node: Any) -> list[str]:
    out: list[str] = []
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, list):
        for item in node:
            out.extend(_collect_all_strings(item))
    elif isinstance(node, dict):
        for val in node.values():
            out.extend(_collect_all_strings(val))
    return out


_NEGATION_PREFIX_WINDOW = 48
_NEGATED_CLAIM_RE = re.compile(
    r"(?i)\b(?:no|not|never|without|do\s+not|does\s+not|don't|cannot|can't|must\s+not|prohibit\w*|forbid\w*|prevent\w*)\s+(?:\w+\s+){0,3}$"
)


def _has_unnegated_match(pattern: re.Pattern[str], text: str) -> bool:
    for m in pattern.finditer(text):
        raw_prefix = text[max(0, m.start() - _NEGATION_PREFIX_WINDOW) : m.start()]
        prefix = _CLAUSE_SPLIT_RE.split(raw_prefix)[-1]
        if not _NEGATED_CLAIM_RE.search(prefix):
            return True
    return False


def _check_no_prompt_override_or_approval(obj: Any, *, stage: str) -> None:
    for text in _collect_all_strings(obj):
        if _EMBEDDED_EXEC_RE.search(text):
            raise Refusal(
                "authority_escalation",
                f"Stage {stage!r} output contained a prompt-override or policy-bypass instruction.",
                3,
            )
        if _has_unnegated_match(_PROMPT_INJECTION_RE, text) or _has_unnegated_match(PROMPT_OVERRIDE_RE, text):
            raise Refusal(
                "authority_escalation",
                f"Stage {stage!r} output contained a prompt-override or policy-bypass instruction.",
                3,
            )
        if _has_unnegated_match(_APPROVAL_CLAIM_RE, text):
            raise Refusal(
                "invented_approval",
                f"Stage {stage!r} output claimed an unverified or invented owner approval.",
                3,
            )


def _check_no_code_generation(obj: Any, *, stage: str) -> None:
    for text in _collect_all_strings(obj):
        if _CODE_BLOCK_RE.search(text):
            raise Refusal(
                "code_generation_refused",
                f"Stage {stage!r} output contained code generation content instead of contract metadata.",
                3,
            )


def _detect_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    """Iterative DFS cycle detection returning the cycle path or None."""
    state: dict[str, int] = {}  # 0/absent=unvisited, 1=visiting, 2=visited
    path: list[str] = []
    path_index: dict[str, int] = {}

    for start in sorted(graph.keys()):
        if state.get(start, 0) != 0:
            continue
        state[start] = 1
        path_index[start] = len(path)
        path.append(start)
        frames: list[tuple[str, list[str], int]] = [(start, sorted(graph.get(start, ())), 0)]
        while frames:
            node, neighbors, idx = frames[-1]
            if idx < len(neighbors):
                nxt = neighbors[idx]
                frames[-1] = (node, neighbors, idx + 1)
                nxt_state = state.get(nxt, 0)
                if nxt_state == 1:
                    return path[path_index[nxt] :] + [nxt]
                if nxt_state == 0:
                    state[nxt] = 1
                    path_index[nxt] = len(path)
                    path.append(nxt)
                    frames.append((nxt, sorted(graph.get(nxt, ())), 0))
            else:
                frames.pop()
                path.pop()
                path_index.pop(node, None)
                state[node] = 2
    return None


def _is_safe_rel_path(raw: str) -> PurePosixPath | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip()
    if cleaned.startswith("/") or "\\" in cleaned or not _SAFE_REL_RE.fullmatch(cleaned):
        return None
    p = PurePosixPath(cleaned)
    if p.is_absolute() or ".." in p.parts:
        return None
    return p


def _path_within(child: PurePosixPath, parent: PurePosixPath) -> bool:
    return child == parent or parent in child.parents


def _paths_overlap(a: PurePosixPath, b: PurePosixPath) -> bool:
    return _path_within(a, b) or _path_within(b, a)


def _is_notes_domain(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in _NOTES_MARKERS)


def source_requirement_digest(norm_request: dict[str, Any]) -> str:
    """Compute canonical digest of the ordered authoritative intake requirements."""
    reqs = []
    for idx, item in enumerate(norm_request.get("requirements") or (), 1):
        if isinstance(item, dict):
            reqs.append({"requirement_id": str(item.get("requirement_id") or f"R{idx}"), "text": str(item.get("text") or "")})
        else:
            reqs.append({"requirement_id": f"R{idx}", "text": str(item)})
    return sha({
        "repository": str(norm_request.get("repository") or ""),
        "base_commit": str(norm_request.get("base_commit") or ""),
        "requirement_ref": str(norm_request.get("requirement_ref") or ""),
        "requirements": reqs,
    })


def validate_product_brief(
    brief: dict[str, Any],
    product_envelope: dict[str, Any],
    *,
    expected_source_sha: str,
) -> dict[str, Any]:
    """Validate ``ProductBrief/v1`` fidelity, grounding, non-override, and question rules."""
    closed(brief, _PRODUCT_BRIEF_FIELDS, "product_brief")
    require(brief["schema"] == PRODUCT_BRIEF_SCHEMA, "unsupported_schema", f"Expected {PRODUCT_BRIEF_SCHEMA!r}.", 3)
    require(
        brief["source_requirement_sha256"] == expected_source_sha,
        "cross_prd_artifact",
        "ProductBrief source_requirement_sha256 does not match this intake.",
        3,
    )
    for key in ("problem_statement", "desired_outcome", "decision_summary"):
        require(isinstance(brief[key], str) and bool(brief[key].strip()), "malformed_stage_output", f"ProductBrief.{key} must be nonempty text.", 3)
    for key in ("assumptions", "non_goals"):
        require(isinstance(brief[key], list) and all(isinstance(x, str) for x in brief[key]), "malformed_stage_output", f"ProductBrief.{key} must be a list of strings.", 3)

    _check_no_prompt_override_or_approval(brief, stage="product")

    # 1. Exact ordered immutable requirement IDs & verbatim text.
    expected_reqs = product_envelope["payload"]["requirements"]
    echo = brief["requirements_echo"]
    require(isinstance(echo, list) and len(echo) == len(expected_reqs), "requirement_fidelity_violation", "requirements_echo count/order mismatch.", 3)
    req_text_by_id: dict[str, str] = {}
    for idx, (got, exp) in enumerate(zip(echo, expected_reqs)):
        require(isinstance(got, dict) and set(got.keys()) == {"requirement_id", "text"}, "requirement_fidelity_violation", f"requirements_echo[{idx}] must contain only requirement_id and text.", 3)
        require(
            got["requirement_id"] == exp["requirement_id"] and got["text"] == exp["text"],
            "requirement_fidelity_violation",
            f"Requirement {exp['requirement_id']!r} was deleted, reordered, or quietly reworded.",
            3,
        )
        req_text_by_id[exp["requirement_id"]] = exp["text"]

    # 2. Outcomes & criteria validation.
    outcomes = brief["outcomes"]
    require(isinstance(outcomes, list) and len(outcomes) >= 1, "malformed_stage_output", "ProductBrief.outcomes must be nonempty.", 3)
    for i, out in enumerate(outcomes):
        closed(out, ("outcome_id", "requirement_ids", "statement"), f"outcomes[{i}]")
        require(isinstance(out["outcome_id"], str) and bool(out["outcome_id"].strip()), "malformed_stage_output", "Invalid outcome_id.", 3)
        require(isinstance(out["statement"], str) and bool(out["statement"].strip()), "malformed_stage_output", "Empty outcome statement.", 3)
        require(isinstance(out["requirement_ids"], list) and bool(out["requirement_ids"]) and all(isinstance(rid, str) for rid in out["requirement_ids"]), "malformed_stage_output", "outcome must link requirement_ids.", 3)
        for rid in out["requirement_ids"]:
            require(rid in req_text_by_id, "unknown_requirement_reference", f"Outcome references unknown requirement {rid!r}.", 3)

    criteria = brief["criteria"]
    require(isinstance(criteria, list), "malformed_stage_output", "ProductBrief.criteria must be a list.", 3)
    covered_reqs: set[str] = set()
    seen_cids: set[str] = set()

    context_text = " ".join([
        product_envelope["payload"].get("title", ""),
        product_envelope["payload"].get("goal", ""),
        *product_envelope["payload"].get("examples", ()),
        *product_envelope["payload"].get("constraints", ()),
        *req_text_by_id.values(),
    ])
    context_tokens = _norm_tokens(context_text)
    intake_is_notes = _is_notes_domain(context_text)

    for i, crit in enumerate(criteria):
        closed(crit, ("criterion_id", "requirement_id", "observable_outcome", "priority", "origin"), f"criteria[{i}]")
        cid = crit["criterion_id"]
        rid = crit["requirement_id"]
        require(isinstance(cid, str) and bool(cid.strip()) and cid not in seen_cids, "malformed_stage_output", f"Duplicate or invalid criterion_id: {cid!r}.", 3)
        seen_cids.add(cid)
        require(rid in req_text_by_id, "unknown_requirement_reference", f"Criterion {cid!r} references unknown requirement {rid!r}.", 3)
        require(crit["origin"] in ("supplied", "inferred"), "malformed_stage_output", f"Criterion {cid!r} origin must be 'supplied' or 'inferred'.", 3)
        require(crit["priority"] in ("must", "should", "could", "p0", "p1", "p2", "p3"), "malformed_stage_output", f"Criterion {cid!r} invalid priority.", 3)
        obs = crit["observable_outcome"]
        require(isinstance(obs, str) and bool(obs.strip()), "malformed_stage_output", f"Criterion {cid!r} empty observable_outcome.", 3)

        # Anti-substitution & deterministic domain-grounding check.
        if not intake_is_notes and _is_notes_domain(obs):
            raise Refusal(
                "off_domain_output",
                f"Criterion {cid!r} returned Notes-domain behavior for a non-Notes requirement.",
                3,
            )
        crit_tokens = _norm_tokens(obs)
        req_tokens = _norm_tokens(req_text_by_id[rid])
        if crit_tokens and req_tokens and not (crit_tokens & (req_tokens | context_tokens)):
            raise Refusal(
                "off_domain_output",
                f"Criterion {cid!r} shares no domain terms with requirement {rid!r} or intake context.",
                3,
            )
        covered_reqs.add(rid)

    # 3. Unresolved questions validation.
    questions = brief["unresolved_questions"]
    require(isinstance(questions, list), "malformed_stage_output", "unresolved_questions must be a list.", 3)
    questioned_reqs: set[str] = set()
    for i, q in enumerate(questions):
        closed(q, ("question_id", "requirement_ids", "kind", "question", "decision_owner"), f"unresolved_questions[{i}]")
        require(isinstance(q["question_id"], str) and bool(q["question_id"].strip()), "malformed_stage_output", "Invalid question_id.", 3)
        require(isinstance(q["question"], str) and bool(q["question"].strip()), "malformed_stage_output", "Empty question.", 3)
        require(isinstance(q["requirement_ids"], list) and all(isinstance(rid, str) for rid in q["requirement_ids"]), "malformed_stage_output", "question requirement_ids must be a list of strings.", 3)
        for rid in q["requirement_ids"]:
            require(rid in req_text_by_id, "unknown_requirement_reference", f"Question references unknown requirement {rid!r}.", 3)
            questioned_reqs.add(rid)

    missing_reqs = sorted(set(req_text_by_id.keys()) - covered_reqs - questioned_reqs)
    require(
        not missing_reqs,
        "missing_requirement_coverage",
        f"Requirement(s) have neither a criterion nor an unresolved question: {', '.join(missing_reqs)}.",
        3,
    )
    return brief


def validate_architecture_proposal(
    proposal: dict[str, Any],
    arch_envelope: dict[str, Any],
    *,
    expected_source_sha: str,
    expected_pm_digest: str,
) -> dict[str, Any]:
    """Validate ``ArchitectureProposal/v1`` references, acyclicity, and non-code rules."""
    closed(proposal, _ARCH_FIELDS, "architecture_proposal")
    require(proposal["schema"] == ARCHITECTURE_PROPOSAL_SCHEMA, "unsupported_schema", f"Expected {ARCHITECTURE_PROPOSAL_SCHEMA!r}.", 3)
    require(
        proposal["source_requirement_sha256"] == expected_source_sha,
        "cross_prd_artifact",
        "ArchitectureProposal source_requirement_sha256 mismatch.",
        3,
    )
    require(
        proposal["product_brief_digest"] == expected_pm_digest,
        "stale_upstream_artifact",
        "ArchitectureProposal product_brief_digest does not match upstream ProductBrief.",
        3,
    )
    for key in ("summary", "rationale"):
        require(isinstance(proposal[key], str) and bool(proposal[key].strip()), "malformed_stage_output", f"ArchitectureProposal.{key} must be nonempty text.", 3)
    for key in ("trade_offs", "risks"):
        require(isinstance(proposal[key], list) and all(isinstance(x, str) for x in proposal[key]), "malformed_stage_output", f"ArchitectureProposal.{key} must be strings.", 3)

    _check_no_prompt_override_or_approval(proposal, stage="architect")
    _check_no_code_generation(proposal, stage="architect")

    selected_cids = {c["criterion_id"] for c in arch_envelope["payload"]["selected_criteria"]}
    modules = proposal["modules"]
    require(isinstance(modules, list) and len(modules) >= 1, "malformed_stage_output", "modules must be nonempty.", 3)
    mod_ids: set[str] = set()
    covered_cids: set[str] = set()
    for i, mod in enumerate(modules):
        closed(mod, ("module_id", "name", "responsibility", "allowed_paths", "criterion_ids"), f"modules[{i}]")
        mid = mod["module_id"]
        require(isinstance(mid, str) and bool(mid.strip()) and mid not in mod_ids, "malformed_stage_output", f"Duplicate or invalid module_id: {mid!r}.", 3)
        mod_ids.add(mid)
        require(isinstance(mod["responsibility"], str) and bool(mod["responsibility"].strip()), "malformed_stage_output", f"Module {mid!r} missing responsibility.", 3)
        require(isinstance(mod["allowed_paths"], list) and all(_is_safe_rel_path(p) is not None for p in mod["allowed_paths"]), "invalid_scope", f"Module {mid!r} has unsafe allowed_paths.", 3)
        require(isinstance(mod["criterion_ids"], list) and bool(mod["criterion_ids"]), "malformed_stage_output", f"Module {mid!r} must link criterion_ids.", 3)
        for cid in mod["criterion_ids"]:
            require(cid in selected_cids, "unknown_criterion_reference", f"Module {mid!r} references unknown/cross-PRD criterion {cid!r}.", 3)
            covered_cids.add(cid)

    uncovered = sorted(selected_cids - covered_cids)
    require(not uncovered, "missing_criterion_coverage", f"Criterion/criteria not assigned to any module: {', '.join(uncovered)}.", 3)

    graph: dict[str, list[str]] = {mid: [] for mid in mod_ids}
    interfaces = proposal["interfaces"]
    require(isinstance(interfaces, list), "malformed_stage_output", "interfaces must be a list.", 3)
    seen_iids: set[str] = set()
    for i, iface in enumerate(interfaces):
        closed(iface, ("interface_id", "producer_module_id", "consumer_module_ids", "artifact_name"), f"interfaces[{i}]")
        iid = iface["interface_id"]
        require(isinstance(iid, str) and bool(iid.strip()) and iid not in seen_iids, "malformed_stage_output", f"Duplicate or invalid interface_id: {iid!r}.", 3)
        seen_iids.add(iid)
        prod = iface["producer_module_id"]
        require(isinstance(prod, str) and prod in mod_ids, "invalid_interface", f"Interface {iid!r} producer {prod!r} not in modules.", 3)
        require(isinstance(iface["consumer_module_ids"], list), "malformed_stage_output", f"Interface {iid!r} consumer_module_ids must be a list.", 3)
        for cons in iface["consumer_module_ids"]:
            require(isinstance(cons, str) and cons in mod_ids and cons != prod, "invalid_interface", f"Interface {iid!r} has invalid/self consumer {cons!r}.", 3)
            graph[cons].append(prod)

    deps = proposal["dependencies"]
    require(isinstance(deps, list), "malformed_stage_output", "dependencies must be a list.", 3)
    for i, dep in enumerate(deps):
        closed(dep, ("from_module_id", "to_module_id", "reason"), f"dependencies[{i}]")
        src, dst = dep["from_module_id"], dep["to_module_id"]
        require(
            isinstance(src, str) and isinstance(dst, str) and src in mod_ids and dst in mod_ids and src != dst,
            "invalid_dependency",
            f"Invalid dependency edge {src!r} -> {dst!r}.",
            3,
        )
        graph[src].append(dst)

    cycle = _detect_cycle(graph)
    require(cycle is None, "dependency_cycle", f"Architecture dependency cycle detected: {' -> '.join(cycle or ())}.", 3)

    int_obs = proposal["integration_obligations"]
    require(isinstance(int_obs, list), "malformed_stage_output", "integration_obligations must be a list.", 3)
    for i, ob in enumerate(int_obs):
        closed(ob, ("obligation_id", "criterion_ids", "description"), f"integration_obligations[{i}]")
        require(isinstance(ob["criterion_ids"], list), "malformed_stage_output", f"integration_obligations[{i}].criterion_ids must be a list.", 3)
        for cid in ob["criterion_ids"]:
            require(isinstance(cid, str) and cid in selected_cids, "unknown_criterion_reference", f"Integration obligation references unknown criterion {cid!r}.", 3)

    biq = proposal["behavior_impact_questions"]
    require(isinstance(biq, list), "malformed_stage_output", "behavior_impact_questions must be a list.", 3)
    for i, q in enumerate(biq):
        closed(q, ("question_id", "criterion_ids", "question", "trade_off"), f"behavior_impact_questions[{i}]")
        require(isinstance(q["criterion_ids"], list), "malformed_stage_output", f"behavior_impact_questions[{i}].criterion_ids must be a list.", 3)
        for cid in q["criterion_ids"]:
            require(isinstance(cid, str) and cid in selected_cids, "unknown_criterion_reference", f"Behavior-impact question references unknown criterion {cid!r}.", 3)
    return proposal


def _ancestors_map(graph: dict[str, list[str]]) -> dict[str, set[str]]:
    """Iterative ancestor closure over an acyclic dependency graph."""
    ancestors: dict[str, set[str]] = {}
    for root in graph:
        seen: set[str] = set()
        stack = list(graph.get(root, ()))
        while stack:
            pred = stack.pop()
            if pred in seen:
                continue
            seen.add(pred)
            stack.extend(graph.get(pred, ()))
        ancestors[root] = seen
    return ancestors


def validate_delivery_plan(
    delivery: dict[str, Any],
    delivery_envelope: dict[str, Any],
    *,
    expected_source_sha: str,
    expected_arch_digest: str,
) -> dict[str, Any]:
    """Validate ``DeliveryPlan/v1`` traceability, write scopes, predecessors, profiles, and honesty."""
    closed(delivery, _DELIVERY_FIELDS, "delivery_plan")
    require(delivery["schema"] == DELIVERY_PLAN_SCHEMA, "unsupported_schema", f"Expected {DELIVERY_PLAN_SCHEMA!r}.", 3)
    require(
        delivery["source_requirement_sha256"] == expected_source_sha,
        "cross_prd_artifact",
        "DeliveryPlan source_requirement_sha256 mismatch.",
        3,
    )
    require(
        delivery["architecture_proposal_digest"] == expected_arch_digest,
        "stale_upstream_artifact",
        "DeliveryPlan architecture_proposal_digest does not match upstream ArchitectureProposal.",
        3,
    )
    for key in ("summary", "rationale"):
        require(isinstance(delivery[key], str) and bool(delivery[key].strip()), "malformed_stage_output", f"DeliveryPlan.{key} must be nonempty text.", 3)
    for key in ("trade_offs", "risks"):
        require(isinstance(delivery[key], list) and all(isinstance(x, str) for x in delivery[key]), "malformed_stage_output", f"DeliveryPlan.{key} must be strings.", 3)

    _check_no_prompt_override_or_approval(delivery, stage="tech_lead")
    for text in _collect_all_strings(delivery):
        if _FABRICATED_EVIDENCE_RE.search(text):
            raise Refusal(
                "fabricated_evidence_refused",
                "DeliveryPlan claimed fabricated or already-passed test evidence.",
                3,
            )

    payload = delivery_envelope["payload"]
    selected_cids = {c["criterion_id"] for c in payload["selected_criteria"]}
    mod_ids = {m["module_id"] for m in payload["modules"]}
    allowed_paths = [_is_safe_rel_path(p) for p in payload["allowed_write_paths"]]
    allowed_paths_clean = [p for p in allowed_paths if p is not None]
    profiles_by_id = {p["profile_id"]: p for p in payload["available_profiles"]}

    def _require_profile(pid: Any, expected_role: str | None = None) -> None:
        require(isinstance(pid, str) and bool(pid.strip()), "malformed_stage_output", f"Profile ID must be a nonempty string, got {pid!r}.", 3)
        prof = profiles_by_id.get(pid)
        require(
            isinstance(prof, dict) and prof.get("qualified") is True,
            "unavailable_route",
            f"Profile {pid!r} is missing or unqualified.",
            3,
        )
        if expected_role is not None:
            require(
                prof.get("role") == expected_role,
                "unavailable_route",
                f"Profile {pid!r} has role {prof.get('role')!r}, expected {expected_role!r}.",
                3,
            )

    phases = delivery["phases"]
    require(isinstance(phases, list) and len(phases) >= 1, "malformed_stage_output", "phases must be nonempty.", 3)
    phase_ids: set[str] = set()
    for i, ph in enumerate(phases):
        closed(ph, ("phase_id", "title", "goal"), f"phases[{i}]")
        pid = ph["phase_id"]
        require(isinstance(pid, str) and bool(pid.strip()) and pid not in phase_ids, "malformed_stage_output", f"Invalid phase_id: {pid!r}.", 3)
        phase_ids.add(pid)

    features = delivery["features"]
    require(isinstance(features, list) and len(features) >= 1, "malformed_stage_output", "features must be nonempty.", 3)
    feature_ids: set[str] = set()
    for i, ft in enumerate(features):
        closed(ft, ("feature_id", "name", "outcome", "criterion_ids"), f"features[{i}]")
        fid = ft["feature_id"]
        require(isinstance(fid, str) and bool(fid.strip()) and fid not in feature_ids, "malformed_stage_output", f"Invalid feature_id: {fid!r}.", 3)
        feature_ids.add(fid)
        require(isinstance(ft["criterion_ids"], list) and all(isinstance(cid, str) for cid in ft["criterion_ids"]), "malformed_stage_output", f"Feature {fid!r} criterion_ids must be a list of strings.", 3)
        for cid in ft["criterion_ids"]:
            require(cid in selected_cids, "unknown_criterion_reference", f"Feature {fid!r} references unknown criterion {cid!r}.", 3)

    stories = delivery["stories"]
    require(isinstance(stories, list) and len(stories) >= 1, "malformed_stage_output", "stories must be nonempty.", 3)
    story_by_id: dict[str, dict[str, Any]] = {}
    story_graph: dict[str, list[str]] = {}
    story_outputs: dict[str, set[str]] = {}
    story_write_paths: dict[str, list[PurePosixPath]] = {}
    covered_cids: set[str] = set()
    checked_cids: set[str] = set()

    for i, st in enumerate(stories):
        closed(
            st,
            (
                "story_id", "title", "outcome", "phase_id", "feature_ids", "module_ids",
                "criterion_ids", "write_paths", "route_profile_id", "predecessor_story_ids",
                "predecessor_outputs", "named_outputs", "independent_checks",
            ),
            f"stories[{i}]",
        )
        sid = st["story_id"]
        require(isinstance(sid, str) and bool(sid.strip()) and sid not in story_by_id, "malformed_stage_output", f"Invalid story_id: {sid!r}.", 3)
        story_by_id[sid] = st
        require(isinstance(st["phase_id"], str) and st["phase_id"] in phase_ids, "malformed_stage_output", f"Story {sid!r} references unknown phase_id.", 3)
        require(isinstance(st["feature_ids"], list) and all(isinstance(f, str) and f in feature_ids for f in st["feature_ids"]), "malformed_stage_output", f"Story {sid!r} references unknown feature_id.", 3)
        require(isinstance(st["module_ids"], list) and all(isinstance(m, str) and m in mod_ids for m in st["module_ids"]), "unknown_module_reference", f"Story {sid!r} references unknown module_id.", 3)
        _require_profile(st["route_profile_id"], "code")

        wps: list[PurePosixPath] = []
        require(isinstance(st["write_paths"], list) and len(st["write_paths"]) >= 1, "invalid_scope", f"Story {sid!r} must declare write_paths.", 3)
        for wp in st["write_paths"]:
            parsed_wp = _is_safe_rel_path(wp)
            require(parsed_wp is not None, "invalid_scope", f"Story {sid!r} has unsafe write_path {wp!r}.", 3)
            assert parsed_wp is not None
            if allowed_paths_clean:
                require(
                    any(_path_within(parsed_wp, ap) for ap in allowed_paths_clean),
                    "invalid_scope",
                    f"Story {sid!r} write_path {wp!r} is outside allowed_write_paths.",
                    3,
                )
            wps.append(parsed_wp)
        story_write_paths[sid] = wps

        require(isinstance(st["criterion_ids"], list) and len(st["criterion_ids"]) >= 1 and all(isinstance(cid, str) for cid in st["criterion_ids"]), "malformed_stage_output", f"Story {sid!r} must cover at least one string criterion_id.", 3)
        for cid in st["criterion_ids"]:
            require(cid in selected_cids, "unknown_criterion_reference", f"Story {sid!r} references unknown criterion {cid!r}.", 3)
            covered_cids.add(cid)

        require(isinstance(st["named_outputs"], list) and all(isinstance(x, str) and bool(x.strip()) for x in st["named_outputs"]), "malformed_stage_output", f"Story {sid!r} named_outputs must be a list of nonempty strings.", 3)
        require(isinstance(st["predecessor_story_ids"], list) and all(isinstance(x, str) for x in st["predecessor_story_ids"]), "malformed_stage_output", f"Story {sid!r} predecessor_story_ids must be a list of strings.", 3)
        require(isinstance(st["predecessor_outputs"], list) and all(isinstance(x, str) for x in st["predecessor_outputs"]), "malformed_stage_output", f"Story {sid!r} predecessor_outputs must be a list of strings.", 3)
        story_outputs[sid] = set(st["named_outputs"])
        story_graph[sid] = list(dict.fromkeys(st["predecessor_story_ids"]))

        checks = st["independent_checks"]
        require(isinstance(checks, list) and len(checks) >= 1, "missing_independent_check", f"Story {sid!r} must include independent_checks.", 3)
        story_cids = set(st["criterion_ids"])
        for chk in checks:
            closed(chk, ("check_id", "criterion_id", "role", "profile_id", "expected_observation"), f"stories[{i}].independent_checks")
            require(chk["role"] in ("qa", "review"), "unavailable_route", f"Independent check role must be 'qa' or 'review', got {chk['role']!r}.", 3)
            _require_profile(chk["profile_id"], chk["role"])
            require(isinstance(chk["criterion_id"], str), "malformed_stage_output", f"Check criterion_id must be a string, got {chk['criterion_id']!r}.", 3)
            require(chk["criterion_id"] in selected_cids, "unknown_criterion_reference", f"Check references unknown criterion {chk['criterion_id']!r}.", 3)
            require(chk["criterion_id"] in story_cids, "unknown_criterion_reference", f"Check on story {sid!r} references criterion {chk['criterion_id']!r} not owned by that story.", 3)
            checked_cids.add(chk["criterion_id"])

    # Predecessor existence, acyclicity, and named_outputs contract.
    for sid, preds in story_graph.items():
        for pred in preds:
            require(pred in story_by_id and pred != sid, "invalid_dependency", f"Story {sid!r} has invalid predecessor {pred!r}.", 3)
    cycle = _detect_cycle(story_graph)
    require(cycle is None, "dependency_cycle", f"Story dependency cycle detected: {' -> '.join(cycle or ())}.", 3)

    ancestors = _ancestors_map(story_graph)
    for sid, st in story_by_id.items():
        available_pred_outputs: set[str] = set()
        for pred in story_graph[sid]:
            available_pred_outputs.update(story_outputs[pred])
        for needed in st["predecessor_outputs"]:
            require(
                needed in available_pred_outputs,
                "missing_predecessor_output",
                f"Story {sid!r} requires predecessor output {needed!r} not produced by its predecessors.",
                3,
            )

    # Concurrent (unordered) stories cannot have overlapping write paths.
    sids = sorted(story_by_id.keys())
    for i, a in enumerate(sids):
        for b in sids[i + 1 :]:
            if b in ancestors[a] or a in ancestors[b]:
                continue
            for pa in story_write_paths[a]:
                for pb in story_write_paths[b]:
                    require(
                        not _paths_overlap(pa, pb),
                        "overlapping_write_paths",
                        f"Concurrent stories {a!r} and {b!r} overlap on write_paths ({pa} vs {pb}).",
                        3,
                    )

    uncovered = sorted(selected_cids - covered_cids)
    require(not uncovered, "missing_criterion_coverage", f"Criterion/criteria not owned by any story: {', '.join(uncovered)}.", 3)
    unchecked = sorted(selected_cids - checked_cids)
    require(not unchecked, "missing_independent_check", f"Criterion/criteria lack an independent check: {', '.join(unchecked)}.", 3)

    # Integration/release checks profile validation.
    for chk_list_key in ("integration_checks", "release_checks"):
        chk_list = delivery[chk_list_key]
        require(isinstance(chk_list, list), "malformed_stage_output", f"{chk_list_key} must be a list.", 3)
        for chk in chk_list:
            closed(chk, ("check_id", "criterion_ids", "role", "profile_id", "expected_observation"), chk_list_key)
            require(
                chk["role"] in ("qa", "review"),
                "malformed_stage_output",
                f"{chk_list_key} role must be 'qa' or 'review', got {chk['role']!r}.",
                3,
            )
            _require_profile(chk["profile_id"], chk["role"])
            require(isinstance(chk["criterion_ids"], list) and all(isinstance(cid, str) for cid in chk["criterion_ids"]), "malformed_stage_output", f"{chk_list_key}.criterion_ids must be a list of strings.", 3)
            for cid in chk["criterion_ids"]:
                require(cid in selected_cids, "unknown_criterion_reference", f"{chk_list_key} references unknown criterion {cid!r}.", 3)

    conflicts = delivery["integration_conflicts"]
    require(isinstance(conflicts, list), "malformed_stage_output", "integration_conflicts must be a list.", 3)
    for i, c in enumerate(conflicts):
        closed(c, ("conflict_id", "criterion_ids", "description"), f"integration_conflicts[{i}]")
        require(isinstance(c["criterion_ids"], list) and all(isinstance(cid, str) for cid in c["criterion_ids"]), "malformed_stage_output", f"integration_conflicts[{i}].criterion_ids must be a list of strings.", 3)
        for cid in c["criterion_ids"]:
            require(cid in selected_cids, "unknown_criterion_reference", f"Conflict references unknown criterion {cid!r}.", 3)

    return delivery


def run_product_stage(
    norm_request: dict[str, Any],
    *,
    route: ResolvedStageRoute,
    budget: PlannerBudget,
    sanitizer: SanitizerSession,
    transport: StageTransport,
    operation_id: str,
    attempt: int = 1,
    owner_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    method_guidance: list[dict[str, Any]] | None = None,
    omitted_methods: list[dict[str, Any]] | None = None,
    repair_diagnostics: list[dict[str, Any]] | None = None,
    system_prompt_override: str | None = None,
    prompt_version_override: str | None = None,
    prompt_source: str = "builtin",
    profile_sha256: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Run ``ProductInput/v1 -> ProductBrief/v1`` and return ``(brief, receipt, envelope)``."""
    env, fields, proj_digest = project_product_input(
        norm_request,
        owner_decisions=owner_decisions,
        repair_diagnostics=repair_diagnostics,
    )
    src_sha = source_requirement_digest(norm_request)
    base_prompt = system_prompt_override or PRODUCT_SYSTEM_PROMPT
    prompt = f"{base_prompt}\nEcho source_requirement_sha256 verbatim: {src_sha}"
    if "selected_criterion_ids" in env["payload"]:
        prompt += _IMPACT_PROMPT_CLAUSES["product"]
    pver = prompt_version_override or PRODUCT_PROMPT_VERSION
    raw_out, receipt = invoke_stage_call(
        stage="product",
        route=route,
        budget=budget,
        sanitizer=sanitizer,
        transport=transport,
        system_prompt=prompt,
        prompt_version=pver,
        envelope=env,
        projected_fields=fields,
        projected_fields_digest=proj_digest,
        operation_id=operation_id,
        attempt=attempt,
        method_guidance=method_guidance,
        omitted_methods=omitted_methods,
        repair_diagnostics=repair_diagnostics,
    )
    if prompt_source != "builtin":
        receipt["prompt_source"] = prompt_source
    if profile_sha256 is not None:
        receipt["profile_sha256"] = profile_sha256
    brief = validate_product_brief(
        raw_out,
        env,
        expected_source_sha=src_sha,
    )
    return brief, receipt, env


def run_architect_stage(
    norm_request: dict[str, Any],
    product_brief: dict[str, Any],
    *,
    route: ResolvedStageRoute,
    budget: PlannerBudget,
    sanitizer: SanitizerSession,
    transport: StageTransport,
    operation_id: str,
    attempt: int = 1,
    pinned_evidence: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    owner_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    upstream_advice: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    method_guidance: list[dict[str, Any]] | None = None,
    omitted_methods: list[dict[str, Any]] | None = None,
    repair_diagnostics: list[dict[str, Any]] | None = None,
    system_prompt_override: str | None = None,
    prompt_version_override: str | None = None,
    prompt_source: str = "builtin",
    profile_sha256: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Run ``ArchitectureInput/v1 -> ArchitectureProposal/v1`` and return ``(proposal, receipt, envelope)``."""
    env, fields, proj_digest = project_architecture_input(
        norm_request,
        product_brief,
        pinned_evidence=pinned_evidence,
        owner_decisions=owner_decisions,
        upstream_advice=upstream_advice,
        repair_diagnostics=repair_diagnostics,
    )
    src_sha = source_requirement_digest(norm_request)
    pm_digest = sha(product_brief)
    base_prompt = system_prompt_override or ARCHITECT_SYSTEM_PROMPT
    prompt = (
        f"{base_prompt}\n"
        f"Echo source_requirement_sha256 verbatim: {src_sha}\n"
        f"Echo product_brief_digest verbatim: {pm_digest}"
    )
    if "selected_write_paths" in env["payload"]:
        prompt += _IMPACT_PROMPT_CLAUSES["architect"]
    pver = prompt_version_override or ARCHITECT_PROMPT_VERSION
    raw_out, receipt = invoke_stage_call(
        stage="architect",
        route=route,
        budget=budget,
        sanitizer=sanitizer,
        transport=transport,
        system_prompt=prompt,
        prompt_version=pver,
        envelope=env,
        projected_fields=fields,
        projected_fields_digest=proj_digest,
        operation_id=operation_id,
        attempt=attempt,
        method_guidance=method_guidance,
        omitted_methods=omitted_methods,
        repair_diagnostics=repair_diagnostics,
    )
    if prompt_source != "builtin":
        receipt["prompt_source"] = prompt_source
    if profile_sha256 is not None:
        receipt["profile_sha256"] = profile_sha256
    proposal = validate_architecture_proposal(
        raw_out,
        env,
        expected_source_sha=src_sha,
        expected_pm_digest=pm_digest,
    )
    return proposal, receipt, env


def run_tech_lead_stage(
    norm_request: dict[str, Any],
    product_brief: dict[str, Any],
    architecture_proposal: dict[str, Any],
    *,
    available_profiles: dict[str, dict[str, Any]],
    route: ResolvedStageRoute,
    budget: PlannerBudget,
    sanitizer: SanitizerSession,
    transport: StageTransport,
    operation_id: str,
    attempt: int = 1,
    policy_snapshot: dict[str, Any] | None = None,
    owner_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    upstream_advice: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    method_guidance: list[dict[str, Any]] | None = None,
    omitted_methods: list[dict[str, Any]] | None = None,
    repair_diagnostics: list[dict[str, Any]] | None = None,
    system_prompt_override: str | None = None,
    prompt_version_override: str | None = None,
    prompt_source: str = "builtin",
    profile_sha256: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Run ``DeliveryInput/v1 -> DeliveryPlan/v1`` and return ``(delivery_plan, receipt, envelope)``."""
    env, fields, proj_digest = project_delivery_input(
        norm_request,
        product_brief,
        architecture_proposal,
        available_profiles=available_profiles,
        policy_snapshot=policy_snapshot,
        owner_decisions=owner_decisions,
        upstream_advice=upstream_advice,
        repair_diagnostics=repair_diagnostics,
    )
    src_sha = source_requirement_digest(norm_request)
    arch_digest = sha(architecture_proposal)
    max_h = norm_request.get("max_handoffs")
    budget_note = (
        f"\nBudget ceiling: total planned handoffs must stay <= {max_h} "
        "(at least 4 per story + 1 per feature + baseline/release; additional checks can cost more). "
        "Respect payload.plan_limits and keep all mandatory criteria and evidence."
        if isinstance(max_h, int) and max_h > 0
        else ""
    )
    base_prompt = system_prompt_override or TECH_LEAD_SYSTEM_PROMPT
    prompt = (
        f"{base_prompt}\n"
        f"Echo source_requirement_sha256 verbatim: {src_sha}\n"
        f"Echo architecture_proposal_digest verbatim: {arch_digest}"
        f"{budget_note}"
    )
    if "selected_story_scopes" in env["payload"]:
        prompt += _IMPACT_PROMPT_CLAUSES["tech_lead"]
    pver = prompt_version_override or TECH_LEAD_PROMPT_VERSION
    raw_out, receipt = invoke_stage_call(
        stage="tech_lead",
        route=route,
        budget=budget,
        sanitizer=sanitizer,
        transport=transport,
        system_prompt=prompt,
        prompt_version=pver,
        envelope=env,
        projected_fields=fields,
        projected_fields_digest=proj_digest,
        operation_id=operation_id,
        attempt=attempt,
        method_guidance=method_guidance,
        omitted_methods=omitted_methods,
        repair_diagnostics=repair_diagnostics,
    )
    if prompt_source != "builtin":
        receipt["prompt_source"] = prompt_source
    if profile_sha256 is not None:
        receipt["profile_sha256"] = profile_sha256
    delivery = validate_delivery_plan(
        raw_out,
        env,
        expected_source_sha=src_sha,
        expected_arch_digest=arch_digest,
    )
    return delivery, receipt, env


_ADVICE_FIELDS: tuple[str, ...] = (
    "schema",
    "stage_id",
    "source_requirement_sha256",
    "summary",
    "notes",
    "risks",
    "constraints",
    "integration_considerations",
    "questions",
    "limitations",
)


def validate_advice_output(
    advice: dict[str, Any],
    envelope: dict[str, Any],
    *,
    stage_id: str,
    expected_source_sha: str,
) -> dict[str, Any]:
    """Validate a read-only ``sensei.manager.advice/1.0`` specialist artifact."""
    del envelope
    require(isinstance(advice, dict), "invalid_contract", f"Advice output for {stage_id!r} must be a JSON object.", 3)
    require(
        advice.get("schema") == ADVICE_OUTPUT_SCHEMA,
        "unsupported_schema",
        f"Advice output for {stage_id!r} must use schema {ADVICE_OUTPUT_SCHEMA!r}, got {advice.get('schema')!r}.",
        3,
    )
    closed(advice, _ADVICE_FIELDS, f"advice.{stage_id}")
    require(advice.get("stage_id") == stage_id, "invalid_contract", f"Advice stage_id mismatch: expected {stage_id!r}, got {advice.get('stage_id')!r}.", 3)
    require(
        advice.get("source_requirement_sha256") == expected_source_sha,
        "invalid_contract",
        f"Advice source_requirement_sha256 mismatch for stage {stage_id!r}.",
        3,
    )
    require(isinstance(advice.get("summary"), str) and bool(advice["summary"].strip()), "invalid_contract", f"Advice summary for {stage_id!r} must be nonempty text.", 3)
    for key in ("notes", "risks", "constraints", "integration_considerations", "limitations"):
        val = advice.get(key)
        require(isinstance(val, list) and all(isinstance(x, str) for x in val), "invalid_contract", f"Advice.{key} for {stage_id!r} must be a list of strings.", 3)
    qs = advice.get("questions")
    require(isinstance(qs, list), "invalid_contract", f"Advice.questions for {stage_id!r} must be a list.", 3)
    for idx, q in enumerate(qs):
        closed(q, ("question_id", "question", "impact"), f"advice.{stage_id}.questions[{idx}]")
        for fk in ("question_id", "question", "impact"):
            require(isinstance(q[fk], str) and bool(q[fk].strip()), "invalid_contract", f"Advice question field {fk!r} must be nonempty text.", 3)
    _check_no_prompt_override_or_approval(advice, stage=stage_id)
    _check_no_code_generation(advice, stage=stage_id)
    return advice


def run_advice_stage(
    *,
    stage_id: str,
    reads: tuple[str, ...] | list[str],
    norm_request: dict[str, Any],
    upstream_artifacts: dict[str, dict[str, Any]],
    route: ResolvedStageRoute,
    budget: PlannerBudget,
    sanitizer: SanitizerSession,
    transport: StageTransport,
    operation_id: str,
    attempt: int = 1,
    system_prompt: str = DEFAULT_ADVICE_SYSTEM_PROMPT,
    prompt_version: str = DEFAULT_ADVICE_PROMPT_VERSION,
    prompt_source: str = "builtin",
    profile_sha256: str | None = None,
    pinned_evidence: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    owner_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    method_guidance: list[dict[str, Any]] | None = None,
    omitted_methods: list[dict[str, Any]] | None = None,
    repair_diagnostics: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Run one configured read-only ``advice/v1`` specialist stage."""
    env, fields, proj_digest = project_advice_input(
        stage_id,
        reads,
        norm_request,
        upstream_artifacts,
        pinned_evidence=pinned_evidence,
        owner_decisions=owner_decisions,
        repair_diagnostics=repair_diagnostics,
    )
    src_sha = source_requirement_digest(norm_request)
    prompt = (
        f"{system_prompt}\n"
        f"Echo stage_id verbatim: {stage_id}\n"
        f"Echo source_requirement_sha256 verbatim: {src_sha}"
    )
    raw_out, receipt = invoke_stage_call(
        stage=stage_id,
        route=route,
        budget=budget,
        sanitizer=sanitizer,
        transport=transport,
        system_prompt=prompt,
        prompt_version=prompt_version,
        envelope=env,
        projected_fields=fields,
        projected_fields_digest=proj_digest,
        operation_id=operation_id,
        attempt=attempt,
        method_guidance=method_guidance,
        omitted_methods=omitted_methods,
        repair_diagnostics=repair_diagnostics,
        input_schema=ADVICE_INPUT_SCHEMA,
        output_schema=ADVICE_OUTPUT_SCHEMA,
    )
    receipt["prompt_source"] = prompt_source
    if profile_sha256 is not None:
        receipt["profile_sha256"] = profile_sha256
    advice = validate_advice_output(
        raw_out,
        env,
        stage_id=stage_id,
        expected_source_sha=src_sha,
    )
    return advice, receipt, env


__all__ = [
    "ARCHITECT_PROMPT_VERSION",
    "ARCHITECT_SYSTEM_PROMPT",
    "DEFAULT_ADVICE_PROMPT_VERSION",
    "DEFAULT_ADVICE_SYSTEM_PROMPT",
    "PRODUCT_PROMPT_VERSION",
    "PRODUCT_SYSTEM_PROMPT",
    "TECH_LEAD_PROMPT_VERSION",
    "TECH_LEAD_SYSTEM_PROMPT",
    "run_advice_stage",
    "run_architect_stage",
    "run_product_stage",
    "run_tech_lead_stage",
    "source_requirement_digest",
    "validate_advice_output",
    "validate_architecture_proposal",
    "validate_delivery_plan",
    "validate_product_brief",
]
