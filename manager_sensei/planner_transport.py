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

import hashlib
import http.client
import io
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import partial
from typing import Any, Protocol
from urllib.parse import urlsplit

from .core import Refusal, canonical, parse, require, sha
from .outbound_privacy import (
    PrivacyRefusal, UnsentPrivacyRefusal, WireProjection, bind_wire, check_wire, current_privacy,
    require_active_privacy,
    require_export_clean, verify_native,
)
from .planner_cli_profile import NativeCLIProfile, native_input
from .planner_connection import connect_before_deadline
from .planner_contracts import (
    OPENAI_FIRST_PARTY_ENDPOINT,
    STAGE_INPUT_SCHEMAS,
    STAGE_OUTPUT_SCHEMAS,
    STAGE_RECEIPT_SCHEMA,
    SUPPORTED_PROVIDERS,
    PlannerBudget,
    ResolvedStageRoute,
)
from .planner_methods import method_omission_references
from .planner_evidence import current_evidence
from .planner_provider import (
    ProviderRefusal, UnsentProviderRefusal, _intent as _active_provider_intent, bind_intent, current_provider,
    decimal_cost, ensure_intent, route_request, usage_record,
)
from .native_effects import emit_native_event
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
    finish_reason: str = "not_reported"
    response_sha256: str | None = None
    process_cleanup_confirmed: bool | None = None
    cached_input_tokens: int | None = None
    reasoning_tokens: int | None = None
    reported_cost_decimal: str | None = None
    total_is_inferred: bool = False

    def completion(self) -> str:
        if self.finish_reason not in ("stop", "not_reported"):
            return self.finish_reason
        return self.finish_reason if self.text.strip() else "empty"

    def require_complete(self, stage: str) -> None:
        reason = self.completion()
        if reason == "privacy_blocked_response":
            raise PrivacyRefusal()
        require(reason in ("stop", "not_reported"), "incomplete_stage_output",
                f"Stage {stage!r} returned {self.response_bytes} bytes with finish reason {reason}. "
                "Output is incomplete. No automatic retry.", 3)

    def evidence(self) -> dict[str, Any]:
        return {
            "finish_reason": self.completion(),
            "response_bytes": self.response_bytes,
            "response_sha256": self.response_sha256 or hashlib.sha256(self.text.encode("utf-8")).hexdigest(),
            "response_is_prefix": self.finish_reason in (
                "response_byte_limit", "incomplete_http_body", "interrupted_http_body", "interrupted_cli_output",
                "cli_input_not_delivered",
            ),
            **({"process_cleanup_confirmed": self.process_cleanup_confirmed}
               if self.process_cleanup_confirmed is not None else {}),
            "usage": {"prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
                      "total_tokens": self.total_tokens, "cost_usd": self.cost_usd},
        }


def _finish_reason(record: dict[str, Any], key: str) -> str:
    # Only allow protocol vocabulary into receipts, never provider free text.
    if key not in record:
        return "not_reported"
    reason = record[key]
    if reason in ("stop", "length", "max_tokens", "content_filter", "tool_calls", "function_call", "error"):
        return reason
    return "incomplete"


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
    if route.provider not in ("openai", "openai-compatible") or route.endpoint != OPENAI_FIRST_PARTY_ENDPOINT:
        body["temperature"] = 0
    # First-party OpenAI shares one configured route with reasoning models
    # that reject temperature overrides. This transport has a bounded
    # response-byte policy. Explicit, qualified native fields are applied
    # separately; the adapter never invents a completion-token default.
    body.update(route.options.request_fields)
    return body


def wire_destination(route: ResolvedStageRoute) -> str:
    return route.endpoint if route.cli_profile is None else f"native:{route.provider}"


def wire_route_digest(route: ResolvedStageRoute) -> str:
    return sha([
        route.stage, route.provider, route.protocol, route.endpoint, route.model, route.api_key_env,
        dict(route.options.request_fields), route.cli_profile.route_binding() if route.cli_profile else None,
    ])


