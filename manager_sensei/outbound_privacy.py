"""Explicit, task-local privacy composition for Manager-owned outbound channels."""
from __future__ import annotations

from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock
from typing import Any, Callable, Iterator, Protocol

from .core import HEX, MAX_BYTES, Refusal, canonical, parse
from .local_sanitizer import PRIVACY_REFUSAL, LocalSanitizer, PrivacyRefusal
from .privacy_sanitizer import _PLACEHOLDER_PREFIX_RE, SanitizerSession


class PrivacySession(Protocol):
    def sanitize(self, packet: Any, *, native_action: str = "continue") -> Any: ...


class CleanVerifier(Protocol):
    def __call__(self, packet: Any, *, policy: Any = None, native_action: str = "continue") -> None: ...


class UnsentPrivacyRefusal(PrivacyRefusal):
    """A last-boundary refusal with no transport side effect."""


def _json_bytes(value: Any) -> bytes:
    def validate(node: Any, depth: int) -> None:
        if depth > 64:
            raise ValueError("deep packet")
        kind = type(node)
        if kind is dict:
            for key, child in node.items():
                if type(key) is not str:
                    raise ValueError("opaque key")
                validate(child, depth + 1)
        elif kind is list:
            for child in node:
                validate(child, depth + 1)
        elif node is not None and kind not in (str, int, float, bool):
            raise ValueError("opaque value")

    validate(value, 0)
    raw = canonical(value)
    if len(raw) > MAX_BYTES:
        raise ValueError("large packet")
    return raw


@dataclass(frozen=True, repr=False)
class _Projection:
    value: Any
    changed: bool


class _TaskNativeSanitizer(SanitizerSession):
    """Track the exact aliases issued by this Manager privacy task."""

    def __init__(self) -> None:
        super().__init__()
        self._alias_lock = Lock()
        self._issued: set[str] = set()
        self._retired = False

    def placeholder_for(self, category: str, raw_value: str) -> str:
        with self._alias_lock:
            return self._issue(category, raw_value)

    def _issue(self, category: str, raw_value: str) -> str:
        # Allocation updates the base mapping and counter under the same lock as issuance.
        if self._retired:
            raise PrivacyRefusal()
        alias = super().placeholder_for(category, raw_value)
        self._issued.add(alias)
        return alias

    def reissue(self, alias: str) -> str:
        with self._alias_lock:
            if alias in self._issued:
                return alias
            # Treat a placeholder from another task as opaque source text.
            return self._issue("sensitive_field", alias)

    def owns_aliases(self, aliases: set[str]) -> bool:
        with self._alias_lock:
            return not self._retired and aliases <= self._issued

    def clear(self) -> None:
        with self._alias_lock:
            self._retired = True
            super().clear()
            self._issued.clear()


class _Task:
    def __init__(self, session: PrivacySession, verify: CleanVerifier, policy: Any, binding: str,
                 check_access: Callable[[str, tuple[str, ...]], bool], stack: ExitStack) -> None:
        self._session = session
        self._verify = verify
        self._policy = policy
        self._check_access = check_access
        self.binding = binding
        self.native = _TaskNativeSanitizer.isolated()
        self.local = LocalSanitizer()
        self.closed = False
        self.cleanup = stack.callback

    def access(self, destination: str, paths: tuple[str, ...] = ()) -> None:
        try:
            if not self.closed and self._check_access(destination, paths) is True:
                return
        except Exception:
            pass
        raise PrivacyRefusal()

    def project(self, packet: Any, *, destination: str, paths: tuple[str, ...] = ()) -> _Projection:
        self.access(destination, paths)
        try:
            original = _json_bytes(packet)

            local = _PLACEHOLDER_PREFIX_RE.sub(
                lambda match: self.native.reissue(match.group()), original.decode("utf-8"),
            )
            projected = self._session.sanitize(parse(local.encode("utf-8")), native_action="continue")
            encoded = _json_bytes(projected)
        except Exception:
            raise PrivacyRefusal() from None
        clean = parse(encoded)
        self.verify(clean)
        return _Projection(clean, original != encoded)

    def verify(self, packet: Any) -> None:
        try:
            if self.closed:
                raise PrivacyRefusal()
            before = _json_bytes(packet)
            aliases = set(_PLACEHOLDER_PREFIX_RE.findall(before.decode("utf-8")))
            if not self.native.owns_aliases(aliases):
                raise PrivacyRefusal()
            candidate = parse(before)
            if self._verify(candidate, policy=self._policy, native_action="continue") is None:
                if not self.closed and _json_bytes(candidate) == before:
                    return
        except Exception:
            pass
        raise PrivacyRefusal()


