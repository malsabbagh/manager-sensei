"""Product-host protection binding for Manager's native model planner (EN-M3 / #180).

Binds ``outbound_privacy`` and ``provider_integration`` to the exact initiative,
task, planner role, provider, model, destination, policy, and current grant while
keeping route credentials in Manager's established environment mechanism and
leaving standalone planning completely unchanged.
"""
from __future__ import annotations

from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit
import urllib.request

from .core import HEX, Refusal, canonical, parse, sha
from .outbound_privacy import (
    CleanVerifier,
    PrivacyRefusal,
    PrivacySession,
    UnsentPrivacyRefusal,
    current_privacy,
    outbound_privacy,
    require_export_clean,
)
from .planner_cli_profile import HeldMuseCLIProfile, NativeCLIProfile
from .planner_contracts import ResolvedStageRoute, SUPPORTED_PROVIDERS
from .planner_provider import (
    Price,
    ProviderCapabilities,
    ProviderRefusal,
    RouteRequest,
    UnsentProviderRefusal,
    provider_integration,
)
from .planner_transport import (
    HttpStageTransport,
    StageTransport,
    wire_destination,
)

# Capture the genuine stdlib opener factory at import time so loopback fixture
# transport can be distinguished cleanly from injected/patched openers.
_STDLIB_BUILD_OPENER = urllib.request.build_opener

PROTECTED_SCOPE_SCHEMA = "sensei.manager.protected-planner-scope/1"
SUPPORTED_ROUTES_SCHEMA = "sensei.manager.supported-protected-routes/1"

SUPPORTED_PROTECTED_WORKFLOWS: frozenset[str] = frozenset({
    "model_planner",
    "initiative_model_plan",
    "workspace_planner_resume",
})

TRANSPORT_CLASSES: frozenset[str] = frozenset({
    "loopback_http_fixture",
    "live_http_route",
    "native_cli_fixture",
})

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

DEFAULT_EXPORT_DESTINATIONS: tuple[str, ...] = (
    "manager:planner-receipt",
    "manager:planner-response",
    "manager:planner-cache",
    "manager:planner-plan",
    "manager:planner-draft",
    "manager:planner-interview",
    "manager:planner-handoff",
    "manager:planner-export",
    "manager:workspace-bind",
    "manager:workspace-planner",
    "manager:workspace-artifact",
    "manager:workspace-export",
    "manager:initiative-markdown",
    "manager:cli-stdout",
    "manager:pinned-evidence",
)

FORBIDDEN_TOOL_KEYS: frozenset[str] = frozenset({
    "tools",
    "tool_choice",
    "tool_calls",
    "functions",
    "function_call",
    "attachments",
})

