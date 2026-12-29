"""Declarative planning persona registry, overlays, typed ports, and explain (#134-#139).

Preserves the packaged three-persona planning recipe (``product`` ->
``architect`` -> ``tech_lead``) with zero overlay setup while allowing an
operator to explicitly load a single closed ``sensei.manager.persona-overlay/1``
file to:
- Override built-in stage ``prompt`` (config-relative file), ``prompt_version``,
  ``route``, or ``qualified_skills`` without weakening contracts or authority.
- Insert read-only ``advice/v1`` specialist stages strictly before ``architect``
  or ``tech_lead``, reading only strictly earlier declared typed ports and
  delivering solely to a declared downstream ``<consumer>.advice`` port.

Security & compatibility boundaries:
- Rejects symlinks, ``..`` traversal, absolute prompt paths, non-regular files,
  and files exceeding 64 KiB.
- Stores only config-relative ``prompt_source`` values and SHA-256 digests in
  public artifacts; never leaks absolute host paths or raw prompt text.
- Zero dynamic code loading, zero hidden route fallback, zero model calls, and
  zero filesystem mutations during validation or ``explain_planner_workflow``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .core import Refusal, canonical, require, sha
from .planner_contracts import (
    ADVICE_INPUT_SCHEMA,
    ADVICE_OUTPUT_SCHEMA,
    PLANNER_STAGES,
    ResolvedStageRoute,
    STAGE_INPUT_SCHEMAS,
    STAGE_OUTPUT_SCHEMAS,
    PlannerBudget,
    resolve_planner_routes,
)
from .planner_methods import (
    DEFAULT_MAX_CONTEXT_BYTES,
    PLANNER_PERSONA_DECISIONS,
    STAGE_TO_PERSONA,
    method_omission_references,
    select_planner_persona_methods,
)
from .planner_stages import (
    ARCHITECT_PROMPT_VERSION,
    ARCHITECT_SYSTEM_PROMPT,
    DEFAULT_ADVICE_PROMPT_VERSION,
    DEFAULT_ADVICE_SYSTEM_PROMPT,
    PRODUCT_PROMPT_VERSION,
    PRODUCT_SYSTEM_PROMPT,
    TECH_LEAD_PROMPT_VERSION,
    TECH_LEAD_SYSTEM_PROMPT,
)

DEFAULT_PLANNING_RECIPE_ID = "manager.planning/1"
PERSONA_OVERLAY_SCHEMA = "sensei.manager.persona-overlay/1"
EFFECTIVE_PLANNING_WORKFLOW_SCHEMA = "sensei.manager.effective-planning-workflow/1.0"
ADVICE_KIND = "advice/v1"

MAX_OVERLAY_BYTES = 64 * 1024
MAX_PROMPT_BYTES = 64 * 1024

_PERSONA_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
_PROMPT_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
RESERVED_PERSONA_IDS: frozenset[str] = frozenset({
    "product",
    "architect",
    "tech_lead",
    "request",
    "all",
    "default",
    "repair",
    "overlay",
})

_OVERLAY_ALLOWED_KEYS = frozenset({"schema", "recipe", "overrides", "add"})
_OVERRIDE_ALLOWED_KEYS = frozenset({"prompt", "prompt_version", "route", "qualified_skills"})
_SPECIALIST_REQUIRED_KEYS = frozenset({"id", "before", "kind", "reads", "deliver_to"})
_SPECIALIST_OPTIONAL_KEYS = frozenset({"role", "prompt", "prompt_version", "route", "qualified_skills", "optional"})

# Built-in named typed ports available to downstream read-only advice/v1 specialists.
PRODUCED_PORTS: dict[str, frozenset[str]] = {
    "request": frozenset({
        "request.requirements",
        "request.goal",
        "request.constraints",
        "request.non_goals",
        "request.owner_decisions",
        "request.pinned_evidence",
    }),
    "product": frozenset({
        "product.outcomes",
        "product.criteria",
        "product.assumptions",
        "product.questions",
    }),
    "architect": frozenset({
        "architect.modules",
        "architect.interfaces",
        "architect.dependencies",
        "architect.integration_obligations",
        "architect.tradeoffs",
        "architect.questions",
    }),
}

VALID_ADVICE_TARGETS: dict[str, str] = {
    "architect.advice": "architect",
    "tech_lead.advice": "tech_lead",
}

_BUILTIN_PROMPTS: dict[str, tuple[str, str]] = {
    "product": (PRODUCT_PROMPT_VERSION, PRODUCT_SYSTEM_PROMPT),
    "architect": (ARCHITECT_PROMPT_VERSION, ARCHITECT_SYSTEM_PROMPT),
    "tech_lead": (TECH_LEAD_PROMPT_VERSION, TECH_LEAD_SYSTEM_PROMPT),
}

_BUILTIN_ROLES: dict[str, str] = {
    "product": "Product Manager",
    "architect": "System Architect",
    "tech_lead": "Tech Lead",
}

_VALIDATOR_VERSIONS: dict[str, str] = {
    "product": "sensei.manager.validator.product-brief/1.0",
    "architect": "sensei.manager.validator.architecture-proposal/1.0",
    "tech_lead": "sensei.manager.validator.delivery-plan/1.0",
    ADVICE_KIND: "sensei.manager.validator.advice/1.0",
}


@dataclass(frozen=True)
class ResolvedPersonaStage:
    """One validated, ordered stage profile in the effective planning workflow."""

    stage_id: str
    kind: str  # "builtin" | "advice/v1"
    role: str
    builtin: bool
    input_schema: str
    output_schema: str
    validator_version: str
    prompt_text: str
    prompt_source: str  # "builtin" | config-relative POSIX path
    prompt_version: str
    prompt_sha256: str
    route: ResolvedStageRoute
    qualified_skills: tuple[str, ...]
    reads: tuple[str, ...]
    deliver_to: str | None
    dependencies: tuple[str, ...]
    optional: bool
    profile_sha256: str
    # Dataclass copies include private fields, so freeze references only.
    _selection_bytes: bytes | None = field(default=None, repr=False, compare=False)

    @property
    def method_selection(self) -> dict[str, Any] | None:
        """Return an independent snapshot of method references without transport text."""
        return json.loads(self._selection_bytes) if self._selection_bytes is not None else None

    def public_summary(self) -> dict[str, Any]:
        """Return redacted, non-secret stage metadata safe for receipts and explain output."""
        summary: dict[str, Any] = {
            "stage_id": self.stage_id,
            "kind": self.kind,
            "role": self.role,
            "builtin": self.builtin,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "validator_version": self.validator_version,
            "prompt_source": self.prompt_source,
            "prompt_version": self.prompt_version,
            "prompt_sha256": self.prompt_sha256,
            "route": self.route.public_summary(),
            "qualified_skills": list(self.qualified_skills),
            "reads": list(self.reads),
            "deliver_to": self.deliver_to,
            "dependencies": list(self.dependencies),
            "optional": self.optional,
            "profile_sha256": self.profile_sha256,
        }
        selection = self.method_selection
        if selection is not None:
            summary["method_guidance"] = {
                "selected": [
                    {key: method[key] for key in ("skill_id", "version", "content_sha256")}
                    for method in selection["selected"]
                ],
                "observed": [],
                "omitted": method_omission_references(selection["omitted"]),
            }
        return summary


@dataclass(frozen=True)
class EffectivePlanningWorkflow:
    """Validated effective stage registry and dependency graph for planning."""

    recipe_id: str
    overlay_sha256: str | None
    overlay_used: bool
    stages: tuple[ResolvedPersonaStage, ...]
    budget: PlannerBudget

    @property
    def stage_ids(self) -> tuple[str, ...]:
        return tuple(s.stage_id for s in self.stages)

    def stage_map(self) -> dict[str, ResolvedPersonaStage]:
        return {s.stage_id: s for s in self.stages}

    def routes_map(self) -> dict[str, ResolvedStageRoute]:
        return {s.stage_id: s.route for s in self.stages}

    def advisors_for(self, consumer_stage: str) -> tuple[ResolvedPersonaStage, ...]:
        target_port = f"{consumer_stage}.advice"
        return tuple(s for s in self.stages if s.deliver_to == target_port)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_regular_file_bounded(path: Path, *, max_bytes: int, label: str, base_dir: Path | None = None) -> bytes:
    """Read a regular non-symlink file strictly within ``base_dir`` (when supplied)."""
    if base_dir is not None:
        base_real = base_dir.resolve()
        # Reject any symlink component between base_dir and path.
        rel_parts = path.parts
        cur = base_real
        for part in rel_parts:
            if part in ("", "."):
                continue
            if part == "..":
                raise Refusal("invalid_persona_overlay", f"{label} must not contain '..' traversal.", 2)
            cur = cur / part
            try:
                st = os.lstat(cur)
            except FileNotFoundError as exc:
                raise Refusal("invalid_persona_overlay", f"{label} does not exist: {path.as_posix()!r}.", 2) from exc
            if stat.S_ISLNK(st.st_mode):
                raise Refusal("invalid_persona_overlay", f"{label} must not traverse or reference a symlink.", 2)
        target = cur
        if not str(target.resolve()).startswith(str(base_real) + os.sep) and target.resolve() != base_real:
            raise Refusal("invalid_persona_overlay", f"{label} escapes overlay directory.", 2)
    else:
        try:
            st = os.lstat(path)
        except FileNotFoundError as exc:
            raise Refusal("invalid_persona_overlay", f"{label} does not exist.", 2) from exc
        if stat.S_ISLNK(st.st_mode):
            raise Refusal("invalid_persona_overlay", f"{label} must not be a symlink.", 2)
        target = path

    st_final = os.lstat(target)
    if not stat.S_ISREG(st_final.st_mode):
        raise Refusal("invalid_persona_overlay", f"{label} must be a regular file.", 2)
    if st_final.st_size > max_bytes:
        raise Refusal("invalid_persona_overlay", f"{label} exceeds maximum size ({max_bytes} bytes).", 2)
    raw = target.read_bytes()
    if len(raw) > max_bytes:
        raise Refusal("invalid_persona_overlay", f"{label} exceeds maximum size ({max_bytes} bytes).", 2)
    return raw


def _validate_rel_prompt_path(raw: object, *, label: str) -> PurePosixPath:
    require(isinstance(raw, str) and bool(raw.strip()), "invalid_persona_overlay", f"{label} must be a non-empty relative path.", 2)
    cleaned = raw.strip()
    require("\\" not in cleaned and "\x00" not in cleaned, "invalid_persona_overlay", f"{label} has invalid characters.", 2)
    p = PurePosixPath(cleaned)
    require(not p.is_absolute() and not cleaned.startswith("/"), "invalid_persona_overlay", f"{label} must be relative to the overlay file.", 2)
    parts = [seg for seg in cleaned.split("/") if seg not in ("", ".")]
    require(bool(parts), "invalid_persona_overlay", f"{label} must name a file.", 2)
    for seg in parts:
        require(seg != "..", "invalid_persona_overlay", f"{label} must not contain '..' traversal.", 2)
        require(bool(_PROMPT_SEGMENT_RE.fullmatch(seg)), "invalid_persona_overlay", f"{label} has disallowed path segment {seg!r}.", 2)
    return PurePosixPath("/".join(parts))


def _load_prompt_override(
    raw_path: object,
    *,
    base_dir: Path | None,
    inline_prompts: dict[str, str] | None,
    label: str,
) -> tuple[str, str, str]:
    rel = _validate_rel_prompt_path(raw_path, label=label)
    rel_str = rel.as_posix()
    if inline_prompts is not None and rel_str in inline_prompts:
        text = inline_prompts[rel_str]
        require(isinstance(text, str) and bool(text.strip()), "invalid_persona_overlay", f"{label} content must be non-empty text.", 2)
        require(len(text.encode("utf-8")) <= MAX_PROMPT_BYTES, "invalid_persona_overlay", f"{label} exceeds {MAX_PROMPT_BYTES} bytes.", 2)
        return rel_str, text.strip(), _sha256_text(text.strip())
    require(base_dir is not None, "invalid_persona_overlay", f"{label} requires a file-based overlay directory.", 2)
    raw = _read_regular_file_bounded(Path(*rel.parts), max_bytes=MAX_PROMPT_BYTES, label=label, base_dir=base_dir)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Refusal("invalid_persona_overlay", f"{label} must be valid UTF-8.", 2) from exc
    require(bool(text.strip()), "invalid_persona_overlay", f"{label} must not be empty.", 2)
    stripped = text.strip()
    return rel_str, stripped, _sha256_text(stripped)


def _validate_skills_list(raw: object, *, stage_id: str) -> tuple[str, ...]:
    require(
        isinstance(raw, list) and all(isinstance(s, str) and s.strip() for s in raw),
        "invalid_persona_overlay", f"qualified_skills for {stage_id!r} must be a list of non-empty strings.", 2,
    )
    # A specialist has no reviewed receiver policy, even if its name resembles one.
    persona = STAGE_TO_PERSONA.get(stage_id)
    allowed = {
        d["skill_id"] for d in PLANNER_PERSONA_DECISIONS
        if persona and d["persona"] == persona and d["decision"] == "adopted_passive_opt_in"
    }
    skills = tuple(dict.fromkeys(s.strip() for s in raw))
    for skill in skills:
        require(skill in allowed, "unauthorized_persona_skill",
                f"Skill {skill!r} is not approved for stage {stage_id!r}.", 3)
    return skills


def _resolve_builtin_methods(
    stage_id: str,
    override: dict[str, Any],
    persona_methods: dict[str, list[dict[str, Any]]] | None,
    method_pack: Path | str | None,
    guidance_by_stage: dict[str, list[dict[str, Any]]],
) -> tuple[tuple[str, ...], bytes | None]:
    """Resolve once before any call. A stage override may replace optional requests only."""
    persona = STAGE_TO_PERSONA[stage_id]
    named = persona_methods or {}
    require(not (stage_id in named and persona in named), "invalid_contract",
            f"Specify only one method list for {stage_id!r}.", 2)
    requested = named.get(persona, named.get(stage_id, []))
    require(isinstance(requested, list), "invalid_contract", f"Expected a method list for persona {stage_id!r}.", 2)
    for req in requested:
        require(
            isinstance(req, dict) and set(req) <= {"skill_id", "required"}
            and isinstance(req.get("skill_id"), str) and req["skill_id"].strip()
            and isinstance(req.get("required", False), bool),
            "invalid_contract",
            f"Each method for persona {stage_id!r} needs a nonempty skill_id and may include a boolean required flag.", 2,
        )
    if "qualified_skills" in override:
        skills = _validate_skills_list(override["qualified_skills"], stage_id=stage_id)
        required = {r["skill_id"].strip() for r in requested if r.get("required")}
        require(required.issubset(skills), "missing_required_method",
                f"Override for {stage_id!r} excludes a required method.", 3)
        requested = [{"skill_id": skill, "required": skill in required} for skill in skills]
    if not requested:
        return (), None
    selection = select_planner_persona_methods(
        persona=persona, requested_methods=requested, pack_dir=method_pack,
    )
    # Keep the exact verified input for this call separate from the stage.
    # Reopening the pack later would separate authorization from delivery.
    selected = selection["selected"]
    if selected:
        guidance_by_stage[stage_id] = selected
    # The selector already enforced the context budget and checked the effective
    # text. Stage copies only need receiver, replay and public reference fields.
    reference_keys = ("skill_id", "version", "persona", "content_sha256", "qualification_sha256")
    references = {
        "schema": selection["schema"],
        "persona": selection["persona"],
        "status": selection["status"],
        "pack_loaded": selection["pack_loaded"],
        "grants_authority": False,
        "selected": [{key: item[key] for key in reference_keys} for item in selected],
        "omitted": method_omission_references(selection["omitted"]),
        "observed": [],
    }
    return tuple(item["skill_id"] for item in selected), canonical(references)


def load_persona_overlay(
    overlay: dict[str, Any] | Path | str,
) -> tuple[dict[str, Any], Path | None, str]:
    """Load and validate one closed ``sensei.manager.persona-overlay/1`` document."""
    base_dir: Path | None = None
    if isinstance(overlay, (str, Path)):
        p = Path(overlay)
        raw = _read_regular_file_bounded(p, max_bytes=MAX_OVERLAY_BYTES, label="persona_overlay")
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise Refusal("invalid_persona_overlay", f"persona_overlay is not valid UTF-8 JSON: {exc}.", 2) from exc
        base_dir = p.resolve().parent
    elif isinstance(overlay, dict):
        doc = overlay
    else:
        raise Refusal("invalid_persona_overlay", "persona_overlay must be a path or JSON object.", 2)

    require(isinstance(doc, dict), "invalid_persona_overlay", "persona_overlay must be a JSON object.", 2)
    extra = set(doc.keys()) - _OVERLAY_ALLOWED_KEYS
    require(not extra, "invalid_persona_overlay", f"Unknown persona_overlay field(s): {', '.join(sorted(extra))}.", 2)
    require(
        doc.get("schema") == PERSONA_OVERLAY_SCHEMA,
        "invalid_persona_overlay",
        f"Unsupported persona_overlay schema {doc.get('schema')!r}; expected {PERSONA_OVERLAY_SCHEMA!r}.",
        2,
    )
    require(
        doc.get("recipe") == DEFAULT_PLANNING_RECIPE_ID,
        "invalid_persona_overlay",
        f"Unsupported planning recipe {doc.get('recipe')!r}; expected {DEFAULT_PLANNING_RECIPE_ID!r}.",
        2,
    )
    overrides = doc.get("overrides") or {}
    require(isinstance(overrides, dict), "invalid_persona_overlay", "persona_overlay.overrides must be an object.", 2)
    unknown_ov = set(overrides.keys()) - set(PLANNER_STAGES)
    require(not unknown_ov, "invalid_persona_overlay", f"Unknown built-in stage override(s): {', '.join(sorted(unknown_ov))}.", 2)
    for sid, ov in overrides.items():
        require(isinstance(ov, dict), "invalid_persona_overlay", f"overrides.{sid} must be an object.", 2)
        bad_keys = set(ov.keys()) - _OVERRIDE_ALLOWED_KEYS
        require(not bad_keys, "invalid_persona_overlay", f"Unknown key(s) in overrides.{sid}: {', '.join(sorted(bad_keys))}.", 2)

    adds = doc.get("add") or []
    require(isinstance(adds, list), "invalid_persona_overlay", "persona_overlay.add must be a list.", 2)
    seen_ids: set[str] = set()
    for idx, spec in enumerate(adds):
        require(isinstance(spec, dict), "invalid_persona_overlay", f"add[{idx}] must be an object.", 2)
        missing = _SPECIALIST_REQUIRED_KEYS - set(spec.keys())
        extra_s = set(spec.keys()) - (_SPECIALIST_REQUIRED_KEYS | _SPECIALIST_OPTIONAL_KEYS)
        require(not missing, "invalid_persona_overlay", f"add[{idx}] missing required field(s): {', '.join(sorted(missing))}.", 2)
        require(not extra_s, "invalid_persona_overlay", f"add[{idx}] has unknown field(s): {', '.join(sorted(extra_s))}.", 2)
        sid = spec["id"]
        require(isinstance(sid, str) and bool(_PERSONA_ID_RE.fullmatch(sid)), "invalid_persona_graph", f"Invalid specialist id {sid!r}.", 2)
        require(sid not in RESERVED_PERSONA_IDS, "invalid_persona_graph", f"Specialist id {sid!r} is reserved.", 2)
        require(sid not in seen_ids, "invalid_persona_graph", f"Duplicate specialist id {sid!r}.", 2)
        seen_ids.add(sid)
        before = spec["before"]
        require(before in ("architect", "tech_lead"), "invalid_persona_graph", f"Specialist {sid!r} 'before' must be 'architect' or 'tech_lead', got {before!r}.", 2)
        kind = spec["kind"]
        require(kind == ADVICE_KIND, "invalid_persona_graph", f"Unsupported specialist kind {kind!r}; only {ADVICE_KIND!r} is supported.", 2)
        reads = spec["reads"]
        require(
            isinstance(reads, list) and bool(reads) and all(isinstance(p, str) and bool(p.strip()) for p in reads),
            "invalid_persona_graph",
            f"Specialist {sid!r} 'reads' must be a non-empty list of named typed ports.",
            2,
        )
        require(len(set(reads)) == len(reads), "invalid_persona_graph", f"Specialist {sid!r} 'reads' contains duplicate ports.", 2)
        deliver_to = spec["deliver_to"]
        require(deliver_to in VALID_ADVICE_TARGETS, "invalid_persona_graph", f"Specialist {sid!r} has invalid deliver_to port {deliver_to!r}.", 2)
        if "optional" in spec:
            require(type(spec["optional"]) is bool, "invalid_persona_overlay", f"Specialist {sid!r} 'optional' must be a boolean.", 2)

    return doc, base_dir, sha(doc)


def resolve_effective_planning_workflow(
    planner_config: dict[str, Any],
    *,
    persona_overlay: dict[str, Any] | Path | str | None = None,
    inline_prompts: dict[str, str] | None = None,
    method_pack: Path | str | None = None,
    persona_methods: dict[str, list[dict[str, Any]]] | None = None,
    env: dict[str, str] | None = None,
    invocation_route: dict[str, Any] | None = None,
    require_credentials: bool = True,
) -> EffectivePlanningWorkflow:
    """Return the validated workflow without the transport's method bodies."""
    workflow, _ = resolve_planning_workflow_for_transport(
        planner_config, persona_overlay=persona_overlay, inline_prompts=inline_prompts,
        method_pack=method_pack, persona_methods=persona_methods, env=env,
        invocation_route=invocation_route,
        require_credentials=require_credentials,
    )
    return workflow


