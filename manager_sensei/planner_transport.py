"""Single-turn sanitized transport and stage-receipt emission for live planning (#113).

Every call (including targeted repairs) executes as a fresh single-turn packet
with zero conversation history:
1. Enforce ``PlannerBudget`` pre-call.
2. Run ``SanitizerSession.sanitize_outbound_packet(...)`` across ALL outbound
   components (``system_prompt``, ``method_guidance``, ``envelope``,
   ``repair_diagnostics``) — fail-closed if unavailable.
3. Optionally compose with ``manager_sensei.local_sanitizer.LocalSanitizer``
   when present (coordinating cleanly with parallel Daybreak security work so
   no independent restriction is duplicated or bypassed).
4. Enforce ``max_request_bytes`` / ``max_total_bytes`` on exact serialized bytes.
5. Transmit via ``StageTransport`` (``HttpStageTransport`` using pure stdlib
   ``urllib.request``).
6. Read capped response bytes, parse strict JSON, and emit a closed
   ``sensei.manager.stage-receipt/1.0`` with zero raw transcripts or secrets.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol

from .core import Refusal, canonical, require, sha
from .planner_contracts import (
    OPENAI_FIRST_PARTY_ENDPOINT,
    STAGE_INPUT_SCHEMAS,
    STAGE_OUTPUT_SCHEMAS,
    STAGE_RECEIPT_SCHEMA,
    PlannerBudget,
    ResolvedStageRoute,
)
from .planner_methods import method_omission_references
from .privacy_sanitizer import SanitizerSession

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*\n([\s\S]*?)\n```\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class TransportResponse:
    """Normalized raw result from a provider transport call."""

    text: str
    response_bytes: int
    observed_model: str | None = None
    observed_provider: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: float | None = None


class StageTransport(Protocol):
    """Protocol for live or deterministic fake planner transports."""

    def call(
        self,
        route: ResolvedStageRoute,
        messages: list[dict[str, str]],
        *,
        max_response_bytes: int,
    ) -> TransportResponse:
        ...


def _build_request_body(route: ResolvedStageRoute, messages: list[dict[str, str]]) -> dict[str, Any]:
    if route.protocol == "ollama":
        return {
            "model": route.model,
            "messages": messages,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0},
        }
    body = {
        "model": route.model,
        "messages": messages,
        "response_format": {"type": "json_object"},
    }
    if route.provider != "openai-compatible" or route.endpoint != OPENAI_FIRST_PARTY_ENDPOINT:
        body["temperature"] = 0
    # First-party OpenAI shares one configured route with reasoning models
    # that reject temperature overrides. This transport has a bounded
    # response-byte policy. Explicit, qualified native fields are applied
    # separately; the adapter never invents a completion-token default.
    body.update(route.options.request_fields)
    return body


def _extract_int_or_none(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _extract_cost_or_none(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return None


class HttpStageTransport:
    """Pure-stdlib HTTP JSON transport supporting Ollama and OpenAI-compatible APIs."""

    def __init__(self, *, env: dict[str, str] | None = None) -> None:
        self._env = env

    def call(
        self,
        route: ResolvedStageRoute,
        messages: list[dict[str, str]],
        *,
        max_response_bytes: int,
    ) -> TransportResponse:
        body_obj = _build_request_body(route, messages)
        body_bytes = canonical(body_obj)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if route.api_key_env:
            source_env = os.environ if self._env is None else self._env
            api_key = (source_env.get(route.api_key_env) or "").strip()
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

        req = urllib.request.Request(
            route.endpoint,
            data=body_bytes,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=route.timeout_seconds) as resp:
                raw = resp.read(max_response_bytes + 1)
        except urllib.error.HTTPError as exc:
            raise Refusal(
                "provider_http_error",
                f"Provider {route.provider!r} returned HTTP {exc.code} for stage {route.stage!r}.",
                3,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise Refusal(
                "provider_transport_error",
                f"Provider {route.provider!r} transport failed for stage {route.stage!r} ({type(exc).__name__}).",
                3,
            ) from exc

        if len(raw) > max_response_bytes:
            raise Refusal(
                "budget_exceeded",
                f"Stage {route.stage!r} response exceeded max_response_bytes ({max_response_bytes}).",
                3,
            )
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise Refusal(
                "malformed_stage_output",
                f"Provider {route.provider!r} returned invalid JSON envelope for stage {route.stage!r}.",
                3,
            ) from exc

        if not isinstance(parsed, dict):
            raise Refusal(
                "malformed_stage_output",
                f"Provider {route.provider!r} returned non-object envelope for stage {route.stage!r}.",
                3,
            )

        observed_model = parsed.get("model") if isinstance(parsed.get("model"), str) else None
        if route.protocol == "ollama":
            msg = parsed.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            p_tok = _extract_int_or_none(parsed.get("prompt_eval_count"))
            c_tok = _extract_int_or_none(parsed.get("eval_count"))
            tot_tok = (p_tok + c_tok) if (p_tok is not None and c_tok is not None) else None
            cost = _extract_cost_or_none(parsed.get("cost_usd"))
        else:
            choices = parsed.get("choices")
            first = choices[0] if isinstance(choices, list) and choices else None
            msg = first.get("message") if isinstance(first, dict) else None
            content = msg.get("content") if isinstance(msg, dict) else None
            usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
            p_tok = _extract_int_or_none(usage.get("prompt_tokens"))
            c_tok = _extract_int_or_none(usage.get("completion_tokens"))
            tot_tok = _extract_int_or_none(usage.get("total_tokens"))
            if tot_tok is None and p_tok is not None and c_tok is not None:
                tot_tok = p_tok + c_tok
            cost = _extract_cost_or_none(usage.get("cost")) or _extract_cost_or_none(usage.get("cost_usd"))

        if not isinstance(content, str) or not content.strip():
            raise Refusal(
                "malformed_stage_output",
                f"Provider {route.provider!r} returned empty content for stage {route.stage!r}.",
                3,
            )
        return TransportResponse(
            text=content,
            response_bytes=len(raw),
            observed_model=observed_model,
            observed_provider=route.provider if observed_model else None,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=tot_tok,
            cost_usd=cost,
        )


def _apply_optional_local_sanitizer(packet: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Compose with ``manager_sensei.local_sanitizer.LocalSanitizer`` if installed.

    Preserves compatibility with parallel Daybreak security work (PR #127)
    without failing standalone checkouts where ``local_sanitizer`` is absent.
    """
    try:
        from .local_sanitizer import LocalSanitizer  # type: ignore[import-not-found]
    except ImportError:
        return packet, None
    try:
        sec = LocalSanitizer()
        projected = dict(packet)
        replacements = 0
        removed = 0
        # Project dynamic/untrusted outbound fields while preserving static
        # system_prompt and reviewed method_guidance (already sanitized by
        # SanitizerSession) so two-capitalized-word heuristics cannot corrupt
        # role titles or break exact method_guidance observation matching.
        env = packet.get("envelope")
        if not (isinstance(env, dict) and "payload" in env):
            raise Refusal(
                "sanitization_unavailable",
                "Outbound packet missing expected envelope.payload; refusing to transmit.",
                3,
            )
        proj_payload, p_rep, p_rem = sec.project(env["payload"], field_name="payload")
        proj_env = dict(env)
        proj_env["payload"] = proj_payload
        projected["envelope"] = proj_env
        replacements += p_rep
        removed += p_rem
        if packet.get("repair_diagnostics") is not None:
            proj_diag, d_rep, d_rem = sec.project(
                packet["repair_diagnostics"], field_name="repair_diagnostics"
            )
            projected["repair_diagnostics"] = proj_diag
            replacements += d_rep
            removed += d_rem
    except Refusal:
        raise
    except Exception as exc:
        raise Refusal(
            "sanitization_unavailable",
            f"Coordinated local_sanitizer failed ({type(exc).__name__}); refusing to transmit.",
            3,
        ) from exc
    return projected, {
        "module": "manager_sensei.local_sanitizer",
        "replacements": int(replacements),
        "removed_fields": int(removed),
    }


