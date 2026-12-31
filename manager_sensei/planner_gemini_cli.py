"""Gemini headless JSON planning dialect, held for live qualification."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from .core import Refusal, canonical, parse
from .planner_transport import TransportResponse


def gemini_home_files(cwd: Path, model: str) -> dict[str, bytes]:
    """Describe the complete Manager-generated visibility for this turn."""
    failures = ("terminal", "transient", "not_found", "unknown")
    only_model = [{
        "model": model, "isLastResort": True, "maxAttempts": 1,
        "actions": dict.fromkeys(failures, "prompt"),
        "stateTransitions": dict.fromkeys(failures, "terminal"),
    }]
    settings = {
        "model": {"name": model, "maxSessionTurns": 1,
                  "disableLoopDetection": True, "skipNextSpeakerCheck": True},
        "modelConfigs": {"modelChains": dict.fromkeys(
            ("preview", "auto-preview", "default", "auto-default", "lite"), only_model)},
        "experimental": {"enableAgents": False, "dynamicModelConfiguration": True},
        "tools": {"core": []},
        "mcpServers": {},
        "advanced": {"ignoreLocalEnv": True},
        "security": {"auth": {"selectedType": "gemini-api-key"}},
        "billing": {"overageStrategy": "never"},
        "privacy": {"usageStatisticsEnabled": False},
    }
    return {"settings.json": canonical(settings),
            "trustedFolders.json": canonical({str(cwd): "TRUST_FOLDER"})}


def prepare_gemini_home(cwd: Path, model: str) -> None:
    """Give one Manager-owned empty workspace an explicit normal trust record."""
    settings_root = cwd / ".gemini"
    try:
        settings_root.mkdir(exist_ok=False)
        for name, data in gemini_home_files(cwd, model).items():
            (settings_root / name).write_bytes(data)
    except OSError as exc:
        raise Refusal("provider_transport_error", "Could not prepare the Gemini CLI fixture workspace.", 3) from exc


def _known_count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _aggregate_count(rows: list[dict], field: str) -> int | None:
    counts = [_known_count(row.get(field)) for row in rows]
    if None in counts:
        return None
    return sum(count for count in counts if count is not None)


def gemini_reply(raw: bytes, model: str, response: TransportResponse) -> TransportResponse:
    """Read the final response and keep primary attribution separate from aggregate usage."""
    try:
        record = parse(raw)
        if not isinstance(record, dict) or record.get("error") is not None or record.get("warnings"):
            raise ValueError("no clean response")
        if not isinstance(record.get("session_id"), str) or not record["session_id"]:
            raise ValueError("missing session")
        text = record.get("response")
        stats = record.get("stats")
        if not isinstance(text, str) or not text.strip() or not isinstance(stats, dict):
            raise ValueError("missing response or statistics")
        models = stats.get("models")
        tools = stats.get("tools")
        if (not isinstance(models, dict) or not models or
                not isinstance(tools, dict) or _known_count(tools.get("totalCalls")) != 0):
            raise ValueError("unexpected model/tool statistics")
        # Manager's synthetic CLI can label the primary response explicitly.
        # Stock Gemini headless JSON reports aggregate stats, including utility models.
        primary = record.get("fixture_primary_model")
        if "fixture_primary_model" in record and (not isinstance(primary, str) or not primary):
            raise ValueError("invalid primary attribution")
        primary_requests = None
        usage = []
        for label, evidence in models.items():
            api = evidence.get("api") if isinstance(evidence, dict) else None
            requests = _known_count(api.get("totalRequests")) if isinstance(api, dict) else None
            if (not label or not requests or _known_count(api.get("totalErrors")) != 0 or
                    (len(models) == 1 and requests != 1)):
                raise ValueError("unexpected native request statistics")
            if label == primary:
                primary_requests = requests
            tokens = evidence.get("tokens")
            usage.append(tokens if isinstance(tokens, dict) else {})
    except (Refusal, ValueError, RecursionError):
        return replace(response, finish_reason="invalid_cli_envelope")
    # Use the reported total from each row because prompt and candidate counts
    # can omit categories included in it.
    result = replace(response, prompt_tokens=_aggregate_count(usage, "prompt"),
                     completion_tokens=_aggregate_count(usage, "candidates"),
                     total_tokens=_aggregate_count(usage, "total"))
    if primary is not None and primary != model:
        return replace(result, finish_reason="model_identity_mismatch")
    if primary is not None and primary_requests != 1:
        return replace(result, finish_reason="invalid_cli_envelope")
    return replace(result, text=text, finish_reason="not_reported", observed_model=primary,
                   observed_provider="gemini-cli" if primary is not None else None)
