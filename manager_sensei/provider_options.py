"""Match explicit route settings to immutable, non-selecting adapter capabilities."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from importlib.resources import files
import json
import re
from typing import Any

from .core import require

_OPENAI_CHAT = "openai.chat.text.v1"
_OPENAI_RESPONSES = "openai.responses.text.v1"


@lru_cache(maxsize=2)
def _packaged_data(name: str) -> tuple[dict[str, Any], str]:
    data = files("manager_sensei").joinpath("data", name).read_bytes()
    return json.loads(data), sha256(data).hexdigest()


def first_party_responses_endpoint() -> str:
    catalog, _ = _packaged_data("capabilities.json")
    return catalog["profiles"][_OPENAI_RESPONSES]["endpoint"]


def model_is_explicitly_incompatible(provider: str, model: str) -> bool:
    hints, _ = _packaged_data("provider-model-compatibility.json")
    return any(provider in row["reject_for"] and re.match(row["model_pattern"], model, re.I)
               for row in hints["rules"])


@dataclass(frozen=True)
class RouteOptions:
    reasoning: str | None = None
    request_fields: tuple[tuple[str, str | int], ...] = ()
    capability_profile: str | None = None
    capability_catalog_sha256: str | None = None

    @property
    def max_output_tokens(self) -> int | None:
        if self.capability_profile is None:
            return None
        catalog, _ = _packaged_data("capabilities.json")
        field = catalog["profiles"][self.capability_profile]["output_budget_field"]
        return dict(self.request_fields).get(field)

    def public_summary(self) -> dict[str, Any]:
        if self.capability_profile is None:
            return {}
        return {
            "capability_profile": self.capability_profile,
            "capability_catalog_sha256": self.capability_catalog_sha256,
            **({"reasoning": self.reasoning} if self.reasoning is not None else {}),
            "request_fields": dict(self.request_fields),
        }


def resolve_route_options(
    stage: str,
    provider: str,
    model: str,
    *,
    endpoint: str,
    reasoning: Any = None,
    provider_options: Any = None,
    max_output_tokens: int | None = None,
) -> RouteOptions:
    """Select options with a closed, known wire mapping; absence is not 'off'."""
    catalog, catalog_sha = _packaged_data("capabilities.json")
    profile = catalog["profiles"][_OPENAI_CHAT]
    is_match = provider in ("openai", "openai-compatible") and endpoint == profile["endpoint"]
    capability = next((row for row in catalog["models"]
                       if row["model"] == model and row["profile"] == _OPENAI_CHAT), None) if is_match else None
    if reasoning is None and provider_options is None and max_output_tokens is None:
        return RouteOptions(
            capability_profile=_OPENAI_CHAT if capability else None,
            capability_catalog_sha256=catalog_sha if capability else None,
        )
    require(capability is not None, "unsupported_route_option",
            f"No reasoning or output option capability is qualified for stage {stage!r} and its selected route.", 3)
    effort_field, budget_field = profile["effort_field"], profile["output_budget_field"]
    accepted_efforts = capability["native_efforts"]
    native: dict[str, Any] = {}
    if provider_options is not None:
        require(isinstance(provider_options, dict) and set(provider_options) in ({provider}, {profile["provider_identity"]}),
                "invalid_route_option", f"Native options for stage {stage!r} must name only the selected adapter.", 3)
        native = next(iter(provider_options.values()))
        require(isinstance(native, dict) and bool(native) and set(native) <= {effort_field, budget_field},
                "unsupported_route_option", f"The adapter does not support a requested native option at stage {stage!r}.", 3)
    wire: dict[str, str | int] = {}
    if budget_field in native:
        limit = native[budget_field]
        require(type(limit) is int and limit > 0,
                "invalid_route_option", f"{budget_field} must be a positive integer at stage {stage!r}.", 3)
        wire[budget_field] = limit
    if max_output_tokens is not None:
        require(type(max_output_tokens) is int and max_output_tokens > 0, "invalid_route_option",
                f"max_output_tokens must be a positive integer at stage {stage!r}.", 3)
        require(budget_field not in native or native[budget_field] == max_output_tokens, "conflicting_route_options",
                f"Native {budget_field} conflicts with max_output_tokens at stage {stage!r}.", 3)
        wire[budget_field] = max_output_tokens
    if effort_field in native:
        effort = native[effort_field]
        require(isinstance(effort, str) and effort in accepted_efforts,
                "unsupported_route_option", f"Native reasoning effort is unsupported at stage {stage!r}.", 3)
        wire[effort_field] = effort
    if reasoning is not None:
        require(isinstance(reasoning, str) and reasoning.strip() == reasoning and bool(reasoning),
                "invalid_route_option", f"Reasoning intent for stage {stage!r} must be a nonempty string.", 3)
        effort = capability["portable_to_native"].get(reasoning, reasoning)
        require(effort in accepted_efforts, "unsupported_route_option",
                f"The selected route does not support the requested reasoning intent at stage {stage!r}.", 3)
        require(wire.get(effort_field, effort) == effort, "conflicting_route_options",
                f"Native reasoning effort conflicts with portable reasoning intent at stage {stage!r}.", 3)
        wire[effort_field] = effort
    return RouteOptions(reasoning, tuple(sorted(wire.items())), _OPENAI_CHAT, catalog_sha)
