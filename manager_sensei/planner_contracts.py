"""Closed contracts, route resolution, and budget enforcement for live initiative planning (#113).

Defines the versioned stage input/output schema identifiers, the common stage
input envelope validator, deterministic default + per-stage route resolution
with zero hidden fallback, and hard call/byte/time budget accounting.
"""
from __future__ import annotations

import math
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .core import COMMIT, HEX, Refusal, closed, require, sha
from .llm_routing import (
    OPERATION_KEYS, load_repository_config, resolve_call_pool, resolve_route_fields,
    validate_registered_stage_overrides,
)
from .planner_cli_profile import (
    HeldMuseCLIProfile, NativeCLIProfile, resolve_codex_profile, resolve_gemini_cli_profile, resolve_muse_cli_profile,
)
from .provider_options import RouteOptions, first_party_responses_endpoint, resolve_route_options

PLANNER_CONFIG_SCHEMA = "sensei.manager.planner-config/1.0"
PRODUCT_INPUT_SCHEMA = "sensei.manager.product-input/1.0"
PRODUCT_BRIEF_SCHEMA = "sensei.manager.product-brief/1.0"
ARCHITECTURE_INPUT_SCHEMA = "sensei.manager.architecture-input/1.0"
ARCHITECTURE_PROPOSAL_SCHEMA = "sensei.manager.architecture-proposal/1.0"
DELIVERY_INPUT_SCHEMA = "sensei.manager.delivery-input/1.0"
DELIVERY_PLAN_SCHEMA = "sensei.manager.delivery-plan/1.0"
ADVICE_INPUT_SCHEMA = "sensei.manager.advice-input/1.0"
ADVICE_OUTPUT_SCHEMA = "sensei.manager.advice/1.0"
STAGE_RECEIPT_SCHEMA = "sensei.manager.stage-receipt/1.0"
PLANNER_RUN_RECEIPT_SCHEMA = "sensei.manager.planner-run-receipt/1.0"

PLANNER_STAGES: tuple[str, ...] = ("product", "architect", "tech_lead")

STAGE_INPUT_SCHEMAS: dict[str, str] = {
    "product": PRODUCT_INPUT_SCHEMA,
    "architect": ARCHITECTURE_INPUT_SCHEMA,
    "tech_lead": DELIVERY_INPUT_SCHEMA,
}

STAGE_OUTPUT_SCHEMAS: dict[str, str] = {
    "product": PRODUCT_BRIEF_SCHEMA,
    "architect": ARCHITECTURE_PROPOSAL_SCHEMA,
    "tech_lead": DELIVERY_PLAN_SCHEMA,
}

ENVELOPE_FIELDS: tuple[str, ...] = (
    "schema",
    "stage",
    "subject",
    "request_digest",
    "upstream",
    "payload",
)

UPSTREAM_REF_FIELDS: tuple[str, ...] = (
    "artifact_id",
    "artifact_digest",
    "projection_digest",
)

SUBJECT_FIELDS: tuple[str, ...] = ("repo", "base", "head")

_ROUTE_KEYS: frozenset[str] = frozenset({
    "reasoning", "provider_options",
    "provider",
    "model",
    "endpoint",
    "api_key_env",
    *OPERATION_KEYS,
    "allow_custom_endpoint",
})

_LIMIT_KEYS: frozenset[str] = frozenset({
    "max_calls",
    "max_total_bytes",
    "max_request_bytes",
    "max_response_bytes",
    "max_total_seconds",
    "stage_timeout_seconds",
    "context_headroom_bytes",
})

OPENAI_FIRST_PARTY_ENDPOINT = "https://api.openai.com/v1/chat/completions"

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