def _wire_channels(route: ResolvedStageRoute, payload: bytes) -> dict[str, Any]:
    if route.cli_profile is not None:
        return {"destination": wire_destination(route), "payload": payload.decode("utf-8")}
    body = parse(payload)
    if type(body) is not dict:
        raise PrivacyRefusal()
    messages = body.get("messages")
    if (not isinstance(messages, list) or len(messages) != 2 or any(
        type(message) is not dict or set(message) != {"role", "content"} or message["role"] != role
        or type(message["content"]) is not str
        for message, role in zip(messages, ("system", "user"), strict=True)
    )):
        raise PrivacyRefusal()
    # The HTTP adapter assembles only this closed single-turn payload. Reject
    # newly introduced tool, history, attachment or routing fields.
    expected = {"model": route.model, "messages": messages}
    if route.protocol == "ollama":
        expected.update(stream=False, format="json", options={"temperature": 0})
    else:
        expected["response_format"] = {"type": "json_object"}
        if route.provider not in ("openai", "openai-compatible") or route.endpoint != OPENAI_FIRST_PARTY_ENDPOINT:
            expected["temperature"] = 0
        expected.update(route.options.request_fields)
    if canonical(expected) != payload:
        raise PrivacyRefusal()
    return {"destination": wire_destination(route), "payload": body}