SUPPORTED_PROTECTED_ROUTES: tuple[dict[str, Any], ...] = (
    {
        "route_class": "loopback_http_fixture",
        "providers": ["local-ollama", "openai-compatible"],
        "protocols": ["ollama", "openai"],
        "scheme": "http (loopback only: 127.0.0.1, localhost, ::1)",
        "transport": "HttpStageTransport / PlannerStageTransport (unpatched stdlib urllib)",
        "status": "supported_fixture",
        "credentials": "optional env var via route.api_key_env (never stored in binding or receipts)",
        "live_qualified": False,
        "notes": "Offline loopback fixture route with real TCP HTTP bytes verified pre-send.",
    },
    {
        "route_class": "injected_opener",
        "providers": ["local-ollama", "openai-compatible", "openai", "deepseek", "openrouter", "cloud-ollama"],
        "protocols": ["ollama", "openai"],
        "scheme": "in-process patched urllib opener",
        "transport": "HttpStageTransport with patched urllib.request.build_opener",
        "status": "test_double_only",
        "credentials": "env var via route.api_key_env",
        "live_qualified": False,
        "notes": "Distinguished from loopback_http_fixture; refused when require_unpatched_loopback=True.",
    },
    {
        "route_class": "live_http_route",
        "providers": ["openai", "openai-compatible", "deepseek", "openrouter", "cloud-ollama"],
        "protocols": ["openai", "ollama"],
        "scheme": "https (no userinfo, query, fragment, or redirects)",
        "transport": "HttpStageTransport / PlannerStageTransport (unpatched stdlib urllib)",
        "status": "supported_with_explicit_approval",
        "credentials": "established product env var via route.api_key_env",
        "live_qualified": False,
        "notes": "Requires explicit route approval for exact provider/model/destination; offline tests never authorize live sends.",
    },
    {
        "route_class": "native_cli_fixture",
        "providers": ["gemini-cli"],
        "protocols": ["gemini-headless-json/1"],
        "scheme": "native:gemini-cli (live_admission == 'admitted' only)",
        "transport": "PlannerStageTransport with isolated home and executable SHA-256 pin",
        "status": "fixture_only",
        "credentials": "GEMINI_CLI_API_KEY in child process env only",
        "live_qualified": False,
        "notes": "Held for live execution unless separately qualified.",
    },
    {
        "route_class": "unsupported_native_cli",
        "providers": ["codex", "muse", "gemini-cli (held)"],
        "protocols": ["codex-jsonl", "muse-staged-jsonl", "gemini-headless-json"],
        "scheme": "opaque or held native CLI subprocess",
        "transport": "PlannerStageTransport",
        "status": "refused_under_protection",
        "credentials": "not accessed",
        "live_qualified": False,
        "notes": "Explicitly refused before credential lookup or dispatch under protection.",
    },
    {
        "route_class": "injected_transport",
        "providers": ["*"],
        "protocols": ["*"],
        "scheme": "custom StageTransport or opaque callback",
        "transport": "non-HttpStageTransport / non-PlannerStageTransport",
        "status": "refused_under_protection",
        "credentials": "not accessed",
        "live_qualified": False,
        "notes": "Opaque transports cannot prove exact final wire bytes; refused before dispatch.",
    },
    {
        "route_class": "unsupported_http",
        "providers": ["*"],
        "protocols": ["*"],
        "scheme": "non-loopback http:// or malformed URL",
        "transport": "HttpStageTransport",
        "status": "refused_under_protection",
        "credentials": "not accessed",
        "live_qualified": False,
        "notes": "Unencrypted non-loopback endpoints or malformed URLs are refused before dispatch.",
    },
)


def describe_supported_routes() -> dict[str, Any]:
    """Return a redacted, JSON-safe copy of Manager's supported protected-route table and rollback policy."""
    return {
        "schema": SUPPORTED_ROUTES_SCHEMA,
        "supported_workflows": sorted(SUPPORTED_PROTECTED_WORKFLOWS),
        "routes": [dict(row) for row in SUPPORTED_PROTECTED_ROUTES],
        "rollback": {
            "new_work": "Run outside protected_planner_scope to return new tasks to standalone planning with user-configured routes intact.",
            "existing_work": "Previously admitted drafts, attempt journals, reservations, and receipts remain bound to their original policy and grant.",
        },
    }


def _is_hex64(value: Any) -> bool:
    return type(value) is str and HEX.fullmatch(value) is not None


def _is_nonempty_str(value: Any, *, max_len: int = 256) -> bool:
    return type(value) is str and 0 < len(value.strip()) <= max_len


def _validate_destination(destination: str, transport_class: str) -> None:
    if not _is_nonempty_str(destination, max_len=2048) or any(c in destination for c in "\r\n\t "):
        raise Refusal("unverifiable_destination", "Protected route destination is malformed.", 3)
    if transport_class == "native_cli_fixture":
        if destination != "native:gemini-cli":
            raise Refusal("unverifiable_destination", "Native CLI fixture destination must be 'native:gemini-cli'.", 3)
        return
    try:
        parsed = urlsplit(destination)
    except ValueError as exc:
        raise Refusal("unverifiable_destination", "Protected HTTP destination URL could not be parsed.", 3) from exc
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or "@" in parsed.netloc:
        raise Refusal("unverifiable_destination", "Protected HTTP destination must not contain credentials, query, or fragment.", 3)
    if transport_class == "loopback_http_fixture":
        if parsed.scheme != "http" or parsed.hostname not in _LOOPBACK_HOSTS:
            raise Refusal(
                "unverifiable_destination",
                "Loopback fixture route must target http://127.0.0.1, http://localhost, or http://[::1].",
                3,
            )
    elif transport_class == "live_http_route":
        if parsed.scheme != "https" or parsed.hostname in _LOOPBACK_HOSTS:
            raise Refusal(
                "unverifiable_destination",
                "Live HTTP route must target a non-loopback https:// endpoint.",
                3,
            )
    else:
        raise Refusal("unverifiable_destination", f"Unsupported transport class {transport_class!r}.", 3)