SUPPORTED_PROVIDERS: dict[str, dict[str, Any]] = {
    "local-ollama": {
        "protocol": "ollama",
        "default_endpoint": "http://127.0.0.1:11434/api/chat",
        "default_api_key_env": None,
        "requires_api_key": False,
        "requires_explicit_endpoint": False,
    },
    "cloud-ollama": {
        "protocol": "ollama",
        "default_endpoint": "https://ollama.com/api/chat",
        "default_api_key_env": "OLLAMA_API_KEY",
        "requires_api_key": True,
        "requires_explicit_endpoint": False,
    },
    "deepseek": {
        "protocol": "openai",
        "default_endpoint": "https://api.deepseek.com/chat/completions",
        "default_api_key_env": "DEEPSEEK_API_KEY",
        "requires_api_key": True,
        "requires_explicit_endpoint": False,
    },
    "openrouter": {
        "protocol": "openai",
        "default_endpoint": "https://openrouter.ai/api/v1/chat/completions",
        "default_api_key_env": "OPENROUTER_API_KEY",
        "requires_api_key": True,
        "requires_explicit_endpoint": False,
    },
    "gemini-cli": {
        "protocol": "gemini-headless-json",
        "default_endpoint": None,
        "default_api_key_env": None,
        "requires_api_key": False,
        "requires_explicit_endpoint": False,
    },
    # Recognized for held fixture configuration. The native resolver and
    # transport enforce launch admission independently of this metadata.
    "muse": {
        "protocol": "muse-staged-jsonl",
        "default_endpoint": None,
        "default_api_key_env": None,
        "requires_api_key": False,
        "requires_explicit_endpoint": False,
    },
    "codex": {
        "protocol": "codex-jsonl",
        "default_endpoint": None,
        "default_api_key_env": None,
        "requires_api_key": False,
        "requires_explicit_endpoint": False,
    },
    "openai": {
        "protocol": "openai",
        "default_endpoint": OPENAI_FIRST_PARTY_ENDPOINT,
        "default_api_key_env": "OPENAI_API_KEY",
        "requires_api_key": True,
        "requires_explicit_endpoint": False,
    },
    "openai-compatible": {
        "protocol": "openai",
        "default_endpoint": None,
        "default_api_key_env": "OPENAI_API_KEY",
        "requires_api_key": True,
        "requires_explicit_endpoint": True,
    },
}

DEFAULT_PLANNER_LIMITS: dict[str, Any] = {
    "max_calls": 6,
    "max_total_bytes": 524288,
    "max_request_bytes": 131072,
    "max_response_bytes": 131072,
    "max_total_seconds": 300.0,
    "stage_timeout_seconds": 120.0,
    "context_headroom_bytes": 0,
}


class PlannerDispatchHold(Refusal):
    """A stopped operation with non-sensitive accounting for attempted calls."""

    def __init__(self, refusal: Refusal, *, stage: str, budget: PlannerBudget):
        super().__init__(refusal.code, refusal.message, refusal.exit_code)
        self.receipt_write_error: dict[str, str] | None = None
        self.receipt = {
            "schema": PLANNER_RUN_RECEIPT_SCHEMA, "status": "held", "held_at_stage": stage,
            "reason": refusal.code, "calls_made": budget.calls_used,
            "budget": budget.snapshot(), "delivery_authorized": False,
        }


class PlannerReceiptWriteError(Refusal):
    """A completed planner result remains available when its receipt cannot be saved."""

    def __init__(self, refusal: Refusal, result: dict[str, Any]):
        super().__init__(refusal.code, refusal.message, refusal.exit_code)
        self.result = result


@dataclass(frozen=True)
class ResolvedStageRoute:
    """Validated effective route for one planner stage."""

    stage: str
    provider: str
    protocol: str
    model: str
    endpoint: str
    api_key_env: str | None
    timeout_seconds: float
    overridden: bool
    route_sources: tuple[tuple[str, str], ...] = ()
    routing_stage: str | None = None
    options: RouteOptions = field(default_factory=RouteOptions)
    discarded_route_options: tuple[tuple[str, str], ...] = ()
    requested_timeout_seconds: float | None = None
    run_max_calls: int | None = None
    max_calls: int | None = None
    max_retries: int | None = None
    cli_profile: NativeCLIProfile | HeldMuseCLIProfile | None = field(default=None, repr=False)
    # Per-attempt monotonic time. Excluded from durable configuration identity.
    dispatch_deadline: float | None = field(default=None, repr=False, compare=False)

    def operations(self, budget: PlannerBudget, default_retries: int = 1) -> dict[str, Any]:
        sources = dict(self.route_sources)
        timeout = self.requested_timeout_seconds
        tokens = self.options.max_output_tokens
        retries = default_retries if self.max_retries is None else self.max_retries
        cap = min(self.max_calls or budget.max_calls, budget.max_calls)
        return {
            "max_output_tokens": {
                "requested": tokens, "effective": tokens, "default": None,
                "source": (sources.get("max_output_tokens") or sources.get("provider_options"))
                          if tokens is not None else "provider_default",
            },
            "timeout_seconds": {
                "requested": timeout, "effective": self.timeout_seconds, "default": budget.stage_timeout_seconds,
                "source": sources.get("timeout_seconds", budget.source("stage_timeout_seconds")),
            },
            "max_calls": {
                "requested": self.max_calls, "effective": cap, "default": budget.max_calls,
                "source": sources.get("max_calls", budget.source("max_calls")),
            },
            "max_retries": {
                "requested": self.max_retries, "effective": min(retries, cap - 1), "default": default_retries,
                "source": sources.get("max_retries", "native_default"),
            },
        }

    def execution_sha256(self, budget: PlannerBudget) -> str:
        # Endpoint identity is bound without exporting the URL or credentials.
        return sha({
            "stage": self.stage, "routing_stage": self.routing_stage, "provider": self.provider,
            "model": self.model, "protocol": self.protocol, "endpoint": self.endpoint,
            "options": self.options.public_summary(), "budget": budget.policy(),
            "operations": {k: v["effective"] for k, v in self.operations(budget).items()},
            **({"native_cli": self.cli_profile.route_binding()} if self.cli_profile else {}),
        })

    def public_summary(self) -> dict[str, str]:
        """Return non-secret route metadata safe for receipts and diagnostics."""
        return {"provider": self.provider, "model": self.model}