def resolve_planning_workflow_for_transport(
    planner_config: dict[str, Any],
    *,
    persona_overlay: dict[str, Any] | Path | str | None = None,
    inline_prompts: dict[str, str] | None = None,
    method_pack: Path | str | None = None,
    persona_methods: dict[str, list[dict[str, Any]]] | None = None,
    env: dict[str, str] | None = None,
    invocation_route: dict[str, Any] | None = None,
    require_credentials: bool = True,
) -> tuple[EffectivePlanningWorkflow, dict[str, list[dict[str, Any]]]]:
    """Validate and resolve the workflow and its per-stage guidance in one pass.

    Explain and execution share this resolver. The second result contains
    method bodies for this invocation's prompts only. Use the workflow's
    stage summaries for receipts and explain output.
    """
    guidance_by_stage: dict[str, list[dict[str, Any]]] = {}
    if persona_methods is not None:
        allowed = set(STAGE_TO_PERSONA) | set(STAGE_TO_PERSONA.values())
        require(isinstance(persona_methods, dict) and set(persona_methods) <= allowed,
                "invalid_contract", "Expected method lists keyed by known planning persona or stage.", 2)
    if persona_overlay is None:
        routes, budget = resolve_planner_routes(
            planner_config, env=env, require_credentials=require_credentials, invocation_route=invocation_route,
        )
        stages_out: list[ResolvedPersonaStage] = []
        for idx, sid in enumerate(PLANNER_STAGES):
            pver, ptxt = _BUILTIN_PROMPTS[sid]
            psha = _sha256_text(ptxt)
            deps: tuple[str, ...] = tuple(PLANNER_STAGES[:idx])
            reads: tuple[str, ...] = (
                tuple(sorted(PRODUCED_PORTS["request"]))
                if sid == "product"
                else (
                    tuple(sorted(PRODUCED_PORTS["request"] | PRODUCED_PORTS["product"]))
                    if sid == "architect"
                    else tuple(sorted(PRODUCED_PORTS["product"] | PRODUCED_PORTS["architect"]))
                )
            )
            skills, references = _resolve_builtin_methods(sid, {}, persona_methods, method_pack, guidance_by_stage)
            prof_sha = sha({
                "stage_id": sid,
                "kind": "builtin",
                "prompt_version": pver,
                "prompt_sha256": psha,
                "route": routes[sid].public_summary(),
                "execution_sha256": routes[sid].execution_sha256(budget),
                **({"route_options": settings} if (settings := routes[sid].options.public_summary()) else {}),
                "qualified_skills": list(skills),
                "reads": list(reads),
                "deliver_to": None,
                "validator_version": _VALIDATOR_VERSIONS[sid],
                "optional": False,
            })
            stages_out.append(ResolvedPersonaStage(
                stage_id=sid,
                kind="builtin",
                role=_BUILTIN_ROLES[sid],
                builtin=True,
                input_schema=STAGE_INPUT_SCHEMAS[sid],
                output_schema=STAGE_OUTPUT_SCHEMAS[sid],
                validator_version=_VALIDATOR_VERSIONS[sid],
                prompt_text=ptxt,
                prompt_source="builtin",
                prompt_version=pver,
                prompt_sha256=psha,
                route=routes[sid],
                qualified_skills=skills,
                _selection_bytes=references,
                reads=reads,
                deliver_to=None,
                dependencies=deps,
                optional=False,
                profile_sha256=prof_sha,
            ))
        return EffectivePlanningWorkflow(
            recipe_id=DEFAULT_PLANNING_RECIPE_ID,
            overlay_sha256=None,
            overlay_used=False,
            stages=tuple(stages_out),
            budget=budget,
        ), guidance_by_stage

    if inline_prompts is not None:
        require(isinstance(inline_prompts, dict), "invalid_persona_overlay", "inline_prompts must be a mapping of relative paths to text.", 2)
        for k, v in inline_prompts.items():
            _validate_rel_prompt_path(k, label="inline_prompts key")
            require(isinstance(v, str) and bool(v.strip()), "invalid_persona_overlay", f"inline_prompts[{k!r}] must be non-empty text.", 2)
            require(len(v.encode("utf-8")) <= MAX_PROMPT_BYTES, "invalid_persona_overlay", f"inline_prompts[{k!r}] exceeds {MAX_PROMPT_BYTES} bytes.", 2)

    doc, base_dir, overlay_sha = load_persona_overlay(persona_overlay)
    overrides: dict[str, dict[str, Any]] = dict(doc.get("overrides") or {})
    adds: list[dict[str, Any]] = list(doc.get("add") or [])

    # Deterministic effective stage order: product -> before:architect -> architect -> before:tech_lead -> tech_lead
    before_arch = [s for s in adds if s["before"] == "architect"]
    before_tl = [s for s in adds if s["before"] == "tech_lead"]
    ordered_specs: list[tuple[str, dict[str, Any] | None]] = (
        [("product", None)]
        + [(s["id"], s) for s in before_arch]
        + [("architect", None)]
        + [(s["id"], s) for s in before_tl]
        + [("tech_lead", None)]
    )
    order_index = {sid: i for i, (sid, _) in enumerate(ordered_specs)}

    # Validate earlier-only reads and deliver_to ordering BEFORE any route/call work.
    all_known_ports = set().union(*PRODUCED_PORTS.values())
    port_producer: dict[str, str] = {}
    for prod_stage, ports in PRODUCED_PORTS.items():
        for port in ports:
            port_producer[port] = prod_stage

    for sid, spec in ordered_specs:
        if spec is None:
            continue
        cur_idx = order_index[sid]
        for port in spec["reads"]:
            if port not in all_known_ports:
                raise Refusal("invalid_persona_graph", f"Specialist {sid!r} reads unknown port {port!r}.", 2)
            prod = port_producer[port]
            if prod != "request" and order_index[prod] >= cur_idx:
                raise Refusal(
                    "invalid_persona_graph",
                    f"Specialist {sid!r} cannot read forward/cyclic port {port!r} produced by {prod!r}.",
                    2,
                )
        consumer = VALID_ADVICE_TARGETS[spec["deliver_to"]]
        if order_index[consumer] <= cur_idx:
            raise Refusal(
                "invalid_persona_graph",
                f"Specialist {sid!r} cannot deliver_to {spec['deliver_to']!r} because consumer {consumer!r} is not strictly downstream.",
                2,
            )

    # Native overlay is the top native layer; shared YAML and OS env still win.
    extra_stages = tuple(s["id"] for s in before_arch + before_tl)
    stage_route_overrides: dict[str, dict[str, Any]] = {}
    for sid, ov in overrides.items():
        if "route" in ov:
            require(isinstance(ov["route"], dict), "invalid_persona_overlay", f"overrides.{sid}.route must be an object.", 2)
            stage_route_overrides[sid] = ov["route"]
    for spec in before_arch + before_tl:
        if "route" in spec:
            require(isinstance(spec["route"], dict), "invalid_persona_overlay", f"Specialist {spec['id']!r}.route must be an object.", 2)
            stage_route_overrides[spec["id"]] = spec["route"]

    routes, budget = resolve_planner_routes(
        planner_config,
        env=env,
        require_credentials=require_credentials,
        extra_stages=extra_stages,
        stage_route_overrides=stage_route_overrides or None,
        invocation_route=invocation_route,
    )

    # Build resolved stage profiles with prompt/skill provenance.
    stages_out = []
    for sid, spec in ordered_specs:
        if spec is None:
            ov = overrides.get(sid) or {}
            default_pver, default_ptxt = _BUILTIN_PROMPTS[sid]
            if "prompt" in ov:
                psrc, ptxt, psha = _load_prompt_override(
                    ov["prompt"], base_dir=base_dir, inline_prompts=inline_prompts, label=f"overrides.{sid}.prompt",
                )
                pver = str(ov.get("prompt_version") or f"{default_pver}+overlay-{psha[:12]}")
            else:
                psrc, ptxt, psha = "builtin", default_ptxt, _sha256_text(default_ptxt)
                pver = str(ov.get("prompt_version") or default_pver)
            skills, references = _resolve_builtin_methods(sid, ov, persona_methods, method_pack, guidance_by_stage)
            if sid == "product":
                reads = tuple(sorted(PRODUCED_PORTS["request"]))
                deps = ()
            elif sid == "architect":
                reads = tuple(sorted(PRODUCED_PORTS["request"] | PRODUCED_PORTS["product"]))
                adv_ids = [s["id"] for s in before_arch if s["deliver_to"] == "architect.advice"]
                deps = tuple(["product"] + adv_ids)
            else:
                reads = tuple(sorted(PRODUCED_PORTS["product"] | PRODUCED_PORTS["architect"]))
                adv_ids = [s["id"] for s in before_arch + before_tl if s["deliver_to"] == "tech_lead.advice"]
                deps = tuple(["product", "architect"] + adv_ids)
            prof_sha = sha({
                "stage_id": sid,
                "kind": "builtin",
                "prompt_version": pver,
                "prompt_sha256": psha,
                "route": routes[sid].public_summary(),
                "execution_sha256": routes[sid].execution_sha256(budget),
                **({"route_options": settings} if (settings := routes[sid].options.public_summary()) else {}),
                "qualified_skills": list(skills),
                "reads": list(reads),
                "deliver_to": None,
                "validator_version": _VALIDATOR_VERSIONS[sid],
                "optional": False,
            })
            stages_out.append(ResolvedPersonaStage(
                stage_id=sid,
                kind="builtin",
                role=_BUILTIN_ROLES[sid],
                builtin=True,
                input_schema=STAGE_INPUT_SCHEMAS[sid],
                output_schema=STAGE_OUTPUT_SCHEMAS[sid],
                validator_version=_VALIDATOR_VERSIONS[sid],
                prompt_text=ptxt,
                prompt_source=psrc,
                prompt_version=pver,
                prompt_sha256=psha,
                route=routes[sid],
                qualified_skills=skills,
                _selection_bytes=references,
                reads=reads,
                deliver_to=None,
                dependencies=deps,
                optional=False,
                profile_sha256=prof_sha,
            ))
        else:
            if "prompt" in spec:
                psrc, ptxt, psha = _load_prompt_override(
                    spec["prompt"], base_dir=base_dir, inline_prompts=inline_prompts, label=f"add.{sid}.prompt",
                )
                pver = str(spec.get("prompt_version") or f"{DEFAULT_ADVICE_PROMPT_VERSION}+overlay-{psha[:12]}")
            else:
                psrc, ptxt, psha = "builtin", DEFAULT_ADVICE_SYSTEM_PROMPT, _sha256_text(DEFAULT_ADVICE_SYSTEM_PROMPT)
                pver = str(spec.get("prompt_version") or DEFAULT_ADVICE_PROMPT_VERSION)
            skills = _validate_skills_list(spec.get("qualified_skills", []), stage_id=sid)
            reads = tuple(spec["reads"])
            dep_set: list[str] = []
            for port in reads:
                prod = port_producer[port]
                if prod != "request" and prod not in dep_set:
                    dep_set.append(prod)
            deps = tuple(dep_set)
            deliver_to = str(spec["deliver_to"])
            optional = bool(spec.get("optional", False))
            role = str(spec.get("role") or sid)
            prof_sha = sha({
                "stage_id": sid,
                "kind": ADVICE_KIND,
                "role": role,
                "prompt_version": pver,
                "prompt_sha256": psha,
                "route": routes[sid].public_summary(),
                "execution_sha256": routes[sid].execution_sha256(budget),
                **({"route_options": settings} if (settings := routes[sid].options.public_summary()) else {}),
                "qualified_skills": list(skills),
                "reads": list(reads),
                "deliver_to": deliver_to,
                "validator_version": _VALIDATOR_VERSIONS[ADVICE_KIND],
                "optional": optional,
            })
            stages_out.append(ResolvedPersonaStage(
                stage_id=sid,
                kind=ADVICE_KIND,
                role=role,
                builtin=False,
                input_schema=ADVICE_INPUT_SCHEMA,
                output_schema=ADVICE_OUTPUT_SCHEMA,
                validator_version=_VALIDATOR_VERSIONS[ADVICE_KIND],
                prompt_text=ptxt,
                prompt_source=psrc,
                prompt_version=pver,
                prompt_sha256=psha,
                route=routes[sid],
                qualified_skills=skills,
                reads=reads,
                deliver_to=deliver_to,
                dependencies=deps,
                optional=optional,
                profile_sha256=prof_sha,
            ))

    return EffectivePlanningWorkflow(
        recipe_id=DEFAULT_PLANNING_RECIPE_ID,
        overlay_sha256=overlay_sha,
        overlay_used=True,
        stages=tuple(stages_out),
        budget=budget,
    ), guidance_by_stage