_active: ContextVar[_Task | None] = ContextVar("manager_outbound_privacy", default=None)


@contextmanager
def outbound_privacy(
    session_factory: Callable[[], AbstractContextManager[PrivacySession]], *, require_clean: CleanVerifier,
    policy_sha256: str, policy: Any = None, check_access: Callable[[str, tuple[str, ...]], bool],
) -> Iterator[None]:
    """Require one fresh local session for a task and recheck the host's grant at each sink."""
    if (_active.get() is not None or not isinstance(policy_sha256, str) or not HEX.fullmatch(policy_sha256)
            or not callable(require_clean) or not callable(check_access)):
        raise PrivacyRefusal()
    stack = ExitStack()
    try:
        session = stack.enter_context(session_factory())
        if not callable(getattr(session, "sanitize", None)):
            raise PrivacyRefusal()
        task = _Task(session, require_clean, policy, policy_sha256, check_access, stack)
    except Exception:
        _close(stack)
        raise PrivacyRefusal() from None
    token = _active.set(task)
    try:
        yield
    finally:
        task.closed = True
        task.native.clear()
        task.local.clear()
        _active.reset(token)
        _close(stack)


def _close(stack: ExitStack) -> None:
    try:
        stack.close()
    except Exception:
        raise PrivacyRefusal() from None


def current_privacy() -> _Task | None:
    return _active.get()


def require_active_privacy(task: _Task | None) -> None:
    """A prepared dispatch must stay in its original live privacy scope."""
    if current_privacy() is not task or (task is not None and task.closed):
        raise UnsentPrivacyRefusal()


def require_saved_privacy(draft: Any) -> None:
    """A saved draft or sealed publication can only continue under its recorded policy."""
    records = draft.get("stages") if isinstance(draft, dict) else None
    if not isinstance(records, dict):
        return
    task = current_privacy()
    for record in records.values():
        if isinstance(record, dict) and "outbound_privacy_sha256" in record:
            if task is None or record["outbound_privacy_sha256"] != task.binding:
                raise PrivacyRefusal()


def require_export_clean(packet: Any, *, destination: str) -> None:
    """Apply the host's opt-in export verifier without rewriting local evidence.

    Standalone callers use the sink's existing native policy. Embedding hosts
    must keep the outbound privacy scope open through export to require the
    additional verifier.
    """
    task = current_privacy()
    if task is not None:
        verify_native(packet)
        task.verify(packet)
        task.access(destination)


def verify_native(packet: Any) -> None:
    try:
        _json_bytes(packet)
        _, native = SanitizerSession().sanitize_payload(packet, call_path="final_boundary")
        if native["replacement_count"] == 0:
            return
    except Exception:
        pass
    raise PrivacyRefusal()


@dataclass(frozen=True, repr=False)
class WireProjection:
    destination: str
    route_digest: str
    payload: bytes
    paths: tuple[str, ...]


_wire: ContextVar[WireProjection | None] = ContextVar("manager_outbound_wire", default=None)


@contextmanager
def bind_wire(projection: WireProjection | None) -> Iterator[None]:
    token = _wire.set(projection)
    try:
        yield
    finally:
        _wire.reset(token)


def check_wire(
    destination: str, route_digest: str, payload: bytes, *, describe: Callable[[], dict[str, Any]],
) -> None:
    """Compare the actual sink input to the budgeted projection and rescan its channels."""
    task = current_privacy()
    if task is None:
        return
    projection = _wire.get()
    try:
        if (projection is None or projection.destination != destination or projection.route_digest != route_digest
                or type(payload) is not bytes or projection.payload != payload):
            raise PrivacyRefusal()
        channels = describe()
        verify_native(channels)
        task.verify(channels)
        task.access(destination, projection.paths)
        require_active_privacy(task)
        from .planner_evidence import current_evidence

        checkpoint = current_evidence()
        if checkpoint is not None:
            checkpoint.check()
        require_active_privacy(task)
        _wire.set(None)
    except (Refusal, TypeError, ValueError, RecursionError):
        raise UnsentPrivacyRefusal() from None