@dataclass(frozen=True)
class DispatchWindow:
    index: int
    started: float
    deadline: float
    cancel_unsent: Callable[[], None]


@dataclass
class PlannerBudget:
    """Hard call, byte, and wall-time budget shared across all calls including repairs."""

    max_calls: int = DEFAULT_PLANNER_LIMITS["max_calls"]
    max_total_bytes: int = DEFAULT_PLANNER_LIMITS["max_total_bytes"]
    max_request_bytes: int = DEFAULT_PLANNER_LIMITS["max_request_bytes"]
    max_response_bytes: int = DEFAULT_PLANNER_LIMITS["max_response_bytes"]
    max_total_seconds: float = DEFAULT_PLANNER_LIMITS["max_total_seconds"]
    stage_timeout_seconds: float = DEFAULT_PLANNER_LIMITS["stage_timeout_seconds"]
    context_headroom_bytes: int = 0
    requested_max_calls: int | None = None
    requested_calls_source: str | None = None
    limit_sources: dict[str, str] = field(default_factory=dict)
    reserved_calls: int = 0
    calls_used: int = 0
    bytes_sent: int = 0
    bytes_received: int = 0
    _started_at: float = field(default_factory=lambda: time.monotonic(), repr=False)
    attempts: list[dict[str, Any]] = field(default_factory=list, repr=False)
    optional_stage: bool = False
    restored_elapsed_seconds: float = field(default=0.0, repr=False)
    restored_unsettled_provider_attempts: int = field(default=0, init=False, repr=False)
    before_dispatch: Callable[[int, int], Callable[[], None] | None] | None = field(default=None, repr=False)
    response_returned: Callable[[dict[str, Any]], None] | None = field(default=None, repr=False)
    evidence_binding: dict[str, Any] | None = field(default=None, init=False, repr=False)
    dispatch_binding: dict[str, Any] | None = field(default=None, init=False, repr=False)

    @property
    def total_bytes(self) -> int:
        return self.bytes_sent + self.bytes_received

    @property
    def elapsed_seconds(self) -> float:
        return self.restored_elapsed_seconds + max(0.0, time.monotonic() - self._started_at)

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.max_total_seconds - self.elapsed_seconds)

    def source(self, key: str) -> str:
        return self.limit_sources.get(key, "native_default")

    def policy(self) -> dict[str, Any]:
        return {key: getattr(self, key) for key in DEFAULT_PLANNER_LIMITS}

    def explain(self) -> dict[str, Any]:
        return {
            **self.policy(),
            "defaults": dict(DEFAULT_PLANNER_LIMITS),
            "sources": {key: self.source(key) for key in DEFAULT_PLANNER_LIMITS},
            "requested_max_calls": self.requested_max_calls,
            "requested_calls_source": self.requested_calls_source,
            "response_reservation_bytes": self.max_response_bytes,
            "request_capacity_bytes": self.max_request_bytes - self.context_headroom_bytes,
            "deadline_basis": "elapsed_wall_time_including_resume_wait",
        }

    def check_before_call(self, *, request_bytes: int) -> None:
        require(type(request_bytes) is int and request_bytes >= 0, "invalid_contract",
                "Measured request bytes must be a nonnegative integer.", 3)
        if self.calls_used + self.reserved_calls >= self.max_calls:
            if self.optional_stage:
                raise Refusal("required_calls_reserved", "Remaining calls are reserved for required stages.", 3)
            raise Refusal(
                "budget_exceeded",
                f"Planner call budget exhausted ({self.calls_used}/{self.max_calls}, "
                f"{self.reserved_calls} required downstream calls reserved).",
                3,
            )
        if request_bytes + self.context_headroom_bytes > self.max_request_bytes:
            raise Refusal(
                "budget_exceeded",
                f"Stage request size {request_bytes} plus {self.context_headroom_bytes} bytes of headroom "
                f"exceeds max_request_bytes ({self.max_request_bytes}).",
                3,
            )
        if self.total_bytes + request_bytes + self.max_response_bytes > self.max_total_bytes:
            raise Refusal(
                "budget_exceeded",
                f"Cannot reserve {self.max_response_bytes} response bytes with {request_bytes} request bytes "
                f"and {self.max_total_bytes - self.total_bytes} bytes remaining.",
                3,
            )
        if self.elapsed_seconds >= self.max_total_seconds:
            raise Refusal(
                "budget_exceeded",
                f"Planner time budget exhausted ({self.elapsed_seconds:.2f}s/{self.max_total_seconds:.2f}s).",
                3,
            )

    def record_attempt(self, *, request_bytes: int) -> int:
        return self.begin_dispatch(request_bytes=request_bytes, timeout_seconds=self.stage_timeout_seconds).index

    def begin_dispatch(self, *, request_bytes: int, timeout_seconds: float) -> DispatchWindow:
        self.check_before_call(request_bytes=request_bytes)
        index = self.calls_used + 1
        # The same absolute deadline covers the marker, request setup and I/O.
        started = time.monotonic()
        run_deadline = self._started_at + self.max_total_seconds - self.restored_elapsed_seconds
        deadline = min(run_deadline, started + timeout_seconds)
        clear_marker = self.before_dispatch(index, request_bytes) if self.before_dispatch else None
        if deadline <= time.monotonic():
            if clear_marker is not None:
                clear_marker()
            raise Refusal("budget_exceeded", "No dispatch time remains.", 3)
        self.calls_used = index
        self.bytes_sent += request_bytes

        def cancel_unsent() -> None:
            # Only the transport's pre-I/O refusal proves that it did not send.
            if clear_marker is not None:
                clear_marker()
            self.calls_used -= 1
            self.bytes_sent -= request_bytes

        return DispatchWindow(index, started, deadline, cancel_unsent)

    def record_response(self, *, response_bytes: int) -> None:
        require(type(response_bytes) is int and response_bytes >= 0, "invalid_contract",
                "Measured response bytes must be a nonnegative integer.", 3)
        # Charge the observed wire bytes even on a terminal, over-limit read.
        self.bytes_received += response_bytes
        if response_bytes > self.max_response_bytes:
            raise Refusal(
                "budget_exceeded",
                f"response_byte_limit: read {response_bytes} bytes, max_response_bytes={self.max_response_bytes}. "
                "Response incomplete. No automatic retry.",
                3,
            )
        projected_total = self.total_bytes
        if projected_total > self.max_total_bytes:
            raise Refusal(
                "budget_exceeded",
                f"Planner byte budget exceeded after response ({projected_total}/{self.max_total_bytes}).",
                3,
            )

    def snapshot(self) -> dict[str, Any]:
        # An unavailable timing measurement must not make a charged hold
        # impossible to serialize. Keep all byte, call and completion evidence.
        def seconds(value: float) -> float | None:
            return round(value, 4) if math.isfinite(value) else None

        elapsed = self.elapsed_seconds
        accounting_error = ("planner_attempt_journal_invalid", "Retained planner accounting is invalid.", 3)
        require(all(isinstance(row, dict) and type(row.get("elapsed_seconds")) in (int, float)
                    for row in self.attempts), *accounting_error)
        attempts = [dict(row) for row in self.attempts]
        try:
            active = sum(row["elapsed_seconds"] for row in attempts)
            observed = seconds(active)
            for row in attempts:
                timing = row["elapsed_seconds"]
                if math.isfinite(timing):
                    require(timing >= 0, *accounting_error)
                else:
                    row["elapsed_seconds"] = None
        except OverflowError:
            raise Refusal(*accounting_error) from None
        usage = {}
        provider_attempts = [row for row in attempts if "provider_intent" in row]
        if provider_attempts or self.restored_unsettled_provider_attempts or any("provider_usage" in row for row in attempts):
            from .planner_provider import usage_totals

            unsettled = self.restored_unsettled_provider_attempts + sum(
                "provider_usage" not in row for row in provider_attempts
            )
            usage = {"provider_usage": {**usage_totals(attempts), "unsettled": unsettled}}
        return {
            **self.explain(), **usage,
            "calls_used": self.calls_used,
            "attempts": attempts,
            "remaining_calls": self.max_calls - self.calls_used,
            "remaining_bytes": self.max_total_bytes - self.total_bytes,
            "bytes_sent": self.bytes_sent,
            "bytes_received": self.bytes_received,
            "total_bytes": self.total_bytes,
            "remaining_seconds": seconds(self.remaining_seconds),
            "restored_wall_seconds": seconds(self.restored_elapsed_seconds),
            "elapsed_seconds": seconds(elapsed),
            "observed_call_seconds": observed,
            "other_wall_seconds": seconds(max(0.0, elapsed - active)) if observed is not None else None,
        }