def _method_summary(selection: dict[str, Any], guidance: list[dict[str, Any]]) -> dict[str, Any]:
    """Report sizes from the selected prompt inputs without exposing method text."""
    selected = [
        {
            "skill_id": ref["skill_id"],
            "version": ref["version"],
            "content_sha256": ref["content_sha256"],
            "context_bytes": item["context_bytes"],
        }
        for ref, item in zip(selection["selected"], guidance, strict=True)
    ]
    return {
        "max_context_bytes": DEFAULT_MAX_CONTEXT_BYTES,
        "selected_bytes": sum(item["context_bytes"] for item in selected),
        "selected": selected,
        "omitted": method_omission_references(selection["omitted"]),
    }


def explain_planner_workflow(
    planner_config: dict[str, Any],
    *,
    request: dict[str, Any] | None = None,
    persona_overlay: dict[str, Any] | Path | str | None = None,
    inline_prompts: dict[str, str] | None = None,
    method_pack: Path | str | None = None,
    persona_methods: dict[str, list[dict[str, Any]]] | None = None,
    env: dict[str, str] | None = None,
    invocation_route: dict[str, Any] | None = None,
    require_credentials: bool = False,
) -> dict[str, Any]:
    """Return a zero-call, non-secret explain view of the effective planning workflow."""
    wf, guidance_by_stage = resolve_planning_workflow_for_transport(
        planner_config,
        persona_overlay=persona_overlay,
        inline_prompts=inline_prompts,
        method_pack=method_pack,
        persona_methods=persona_methods,
        env=env,
        invocation_route=invocation_route,
        require_credentials=require_credentials,
    )
    from .initiative_plan import _normalize_request, planning_limits

    bounds = planning_limits({}) if request is None else _normalize_request(request, model_plan=True)["plan_limits"]
    mandatory = sum(not stage.optional for stage in wf.stages)
    return {
        "schema": EFFECTIVE_PLANNING_WORKFLOW_SCHEMA,
        "operations": {s.stage_id: s.route.operations(wf.budget) for s in wf.stages},
        "methods": {
            stage.stage_id: _method_summary(selection, guidance_by_stage.get(stage.stage_id, []))
            for stage in wf.stages if (selection := stage.method_selection) is not None
        },
        "budget": {
            **wf.budget.explain(),
            "mandatory_calls": mandatory,
            "optional_stages": [s.stage_id for s in wf.stages if s.optional],
            "optional_and_repair_calls": max(0, wf.budget.max_calls - mandatory),
            "missing_mandatory_calls": max(0, mandatory - wf.budget.max_calls),
        },
        "plan_limits": bounds,
        "recipe_id": wf.recipe_id,
        "overlay_used": wf.overlay_used,
        "overlay_sha256": wf.overlay_sha256,
        "ordered_stages": list(wf.stage_ids),
        "stages": [s.public_summary() for s in wf.stages],
        "dependency_edges": {s.stage_id: list(s.dependencies) for s in wf.stages},
        "routes": {s.stage_id: s.route.public_summary() for s in wf.stages},
        "route_sources": {s.stage_id: dict(s.route.route_sources) for s in wf.stages},
        **({"native_cli_profiles": native} if (native := {
            s.stage_id: s.route.cli_profile.public_summary()
            for s in wf.stages if s.route.cli_profile is not None
        }) else {}),
        "route_options": {s.stage_id: opts for s in wf.stages if (opts := s.route.options.public_summary())},
        "discarded_route_options": {s.stage_id: dict(s.route.discarded_route_options)
                                    for s in wf.stages if s.route.discarded_route_options},
        "credentials_checked": bool(require_credentials),
        "calls_made": 0,
        "delivery_authorized": False,
    }


__all__ = [
    "ADVICE_KIND",
    "DEFAULT_PLANNING_RECIPE_ID",
    "EFFECTIVE_PLANNING_WORKFLOW_SCHEMA",
    "EffectivePlanningWorkflow",
    "MAX_OVERLAY_BYTES",
    "MAX_PROMPT_BYTES",
    "PERSONA_OVERLAY_SCHEMA",
    "PRODUCED_PORTS",
    "RESERVED_PERSONA_IDS",
    "ResolvedPersonaStage",
    "VALID_ADVICE_TARGETS",
    "explain_planner_workflow",
    "load_persona_overlay",
    "resolve_effective_planning_workflow",
    "resolve_planning_workflow_for_transport",
]