def classify_route_transport(
    route: ResolvedStageRoute,
    transport: StageTransport,
    *,
    opener_factory: Any = None,
    opener: Any = None,
) -> str:
    """Classify the concrete transport boundary for a resolved planner stage route.

    Explicitly separates real loopback HTTP fixtures, injected/patched openers,
    custom opaque transports, live HTTPS routes, and fixture/held native CLIs.
    """
    from .planner_cli_transport import PlannerStageTransport

    if type(transport) not in (HttpStageTransport, PlannerStageTransport):
        return "injected_transport"

    profile = route.cli_profile
    if profile is not None:
        if (
            type(transport) is PlannerStageTransport
            and type(profile) is NativeCLIProfile
            and route.provider == profile.provider == "gemini-cli"
            and profile.live_admission == "admitted"
        ):
            return "native_cli_fixture"
        return "unsupported_native_cli"

    try:
        parsed = urlsplit(route.endpoint)
    except ValueError:
        return "unsupported_http"
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or "@" in parsed.netloc
        or any(c in route.endpoint for c in "\r\n\t")
        or route.protocol not in ("ollama", "openai")
    ):
        return "unsupported_http"

    active_opener = getattr(urllib.request, "build_opener") if opener_factory is None else opener_factory
    is_patched_opener = active_opener is not _STDLIB_BUILD_OPENER
    if not is_patched_opener and opener is not None:
        if type(opener) is not urllib.request.OpenerDirector:
            is_patched_opener = True
        else:
            from . import native_effects as _ne

            allowed_opens = (_ne._ORIG_OPENER_OPEN, _ne._tracked_opener_open)
            if urllib.request.OpenerDirector.open not in allowed_opens:
                is_patched_opener = True

    if parsed.scheme == "http" and parsed.hostname in _LOOPBACK_HOSTS:
        return "injected_opener" if is_patched_opener else "loopback_http_fixture"
    if parsed.scheme == "https" and parsed.hostname not in _LOOPBACK_HOSTS:
        return "injected_opener" if is_patched_opener else "live_http_route"
    return "unsupported_http"


@dataclass(frozen=True)
class ApprovedRoute:
    """One explicitly approved provider/model/destination route for a planner stage."""

    stage: str
    provider: str
    model: str
    destination: str
    protocol: str | None = None
    transport_class: str = "loopback_http_fixture"

    def validate(self) -> None:
        if not _is_nonempty_str(self.stage, max_len=64):
            raise Refusal("invalid_protected_scope", "ApprovedRoute.stage must be a non-empty string.", 3)
        if not _is_nonempty_str(self.provider, max_len=64) or self.provider not in SUPPORTED_PROVIDERS:
            raise Refusal("unsupported_protected_route", f"Unsupported provider {self.provider!r} under protection.", 3)
        if self.provider in ("codex", "muse"):
            raise Refusal("unsupported_protected_route", f"Opaque or held provider {self.provider!r} is refused under protection.", 3)
        if not _is_nonempty_str(self.model, max_len=128):
            raise Refusal("invalid_protected_scope", "ApprovedRoute.model must be a non-empty string.", 3)
        if self.transport_class not in TRANSPORT_CLASSES:
            raise Refusal("unsupported_protected_route", f"Unsupported transport_class {self.transport_class!r}.", 3)
        if self.protocol is not None and not _is_nonempty_str(self.protocol, max_len=64):
            raise Refusal("invalid_protected_scope", "ApprovedRoute.protocol must be None or a non-empty string.", 3)
        _validate_destination(self.destination, self.transport_class)

    @property
    def origin(self) -> str | None:
        if self.transport_class == "native_cli_fixture":
            return None
        parsed = urlsplit(self.destination)
        return f"{parsed.scheme}://{parsed.netloc}"

    @property
    def destination_sha256(self) -> str:
        return sha(self.destination)

    def matches_route(self, stage: str, route: ResolvedStageRoute) -> bool:
        if self.stage not in ("*", stage):
            return False
        if route.provider != self.provider or route.model != self.model:
            return False
        if wire_destination(route) != self.destination:
            return False
        if self.protocol is not None and route.protocol != self.protocol:
            return False
        return True

    def matches_request(self, request: RouteRequest) -> bool:
        if request.provider != self.provider or request.model != self.model:
            return False
        if self.protocol is not None and request.protocol != self.protocol:
            return False
        if self.transport_class == "native_cli_fixture":
            return request.transport == "native_cli" and request.origin is None
        return (
            request.transport == "api"
            and request.origin == self.origin
            and request.endpoint_profile == self.destination_sha256
        )

    def redacted_summary(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "provider": self.provider,
            "model": self.model,
            "protocol": self.protocol,
            "transport_class": self.transport_class,
            "destination_sha256": self.destination_sha256,
            "origin": self.origin,
        }


