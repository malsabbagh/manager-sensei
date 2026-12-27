"""Explicit routing for Manager's live rehearsal coders and pinned Review child."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .core import Refusal, require
from .llm_routing import load_repository_config, load_route_yaml, resolve_route_fields
from .planner_contracts import (
    OPENAI_FIRST_PARTY_ENDPOINT, SUPPORTED_PROVIDERS, PlannerBudget, ResolvedStageRoute,
    validate_effective_route,
)
from .planner_transport import StageTransport
from .privacy_sanitizer import SanitizerSession

_REHEARSAL_STAGES = {"stage2-coder": "REVIEWSENSEI_CLOUD_MODEL", "pilot-106-coder": "PILOT_106_MODEL"}
# The pinned Review children and direct rehearsal bridges support these two
# transports. This is capability validation, not a route/model default.
_REHEARSAL_PROVIDERS = frozenset({"cloud-ollama", "openai-compatible"})


@dataclass(frozen=True)
class RehearsalRoutes:
    coder: ResolvedStageRoute
    review: ResolvedStageRoute


def _review_file_route(root: Path) -> dict[str, Any]:
    path = root / ".reviewsensei.yml"
    if not path.exists():
        return {}
    doc = load_route_yaml(path)
    require(isinstance(doc, dict), "invalid_llm_config", ".reviewsensei.yml must be a mapping.", 2)
    inference = doc.get("inference", {})
    require(isinstance(inference, dict), "invalid_llm_config", ".reviewsensei.yml inference must be a mapping.", 2)
    route = {k: inference[k] for k in ("model", "reasoning", "provider_options") if k in inference}
    if "backend" in inference:
        route["provider"] = inference["backend"]
    # The integration only qualifies provider-owned endpoints. Preserve a
    # native endpoint as evidence for validation rather than silently replacing
    # it; a higher-layer provider change discards that lower-provider endpoint.
    advanced = doc.get("advanced", {})
    require(isinstance(advanced, dict) and isinstance(advanced.get("endpoint", {}), dict),
            "invalid_llm_config", "Expected a Review endpoint mapping.", 2)
    endpoint = advanced.get("endpoint", {})
    if "credential_env" in endpoint:
        provider = route.get("provider")
        require(isinstance(provider, str) and provider in _REHEARSAL_PROVIDERS
                and endpoint["credential_env"] == SUPPORTED_PROVIDERS[provider]["default_api_key_env"],
                "unavailable_route", "The Review child requires its provider's declared credential.", 3)
    if "base_url" in endpoint:
        base_url = endpoint["base_url"]
        require(isinstance(base_url, str) and bool(base_url.strip()),
                "unavailable_route", "The Review child requires a valid provider endpoint.", 3)
        route["endpoint"] = base_url.rstrip("/")
    if route.get("provider") == "openai-compatible":
        base_url = route.get("endpoint")
        route["endpoint"] = (base_url + "/chat/completions") if base_url else OPENAI_FIRST_PARTY_ENDPOINT
    elif route.get("provider") == "cloud-ollama" and route.get("endpoint"):
        route["endpoint"] += "/api/chat"
    return route


def resolve_rehearsal_routes(
    stage: str,
    root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> RehearsalRoutes:
    """Both roles must be valid before the first credential lookup."""
    routes = plan_rehearsal_routes(stage, root, env=env)
    selected_credentials(routes, env=env)
    return routes


def credential_name(role: ResolvedStageRoute, *, review: bool) -> str:
    """Only the two qualified, provider-owned transports may receive credentials."""
    expected = role.stage == "primary" if review else role.stage in _REHEARSAL_STAGES
    require(expected and role.provider in _REHEARSAL_PROVIDERS,
            "unavailable_route", "Unqualified rehearsal role.", 3)
    spec = SUPPORTED_PROVIDERS[role.provider]
    name = role.api_key_env
    require(name and name == spec["default_api_key_env"] and role.protocol == spec["protocol"]
            and role.endpoint == (spec["default_endpoint"] or OPENAI_FIRST_PARTY_ENDPOINT),
            "unavailable_route", "Unqualified rehearsal endpoint or credential reference.", 3)
    return name


def selected_credentials(
    routes: RehearsalRoutes, *, env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Materialize only the symbolic references admitted for this run."""
    source = os.environ if env is None else env
    names = (credential_name(routes.coder, review=False), credential_name(routes.review, review=True))
    selected: dict[str, str] = {}
    for name in dict.fromkeys(names):
        value = (source.get(name) or "").strip()
        require(bool(value) and not any(c in value for c in "\r\n\x00"),
                "missing_credentials", "A required rehearsal credential is unavailable.", 3)
        selected[name] = value
    return selected