def _validate_planner_schema(config: dict[str, Any]) -> None:
    if "schema" in config:
        require(
            config["schema"] == PLANNER_CONFIG_SCHEMA,
            "invalid_planner_config",
            f"Unsupported planner config schema: {config['schema']!r}.",
            2,
        )


def _unwrap_planner_config(config: dict[str, Any]) -> dict[str, Any]:
    require(isinstance(config, dict), "invalid_planner_config", "Planner config must be a JSON object.", 2)
    _validate_planner_schema(config)
    if "planner" in config:
        allowed_outer = {"schema", "planner"}
        extra = set(config.keys()) - allowed_outer
        require(not extra, "invalid_planner_config", f"Unexpected top-level planner config keys: {', '.join(sorted(extra))}.", 2)
        inner = config["planner"]
        require(isinstance(inner, dict), "invalid_planner_config", "'planner' config entry must be a JSON object.", 2)
        _validate_planner_schema(inner)
        return inner
    return config


def build_planner_budget(config: dict[str, Any] | None = None) -> PlannerBudget:
    """Build and validate a ``PlannerBudget`` from optional config limits."""
    raw_limits: dict[str, Any] = {}
    if config is not None:
        inner = _unwrap_planner_config(config)
        if "limits" in inner:
            supplied = inner["limits"]
            require(isinstance(supplied, dict), "invalid_planner_config", "planner.limits must be a JSON object.", 2)
            extra = set(supplied.keys()) - _LIMIT_KEYS
            require(not extra, "invalid_planner_config", f"Unknown planner.limits keys: {', '.join(sorted(extra))}.", 2)
            raw_limits = supplied
    merged = {**DEFAULT_PLANNER_LIMITS, **raw_limits}
    for key in ("max_calls", "max_total_bytes", "max_request_bytes", "max_response_bytes"):
        val = merged[key]
        require(type(val) is int and val >= 1, "invalid_planner_config", f"planner.limits.{key} must be a positive integer.", 2)
    headroom = merged["context_headroom_bytes"]
    require(type(headroom) is int and 0 <= headroom < merged["max_request_bytes"], "invalid_planner_config",
            "context_headroom_bytes must be nonnegative and leave positive request capacity.", 2)
    for key in ("max_total_seconds", "stage_timeout_seconds"):
        val = merged[key]
        require(
            type(val) in (int, float) and 0 < val <= sys.float_info.max,
            "invalid_planner_config",
            f"planner.limits.{key} must be a positive number.",
            2,
        )
    return PlannerBudget(
        max_calls=int(merged["max_calls"]),
        context_headroom_bytes=headroom,
        limit_sources={key: f"planner.limits.{key}" for key in raw_limits},
        max_total_bytes=int(merged["max_total_bytes"]),
        max_request_bytes=int(merged["max_request_bytes"]),
        max_response_bytes=int(merged["max_response_bytes"]),
        max_total_seconds=float(merged["max_total_seconds"]),
        stage_timeout_seconds=float(merged["stage_timeout_seconds"]),
    )


