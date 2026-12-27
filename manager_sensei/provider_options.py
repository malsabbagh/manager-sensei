"""Closed request options, qualified against a concrete adapter/model contract."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .core import require


@dataclass(frozen=True)
class OpenAIChatCapability:
    reasoning_efforts: frozenset[str]
    max_output_tokens: int


# This is an adapter capability registry, never a route/model default.
# https://developers.openai.com/api/docs/models/gpt-5
# https://developers.openai.com/api/docs/models/gpt-5.1
# https://developers.openai.com/api/reference/resources/chat/methods/create
_OPENAI_CHAT_CAPABILITIES = {
    "gpt-5": OpenAIChatCapability(frozenset({"minimal", "low", "medium", "high"}), 128_000),
    "gpt-5.1": OpenAIChatCapability(frozenset({"none", "low", "medium", "high"}), 128_000),
}
_OPENAI_OPTION_NAMES = frozenset({"reasoning_effort", "max_completion_tokens"})


@dataclass(frozen=True)
class RouteOptions:
    reasoning: str | None = None
    request_fields: tuple[tuple[str, str | int], ...] = ()

    def public_summary(self) -> dict[str, Any]:
        if not self.request_fields:
            return {}
        return {
            **({"reasoning": self.reasoning} if self.reasoning is not None else {}),
            "request_fields": dict(self.request_fields),
        }


def resolve_route_options(
    stage: str,
    provider: str,
    model: str,
    *,
    first_party_openai: bool,
    reasoning: Any = None,
    provider_options: Any = None,
) -> RouteOptions:
    """Select only options with a known wire mapping. Absence is not 'off'."""
    if reasoning is None and provider_options is None:
        return RouteOptions()
    capability = _OPENAI_CHAT_CAPABILITIES.get(model) if first_party_openai else None
    require(capability is not None, "unsupported_route_option",
            f"No reasoning/native-option capability is qualified for stage {stage!r} and its selected route.", 3)
    native: dict[str, Any] = {}
    if provider_options is not None:
        require(isinstance(provider_options, dict) and set(provider_options) == {provider},
                "invalid_route_option", f"Native options for stage {stage!r} must name only the selected adapter.", 3)
        native = provider_options[provider]
        require(isinstance(native, dict) and bool(native) and set(native) <= _OPENAI_OPTION_NAMES,
                "unsupported_route_option", f"The adapter does not support a requested native option at stage {stage!r}.", 3)
    wire: dict[str, str | int] = {}
    if "max_completion_tokens" in native:
        limit = native["max_completion_tokens"]
        require(type(limit) is int and 0 < limit <= capability.max_output_tokens,
                "invalid_route_option", f"max_completion_tokens is outside the qualified model limit at stage {stage!r}.", 3)
        wire["max_completion_tokens"] = limit
    if "reasoning_effort" in native:
        effort = native["reasoning_effort"]
        require(isinstance(effort, str) and effort in capability.reasoning_efforts,
                "unsupported_route_option", f"Native reasoning effort is unsupported at stage {stage!r}.", 3)
        wire["reasoning_effort"] = effort
    if reasoning is not None:
        require(isinstance(reasoning, str) and reasoning.strip() == reasoning and bool(reasoning),
                "invalid_route_option", f"Reasoning intent for stage {stage!r} must be a nonempty string.", 3)
        effort = "none" if reasoning == "off" else reasoning
        require(effort in capability.reasoning_efforts, "unsupported_route_option",
                f"The selected route does not support the requested reasoning intent at stage {stage!r}.", 3)
        require(wire.get("reasoning_effort", effort) == effort, "conflicting_route_options",
                f"Native reasoning effort conflicts with portable reasoning intent at stage {stage!r}.", 3)
        wire["reasoning_effort"] = effort
    return RouteOptions(reasoning, tuple(sorted(wire.items())))
