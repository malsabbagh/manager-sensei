"""Non-secret route selection shared by planner and live rehearsal entry points.

This module does not authorize a call or resolve a credential. It selects only
provider/model/options and tracks their input sources. Manager's existing route and
transport policy validates the selected route before dispatch.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .core import Refusal, load_bytes, parse, require
from .provider_options import model_is_explicitly_incompatible

_SCALAR_KEYS = ("provider", "model", "reasoning")
_ROUTING_KEYS = frozenset((*_SCALAR_KEYS, "provider_options"))
_MODEL_SCOPED_KEYS = ("reasoning", "provider_options")
_TOOLS = frozenset({"manager", "code", "qa", "review"})
_STAGE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")


def stage_suffix(stage: str) -> str:
    require(isinstance(stage, str) and bool(_STAGE_ID.fullmatch(stage)),
            "invalid_route_stage", "Routing requires a stable registered stage ID.", 3)
    return re.sub(r"[^A-Z0-9]+", "_", stage.upper())


def check_stage_ids(stages: Iterable[str]) -> None:
    seen: dict[str, str] = {}
    for stage in stages:
        normalized = stage_suffix(stage)
        previous = seen.setdefault(normalized, stage)
        require(previous == stage, "ambiguous_route_stage",
                f"Registered stages {previous!r} and {stage!r} share an environment override name.", 3)


def validate_registered_stage_overrides(
    tool: str,
    registered: Iterable[str],
    config: dict[str, Any],
    env: Mapping[str, str],
) -> None:
    """Validate all stage routes at an entry point that owns the full registry."""
    ids = tuple(registered)
    check_stage_ids(ids)
    suffixes = {stage_suffix(stage) for stage in ids}
    _yaml_layers(config, tool, ids[0])
    yaml_stages = config.get("llm", {}).get("tools", {}).get(tool, {}).get("stages", {})
    writes = _structured_scope(env, tool)
    for name, table in ((".sensei.yml", yaml_stages), ("SENSEI_STAGE_ROUTES", writes)):
        for stage, pair in table.items():
            require(stage in ids, "invalid_route_stage", f"{name} specifies an unregistered {tool} stage: {stage!r}.", 3)
            _pair(pair, f"{name}:{tool}:{stage}", allow_native=name != "SENSEI_STAGE_ROUTES")
    expression = re.compile(rf"SENSEI_{tool.upper()}_(.+)_(?:PROVIDER|MODEL|REASONING)\Z")
    for key in env:
        match = expression.fullmatch(key)
        if match and env[key].strip():
            require(match[1] in suffixes, "invalid_route_stage",
                    f"{key} does not identify a registered {tool} stage.", 3)


def _pair(value: Any, where: str, *, allow_native: bool = True) -> dict[str, Any]:
    keys = _ROUTING_KEYS if allow_native else frozenset(_SCALAR_KEYS)
    require(isinstance(value, dict) and set(value) <= keys,
            "invalid_llm_config", f"{where} contains an unsupported route field.", 2)
    out: dict[str, Any] = {}
    for key, item in value.items():
        if key == "provider_options":
            require(isinstance(item, dict) and bool(item),
                    "invalid_llm_config", f"{where}.{key} must map providers to native options.", 2)
            out[key] = item
        else:
            require(isinstance(item, str) and bool(item.strip()),
                    "invalid_llm_config", f"{where}.{key} must be nonempty text.", 2)
            out[key] = item.strip()
    return out


def _repo_root(start: Path | None) -> Path:
    start = (start or Path.cwd()).resolve()
    # A linked worktree has a .git file. Do not walk for arbitrary config in
    # parent directories outside the selected checkout.
    return next((p for p in (start, *start.parents) if (p / ".git").exists()), start)


def load_repository_config(start: Path | None = None) -> dict[str, Any]:
    """Read optional versioned repository YAML, not user/home/child-workdir defaults."""
    path = _repo_root(start) / ".sensei.yml"
    if not path.exists():
        return {}
    doc = load_route_yaml(path)
    require(isinstance(doc, dict) and type(doc.get("schema")) is int and doc["schema"] == 1,
            "invalid_llm_config", ".sensei.yml must be a mapping with schema: 1.", 2)
    return doc


def load_route_yaml(path: Path) -> Any:
    """Load an explicitly selected route configuration without executing YAML tags."""
    import yaml

    class MappingLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            result = {}
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                require(isinstance(key, str) and key not in result,
                        "invalid_llm_config", "YAML configuration mapping keys must be unique strings.", 2)
                result[key] = self.construct_object(value_node, deep=deep)
            return result

    # Interpret only true/false as booleans; YAML 1.1 treats unquoted 'off'
    # as false, but off is a deliberate string intent in the route schema.
    MappingLoader.yaml_implicit_resolvers = {
        prefix: [(tag, regex) for tag, regex in entries if tag != "tag:yaml.org,2002:bool"]
        for prefix, entries in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    MappingLoader.add_implicit_resolver("tag:yaml.org,2002:bool",
                                        re.compile(r"^(?:true|false)$", re.I), "tTfF")
    try:
        return yaml.load(load_bytes(path).decode("utf-8"), Loader=MappingLoader)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise Refusal("invalid_llm_config", "Unable to read the selected UTF-8 YAML configuration.", 2) from exc


def _yaml_layers(config: dict[str, Any], tool: str, stage: str) -> list[tuple[str, dict[str, Any]]]:
    if not config:
        return []
    require(type(config.get("schema")) is int and config["schema"] == 1,
            "invalid_llm_config", ".sensei.yml must declare schema: 1.", 2)
    llm = config.get("llm", {})
    require(isinstance(llm, dict) and set(llm) <= {"default", "tools"},
            "invalid_llm_config", ".sensei.yml llm supports default/tools.", 2)
    tools = llm.get("tools", {})
    require(isinstance(tools, dict) and set(tools) <= _TOOLS,
            "invalid_llm_config", ".sensei.yml llm.tools has an unknown tool.", 2)
    selected = tools.get(tool, {})
    require(isinstance(selected, dict) and set(selected) <= {"default", "stages"},
            "invalid_llm_config", f".sensei.yml llm.tools.{tool} supports default/stages.", 2)
    stages = selected.get("stages", {})
    require(isinstance(stages, dict), "invalid_llm_config", "llm.tools stages must be a mapping.", 2)
    check_stage_ids(stages)
    return [(name, _pair(raw, name)) for name, raw in (
        (".sensei.yml:llm.default", llm.get("default", {})),
        (f".sensei.yml:llm.tools.{tool}.default", selected.get("default", {})),
        (f".sensei.yml:llm.tools.{tool}.stages.{stage}", stages.get(stage, {})),
    )]


def _env_pair(env: Mapping[str, str], prefix: str) -> dict[str, str]:
    return {field: val for field in _SCALAR_KEYS
            if (val := env.get(f"{prefix}_{field.upper()}", "").strip())}


def _structured_scope(env: Mapping[str, str], tool: str) -> dict[str, Any]:
    raw = env.get("SENSEI_STAGE_ROUTES", "").strip()
    if not raw:
        return {}
    # This is a bounded, non-secret Actions bridge for registered dynamic stages.
    # Don't dump GitHub vars or copy another tool's arbitrary environment.
    try:
        config = parse(raw.encode("utf-8"))
    except Refusal as exc:
        raise Refusal("invalid_llm_config", "SENSEI_STAGE_ROUTES must be a valid JSON object.", 2) from exc
    require(isinstance(config, dict) and set(config) <= _TOOLS,
            "invalid_llm_config", "SENSEI_STAGE_ROUTES must map known tools to stage routes.", 2)
    stages = config.get(tool, {})
    require(isinstance(stages, dict), "invalid_llm_config",
            f"SENSEI_STAGE_ROUTES.{tool} must be a stage mapping.", 2)
    check_stage_ids(stages)
    return stages


def _structured_stage(env: Mapping[str, str], tool: str, stage: str) -> dict[str, str]:
    stages = _structured_scope(env, tool)
    return _pair(stages.get(stage, {}), f"SENSEI_STAGE_ROUTES.{tool}.{stage}", allow_native=False)


def resolve_route_fields(
    tool: str,
    stage: str,
    *,
    native_layers: Iterable[tuple[str, dict[str, Any]]] = (),
    invocation: dict[str, Any] | None = None,
    repository_config: dict[str, Any] | None = None,
    repository_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    legacy_stage_model: str | None = None,
    legacy_stage_provider: str | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Apply one precedence lattice, with provider changes invalidating inherited routes."""
    require(tool in _TOOLS, "invalid_route_stage", "Unknown routing tool.", 3)
    source = os.environ if env is None else env
    tool_prefix = f"SENSEI_{tool.upper()}"
    stage_prefix = f"{tool_prefix}_{stage_suffix(stage)}"
    named = _env_pair(source, stage_prefix)
    bridged = _structured_stage(source, tool, stage)
    legacy_names = {"provider": legacy_stage_provider, "model": legacy_stage_model}
    legacy = {key: value for key, name in legacy_names.items()
              if name and (value := source.get(name, "").strip())}
    for key, value in legacy.items():
        require(named.get(key, value) == value and bridged.get(key, value) == value,
                "invalid_llm_config", f"Conflicting {key} overrides for {tool}/{stage}.", 2)
    require(all(bridged[k] == named[k] for k in set(bridged) & set(named)),
            "invalid_llm_config", f"Conflicting stage overrides for {tool}/{stage}.", 2)
    doc = load_repository_config(repository_root) if repository_config is None else repository_config

    route: dict[str, Any] = {}
    provenance: dict[str, str] = {}
    discarded_options: dict[str, str] = {}
    tuple_bound: set[str] = set()

    def apply(layer: dict[str, Any], label: str, *, env_prefix: str | None = None) -> None:
        if layer.get("provider") == "openai":
            layer = {**layer, "provider": "openai-compatible"}
        provider_changed = "provider" in layer and layer["provider"] != route.get("provider")
        endpoint_changed = "endpoint" in layer and layer["endpoint"] != route.get("endpoint")
        model_changed = "model" in layer and layer["model"] != route.get("model")
        if provider_changed:
            # A lower-layer model and endpoint belong to its old provider.
            # Do not let a provider-only override redirect that old request.
            for key in ("model", "endpoint", "api_key_env", "allow_custom_endpoint"):
                route.pop(key, None)
                provenance.pop(key, None)
        if provider_changed or endpoint_changed or model_changed:
            # Route settings belong to one qualified provider/model/profile.
            # Changing that identity requires reasserting its options.
            for key in _MODEL_SCOPED_KEYS:
                if key == "reasoning" and key not in tuple_bound and not (provider_changed or endpoint_changed):
                    # Independent portable intent is not an old model-specific
                    # setting. It may qualify for a replacement model.
                    continue
                tuple_bound.discard(key)
                route.pop(key, None)
                previous_source = provenance.pop(key, None)
                if previous_source is not None:
                    discarded_options[key] = previous_source
        for key in layer:
            discarded_options.pop(key, None)
        if "reasoning" in layer:
            if {"provider", "model", "endpoint"} & set(layer):
                tuple_bound.add("reasoning")
            else:
                tuple_bound.discard("reasoning")
        route.update(layer)
        for key in layer:
            if key in _ROUTING_KEYS:
                provenance[key] = f"env:{env_prefix}_{key.upper()}" if env_prefix else label

    for label, layer in [*native_layers, *_yaml_layers(doc, tool, stage)]:
        apply(layer, label)
    for prefix in ("SENSEI", tool_prefix):
        apply(_env_pair(source, prefix), f"env:{prefix}", env_prefix=prefix)
    # Structured and named stage variables are the same tier. Apply the pair
    # atomically, otherwise a provider in one form can erase a matching model
    # explicitly configured in the other form.
    stage_pair = {**legacy, **bridged, **named}
    apply(stage_pair, f"env:SENSEI_STAGE_ROUTES.{tool}.{stage}")
    for key in named:
        provenance[key] = f"env:{stage_prefix}_{key.upper()}"
    for key in set(legacy) - set(named) - set(bridged):
        provenance[key] = f"env:{legacy_names[key]}"
    if invocation is not None:
        apply(_pair(invocation, "invocation"), "invocation")
    for key in ("provider", "model"):
        require(isinstance(route.get(key), str) and bool(route[key].strip()),
                "unavailable_route", f"Configure an explicit {key} for live stage {tool}/{stage}.", 3)
    # A recognizable first-party OpenAI model name is not an Ollama model.
    # Unknown/custom IDs still go through the owning provider's validation.
    require(not model_is_explicitly_incompatible(route["provider"], route["model"]),
            "incompatible_model", f"Model is incompatible with the configured provider for {tool}/{stage}.", 3)
    if discarded_options:
        route["discarded_route_options"] = discarded_options
    return route, provenance