def _validate_endpoint(provider: str, endpoint: str, *, allow_custom_endpoint: bool) -> str:
    require(isinstance(endpoint, str) and bool(endpoint.strip()), "unavailable_route", f"Empty endpoint for provider {provider!r}.", 3)
    parsed = urlparse(endpoint.strip())
    require(
        parsed.scheme in ("http", "https") and bool(parsed.hostname),
        "unavailable_route",
        f"Invalid endpoint URL scheme/host for provider {provider!r}.",
        3,
    )
    host = (parsed.hostname or "").lower()
    if provider == "local-ollama" and host not in _LOOPBACK_HOSTS and not allow_custom_endpoint:
        raise Refusal(
            "unavailable_route",
            f"local-ollama endpoint host {host!r} is not loopback; set allow_custom_endpoint=true to permit it.",
            3,
        )
    spec = SUPPORTED_PROVIDERS[provider]
    default_ep = spec["default_endpoint"]
    if default_ep is not None and endpoint.strip() != default_ep and not allow_custom_endpoint:
        raise Refusal(
            "unavailable_route",
            f"Custom endpoint override for provider {provider!r} requires allow_custom_endpoint=true.",
            3,
        )
    if provider != "local-ollama" and parsed.scheme != "https" and host not in _LOOPBACK_HOSTS:
        raise Refusal(
            "unavailable_route",
            f"Non-loopback endpoint for provider {provider!r} must use https.",
            3,
        )
    return endpoint.strip()


def resolve_stage_routes(config: dict[str, Any], **kwargs: Any) -> dict[str, ResolvedStageRoute]:
    return resolve_planner_routes(config, **kwargs)[0]


