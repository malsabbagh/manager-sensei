"""Optional Sensei Core activation, mode resolution, and redacted diagnostics (EN-M1 / EN-M5).

CRITICAL INVARIANT: Importing this module NEVER imports ``sensei_core``.
Standalone invocations stay 100% independent of ``sensei_core`` and preserve
all existing Manager behavior, routes, exit codes, and approval boundaries.
``sensei_core.activation`` is loaded lazily ONLY when ``preview``, ``enabled``,
``--core-explain``, or an explicit ``--core-profile`` requires it.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import importlib
import json
from pathlib import Path
from typing import Any

from .core import Refusal, canonical, sha

MANAGER_PRODUCT = "manager-sensei"
ACTIVATION_SCHEMA = "sensei.activation/1"
DIAGNOSTIC_SCHEMA = "sensei.activation-explain/1"
PINNED_CAPABILITY_DIGEST = "8d783c90149708d53d0361c928f722eed2485f7d68db1752426f2ef3bd4a09d3"

MODES: tuple[str, ...] = ("standalone", "preview", "enabled")
ROUTE_CLASSES: tuple[str, ...] = ("offline", "api", "native_cli")

REQUIRED_ACTIVATION_HOOKS: tuple[str, ...] = (
    "ActivationRequest",
    "resolve_activation",
    "explain_activation",
    "describe_core_build",
    "check_compatibility",
    "format_explanation_human",
)

DEFAULT_REQUIRED_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "impact": ("activation.v1", "knowledge.v1"),
    "initiative": ("activation.v1", "knowledge.v1", "knowledge.managed_index.v1"),
    "plan": ("activation.v1", "knowledge.v1", "knowledge.managed_index.v1"),
    "workspace": ("activation.v1", "knowledge.v1", "workspace.v1"),
}

_FORBIDDEN_PROFILE_KEYS: frozenset[str] = frozenset({
    "api_key",
    "api_key_value",
    "secret",
    "token",
    "password",
    "authorization",
    "credentials",
})

_PROFILE_TOP_KEYS: frozenset[str] = frozenset({
    "schema",
    "defaults",
    "products",
    "inputs",
    "references",
    "metadata",
})


@dataclass(frozen=True)
class ManagerCoreOptions:
    """Typed library parity for `--core-profile`, `--core-mode`, and `--core-explain`."""

    core_mode: str | None = None
    core_profile: str | Path | None = None
    core_explain: bool = False
    workflow: str = "initiative"
    route_class: str = "offline"
    required_capabilities: tuple[str, ...] | None = None
    admitted_mode: str | None = None
    grant_state: str = "valid"
    source_state: str = "verified"
    destination_state: str = "verified"
    coverage: str = "complete"
    cache_decision: str = "none"
    budget_state: str = "zero"
    expected_capability_digest: str | None = PINNED_CAPABILITY_DIGEST

    def is_unchanged_standalone(self) -> bool:
        return (
            self.core_mode in (None, "standalone")
            and self.core_profile is None
            and not self.core_explain
            and self.admitted_mode is None
        )


def _zero_effects() -> dict[str, bool]:
    return {
        "import_core": False,
        "network": False,
        "model_dispatch": False,
        "tool_execution": False,
        "workspace_write": False,
        "journal_mutation": False,
        "cache_publication": False,
        "budget_reservation": False,
        "approval_or_publish": False,
    }


def _default_limits() -> dict[str, Any]:
    return {
        "allow_network": False,
        "budget_units": 0,
        "privacy": "strict",
        "read_roots_count": 0,
        "allowed_routes": ["offline"],
        "cache_enabled": False,
    }


def _build_local_diagnostic(
    options: ManagerCoreOptions,
    *,
    requested_mode: str,
    effective_mode: str,
    status: str,
    reason_code: str,
    exit_code: int,
    remediation: str,
    adapter_status: str = "not_required",
    adapter_kind: str = "absent",
    adapter_reason: str = "ok",
    hooks_verified: bool = False,
    core_version: str | None = None,
    capability_digest: str | None = None,
    config_origins: dict[str, list[str]] | None = None,
    input_fingerprints: dict[str, str] | None = None,
    affected_field: str | None = None,
) -> dict[str, Any]:
    return {
        "schema": DIAGNOSTIC_SCHEMA,
        "product": MANAGER_PRODUCT,
        "workflow": options.workflow if isinstance(options.workflow, str) and options.workflow else "invalid",
        "route_class": options.route_class if options.route_class in ROUTE_CLASSES else "invalid",
        "requested_mode": requested_mode,
        "effective_mode": effective_mode,
        "core_version": core_version,
        "capability_digest": capability_digest,
        "adapter_compatibility": {
            "status": adapter_status,
            "reason_code": adapter_reason,
            "adapter_kind": adapter_kind,
            "hooks_verified": hooks_verified,
            "core_version": core_version,
            "capability_digest": capability_digest,
        },
        "capabilities": {},
        "qualification_scope": "offline_only" if options.route_class == "offline" else "local_synthetic_only",
        "config_origins": config_origins or {},
        "effective_limits": _default_limits(),
        "allowed_effects": _zero_effects(),
        "input_fingerprints": input_fingerprints or {},
        "coverage": options.coverage if effective_mode != "standalone" else "unknown",
        "cache_decision": options.cache_decision,
        "budget_state": options.budget_state,
        "status": status,
        "reason_code": reason_code,
        "affected_field": affected_field,
        "next_action": remediation,
        "remediation": remediation,
        "exit_code": exit_code,
        "authorization_granted": False,
        "effects_occurred": False,
    }


def _parse_json_no_duplicates(raw: bytes) -> Any:
    def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, val in pairs:
            if key in out:
                raise Refusal("duplicate_key", f"Duplicate key {key!r} in activation profile.", 2)
            out[key] = val
        return out

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
    except Refusal:
        raise
    except (UnicodeError, ValueError) as exc:
        raise Refusal("invalid_profile", "Activation profile is not valid JSON.", 2) from exc


def _check_no_credential_fields(node: Any, *, depth: int = 0) -> None:
    if depth > 32:
        raise Refusal("invalid_profile", "Activation profile exceeds maximum nesting depth.", 2)
    if isinstance(node, dict):
        for key, val in node.items():
            if isinstance(key, str) and key.lower() in _FORBIDDEN_PROFILE_KEYS:
                raise Refusal(
                    "credential_field_forbidden",
                    f"Activation profile must not include credential field {key!r}.",
                    2,
                )
            _check_no_credential_fields(val, depth=depth + 1)
    elif isinstance(node, list):
        for item in node:
            _check_no_credential_fields(item, depth=depth + 1)


def _inspect_profile_without_core(
    profile_path: Path,
    *,
    workflow: str,
) -> tuple[str, dict[str, list[str]], dict[str, str]]:
    """Minimal strict local validation of `sensei.activation/1` when Core is absent."""
    if profile_path.is_symlink() or not profile_path.is_file():
        raise Refusal("unreadable_profile", "Activation profile must be an existing regular file.", 2)
    try:
        raw = profile_path.read_bytes()
    except OSError as exc:
        raise Refusal("unreadable_profile", "Could not read activation profile.", 2) from exc
    doc = _parse_json_no_duplicates(raw)
    if not isinstance(doc, dict):
        raise Refusal("invalid_profile", "Activation profile must be a JSON object.", 2)
    _check_no_credential_fields(doc)
    extra = set(doc.keys()) - _PROFILE_TOP_KEYS
    if extra:
        raise Refusal("unknown_field", f"Unknown top-level profile field(s): {', '.join(sorted(extra))}.", 2)
    if doc.get("schema") != ACTIVATION_SCHEMA:
        raise Refusal("unsupported_schema", f"Profile schema must be {ACTIVATION_SCHEMA!r}.", 2)

    origins: list[str] = ["builtin_default"]
    mode = "standalone"
    defaults = doc.get("defaults")
    if defaults is not None:
        if not isinstance(defaults, dict):
            raise Refusal("invalid_profile", "Profile defaults must be an object.", 2)
        if "mode" in defaults:
            if defaults["mode"] not in MODES:
                raise Refusal("invalid_mode", f"Invalid profile default mode {defaults['mode']!r}.", 2)
            mode = defaults["mode"]
            origins.append("profile:defaults")

    products = doc.get("products")
    if products is not None:
        if not isinstance(products, dict):
            raise Refusal("invalid_profile", "Profile products must be an object.", 2)
        mgr = products.get(MANAGER_PRODUCT)
        if mgr is not None:
            if not isinstance(mgr, dict):
                raise Refusal("invalid_profile", "Profile product entry must be an object.", 2)
            if "mode" in mgr:
                if mgr["mode"] not in MODES:
                    raise Refusal("invalid_mode", f"Invalid product mode {mgr['mode']!r}.", 2)
                mode = mgr["mode"]
                origins.append(f"profile:product:{MANAGER_PRODUCT}")
            workflows = mgr.get("workflows")
            if workflows is not None:
                if not isinstance(workflows, dict):
                    raise Refusal("invalid_profile", "Profile workflows must be an object.", 2)
                wf = workflows.get(workflow)
                if wf is not None:
                    if not isinstance(wf, dict):
                        raise Refusal("invalid_profile", "Profile workflow entry must be an object.", 2)
                    if "mode" in wf:
                        if wf["mode"] not in MODES:
                            raise Refusal("invalid_mode", f"Invalid workflow mode {wf['mode']!r}.", 2)
                        mode = wf["mode"]
                        origins.append(f"profile:workflow:{workflow}")

    return mode, {"mode": origins}, {"profile_sha256": sha256(raw).hexdigest()}


def _load_core_activation() -> tuple[Any | None, str | None, str | None]:
    """Lazily import `sensei_core.activation` and verify required callable hooks.

    Returns ``(module_or_none, failure_reason_code, core_version_or_none)``.
    """
    try:
        core_pkg = importlib.import_module("sensei_core")
    except ModuleNotFoundError as exc:
        if exc.name == "sensei_core":
            return None, "core_absent", None
        return None, "incompatible_build", None
    except (ImportError, SyntaxError, RuntimeError, ValueError, AttributeError, TypeError, OSError):
        return None, "incompatible_build", None

    core_ver = getattr(core_pkg, "__version__", None)
    safe_ver = core_ver if isinstance(core_ver, str) else None
    try:
        act_mod = importlib.import_module("sensei_core.activation")
    except (ImportError, SyntaxError, RuntimeError, ValueError, AttributeError, TypeError, OSError):
        return None, "incompatible_build", safe_ver

    for hook in REQUIRED_ACTIVATION_HOOKS:
        if not callable(getattr(act_mod, hook, None)):
            return None, "incompatible_build", safe_ver
    return act_mod, None, safe_ver


def resolve_manager_activation(options: ManagerCoreOptions) -> dict[str, Any]:
    """Resolve Manager activation mode and compatibility using Core lazily when needed.

    Never imports ``sensei_core`` for unchanged standalone invocations, never
    opens credentials, and never mutates state.
    """
    if options.core_mode is not None and options.core_mode not in MODES:
        return _build_local_diagnostic(
            options,
            requested_mode="invalid",
            effective_mode="standalone",
            status="refused",
            reason_code="invalid_mode",
            exit_code=2,
            remediation="Specify --core-mode standalone, preview, or enabled.",
            affected_field="core_mode",
        )
    if options.route_class not in ROUTE_CLASSES:
        return _build_local_diagnostic(
            options,
            requested_mode=options.core_mode or "standalone",
            effective_mode="standalone",
            status="refused",
            reason_code="invalid_route_class",
            exit_code=2,
            remediation="Use route class offline, api, or native_cli.",
            affected_field="route_class",
        )

    # Prevent downgrading an already-enabled admitted job back to standalone BEFORE any standalone fast path.
    if options.admitted_mode == "enabled" and (
        options.core_mode == "standalone"
        or (options.core_mode is None and options.core_profile is None)
    ):
        return _build_local_diagnostic(
            options,
            requested_mode="standalone",
            effective_mode="standalone",
            status="refused",
            reason_code="admitted_downgrade_forbidden",
            exit_code=1,
            remediation="An already-admitted enabled operation cannot be downgraded to standalone; keep its original protection or start a new workflow.",
            config_origins={"mode": ["admitted_job", "invocation"]},
        )

    # Fast standalone path: ZERO Core import!
    if options.is_unchanged_standalone():
        return _build_local_diagnostic(
            options,
            requested_mode="standalone",
            effective_mode="standalone",
            status="ready",
            reason_code="standalone_default",
            exit_code=0,
            remediation="Standalone mode active; no Sensei Core integration requested.",
            config_origins={"mode": ["builtin_default"]},
        )

    # Try lazy Core import.
    act_mod, load_error, core_ver = _load_core_activation()
    if act_mod is None:
        # Core is either absent or a same-version wrong build lacking activation hooks.
        profile_mode = "standalone"
        origins: dict[str, list[str]] = {"mode": ["builtin_default"]}
        fps: dict[str, str] = {}
        if options.core_profile is not None:
            try:
                profile_mode, origins, fps = _inspect_profile_without_core(
                    Path(options.core_profile),
                    workflow=options.workflow,
                )
            except Refusal as exc:
                return _build_local_diagnostic(
                    options,
                    requested_mode=options.core_mode or "standalone",
                    effective_mode="standalone",
                    status="refused",
                    reason_code=exc.code,
                    exit_code=exc.exit_code,
                    remediation=exc.message,
                    affected_field="core_profile",
                )
        effective = options.core_mode if options.core_mode is not None else profile_mode
        if options.core_mode is not None:
            origins = {"mode": [*origins.get("mode", []), "invocation"]}
        if options.admitted_mode == "enabled" and effective == "standalone":
            return _build_local_diagnostic(
                options,
                requested_mode="standalone",
                effective_mode="standalone",
                status="refused",
                reason_code="admitted_downgrade_forbidden",
                exit_code=1,
                remediation="An already-admitted enabled operation cannot be downgraded to standalone.",
                config_origins=origins,
                input_fingerprints=fps,
            )
        if effective == "standalone":
            return _build_local_diagnostic(
                options,
                requested_mode="standalone",
                effective_mode="standalone",
                status="ready",
                reason_code="standalone_default",
                exit_code=0,
                remediation="Standalone mode active; Sensei Core is optional and not required.",
                config_origins=origins,
                input_fingerprints=fps,
            )
        # Non-standalone mode requested without compatible Core -> fail closed!
        is_incompat = load_error == "incompatible_build"
        reason = "incompatible_build" if is_incompat else "core_absent"
        remediation = (
            "Installed sensei-core build is missing required activation hooks or does not match the pinned capability digest; install the verified sensei-core wheel or return new work to standalone."
            if is_incompat
            else "Install the pinned sensei-core package to use preview or enabled modes, or omit activation flags for standalone mode."
        )
        return _build_local_diagnostic(
            options,
            requested_mode=effective,
            effective_mode=effective,
            status="hold",
            reason_code=reason,
            exit_code=1,
            remediation=remediation,
            adapter_status="incompatible",
            adapter_kind="same_version_wrong_build" if is_incompat else "absent",
            adapter_reason=reason,
            hooks_verified=False,
            core_version=core_ver,
            config_origins=origins,
            input_fingerprints=fps,
        )

    # Compatible Core activation module loaded: delegate resolution & explanation to Core!
    req_caps = (
        options.required_capabilities
        if options.required_capabilities is not None
        else DEFAULT_REQUIRED_CAPABILITIES.get(options.workflow, ("activation.v1", "knowledge.v1"))
    )
    activation_req = act_mod.ActivationRequest(
        product=MANAGER_PRODUCT,
        workflow=options.workflow,
        route_class=options.route_class,
        requested_mode=options.core_mode,
        profile_path=Path(options.core_profile) if options.core_profile is not None else None,
        required_capabilities=req_caps,
        admitted_mode=options.admitted_mode,
        grant_state=options.grant_state,
        source_state=options.source_state,
        destination_state=options.destination_state,
        coverage=options.coverage,
        cache_decision=options.cache_decision,
        budget_state=options.budget_state,
        expected_capability_digest=options.expected_capability_digest,
    )
    doc = act_mod.explain_activation(activation_req)
    return dict(doc)


def format_manager_explanation_human(doc: dict[str, Any]) -> str:
    """Render deterministic, redacted human output with exact parity to JSON explanation."""
    act_mod, _, _ = _load_core_activation()
    if act_mod is not None:
        return act_mod.format_explanation_human(doc)
    compat = doc["adapter_compatibility"]
    limits = doc["effective_limits"]
    lines = [
        f"schema: {doc['schema']}",
        f"product: {doc['product']}",
        f"workflow: {doc['workflow']}",
        f"route_class: {doc['route_class']}",
        f"mode: requested={doc['requested_mode']} effective={doc['effective_mode']}",
        f"core_version: {doc['core_version'] or 'none'}",
        f"capability_digest: {doc['capability_digest'] or 'none'}",
        (
            "adapter_compatibility: "
            f"status={compat['status']} adapter={compat['adapter_kind']} "
            f"hooks_verified={str(compat['hooks_verified']).lower()} reason={compat['reason_code']}"
        ),
        f"qualification_scope: {doc['qualification_scope']}",
        f"status: {doc['status']}",
        f"reason_code: {doc['reason_code']}",
        f"exit_code: {doc['exit_code']}",
        f"coverage: {doc['coverage']}",
        f"cache_decision: {doc['cache_decision']}",
        f"budget_state: {doc['budget_state']}",
        (
            "limits: "
            f"allow_network={str(limits['allow_network']).lower()} "
            f"budget_units={limits['budget_units']} "
            f"privacy={limits['privacy']} "
            f"read_roots={limits['read_roots_count']} "
            f"routes={','.join(limits['allowed_routes']) or 'none'} "
            f"cache_enabled={str(limits['cache_enabled']).lower()}"
        ),
    ]
    if doc.get("affected_field"):
        lines.append(f"affected_field: {doc['affected_field']}")
    if doc["capabilities"]:
        caps = ", ".join(f"{k}={v}" for k, v in sorted(doc["capabilities"].items()))
        lines.append(f"capabilities: {caps}")
    else:
        lines.append("capabilities: none")
    if doc["config_origins"]:
        origins = ", ".join(f"{k}={'->'.join(v)}" for k, v in sorted(doc["config_origins"].items()))
        lines.append(f"config_origins: {origins}")
    else:
        lines.append("config_origins: none")
    if doc["input_fingerprints"]:
        fps = ", ".join(f"{k}={v[:12]}" for k, v in sorted(doc["input_fingerprints"].items()))
        lines.append(f"input_fingerprints: {fps}")
    else:
        lines.append("input_fingerprints: none")
    lines.append(f"next_action: {doc['next_action']}")
    lines.append(f"authorization_granted: {str(doc['authorization_granted']).lower()}")
    lines.append(f"effects_occurred: {str(doc['effects_occurred']).lower()}")
    return "\n".join(lines) + "\n"


def explain_manager_activation(options: ManagerCoreOptions) -> tuple[dict[str, Any], str, int]:
    """Typed library entry point returning ``(json_doc, human_text, exit_code)`` with zero effects."""
    doc = resolve_manager_activation(options)
    human = format_manager_explanation_human(doc)
    return doc, human, int(doc["exit_code"])


def summarize_impact_preview(
    impact: dict[str, Any],
    *,
    activation: dict[str, Any],
    norm_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a redacted advisory preview summary with zero side effects and zero authority."""
    stories = impact.get("stories") if isinstance(impact.get("stories"), dict) else {}
    disposition = impact.get("disposition") if isinstance(impact.get("disposition"), dict) else {}
    parallel_batches = list(impact.get("parallel_batches") or ())

    affected_stories: list[str] = []
    retained_stories: list[str] = []
    admitted_stories: list[str] = []
    unresolved_peers: list[dict[str, Any]] = []
    advisory_followups: list[dict[str, Any]] = []
    story_table: list[dict[str, Any]] = []

    for sid in sorted(disposition):
        disp = disposition[sid]
        if disp == "preserve_admitted":
            admitted_stories.append(sid)
        elif disp == "preserve_pending":
            retained_stories.append(sid)
        elif disp in ("replan_pending", "new_pending", "retire_pending"):
            affected_stories.append(sid)

    for sid in sorted(stories):
        view = stories[sid]
        if not isinstance(view, dict):
            continue
        reasons = list(view.get("reasons") or ())
        status = view.get("status", "hold")
        retry_map = view.get("retry") if isinstance(view.get("retry"), dict) else {}
        for pol_id, assess in sorted(retry_map.items()):
            if not isinstance(assess, dict):
                continue
            if assess.get("status") == "unknown":
                unresolved_peers.append({
                    "story_id": sid,
                    "policy_id": pol_id,
                    "reason": "missing_or_unknown_peer_observation",
                })
            for fup in assess.get("followups") or ():
                if isinstance(fup, dict):
                    advisory_followups.append({
                        "story_id": sid,
                        "policy_id": pol_id,
                        "layer": fup.get("layer"),
                        "scheduled": False,
                        "authorized": False,
                    })
        for reason in reasons:
            if reason in ("unresolved_interface", "unresolved_dependency", "unobserved_edit", "outside_scope", "retry_unknown"):
                unresolved_peers.append({"story_id": sid, "reason": reason})
        story_table.append({
            "story_id": sid,
            "disposition": disposition.get(sid, "unknown"),
            "status": status,
            "reasons": reasons,
            "edit_count": len(view.get("edits") or ()),
            "obligation_count": len(view.get("obligations") or ()),
            "predecessors": list(view.get("predecessors") or ()),
        })

    for sid in admitted_stories:
        if sid not in stories:
            story_table.append({
                "story_id": sid,
                "disposition": "preserve_admitted",
                "status": "admitted_preserved",
                "reasons": [],
                "edit_count": 0,
                "obligation_count": 0,
                "predecessors": [],
            })

    ready_count = sum(1 for row in stories.values() if isinstance(row, dict) and row.get("status") == "ready")
    hold_count = sum(1 for row in stories.values() if isinstance(row, dict) and row.get("status") == "hold")
    no_change_count = sum(1 for row in stories.values() if isinstance(row, dict) and row.get("status") == "no_change")

    preview_status = "ready" if impact.get("status") in ("ready", "no_change") else "hold"
    return {
        "schema": "sensei.manager.core-preview/1.0",
        "mode": "preview",
        "status": preview_status,
        "impact_status": impact.get("status"),
        "activation": {
            "effective_mode": activation["effective_mode"],
            "status": activation["status"],
            "reason_code": activation["reason_code"],
            "core_version": activation.get("core_version"),
            "capability_digest": activation.get("capability_digest"),
            "config_origins": activation.get("config_origins", {}),
        },
        "affected_stories": affected_stories,
        "retained_stories": retained_stories,
        "admitted_stories": admitted_stories,
        "unresolved_peers": unresolved_peers,
        "advisory_followups": advisory_followups,
        "proposed_batches": parallel_batches,
        "story_table": story_table,
        "estimated_work": {
            "ready_stories": ready_count,
            "held_stories": hold_count,
            "unchanged_stories": no_change_count,
            "preserved_admitted_stories": len(admitted_stories),
            "proposed_batch_count": len(parallel_batches),
            "estimated_model_calls": 3 if (norm_request is not None and ready_count > 0 and hold_count == 0) else 0,
        },
        "impact": impact,
        "plan": None,
        "calls_made": 0,
        "authorization_granted": False,
        "delivery_authorized": False,
        "effects_occurred": False,
    }