@dataclass(frozen=True)
class ProtectedPlannerBinding:
    """Immutable binding of initiative, task, planner roles, routes, policy, and grant."""

    initiative_id: str
    task_id: str
    workflow: str
    planner_roles: tuple[str, ...]
    approved_routes: tuple[ApprovedRoute, ...]
    policy_sha256: str
    grant_sha256: str
    allowed_paths: tuple[str, ...] = ()
    allowed_export_destinations: tuple[str, ...] = DEFAULT_EXPORT_DESTINATIONS
    allow_tools: bool = False
    allow_attachments: bool = False
    require_unpatched_loopback: bool = False

    def validate(self) -> None:
        if not _is_nonempty_str(self.workflow, max_len=64) or self.workflow not in SUPPORTED_PROTECTED_WORKFLOWS:
            raise Refusal(
                "unsupported_protected_workflow",
                f"Workflow {self.workflow!r} is not supported under Manager planner protection; holding before dispatch.",
                3,
            )
        if self.allow_tools:
            raise Refusal(
                "unsupported_protected_tool",
                "Tool calls are unsupported under Manager planner protection; holding before dispatch.",
                3,
            )
        if self.allow_attachments:
            raise Refusal(
                "unsupported_protected_attachment",
                "Opaque attachments are unsupported under Manager planner protection; holding before dispatch.",
                3,
            )
        if not _is_nonempty_str(self.initiative_id, max_len=128) or not _is_nonempty_str(self.task_id, max_len=128):
            raise Refusal("invalid_protected_scope", "ProtectedPlannerBinding requires initiative_id and task_id.", 3)
        if not (_is_hex64(self.policy_sha256) and _is_hex64(self.grant_sha256)):
            raise Refusal("invalid_protected_scope", "ProtectedPlannerBinding requires 64-hex policy_sha256 and grant_sha256.", 3)
        if (
            type(self.planner_roles) is not tuple
            or not self.planner_roles
            or any(not _is_nonempty_str(role, max_len=64) for role in self.planner_roles)
        ):
            raise Refusal("invalid_protected_scope", "ProtectedPlannerBinding requires non-empty planner_roles.", 3)
        if (
            type(self.approved_routes) is not tuple
            or not self.approved_routes
            or any(type(route) is not ApprovedRoute for route in self.approved_routes)
        ):
            raise Refusal("invalid_protected_scope", "ProtectedPlannerBinding requires non-empty ApprovedRoute entries.", 3)
        for route in self.approved_routes:
            route.validate()
        if type(self.allowed_paths) is not tuple or any(not _is_nonempty_str(p, max_len=512) for p in self.allowed_paths):
            raise Refusal("invalid_protected_scope", "allowed_paths must be a tuple of non-empty path strings.", 3)
        if (
            type(self.allowed_export_destinations) is not tuple
            or any(not _is_nonempty_str(d, max_len=128) for d in self.allowed_export_destinations)
        ):
            raise Refusal("invalid_protected_scope", "allowed_export_destinations must be a tuple of non-empty strings.", 3)

    @property
    def scope_digest(self) -> str:
        return sha({
            "schema": PROTECTED_SCOPE_SCHEMA,
            "initiative_id": self.initiative_id,
            "task_id": self.task_id,
            "workflow": self.workflow,
            "planner_roles": list(self.planner_roles),
            "approved_routes": [route.redacted_summary() for route in self.approved_routes],
            "policy_sha256": self.policy_sha256,
            "grant_sha256": self.grant_sha256,
            "require_unpatched_loopback": bool(self.require_unpatched_loopback),
        })

    @property
    def task_sha256(self) -> str:
        return sha({
            "schema": "sensei.manager.protected-task/1",
            "initiative_id": self.initiative_id,
            "task_id": self.task_id,
            "workflow": self.workflow,
            "planner_roles": list(self.planner_roles),
            "grant_sha256": self.grant_sha256,
        })

    @property
    def privacy_binding_sha256(self) -> str:
        return sha({
            "schema": "sensei.manager.protected-privacy/1",
            "scope_digest": self.scope_digest,
            "policy_sha256": self.policy_sha256,
            "grant_sha256": self.grant_sha256,
        })

    def approved_destinations(self) -> frozenset[str]:
        return frozenset(route.destination for route in self.approved_routes)

    def redacted_summary(self) -> dict[str, Any]:
        return {
            "schema": PROTECTED_SCOPE_SCHEMA,
            "scope_digest": self.scope_digest,
            "task_sha256": self.task_sha256,
            "privacy_binding_sha256": self.privacy_binding_sha256,
            "initiative_sha256": sha(self.initiative_id),
            "task_id_sha256": sha(self.task_id),
            "workflow": self.workflow,
            "planner_roles": list(self.planner_roles),
            "policy_sha256": self.policy_sha256,
            "grant_sha256": self.grant_sha256,
            "require_unpatched_loopback": bool(self.require_unpatched_loopback),
            "approved_routes": [route.redacted_summary() for route in self.approved_routes],
        }