def resolve_planner_routes(
    config: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    require_credentials: bool = True,
    extra_stages: tuple[str, ...] = (),
    stage_route_overrides: dict[str, dict[str, Any]] | None = None,
    repository_config: dict[str, Any] | None = None,
    repository_root: Path | None = None,
    invocation_route: dict[str, Any] | None = None,
) -> tuple[dict[str, ResolvedStageRoute], PlannerBudget]:
    """Resolve and validate one effective route per planning stage with zero hidden fallback."""
    inner = _unwrap_planner_config(config)
    allowed_inner = {"schema", "default", "stages", "limits"}
    extra_inner = set(inner.keys()) - allowed_inner
    require(
        not extra_inner,
        "invalid_planner_config",
        f"Unknown planner config keys: {', '.join(sorted(extra_inner))}.",
        2,
    )
    default_cfg = inner.get("default", {})
    require(isinstance(default_cfg, dict), "invalid_planner_config", "planner.default must be an object.", 2)
    extra_def = set(default_cfg.keys()) - _ROUTE_KEYS
    require(not extra_def, "invalid_planner_config", f"Unknown planner.default keys: {', '.join(sorted(extra_def))}.", 2)

    all_stages: tuple[str, ...] = tuple(dict.fromkeys((*PLANNER_STAGES, *extra_stages)))
    stages_cfg = inner.get("stages", {})
    require(isinstance(stages_cfg, dict), "invalid_planner_config", "planner.stages must be a JSON object.", 2)
    unknown_stages = set(stages_cfg.keys()) - set(all_stages)
    require(
        not unknown_stages,
        "unavailable_route",
        f"Unknown planner stage override(s): {', '.join(sorted(unknown_stages))}.",
        3,
    )

    overlay_routes = stage_route_overrides or {}
    budget = build_planner_budget(config)
    active_env = os.environ if env is None else env
    resolved: dict[str, ResolvedStageRoute] = {}

    logical_stages = {"product": "pm", "architect": "architect", "tech_lead": "tech-lead"}
    logical_stages.update({stage: f"advice-{stage}" for stage in extra_stages})
    shared = load_repository_config(repository_root) if repository_config is None else repository_config
    requested, source = resolve_call_pool("manager", default_cfg, shared, active_env, invocation_route)
    if requested is not None:
        budget.requested_max_calls = requested
        budget.requested_calls_source = source
        # An authored aggregate ceiling still binds a portable run request.
        if "max_calls" not in budget.limit_sources or requested <= budget.max_calls:
            budget.max_calls = requested
            budget.limit_sources["max_calls"] = source
    validate_registered_stage_overrides(
        "manager", (*logical_stages.values(), "stage2-coder", "pilot-106-coder"), shared, active_env,
    )

    for stage in all_stages:
        layers = [("planner.default", default_cfg)]
        for layer_label, overrides in (
            (f"planner.stages.{stage}", stages_cfg),
            (f"overlay.route.{stage}", overlay_routes),
        ):
            if stage not in overrides:
                continue
            layer = overrides[stage]
            require(isinstance(layer, dict), "invalid_planner_config", f"{layer_label} must be a JSON object.", 2)
            extra_ov = set(layer.keys()) - _ROUTE_KEYS
            require(
                not extra_ov,
                "invalid_planner_config",
                f"Unknown {layer_label} keys: {', '.join(sorted(extra_ov))}.",
                2,
            )
            layers.append((layer_label, layer))

        effective, provenance = resolve_route_fields(
            "manager", logical_stages[stage], native_layers=layers,
            repository_config=shared, env=active_env, invocation=invocation_route, first_party_openai=True,
        )
        resolved[stage] = validate_effective_route(
            stage, effective, provenance, budget=budget, env=active_env,
            require_credentials=require_credentials,
            routing_stage=logical_stages[stage],
            overridden=len(layers) > 1 or any(value != "planner.default" for value in provenance.values()),
        )

    return resolved, budget