def run_initiative_impact(
    impact_input: dict[str, Any],
    *,
    core_options: ManagerCoreOptions | None = None,
) -> tuple[dict[str, Any], int]:
    """Typed library entry point matching `manager-sensei initiative impact` with Core modes."""
    from .planner_impact import plan_impact

    opts = core_options or ManagerCoreOptions(workflow="initiative", route_class="offline")
    if opts.core_explain:
        doc, _, code = explain_manager_activation(opts)
        return doc, code

    activation = resolve_manager_activation(opts)
    if activation["status"] != "ready":
        return activation, int(activation["exit_code"])

    result = plan_impact(**impact_input)
    if activation["effective_mode"] == "standalone":
        return result, 3 if result["status"] == "hold" else 0

    preview = summarize_impact_preview(result, activation=activation)
    if activation["effective_mode"] == "preview":
        return preview, 3 if result["status"] == "hold" else 0

    # Enabled mode: impact remains advisory with zero new authority.
    out = dict(result)
    out["activation"] = preview["activation"]
    out["story_table"] = preview["story_table"]
    out["effects_occurred"] = False
    out["delivery_authorized"] = False
    return out, 3 if result["status"] == "hold" else 0


__all__ = [
    "ACTIVATION_SCHEMA",
    "DEFAULT_REQUIRED_CAPABILITIES",
    "DIAGNOSTIC_SCHEMA",
    "MANAGER_PRODUCT",
    "MODES",
    "ManagerCoreOptions",
    "PINNED_CAPABILITY_DIGEST",
    "REQUIRED_ACTIVATION_HOOKS",
    "ROUTE_CLASSES",
    "explain_manager_activation",
    "format_manager_explanation_human",
    "resolve_manager_activation",
    "run_initiative_impact",
    "summarize_impact_preview",
]