def _contains_forbidden_tool_or_attachment_key(value: Any, *, depth: int = 0) -> str | None:
    if depth > 32:
        return "depth_exceeded"
    if isinstance(value, dict):
        for key, child in value.items():
            if key in FORBIDDEN_TOOL_KEYS and child is not None:
                return str(key)
            found = _contains_forbidden_tool_or_attachment_key(child, depth=depth + 1)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _contains_forbidden_tool_or_attachment_key(item, depth=depth + 1)
            if found is not None:
                return found
    return None


class ProtectedPlannerScope:
    """Live per-task handle enforcing initiative, route, grant, and wire bindings."""

    def __init__(
        self,
        binding: ProtectedPlannerBinding,
        *,
        check_grant: Callable[[], bool],
    ) -> None:
        self.binding = binding
        self._check_grant = check_grant
        self.closed = False
        self._lock = Lock()
        self._confirmations: list[dict[str, Any]] = []
        self._transport_classes: list[dict[str, Any]] = []
        self._wire_digests: list[dict[str, Any]] = []

    def _grant_active(self) -> bool:
        if self.closed or current_protected_scope() is not self:
            return False
        try:
            return self._check_grant() is True
        except Exception:
            return False

    def require_grant(self, *, unsent: bool = False) -> None:
        if not self._grant_active():
            raise UnsentProviderRefusal() if unsent else ProviderRefusal()

    def check_access(self, destination: str, paths: tuple[str, ...]) -> bool:
        if not self._grant_active():
            return False
        allowed_dests = self.binding.approved_destinations() | frozenset(self.binding.allowed_export_destinations)
        if destination not in allowed_dests:
            return False
        if paths and self.binding.allowed_paths:
            permitted = frozenset(self.binding.allowed_paths)
            if any(path not in permitted for path in paths):
                return False
        return True

    def authorize_route_request(self, request: RouteRequest, user_authorize: Callable[[RouteRequest], bool] | None) -> bool:
        if not self._grant_active():
            return False
        matched = next((route for route in self.binding.approved_routes if route.matches_request(request)), None)
        if matched is None:
            return False
        if user_authorize is not None:
            try:
                if user_authorize(request) is not True:
                    return False
            except Exception:
                return False
        with self._lock:
            self._confirmations.append({
                "scope_digest": self.binding.scope_digest,
                "route_request_sha256": request.digest,
                "provider": request.provider,
                "model": request.model,
                "transport": request.transport,
                "transport_class": matched.transport_class,
                "destination_sha256": matched.destination_sha256,
            })
        return True

    def verify_request_identity(self, request: dict[str, Any]) -> None:
        """Verify that the incoming planner request belongs to this bound initiative and lacks tools/attachments."""
        self.require_grant()
        if not isinstance(request, dict):
            raise Refusal("invalid_protected_scope", "Planner request must be a JSON object.", 3)
        req_init = request.get("initiative_id")
        if req_init != self.binding.initiative_id:
            raise Refusal(
                "protected_initiative_mismatch",
                "Planner request initiative_id does not match the bound protected scope.",
                3,
            )
        forbidden = _contains_forbidden_tool_or_attachment_key(request)
        if forbidden is not None:
            raise Refusal(
                "unsupported_protected_tool",
                f"Forbidden field {forbidden!r} is not allowed under planner protection.",
                3,
            )

    def verify_route_for_stage(
        self,
        stage: str,
        route: ResolvedStageRoute,
        transport: StageTransport,
        *,
        opener_factory: Any = None,
    ) -> str:
        """Verify stage role, exact route approval, and transport class before credential lookup or dispatch."""
        self.require_grant()
        if stage not in self.binding.planner_roles:
            raise Refusal(
                "unsupported_protected_role",
                f"Planner stage {stage!r} is not in the bound planner_roles for this protected scope.",
                3,
            )
        matched = next((entry for entry in self.binding.approved_routes if entry.matches_route(stage, route)), None)
        if matched is None:
            raise ProviderRefusal()
        observed_class = classify_route_transport(route, transport, opener_factory=opener_factory)
        if observed_class in ("injected_transport", "unsupported_native_cli", "unsupported_http"):
            raise Refusal(
                "unsupported_protected_transport",
                f"Transport class {observed_class!r} is refused under planner protection before dispatch.",
                3,
            )
        if observed_class == "injected_opener":
            if self.binding.require_unpatched_loopback or matched.transport_class != "loopback_http_fixture":
                raise Refusal(
                    "injected_opener_refused",
                    "Injected HTTP opener is refused when unpatched loopback or live transport is required.",
                    3,
                )
        elif observed_class != matched.transport_class:
            raise Refusal(
                "transport_class_mismatch",
                f"Observed transport class {observed_class!r} does not match approved class {matched.transport_class!r}.",
                3,
            )
        with self._lock:
            self._transport_classes.append({
                "stage": stage,
                "provider": route.provider,
                "model": route.model,
                "approved_class": matched.transport_class,
                "observed_class": observed_class,
                "destination_sha256": matched.destination_sha256,
            })
        return observed_class

    def verify_wire_dispatch(
        self,
        route: ResolvedStageRoute,
        req: urllib.request.Request,
        body_bytes: bytes,
        *,
        transport: StageTransport,
        opener_factory: Any = None,
        opener: Any = None,
    ) -> None:
        """Final transport-boundary check immediately before HTTP transmission."""
        if not self._grant_active():
            raise UnsentProviderRefusal()
        matched = next((entry for entry in self.binding.approved_routes if entry.matches_route(route.stage, route)), None)
        if matched is None or req.full_url != matched.destination or req.data != body_bytes:
            raise UnsentProviderRefusal()
        observed_class = classify_route_transport(
            route,
            transport,
            opener_factory=opener_factory,
            opener=opener,
        )
        if observed_class == "injected_opener" and (
            self.binding.require_unpatched_loopback or matched.transport_class != "loopback_http_fixture"
        ):
            raise UnsentProviderRefusal()
        if observed_class not in (matched.transport_class, "injected_opener"):
            raise UnsentProviderRefusal()
        try:
            body_obj = parse(req.data)
        except Exception:
            raise UnsentPrivacyRefusal() from None
        if not isinstance(body_obj, dict) or _contains_forbidden_tool_or_attachment_key(body_obj) is not None:
            raise UnsentPrivacyRefusal()
        # Also verify the decoded user message JSON has no injected tool/attachment keys.
        messages = body_obj.get("messages")
        if isinstance(messages, list):
            for msg in messages:
                if isinstance(msg, dict) and msg.get("role") == "user" and isinstance(msg.get("content"), str):
                    try:
                        user_obj = parse(msg["content"].encode("utf-8"))
                    except Exception:
                        raise UnsentPrivacyRefusal() from None
                    if _contains_forbidden_tool_or_attachment_key(user_obj) is not None:
                        raise UnsentPrivacyRefusal()
        with self._lock:
            self._wire_digests.append({
                "stage": route.stage,
                "destination_sha256": matched.destination_sha256,
                "request_sha256": sha256(req.data).hexdigest(),
                "observed_class": observed_class,
            })

    @property
    def confirmations(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(dict(item) for item in self._confirmations)

    @property
    def transport_classes_observed(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(dict(item) for item in self._transport_classes)

    @property
    def wire_digests(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(dict(item) for item in self._wire_digests)

    def redacted_summary(self) -> dict[str, Any]:
        return {
            **self.binding.redacted_summary(),
            "confirmations": list(self.confirmations),
            "transport_classes_observed": list(self.transport_classes_observed),
            "wire_digests": list(self.wire_digests),
        }


_active_protected: ContextVar[ProtectedPlannerScope | None] = ContextVar("manager_protected_planner", default=None)


def current_protected_scope() -> ProtectedPlannerScope | None:
    return _active_protected.get()


def verify_protected_export(packet: Any, *, destination: str = "manager:planner-export") -> None:
    """Verify a protected export or compiled artifact before use or write."""
    scope = current_protected_scope()
    if scope is not None:
        scope.require_grant()
        if destination not in scope.binding.allowed_export_destinations:
            raise PrivacyRefusal()
        if _contains_forbidden_tool_or_attachment_key(packet) is not None:
            raise PrivacyRefusal()
    require_export_clean(packet, destination=destination)


def verify_protected_handoff(handoff: Any, *, destination: str = "manager:planner-handoff") -> None:
    """Verify a planner or initiative handoff before use or write under protection."""
    verify_protected_export(handoff, destination=destination)


@contextmanager
def protected_planner_scope(
    binding: ProtectedPlannerBinding,
    *,
    session_factory: Callable[[], AbstractContextManager[PrivacySession]],
    require_clean: CleanVerifier,
    capabilities: ProviderCapabilities,
    policy: Any = None,
    check_grant: Callable[[], bool] = lambda: True,
    authorize: Callable[[RouteRequest], bool] | None = None,
    required: tuple[str, ...] = (),
    prices: tuple[Price, ...] = (),
) -> Iterator[ProtectedPlannerScope]:
    """Compose Manager's scoped outbound privacy and provider confirmation around a planner task.

    Standalone planning remains untouched outside this context manager.
    Credentials remain in Manager's established environment mechanism.
    """
    if _active_protected.get() is not None:
        raise PrivacyRefusal()
    if type(binding) is not ProtectedPlannerBinding or not callable(check_grant):
        raise Refusal("invalid_protected_scope", "protected_planner_scope requires a ProtectedPlannerBinding and check_grant callable.", 3)
    binding.validate()
    if check_grant() is not True:
        raise ProviderRefusal()

    scope = ProtectedPlannerScope(binding, check_grant=check_grant)

    def _authorize(request: RouteRequest) -> bool:
        return scope.authorize_route_request(request, authorize)

    token = _active_protected.set(scope)
    try:
        with (
            outbound_privacy(
                session_factory,
                require_clean=require_clean,
                policy_sha256=binding.privacy_binding_sha256,
                policy=policy,
                check_access=scope.check_access,
            ),
            provider_integration(
                capabilities,
                policy_sha256=binding.policy_sha256,
                task_sha256=binding.task_sha256,
                authorize=_authorize,
                required=required,
                prices=prices,
            ),
        ):
            yield scope
    finally:
        scope.closed = True
        _active_protected.reset(token)


__all__ = [
    "ApprovedRoute",
    "DEFAULT_EXPORT_DESTINATIONS",
    "FORBIDDEN_TOOL_KEYS",
    "PROTECTED_SCOPE_SCHEMA",
    "ProtectedPlannerBinding",
    "ProtectedPlannerScope",
    "SUPPORTED_PROTECTED_ROUTES",
    "SUPPORTED_PROTECTED_WORKFLOWS",
    "SUPPORTED_ROUTES_SCHEMA",
    "TRANSPORT_CLASSES",
    "classify_route_transport",
    "current_protected_scope",
    "describe_supported_routes",
    "protected_planner_scope",
    "verify_protected_export",
    "verify_protected_handoff",
]