def validate_effective_route(
    stage: str,
    effective: dict[str, Any],
    provenance: dict[str, str],
    *,
    budget: PlannerBudget,
    env: dict[str, str] | None = None,
    require_credentials: bool = True,
    overridden: bool = True,
    routing_stage: str | None = None,
) -> ResolvedStageRoute:
    """Validate an explicitly selected route using the existing Manager transport policy."""
    active_env = os.environ if env is None else env
    provider = effective.get("provider")
    require(
        isinstance(provider, str) and provider in SUPPORTED_PROVIDERS,
        "unavailable_route",
        f"Unsupported planner provider for stage {stage!r}: {provider!r}.",
        3,
    )
    spec = SUPPORTED_PROVIDERS[provider]

    model = effective.get("model")
    require(
        isinstance(model, str) and bool(model.strip()),
        "unavailable_route",
        f"Missing or empty model ID for stage {stage!r} (provider {provider!r}).",
        3,
    )
    model = model.strip()

    native_profiles = {"codex": resolve_codex_profile, "gemini-cli": resolve_gemini_cli_profile,
                       "muse": resolve_muse_cli_profile}
    if provider in native_profiles:
        # A native process has no endpoint or API credential alias.
        profile = native_profiles[provider](model, effective, active_env, require_credentials=require_credentials)
        timeout = effective.get("timeout_seconds", budget.stage_timeout_seconds)
        require(type(timeout) in (int, float) and timeout > 0, "invalid_planner_config",
                f"Invalid timeout_seconds for stage {stage!r}.", 2)
        return ResolvedStageRoute(
            stage=stage, provider=provider, protocol=spec["protocol"], model=model, endpoint="",
            api_key_env=None, timeout_seconds=min(float(timeout), budget.max_total_seconds),
            overridden=overridden, route_sources=tuple(sorted(provenance.items())), routing_stage=routing_stage,
            requested_timeout_seconds=effective.get("timeout_seconds"), run_max_calls=budget.requested_max_calls,
            max_calls=effective.get("max_calls"), max_retries=effective.get("max_retries"),
            discarded_route_options=tuple(sorted(effective.get("discarded_route_options", {}).items())),
            cli_profile=profile,
        )
    allow_custom = bool(effective.get("allow_custom_endpoint", False))
    endpoint = effective.get("endpoint")
    if provider == "openai":
        pinned_endpoint = spec["default_endpoint"]
        require(endpoint in (None, pinned_endpoint) and not allow_custom,
                "unavailable_route",
                f"First-party {provider!r} cannot use a custom endpoint at stage {stage!r}.", 3)
        require(effective.get("api_key_env", spec["default_api_key_env"]) == spec["default_api_key_env"],
                "unavailable_route",
                f"First-party {provider!r} requires its declared credential at stage {stage!r}.", 3)
    if endpoint is None:
        # Explicit portable selection of this adapter uses its qualified
        # first-party capability. Keep the existing native custom route
        # contract: a native OpenAI-compatible route specifies its URL.
        portable_openai = provider == "openai-compatible" and (
            provenance.get("provider", "").startswith(("env:", ".sensei.yml:"))
            or provenance.get("provider") == "invocation"
        )
        if portable_openai:
            endpoint = OPENAI_FIRST_PARTY_ENDPOINT
        elif spec["requires_explicit_endpoint"]:
            raise Refusal(
                "unavailable_route",
                f"Provider {provider!r} for stage {stage!r} requires an explicit endpoint.",
                3,
            )
        else:
            endpoint = spec["default_endpoint"]
    endpoint = _validate_endpoint(provider, str(endpoint), allow_custom_endpoint=allow_custom)
    require(endpoint != first_party_responses_endpoint(), "unavailable_route",
            f"Manager's planner transport uses Chat Completions, not Responses, at stage {stage!r}.", 3)
    for key in ("reasoning", "provider_options"):
        require(key not in effective or effective[key] is not None, "invalid_route_option",
                f"Explicit {key} must not be null at stage {stage!r}.", 3)
    options = resolve_route_options(
        stage, provider, model,
        endpoint=endpoint,
        reasoning=effective.get("reasoning"), provider_options=effective.get("provider_options"),
        max_output_tokens=effective.get("max_output_tokens"),
    )

    api_key_env = effective.get("api_key_env", spec["default_api_key_env"])
    if api_key_env is not None:
        require(
            isinstance(api_key_env, str) and bool(api_key_env.strip()),
            "unavailable_route",
            f"Invalid api_key_env for stage {stage!r}.",
            3,
        )
        api_key_env = api_key_env.strip()

    if require_credentials and spec["requires_api_key"]:
        require(
            api_key_env is not None and bool((active_env.get(api_key_env) or "").strip()),
            "missing_credentials",
            f"Missing credential environment variable {api_key_env!r} for stage {stage!r} (provider {provider!r}).",
            3,
        )

    timeout = effective.get("timeout_seconds", budget.stage_timeout_seconds)
    require(
        isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0,
        "invalid_planner_config",
        f"Invalid timeout_seconds for stage {stage!r}.",
        2,
    )
    return ResolvedStageRoute(
        stage=stage,
        provider=provider,
        protocol=str(spec["protocol"]),
        model=model,
        endpoint=endpoint,
        api_key_env=api_key_env,
        timeout_seconds=min(float(timeout), budget.max_total_seconds),
        requested_timeout_seconds=effective.get("timeout_seconds"),
        run_max_calls=budget.requested_max_calls,
        max_calls=effective.get("max_calls"),
        max_retries=effective.get("max_retries"),
        overridden=overridden,
        route_sources=tuple(sorted(provenance.items())),
        routing_stage=routing_stage,
        options=options,
        discarded_route_options=tuple(sorted(effective.get("discarded_route_options", {}).items())),
    )