def _parse_json_object(text: str, *, stage: str) -> dict[str, Any]:
    stripped = text.strip()
    fence = _JSON_FENCE_RE.match(stripped)
    if fence:
        stripped = fence.group(1).strip()
    try:
        obj = json.loads(stripped)
    except ValueError as exc:
        raise Refusal(
            "malformed_stage_output",
            f"Stage {stage!r} model output was not valid JSON.",
            3,
        ) from exc
    require(
        isinstance(obj, dict),
        "malformed_stage_output",
        f"Stage {stage!r} model output must be a JSON object.",
        3,
    )
    return obj


def _build_user_message(sanitized_packet: dict[str, Any]) -> str:
    payload: dict[str, Any] = {"envelope": sanitized_packet["envelope"]}
    if sanitized_packet.get("method_guidance"):
        payload["method_guidance"] = sanitized_packet["method_guidance"]
    if sanitized_packet.get("repair_diagnostics"):
        payload["repair_diagnostics"] = sanitized_packet["repair_diagnostics"]
    return canonical(payload).decode("utf-8")


def _extract_method_receipt(
    method_guidance: list[dict[str, Any]] | None,
    omitted_methods: list[dict[str, Any]] | None,
    user_text: str,
) -> dict[str, Any]:
    selected: list[dict[str, str]] = []
    observed: list[dict[str, str]] = []
    try:
        parsed_user = json.loads(user_text)
    except ValueError:
        parsed_user = None
    wire_guidance = parsed_user.get("method_guidance") if isinstance(parsed_user, dict) else None
    for item in method_guidance or ():
        if not isinstance(item, dict):
            continue
        meta = {
            "skill_id": str(item.get("skill_id") or ""),
            "version": str(item.get("version") or ""),
            "content_sha256": str(item.get("content_sha256") or ""),
        }
        selected.append(meta)
        body = item.get("text")
        if isinstance(body, str) and body and isinstance(wire_guidance, list):
            for entry in wire_guidance:
                if (
                    isinstance(entry, dict)
                    and entry.get("skill_id") == meta["skill_id"]
                    and entry.get("text") == body
                ):
                    observed.append(meta)
                    break
    return {
        "selected": selected,
        "observed": observed,
        "omitted": method_omission_references(omitted_methods),
    }