def prepare_wire(
    route: ResolvedStageRoute, transport: StageTransport, payload: bytes, *, paths: tuple[str, ...] = (),
) -> WireProjection | None:
    task = current_privacy()
    if task is None:
        return None
    from .planner_cli_transport import PlannerStageTransport

    profile = route.cli_profile
    if profile is None:
        try:
            url = urlsplit(route.endpoint)
        except ValueError:
            raise PrivacyRefusal() from None
        fields = dict(route.options.request_fields)
        supported = (type(transport) in (HttpStageTransport, PlannerStageTransport)
                     and route.protocol in ("ollama", "openai")
                     and (url.scheme == "https" or
                          (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")))
                     and url.hostname and not (url.username or url.password or url.query or url.fragment)
                     and "@" not in url.netloc and not any(c in route.endpoint for c in "\r\n\t")
                     and set(fields) <= {"reasoning_effort", "max_completion_tokens"})
    else:
        # A Codex read-only sandbox can still read host files. Neither it nor
        # a separately managed child can prove the exact provider-bound bytes.
        supported = (type(transport) is PlannerStageTransport and type(profile) is NativeCLIProfile
                     and route.provider == profile.provider == "gemini-cli" and profile.live_admission == "admitted")
    if not supported:
        raise PrivacyRefusal()
    destination = wire_destination(route)
    task.access(destination, paths)
    try:
        channels = _wire_channels(route, payload)
    except (Refusal, UnicodeError, RecursionError):
        raise PrivacyRefusal() from None
    verify_native(channels)
    task.verify(channels)
    require_active_privacy(task)
    return WireProjection(destination, wire_route_digest(route), payload, paths)


def compose_packet(
    packet: dict[str, Any], receipt: dict[str, Any], *, route: ResolvedStageRoute,
    paths: tuple[str, ...] = (),
) -> tuple[dict[str, Any], dict[str, Any]]:
    task = current_privacy()
    if task is None:
        return packet, receipt
    projection = task.project(packet, destination=wire_destination(route), paths=paths)
    result = projection.value
    if (type(result) is not dict or set(result) != set(packet)
            or type(result["system_prompt"]) is not str or type(result["envelope"]) is not dict
            or set(result["envelope"]) != set(packet["envelope"])
            or any(result["envelope"][key] != value for key, value in packet["envelope"].items()
                   if key not in ("payload", "user_prompt"))
            or any(result[key] is not None and type(result[key]) is not list
                   for key in ("method_guidance", "repair_diagnostics"))):
        raise PrivacyRefusal()
    # A second recognizer may impose a stricter action. Newly introduced
    # native-sensitive content is refused at the same boundary.
    verify_native(result)
    return result, dict(
        receipt, field_replacements=[], category_counts={},
        outbound_privacy={
            "changed": projection.changed,
            "native_whole_field_replacements": len(receipt["field_replacements"]),
            "native_categories": [{"category": category, "count": count}
                                  for category, count in receipt["category_counts"].items()],
        },
    )


def evidence_paths(envelope: dict[str, Any]) -> tuple[str, ...]:
    if current_privacy() is None:
        return ()
    payload = envelope.get("payload", {})
    if (
        type(payload) is not dict
        or any(key in payload for key in ("attachments", "tools", "tool_choice", "tool_calls", "functions", "function_call"))
    ):
        raise PrivacyRefusal()
    pinned = payload.get("pinned_evidence", [])
    if type(pinned) is not list or any(
        type(item) is not dict or type(item.get("path")) is not str or not item["path"]
        or type(item.get("excerpt")) is not str for item in pinned
    ):
        raise PrivacyRefusal()
    return tuple(item["path"] for item in pinned)


def _extract_int_or_none(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _extract_cost_or_none(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return None


class _DeadlineBeforeSend(Refusal):
    """Issued only when the request could not yet have reached a provider."""

    def __init__(self) -> None:
        super().__init__("budget_exceeded", "The deadline expired before transmission. No request sent.", 3)


class _DeadlineReader(io.RawIOBase):
    """Apply the same deadline to every socket read, including HTTP framing."""

    def __init__(self, raw, sock, deadline: float) -> None:
        self._raw = raw
        self._socket = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        self._socket.settimeout(remaining)
        return self._raw.readinto(buffer)

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()


class _DeadlineResponse(http.client.HTTPResponse):
    def __init__(self, sock, *args, deadline: float, **kwargs) -> None:
        super().__init__(sock, *args, **kwargs)
        # Install before begin() parses the status and headers. A single
        # buffered readline() may need many socket reads, also for chunk sizes.
        self.fp = io.BufferedReader(_DeadlineReader(self.fp.detach(), sock, deadline))


class _DeadlineHandler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    """Keep urllib's standard handlers and scope the deadline to one opener."""

    def __init__(self, deadline: float) -> None:
        super().__init__()
        self._deadline = deadline
        self._connected = False

    def _connect(self, address, timeout, source_address=None):
        try:
            sock = connect_before_deadline(address, timeout, source_address, deadline=self._deadline)
        except TimeoutError as exc:
            if not self._connected:
                raise _DeadlineBeforeSend() from exc
            raise
        self._connected = True
        return sock

    def do_open(self, http_class, req, **kwargs):
        def connection(*args, **options):
            conn = http_class(*args, **options)
            conn._create_connection = self._connect
            conn.response_class = partial(_DeadlineResponse, deadline=self._deadline)
            return conn

        return super().do_open(connection, req, **kwargs)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A charged dispatch authorizes only its configured provider endpoint."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _check_http_credential_wire(api_key: str, endpoint: str, payload: bytes) -> None:
    if api_key and (api_key in endpoint or api_key in payload.decode("utf-8")):
        raise UnsentPrivacyRefusal()


class HttpStageTransport:
    """Pure-stdlib HTTP JSON transport supporting Ollama and OpenAI-compatible APIs."""

    def __init__(self, *, env: dict[str, str] | None = None) -> None:
        self._env = env

    def _api_key(self, route: ResolvedStageRoute) -> str:
        if not route.api_key_env:
            return ""
        source_env = os.environ if self._env is None else self._env
        return (source_env.get(route.api_key_env) or "").strip()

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
        provider = current_provider()
        privacy = current_privacy()
        if provider is not None and privacy is None:
            raise UnsentProviderRefusal()
        route_sha256 = wire_route_digest(route)
        ensure_intent(route_sha256, body_bytes, max_response_bytes)
        api_key = self._api_key(route)
        if api_key:
            if privacy is not None and re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", api_key) is None:
                raise UnsentPrivacyRefusal()
            headers["Authorization"] = f"Bearer {api_key}"
        if provider is not None and (route.provider not in SUPPORTED_PROVIDERS
                                     or SUPPORTED_PROVIDERS[route.provider]["requires_api_key"] and not api_key):
            raise UnsentProviderRefusal()

        req = urllib.request.Request(
            route.endpoint,
            data=body_bytes,
            headers=headers,
            method="POST",
        )
        buffer = bytearray()
        now = time.monotonic()
        deadline = route.dispatch_deadline if route.dispatch_deadline is not None else now + route.timeout_seconds
        require_active_privacy(privacy)
        handlers = [urllib.request.ProxyHandler({})] if privacy is not None else []
        opener = urllib.request.build_opener(*handlers, _DeadlineHandler(deadline), _NoRedirect())
        wait = min(route.timeout_seconds, deadline - time.monotonic())
        if wait <= 0:
            raise _DeadlineBeforeSend()
        if privacy is not None:
            expected_headers = {key.capitalize(): val for key, val in headers.items()}

            def check_request_identity() -> None:
                require_active_privacy(privacy)
                if (req.full_url != route.endpoint or req.get_method() != "POST" or req.data != body_bytes
                        or dict(req.header_items()) != expected_headers):
                    raise UnsentPrivacyRefusal()

            check_request_identity()
            _check_http_credential_wire(api_key, req.full_url, body_bytes)
            headers_to_screen = {key: val for key, val in req.header_items() if key != "Authorization"}
            check_wire(wire_destination(route), route_sha256, req.data,
                       describe=lambda: {**_wire_channels(route, req.data), "headers": headers_to_screen})
            check_request_identity()
            wait = min(route.timeout_seconds, deadline - time.monotonic())
            if wait <= 0:
                raise _DeadlineBeforeSend()
        from .protected_planner import current_protected_scope

        protected = current_protected_scope()
        if protected is not None:
            protected.verify_wire_dispatch(
                route,
                req,
                body_bytes,
                transport=self,
                opener_factory=getattr(urllib.request, "build_opener"),
                opener=opener,
            )
        ensure_intent(route_sha256, req.data, max_response_bytes, consume=True)
        if provider is not None:
            check_request_identity()
            wait = min(route.timeout_seconds, deadline - time.monotonic())
            if wait <= 0:
                raise _DeadlineBeforeSend()
        require_active_privacy(privacy)
        active_intent = _active_provider_intent.get()
        attempt_key = active_intent.key if active_intent is not None else hashlib.sha256(req.data).hexdigest()
        emit_native_event(
            "provider_dispatch",
            attempt_id=attempt_key,
            stage=route.stage,
            detail=f"http:{route.provider}",
        )
        try:
            with opener.open(req, timeout=wait) as resp:
                while len(buffer) <= max_response_bytes:
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    chunk = resp.read1(min(65536, max_response_bytes + 1 - len(buffer)))
                    if not chunk:
                        break
                    buffer.extend(chunk)
                raw = bytes(buffer)
                remaining_body = getattr(resp, "length", None)
        except urllib.error.HTTPError as exc:
            exc.close()
            emit_native_event(
                "provider_charge",
                attempt_id=attempt_key,
                stage=route.stage,
                dedupe_key=attempt_key,
                cost_basis="unknown",
                settled=False,
                detail=f"http_error:{exc.code}",
            )
            raise Refusal(
                "provider_http_error",
                f"Provider {route.provider!r} returned HTTP {exc.code} for stage {route.stage!r}.",
                3,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            emit_native_event(
                "provider_charge",
                attempt_id=attempt_key,
                stage=route.stage,
                dedupe_key=attempt_key,
                cost_basis="unknown",
                settled=False,
                detail=f"transport_error:{type(exc).__name__}",
            )
            if isinstance(exc, http.client.IncompleteRead):
                buffer.extend(exc.partial[:max_response_bytes + 1 - len(buffer)])
            if buffer:
                return TransportResponse("", len(buffer), finish_reason="interrupted_http_body",
                                         response_sha256=hashlib.sha256(buffer).hexdigest())
            raise Refusal(
                "provider_transport_error",
                f"Provider {route.provider!r} transport failed for stage {route.stage!r} ({type(exc).__name__}).",
                3,
            ) from exc

        digest = hashlib.sha256(raw).hexdigest()
        if len(raw) > max_response_bytes:
            emit_native_event("provider_charge", attempt_id=attempt_key, stage=route.stage,
                              dedupe_key=attempt_key, cost_basis="unknown", settled=False, detail="response_byte_limit")
            return TransportResponse("", len(raw), finish_reason="response_byte_limit", response_sha256=digest)
        if isinstance(remaining_body, int) and remaining_body > 0:
            emit_native_event("provider_charge", attempt_id=attempt_key, stage=route.stage,
                              dedupe_key=attempt_key, cost_basis="unknown", settled=False, detail="incomplete_http_body")
            return TransportResponse("", len(raw), finish_reason="incomplete_http_body", response_sha256=digest)
        try:
            parsed = json.loads(raw.decode("utf-8"), parse_float=Decimal if provider is not None else float)
        except (ValueError, UnicodeError, RecursionError):
            parsed = None
        if not isinstance(parsed, dict):
            emit_native_event("provider_charge", attempt_id=attempt_key, stage=route.stage,
                              dedupe_key=attempt_key, cost_basis="unknown", settled=False, detail="invalid_envelope")
            return TransportResponse("", len(raw), finish_reason="invalid_envelope", response_sha256=digest)
        observed_model = parsed.get("model") if isinstance(parsed.get("model"), str) else None
        cached = reasoning = amount = None
        inferred_total = False
        if route.protocol == "ollama":
            finish = _finish_reason(parsed, "done_reason")
            if "done" in parsed and parsed["done"] is not True:
                finish = "incomplete"
            msg = parsed.get("message")
            if isinstance(msg, dict) and (msg.get("tool_calls") or msg.get("function_call")):
                finish = "tool_calls"
            content = msg.get("content") if isinstance(msg, dict) else None
            p_tok = _extract_int_or_none(parsed.get("prompt_eval_count"))
            c_tok = _extract_int_or_none(parsed.get("eval_count"))
            tot_tok = (p_tok + c_tok) if (p_tok is not None and c_tok is not None) else None
            cost = _extract_cost_or_none(parsed.get("cost_usd"))
            if provider is not None:
                amount = decimal_cost(parsed.get("cost_usd"))
                inferred_total = tot_tok is not None
        else:
            choices = parsed.get("choices")
            first = choices[0] if isinstance(choices, list) and choices else None
            finish = _finish_reason(first, "finish_reason") if isinstance(first, dict) else "missing_choice"
            msg = first.get("message") if isinstance(first, dict) else None
            if isinstance(msg, dict) and (msg.get("tool_calls") or msg.get("function_call")):
                finish = "tool_calls"
            content = msg.get("content") if isinstance(msg, dict) else None
            usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
            p_tok = _extract_int_or_none(usage.get("prompt_tokens"))
            c_tok = _extract_int_or_none(usage.get("completion_tokens"))
            tot_tok = _extract_int_or_none(usage.get("total_tokens"))
            if tot_tok is None and p_tok is not None and c_tok is not None:
                tot_tok = p_tok + c_tok
                inferred_total = True
            cost = _extract_cost_or_none(usage.get("cost"))
            if cost is None:
                cost = _extract_cost_or_none(usage.get("cost_usd"))
            if provider is not None:
                amount = decimal_cost(usage.get("cost")) or decimal_cost(usage.get("cost_usd"))
                prompt_details = usage.get("prompt_tokens_details")
                completion_details = usage.get("completion_tokens_details")
                cached = _extract_int_or_none(prompt_details.get("cached_tokens")) if isinstance(prompt_details, dict) else None
                reasoning = (_extract_int_or_none(completion_details.get("reasoning_tokens"))
                             if isinstance(completion_details, dict) else None)
        if isinstance(amount, Decimal):
            reported_cost_str = format(amount, "f")
        elif isinstance(amount, str):
            reported_cost_str = amount
        elif cost is not None:
            reported_cost_str = decimal_cost(cost)
        else:
            reported_cost_str = None
        if amount is not None:
            cost = float(amount)
        emit_native_event(
            "provider_charge",
            attempt_id=attempt_key,
            stage=route.stage,
            dedupe_key=attempt_key,
            cost_basis="reported" if reported_cost_str is not None else "unknown",
            reported_cost_usd=reported_cost_str,
            settled=True,
            detail=f"http:{route.provider}",
        )

        if privacy is not None and api_key and (api_key in (observed_model or "")
                                                or isinstance(content, str)
                                                and _credential_in_reply(content, api_key, stage=route.stage)):
            content = None
            observed_model = None
            finish = "privacy_blocked_response"
        return TransportResponse(
            text=content if isinstance(content, str) else "",
            finish_reason=finish,
            response_sha256=digest,
            response_bytes=len(raw),
            observed_model=observed_model,
            observed_provider=route.provider if observed_model else None,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=tot_tok,
            cost_usd=cost, cached_input_tokens=cached, reasoning_tokens=reasoning,
            reported_cost_decimal=amount, total_is_inferred=inferred_total,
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
        task = current_privacy()
        sec = task.local if task is not None else LocalSanitizer()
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
        obj = parse(stripped.encode("utf-8")) if current_privacy() is not None else json.loads(stripped)
    except (Refusal, UnicodeError, RecursionError, ValueError) as exc:
        if current_privacy() is not None and not (isinstance(exc, Refusal) and exc.code == "invalid_json"):
            raise PrivacyRefusal() from None
        if not isinstance(exc, (Refusal, ValueError)):
            raise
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


def _credential_in_reply(content: str, credential: str, *, stage: str) -> bool:
    if credential in content:
        return True
    # JSON escapes can hide a credential from the literal check.
    if "\\" not in content:
        return False
    try:
        pending: list[Any] = [_parse_json_object(content, stage=stage)]
    except Refusal:
        # The stage parser reports malformed responses after wire accounting.
        return False
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and credential in value:
            return True
    return False


def _build_user_message(sanitized_packet: dict[str, Any]) -> str:
    payload: dict[str, Any] = {"envelope": sanitized_packet["envelope"]}
    if sanitized_packet.get("method_guidance"):
        payload["method_guidance"] = sanitized_packet["method_guidance"]
    # The normal envelope already binds the projected diagnostics in its
    # request digest. Keep the separate field only for callers without it.
    if (sanitized_packet.get("repair_diagnostics")
            and "repair_diagnostics" not in sanitized_packet["envelope"].get("payload", {})):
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
    paths = evidence_paths(envelope)
    task = current_privacy()
    provider = current_provider()
    if provider is not None and task is None:
        raise ProviderRefusal()
    if task is not None:
        task.access(wire_destination(route), paths)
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

    sanitized_packet, sanitizer_receipt = compose_packet(sanitized_packet, sanitizer_receipt, route=route, paths=paths)
    if task is not None and not isinstance(sanitized_packet["envelope"].get("payload"), dict):
        raise PrivacyRefusal()

    # Step 3: construct strictly single-turn messages (zero chat history).
    user_text = _build_user_message(sanitized_packet)
    messages = [
        {"role": "system", "content": str(sanitized_packet["system_prompt"])},
        {"role": "user", "content": user_text},
    ]
    if route.cli_profile is not None:
        wire_bytes = native_input(messages)
    else:
        wire_bytes = canonical(_build_request_body(route, messages))
    request_bytes = len(wire_bytes)
    if task is not None:
        budget.check_before_call(request_bytes=request_bytes)
    require_active_privacy(task)
    projection = prepare_wire(route, transport, wire_bytes, paths=paths)

    method_receipt = _extract_method_receipt(
        method_guidance if task is not None else sanitized_packet.get("method_guidance"),
        omitted_methods,
        user_text,
    )
    if task is not None and (method_receipt["selected"] or method_receipt["omitted"]):
        # The receipt retains stable selection references even when the wire text is projected.
        require_export_clean({"method_guidance": method_receipt}, destination="manager:planner-receipt")

    # Compute durable evidence before reserving the send. The HTTP adapter
    # receives the absolute deadline so preparation cannot renew its timeout.
    evidence = {
        "stage": stage, "attempt": attempt,
        "execution_sha256": route.execution_sha256(budget),
        "request_sha256": hashlib.sha256(wire_bytes).hexdigest(), "request_bytes": request_bytes,
        "message_content_bytes": sum(len(m["content"].encode("utf-8")) for m in messages),
        "projected_fields_digest": projected_fields_digest,
        "reserved_response_bytes": budget.max_response_bytes,
        "finish_reason": "unknown", "elapsed_seconds": 0.0,
    }
    if route.cli_profile is not None:
        evidence["native_cli_profile"] = route.cli_profile.public_summary()
    require_active_privacy(task)
    route_selection = None
    if provider is not None:
        route_selection = route_request(route, budget, provider.extras)
        provider.confirm(route_selection)
    preflight = getattr(transport, "preflight", None)
    if route.cli_profile is not None and preflight is not None:
        budget.check_before_call(request_bytes=request_bytes)
        preflight(route, deadline=time.monotonic() + min(route.timeout_seconds, budget.remaining_seconds))
    checkpoint = current_evidence()
    if checkpoint is not None:
        checkpoint.check()
        evidence["checkpoint_intent"] = {
            **checkpoint.record["binding"], "evidence_sha256": checkpoint.record["digest"],
            "stage": stage, "attempt": attempt, "request_sha256": evidence["request_sha256"],
            "route_sha256": wire_route_digest(route),
        }
    if task is not None and route.cli_profile is None:
        from .planner_cli_transport import PlannerStageTransport

        require_active_privacy(task)
        http = transport._http if type(transport) is PlannerStageTransport else transport
        if type(http) is HttpStageTransport:
            # Check only the projected bytes after route admission. The sink
            # reads the credential again and checks the actual request.
            _check_http_credential_wire(http._api_key(route), route.endpoint, wire_bytes)

    intent = None
    if provider is not None:
        route_digest = wire_route_digest(route)
        require_active_privacy(task)
        intent = provider.reserve(route_selection, operation_id, stage, attempt, wire_bytes, route_digest)
    if intent is not None:
        evidence["provider_intent"] = intent.binding()
        budget.dispatch_binding = evidence["provider_intent"]
    budget.evidence_binding = evidence.get("checkpoint_intent")
    try:
        window = budget.begin_dispatch(request_bytes=request_bytes, timeout_seconds=route.timeout_seconds)
    except Refusal:
        if intent is not None:
            intent.cancel_unsent()
        raise
    finally:
        budget.dispatch_binding = None
        budget.evidence_binding = None
    started = window.started
    timeout = window.deadline - started
    evidence.update(call_index=window.index, dispatch_timeout_seconds=timeout)
    budget.attempts.append(evidence)
    try:
        remaining = window.deadline - time.monotonic()
        if remaining <= 0:
            raise _DeadlineBeforeSend()
        dispatch_route = replace(route, timeout_seconds=remaining, dispatch_deadline=window.deadline)
        with bind_wire(projection), bind_intent(intent):
            require_active_privacy(task)
            resp = transport.call(dispatch_route, messages, max_response_bytes=budget.max_response_bytes)
        if intent is not None and not intent.consumed:
            raise ProviderRefusal()
    except (_DeadlineBeforeSend, UnsentPrivacyRefusal, UnsentProviderRefusal):
        budget.attempts.pop()
        window.cancel_unsent()
        if intent is not None:
            intent.cancel_unsent()
        raise
    except Refusal as exc:
        evidence.update(error_code=exc.code, elapsed_seconds=round(time.monotonic() - started, 4))
        if isinstance(exc.__cause__, urllib.error.HTTPError):
            evidence["http_status"] = exc.__cause__.code
        raise
    elapsed = max(0.0, time.monotonic() - started)
    evidence.update(elapsed_seconds=round(elapsed, 4), **resp.evidence())
    if intent is not None and not evidence["response_is_prefix"] and resp.process_cleanup_confirmed is not False:
        evidence["provider_usage"] = usage_record(intent, resp)
    if budget.response_returned is not None:
        budget.response_returned(evidence)
    budget.record_response(response_bytes=resp.response_bytes)
    require(time.monotonic() < window.deadline and budget.remaining_seconds > 0, "budget_exceeded",
            f"Stage {stage!r} missed its deadline before accepting {resp.response_bytes} bytes "
            f"(finish reason {resp.completion()}). No automatic retry.", 3)
    resp.require_complete(stage)

    # Step 5: parse strict JSON object output.
    if task is not None:
        require_export_clean({"response": resp.text, "model": resp.observed_model,
                              "provider": resp.observed_provider}, destination="manager:planner-response")
    parsed_output = _parse_json_object(resp.text, stage=stage)
    require_export_clean(parsed_output, destination="manager:planner-response")

    observed_route = (
        {"provider": resp.observed_provider or route.provider, "model": resp.observed_model}
        if resp.observed_model
        else None
    )
    limitations: list[str] = []
    if resp.finish_reason == "not_reported":
        limitations.append("provider_did_not_report_finish_reason")
    if observed_route is None:
        limitations.append("provider_did_not_report_observed_model")
    if resp.cost_usd is None:
        limitations.append("cost_unknown")
    if resp.total_tokens is None:
        limitations.append("token_usage_unknown")

    receipt = {
        "schema": STAGE_RECEIPT_SCHEMA,
        "input_schema": input_schema if input_schema is not None else STAGE_INPUT_SCHEMAS[stage],
        "output_schema": output_schema if output_schema is not None else STAGE_OUTPUT_SCHEMAS[stage],
        "operation_id": operation_id,
        "subject": dict(envelope["subject"]),
        "requested_route": route.public_summary(),
        "observed_route": observed_route,
        "prompt_version": prompt_version,
        "method_guidance": method_receipt,
        "input_digest": envelope["request_digest"],
        "output_digest": sha(parsed_output),
        "projected_fields": list(projected_fields),
        "predecessor_digests": [ref["artifact_digest"] for ref in envelope["upstream"]],
        "sanitizer": sanitizer_receipt,
        "calls": 1,
        **evidence,
        "status": "ok",
        "limitations": limitations,
    }
    require_export_clean(receipt, destination="manager:planner-receipt")
    return parsed_output, receipt


__all__ = [
    "HttpStageTransport",
    "StageTransport",
    "TransportResponse",
    "invoke_stage_call",
]