def validate_stage_input_envelope(
    envelope: dict[str, Any],
    *,
    expected_stage: str | None = None,
    expected_schema: str | None = None,
    allow_custom_stage: bool = False,
) -> dict[str, Any]:
    """Validate the closed common stage input envelope ``sensei.manager.<stage>-input/1.0``."""
    closed(envelope, ENVELOPE_FIELDS, "stage_input_envelope")
    stage = envelope["stage"]
    if not allow_custom_stage:
        require(stage in PLANNER_STAGES, "invalid_contract", f"Unknown planner stage: {stage!r}.", 2)
    else:
        require(isinstance(stage, str) and bool(stage.strip()), "invalid_contract", "stage must be nonempty text.", 2)
    if expected_stage is not None:
        require(stage == expected_stage, "invalid_contract", f"Expected stage {expected_stage!r}, got {stage!r}.", 2)
    req_schema = expected_schema if expected_schema is not None else STAGE_INPUT_SCHEMAS.get(stage)
    require(
        req_schema is not None and envelope["schema"] == req_schema,
        "unsupported_schema",
        f"Stage {stage!r} requires schema {req_schema!r}, got {envelope['schema']!r}.",
        2,
    )
    subject = envelope["subject"]
    closed(subject, SUBJECT_FIELDS, "stage_input_envelope.subject")
    require(isinstance(subject["repo"], str) and bool(subject["repo"].strip()), "invalid_contract", "subject.repo must be nonempty text.", 2)
    require(isinstance(subject["base"], str) and COMMIT.fullmatch(subject["base"]) is not None, "invalid_source", "subject.base must be an immutable commit hash.", 2)
    if subject["head"] is not None:
        require(isinstance(subject["head"], str) and COMMIT.fullmatch(subject["head"]) is not None, "invalid_source", "subject.head must be a commit hash or null.", 2)
    require(isinstance(envelope["request_digest"], str) and HEX.fullmatch(envelope["request_digest"]) is not None, "invalid_contract", "request_digest must be a 64-hex SHA-256.", 2)
    upstream = envelope["upstream"]
    require(isinstance(upstream, list), "invalid_contract", "upstream must be a list.", 2)
    for idx, ref in enumerate(upstream):
        closed(ref, UPSTREAM_REF_FIELDS, f"stage_input_envelope.upstream[{idx}]")
        require(isinstance(ref["artifact_id"], str) and bool(ref["artifact_id"].strip()), "invalid_contract", "upstream.artifact_id must be nonempty text.", 2)
        for key in ("artifact_digest", "projection_digest"):
            require(isinstance(ref[key], str) and HEX.fullmatch(ref[key]) is not None, "invalid_contract", f"upstream.{key} must be a 64-hex SHA-256.", 2)
    payload = envelope["payload"]
    require(isinstance(payload, dict), "invalid_contract", "payload must be a JSON object.", 2)
    expected_digest = sha({
        "schema": envelope["schema"],
        "stage": envelope["stage"],
        "subject": envelope["subject"],
        "upstream": envelope["upstream"],
        "payload": envelope["payload"],
    })
    require(envelope["request_digest"] == expected_digest, "invalid_contract", "request_digest does not match envelope contents.", 2)
    return envelope


__all__ = [
    "ADVICE_INPUT_SCHEMA",
    "ADVICE_OUTPUT_SCHEMA",
    "ARCHITECTURE_INPUT_SCHEMA",
    "ARCHITECTURE_PROPOSAL_SCHEMA",
    "DEFAULT_PLANNER_LIMITS",
    "DELIVERY_INPUT_SCHEMA",
    "DELIVERY_PLAN_SCHEMA",
    "ENVELOPE_FIELDS",
    "PLANNER_CONFIG_SCHEMA",
    "PLANNER_RUN_RECEIPT_SCHEMA",
    "PLANNER_STAGES",
    "PRODUCT_BRIEF_SCHEMA",
    "PRODUCT_INPUT_SCHEMA",
    "STAGE_INPUT_SCHEMAS",
    "STAGE_OUTPUT_SCHEMAS",
    "STAGE_RECEIPT_SCHEMA",
    "SUBJECT_FIELDS",
    "SUPPORTED_PROVIDERS",
    "UPSTREAM_REF_FIELDS",
    "PlannerBudget",
    "ResolvedStageRoute",
    "build_planner_budget",
    "resolve_stage_routes",
    "validate_stage_input_envelope",
]