def plan_rehearsal_routes(
    stage: str,
    root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> RehearsalRoutes:
    """Resolve both independent routes before Docker, a coder call, or a review."""
    require(stage in _REHEARSAL_STAGES, "invalid_route_stage", "Unknown Manager rehearsal stage.", 3)
    shared = load_repository_config(root)
    coder, coder_sources = resolve_route_fields(
        "manager", stage, repository_config=shared, env=env,
        legacy_stage_model=_REHEARSAL_STAGES[stage],
    )
    review, review_sources = resolve_route_fields(
        "review", "primary", repository_config=shared, env=env,
        native_layers=[(".reviewsensei.yml:inference", _review_file_route(root))],
        # Legacy Review names apply to the child route only.
        legacy_stage_model="REVIEWSENSEI_MODEL",
        legacy_stage_provider="REVIEWSENSEI_PROVIDER",
    )
    require(not ({"reasoning", "provider_options"} & set(review)), "unsupported_route_option",
            "The pinned Review rehearsal child cannot preserve the requested reasoning/native options.", 3)
    for label, route in ((stage, coder), ("review/primary", review)):
        require(route["provider"] in _REHEARSAL_PROVIDERS, "unavailable_route",
                f"The pinned rehearsal transport does not support the configured provider for {label}.", 3)
        require(route["provider"] != "openai-compatible" or route.get("endpoint") in (None, OPENAI_FIRST_PARTY_ENDPOINT),
                "unavailable_route", f"The pinned rehearsal route for {label} requires the qualified first-party endpoint.", 3)
    # Preserve the current 180-second coder and 300-second Review boundaries.
    # This budget supplies validation settings, not a second charge ledger.
    code_limits = PlannerBudget(max_total_seconds=180, stage_timeout_seconds=180)
    return RehearsalRoutes(
        validate_effective_route(stage, coder, coder_sources, budget=code_limits, env=env, require_credentials=False),
        validate_effective_route(
            "primary", review, review_sources,
            budget=PlannerBudget(max_total_seconds=300, stage_timeout_seconds=300), env=env, require_credentials=False,
        ),
    )


def route_evidence(route: ResolvedStageRoute, tool: str) -> dict[str, Any]:
    return {
        "tool": tool,
        "stage": route.stage,
        "provider": route.provider,
        "model": route.model,
        "route_sources": dict(route.route_sources),
        "api_key_env": route.api_key_env,
        "protocol": route.protocol,
        "endpoint": route.endpoint,
        "timeout_seconds": route.timeout_seconds,
        **route.options.public_summary(),
        **({"discarded_route_options": dict(route.discarded_route_options)} if route.discarded_route_options else {}),
    }


def review_cli_route_args(route: ResolvedStageRoute) -> list[str]:
    """The args come from the Review namespace, not the Manager coder."""
    args = ["--provider", route.provider, "--model", route.model]
    endpoint_suffix = "/chat/completions" if route.protocol == "openai" else "/api/chat"
    return args + ["--base-url", route.endpoint.removesuffix(endpoint_suffix)]


class RehearsalCoder:
    """One frozen route and task sanitizer for initial attempts and rework."""

    def __init__(self, route: ResolvedStageRoute, transport: StageTransport):
        credential_name(route, review=False)
        self.route = route
        self.transport = transport
        self.sanitizer = SanitizerSession()
        self.attempts: list[dict[str, Any]] = []

    def call(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        before_send: Callable[[], None],
        label: str,
    ) -> tuple[str, dict[str, Any]]:
        packet, receipt = self.sanitizer.sanitize_outbound_packet(
            system_prompt=system_prompt, method_guidance=None,
            envelope={"user_prompt": user_prompt}, call_path=self.route.stage,
        )
        messages = [
            {"role": "system", "content": packet["system_prompt"]},
            {"role": "user", "content": packet["envelope"]["user_prompt"]},
        ]
        before_send()
        started = time.monotonic()
        evidence = {
            **route_evidence(self.route, "manager"), "label": label,
            "requested_model": self.route.model, "sanitization": receipt,
        }
        self.attempts.append(evidence)
        try:
            result = self.transport.call(self.route, messages, max_response_bytes=1 << 20)
        except Refusal as exc:
            evidence.update(status="failed", error_code=exc.code, elapsed_ms=round((time.monotonic() - started) * 1000))
            raise
        elapsed = time.monotonic() - started
        evidence.update({
            "status": "returned",
            "observed_model": result.observed_model,
            "observed_provider": result.observed_provider,
            "elapsed_ms": round(elapsed * 1000),
            "elapsed_seconds": round(elapsed, 3),
            # Historical report keys remain; counts come from normalized transport.
            "prompt_eval_count": result.prompt_tokens,
            "eval_count": result.completion_tokens,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "total_tokens": result.total_tokens,
            "cost_usd": result.cost_usd,
        })
        return result.text, evidence