def invoke_stage_call(
    *,
    stage: str,
    route: ResolvedStageRoute,
    budget: PlannerBudget,
    sanitizer: SanitizerSession,
    transport: StageTransport,
    system_prompt: str,
    prompt_version: str,
    envelope: dict[str, Any],
    projected_fields: list[str],
    projected_fields_digest: str,
    operation_id: str,
    attempt: int = 1,
    method_guidance: list[dict[str, Any]] | None = None,
    omitted_methods: list[dict[str, Any]] | None = None,
    repair_diagnostics: list[dict[str, Any]] | None = None,
    input_schema: str | None = None,
    output_schema: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Sanitize, budget-fence, invoke one single-turn stage call, and emit its receipt."""
    # Step 1: sanitize ALL outbound components together in one task-scoped session.
    sanitized_packet, sanitizer_receipt = sanitizer.sanitize_outbound_packet(
        system_prompt=system_prompt,
        method_guidance=method_guidance,
        envelope=envelope,
        repair_diagnostics=repair_diagnostics,
        call_path=f"planner.{stage}",
    )
    # Step 2: compose cleanly with Daybreak local_sanitizer if present.
    sanitized_packet, extra_sec = _apply_optional_local_sanitizer(sanitized_packet)
    if extra_sec is not None:
        sanitizer_receipt = dict(sanitizer_receipt, coordinated_local_sanitizer=extra_sec)

    # Step 3: construct strictly single-turn messages (zero chat history).
    user_text = _build_user_message(sanitized_packet)
    messages = [
        {"role": "system", "content": str(sanitized_packet["system_prompt"])},
        {"role": "user", "content": user_text},
    ]
    wire_bytes = canonical(_build_request_body(route, messages))
    request_bytes = len(wire_bytes)

    # Step 4: budget check + record attempt before transmission.
    call_index = budget.record_attempt(request_bytes=request_bytes)
    if budget.before_dispatch is not None:
        budget.before_dispatch(call_index, request_bytes)
    started = time.monotonic()
    resp = transport.call(route, messages, max_response_bytes=budget.max_response_bytes)
    if budget.response_returned is not None:
        budget.response_returned()
    elapsed = max(0.0, time.monotonic() - started)
    budget.record_response(response_bytes=resp.response_bytes)

    # Step 5: parse strict JSON object output.
    parsed_output = _parse_json_object(resp.text, stage=stage)

    observed_route = (
        {"provider": resp.observed_provider or route.provider, "model": resp.observed_model}
        if resp.observed_model
        else None
    )
    limitations: list[str] = []
    if observed_route is None:
        limitations.append("provider_did_not_report_observed_model")
    if resp.cost_usd is None:
        limitations.append("cost_unknown")
    if resp.total_tokens is None:
        limitations.append("token_usage_unknown")

    receipt = {
        "schema": STAGE_RECEIPT_SCHEMA,
        "stage": stage,
        "input_schema": input_schema if input_schema is not None else STAGE_INPUT_SCHEMAS[stage],
        "output_schema": output_schema if output_schema is not None else STAGE_OUTPUT_SCHEMAS[stage],
        "operation_id": operation_id,
        "attempt": attempt,
        "call_index": call_index,
        "subject": dict(envelope["subject"]),
        "requested_route": route.public_summary(),
        "observed_route": observed_route,
        "prompt_version": prompt_version,
        "method_guidance": _extract_method_receipt(
            sanitized_packet.get("method_guidance"),
            omitted_methods,
            user_text,
        ),
        "input_digest": envelope["request_digest"],
        "output_digest": sha(parsed_output),
        "projected_fields": list(projected_fields),
        "projected_fields_digest": projected_fields_digest,
        "predecessor_digests": [ref["artifact_digest"] for ref in envelope["upstream"]],
        "sanitizer": sanitizer_receipt,
        "calls": 1,
        "usage": {
            "prompt_tokens": resp.prompt_tokens,
            "completion_tokens": resp.completion_tokens,
            "total_tokens": resp.total_tokens,
            "cost_usd": resp.cost_usd,
        },
        "elapsed_seconds": round(elapsed, 4),
        "request_bytes": request_bytes,
        "response_bytes": resp.response_bytes,
        "status": "ok",
        "limitations": limitations,
    }
    return parsed_output, receipt


__all__ = [
    "HttpStageTransport",
    "StageTransport",
    "TransportResponse",
    "invoke_stage_call",
]
