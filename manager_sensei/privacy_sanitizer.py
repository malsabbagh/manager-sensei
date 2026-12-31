"""Local, offline sanitize-and-continue guard for outbound model payloads.

Every LLM-facing request runs through a task-scoped ``SanitizerSession`` before
transmission. Detected secrets and personal data are replaced with consistent,
opaque, task-local placeholders so cross-field and cross-stage relationships
remain usable without exposing original values to external endpoints, logs, or
exported receipts.

This module uses the Python standard library only. It exposes the pluggable
``SanitizerBackend`` protocol so separately qualified local security tooling
(for example Daybreak integrations or future evaluated scanners) can be plugged
in without duplicating or bypassing existing restrictions.
"""
from __future__ import annotations

import re
from secrets import token_hex
from typing import Any, Callable, Protocol, runtime_checkable

from .core import Refusal, require

SANITIZER_VERSION = "sensei.manager.local-sanitizer/1.0"
SANITIZER_POLICY = "sanitize-and-continue/1.0"
SANITIZER_MODE = "local_offline"

COVERED_CATEGORIES: tuple[str, ...] = (
    "api_key",
    "bearer_token",
    "jwt",
    "private_key",
    "credential_url",
    "secret_assignment",
    "email",
    "phone",
    "ssn",
    "credit_card",
    "sensitive_field",
)

SENSITIVE_FIELD_KEYS: frozenset[str] = frozenset({
    "password",
    "passwd",
    "pwd",
    "secret",
    "secrets",
    "client_secret",
    "webhook_secret",
    "signing_secret",
    "api_key",
    "apikey",
    "api_token",
    "access_token",
    "refresh_token",
    "auth_token",
    "id_token",
    "bearer_token",
    "private_key",
    "ssh_key",
    "credential",
    "credentials",
    "authorization",
    "proxy_authorization",
    "cookie",
    "set_cookie",
    "ssn",
    "social_security",
    "social_security_number",
    "tax_id",
    "tin",
    "ein",
    "credit_card",
    "card_number",
    "cvv",
    "cvc",
    "raw_secret_blob",
    "pem_key",
})

LIMITATIONS_NOTE = (
    "Local pattern-based sanitization is best-effort and does not guarantee detection "
    "of all secrets or personal data; false positives and false negatives are possible. "
    "Library qualification (e.g. Presidio, detect-secrets, Gitleaks) is tracked separately. "
    "Original values are never sent as a fallback when sanitization fails."
)

# Patterns ordered from broadest structural blocks / highest-specificity tokens
# to shorter personal-data patterns.
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_PEM_HEADER_ONLY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_CREDENTIAL_URL_RE = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s:@/]+):([^\s@/]+)@([^\s/]+)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._~+/=-]{12,})")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_API_KEY_RE = re.compile(
    r"\b(?:"
    r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{22,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{16,}"
    r")\b"
)
# Matches inline assignments such as `password=hunter2`, `api_key: "abc12345"`.
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|api[_-]?key|secret|access[_-]?token|refresh[_-]?token|auth[_-]?token|client[_-]?secret|token)"
    r"(\s*[:=]\s*)"
    r"([\"']?)([^\s\"',;\}]{6,})(\3)"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
_CC_CANDIDATE_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
# Matches common US/international phone formats while avoiding bare short IDs or dates.
_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]\d{3}[\s.-]\d{4}(?!\w)"
)

_KEY_NORM_RE = re.compile(r"[^a-z0-9_]+")
_PLACEHOLDER_PREFIX_RE = re.compile(r"<REDACTED_[A-Z0-9_]+_\d+>")

# Non-sensitive placeholder/reference keywords that should not trigger inline assignment redaction.
_SAFE_ASSIGNMENT_VALUES = frozenset({"none", "null", "true", "false", "redacted", "required", "optional", "env", "unset"})


def _luhn_valid(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    reverse = digits[::-1]
    for idx, ch in enumerate(reverse):
        num = ord(ch) - 48
        if idx % 2 == 1:
            num *= 2
            if num > 9:
                num -= 9
        total += num
    return total % 10 == 0


def _normalize_key(key: str) -> str:
    # Convert camelCase / kebab-case / spaces to lowercase snake_case for matching.
    step1 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key.strip())
    return _KEY_NORM_RE.sub("_", step1.lower()).strip("_")


def is_sensitive_field_key(key: str) -> bool:
    """Return True when a mapping key names content requiring whole-field replacement."""
    if not isinstance(key, str):
        return False
    norm = _normalize_key(key)
    if norm in SENSITIVE_FIELD_KEYS:
        return True
    parts = norm.split("_")
    return any(
        norm.endswith(suffix)
        for suffix in (
            "_password",
            "_passwd",
            "_secret",
            "_api_key",
            "_access_token",
            "_refresh_token",
            "_auth_token",
            "_private_key",
            "_ssh_key",
            "_credential",
            "_credentials",
            "_ssn",
            "_tax_id",
            "_card_number",
            "_authorization",
            "_cookie",
        )
    ) or (len(parts) >= 2 and parts[-1] == "token" and parts[-2] in {"bearer", "api", "auth", "access", "refresh", "id", "session", "oauth"})


def _looks_unisolatable_secret(text: str) -> bool:
    """Detect truncated/malformed key blocks where span isolation is unsafe."""
    if _PEM_HEADER_ONLY_RE.search(text) and not _PEM_BLOCK_RE.search(text):
        return True
    return False


PlaceholderAllocator = Callable[[str, str], str]


@runtime_checkable
class SanitizerBackend(Protocol):
    """Pluggable local sanitization backend interface.

    Implementations MUST run locally/offline and MUST NOT retain or emit raw
    values outside the opaque placeholder mapping managed by ``SanitizerSession``.
    """

    def sanitize_text(
        self,
        text: str,
        *,
        field_path: str,
        allocate_placeholder: PlaceholderAllocator,
    ) -> tuple[str, list[dict[str, str]]]:
        """Return ``(sanitized_text, findings)`` where each finding has ``category`` and ``mode``."""
        ...


class LocalRegexSanitizerBackend:
    """Default pure-stdlib local regex and Luhn sanitizer backend."""

    name = "local-regex-stdlib"
    version = SANITIZER_VERSION

    def sanitize_text(
        self,
        text: str,
        *,
        field_path: str,
        allocate_placeholder: Any,
    ) -> tuple[str, list[dict[str, str]]]:
        if not text:
            return text, []

        findings: list[dict[str, str]] = []

        # Truncated/unclosed private key blocks cannot be safely isolated inline.
        if _looks_unisolatable_secret(text):
            token = allocate_placeholder("sensitive_field", text)
            findings.append({"category": "private_key", "mode": "whole_field"})
            return token, findings

        current = text

        def _replace(pattern: re.Pattern[str], category: str, value_group: int = 0) -> None:
            nonlocal current

            def _sub(match: re.Match[str]) -> str:
                raw = match.group(value_group)
                if _PLACEHOLDER_PREFIX_RE.fullmatch(raw):
                    return match.group(0)
                token = allocate_placeholder(category, raw)
                findings.append({"category": category, "mode": "span"})
                if value_group == 0:
                    return token
                start, end = match.span(value_group)
                base = match.start(0)
                full = match.group(0)
                return full[: start - base] + token + full[end - base :]

            current = pattern.sub(_sub, current)

        _replace(_PEM_BLOCK_RE, "private_key", 0)

        def _sub_cred_url(match: re.Match[str]) -> str:
            scheme, user, password, host = match.groups()
            raw_creds = f"{user}:{password}"
            token = allocate_placeholder("credential_url", raw_creds)
            findings.append({"category": "credential_url", "mode": "span"})
            return f"{scheme}{token}@{host}"

        current = _CREDENTIAL_URL_RE.sub(_sub_cred_url, current)
        _replace(_BEARER_TOKEN_RE, "bearer_token", 1)
        _replace(_JWT_RE, "jwt", 0)
        _replace(_API_KEY_RE, "api_key", 0)

        def _sub_secret_assignment(match: re.Match[str]) -> str:
            key, sep, quote, val, close_quote = match.groups()
            if _PLACEHOLDER_PREFIX_RE.fullmatch(val) or val.lower() in _SAFE_ASSIGNMENT_VALUES:
                return match.group(0)
            if val.startswith("<") and val.endswith(">"):
                return match.group(0)
            if val.startswith("$"):
                return match.group(0)
            token = allocate_placeholder("secret_assignment", val)
            findings.append({"category": "secret_assignment", "mode": "span"})
            return f"{key}{sep}{quote}{token}{close_quote}"

        current = _SECRET_ASSIGNMENT_RE.sub(_sub_secret_assignment, current)

        # Credit cards (Luhn-validated to reduce false positives on arbitrary digit strings).
        def _sub_cc(match: re.Match[str]) -> str:
            raw = match.group(0)
            digits = re.sub(r"[ -]", "", raw)
            if not _luhn_valid(digits):
                return raw
            token = allocate_placeholder("credit_card", digits)
            findings.append({"category": "credit_card", "mode": "span"})
            return token

        current = _CC_CANDIDATE_RE.sub(_sub_cc, current)
        _replace(_SSN_RE, "ssn", 0)
        _replace(_EMAIL_RE, "email", 0)
        _replace(_PHONE_RE, "phone", 0)

        return current, findings


_CATEGORY_LABELS = {
    "api_key": "API_KEY",
    "bearer_token": "BEARER_TOKEN",
    "jwt": "JWT",
    "private_key": "PRIVATE_KEY",
    "credential_url": "CREDENTIAL_URL",
    "secret_assignment": "SECRET",
    "email": "EMAIL",
    "phone": "PHONE",
    "ssn": "SSN",
    "credit_card": "CREDIT_CARD",
    "sensitive_field": "FIELD",
}


class SanitizerSession:
    """Task-scoped local sanitization session.

    The in-memory placeholder map preserves relational coherence across fields
    and across sequential planner calls within a single task. It is never
    serialized, logged, or included in exported receipts.
    """

    def __init__(
        self,
        *,
        backend: SanitizerBackend | None = None,
        categories_checked: tuple[str, ...] = COVERED_CATEGORIES,
    ) -> None:
        self._backend: SanitizerBackend | None = (
            LocalRegexSanitizerBackend() if backend is None else backend
        )
        self._categories_checked = tuple(categories_checked)
        self._mapping: dict[tuple[str, str], str] = {}
        self._counters: dict[str, int] = {}
        self._namespace = ""

    @classmethod
    def isolated(cls) -> SanitizerSession:
        session = cls()
        session._namespace = token_hex(16).upper() + "_"
        return session

    def clear(self) -> None:
        self._mapping.clear()
        self._counters.clear()

    def placeholder_for(self, category: str, raw_value: str) -> str:
        """Return a stable opaque task-local placeholder for ``(category, raw_value)``."""
        cat = category if category in _CATEGORY_LABELS else "sensitive_field"
        key = (cat, raw_value)
        existing = self._mapping.get(key)
        if existing is not None:
            return existing
        count = self._counters.get(cat, 0) + 1
        self._counters[cat] = count
        token = f"<REDACTED_{_CATEGORY_LABELS[cat]}_{self._namespace}{count}>"
        self._mapping[key] = token
        return token

    def _ensure_backend(self) -> SanitizerBackend:
        if self._backend is None or not callable(getattr(self._backend, "sanitize_text", None)):
            raise Refusal(
                "sanitization_unavailable",
                "Local sanitizer backend is unavailable; refusing to transmit unsanitized text.",
                3,
            )
        return self._backend

    def _sanitize_node(
        self,
        node: Any,
        *,
        field_path: str,
        stats: dict[str, Any],
    ) -> Any:
        backend = self._ensure_backend()
        if isinstance(node, str):
            if _PLACEHOLDER_PREFIX_RE.fullmatch(node):
                return node
            try:
                sanitized, findings = backend.sanitize_text(
                    node,
                    field_path=field_path,
                    allocate_placeholder=self.placeholder_for,
                )
            except Refusal:
                raise
            except Exception as exc:
                raise Refusal(
                    "sanitization_unavailable",
                    f"Local sanitizer failed ({type(exc).__name__}); refusing to transmit unsanitized text.",
                    3,
                ) from exc
            if not isinstance(sanitized, str) or not isinstance(findings, list):
                raise Refusal(
                    "sanitization_unavailable",
                    "Local sanitizer returned an invalid result; refusing to transmit unsanitized text.",
                    3,
                )
            if findings:
                stats["replacement_count"] += len(findings)
                for item in findings:
                    cat = str(item.get("category", "sensitive_field")) if isinstance(item, dict) else "sensitive_field"
                    stats["category_counts"][cat] = stats["category_counts"].get(cat, 0) + 1
                    if isinstance(item, dict) and item.get("mode") == "whole_field":
                        stats["field_replacements"].append(field_path)
            return sanitized
        if isinstance(node, list):
            return [
                self._sanitize_node(item, field_path=f"{field_path}[{idx}]", stats=stats)
                for idx, item in enumerate(node)
            ]
        if isinstance(node, tuple):
            return [
                self._sanitize_node(item, field_path=f"{field_path}[{idx}]", stats=stats)
                for idx, item in enumerate(node)
            ]
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                if not isinstance(k, str):
                    raise Refusal(
                        "sanitization_unavailable",
                        f"Unsupported non-string mapping key type ({type(k).__name__}); refusing to transmit unsanitized data.",
                        3,
                    )
                child_path = f"{field_path}.{k}" if field_path else k
                sanitized_key = self._sanitize_node(k, field_path=f"{child_path}<key>", stats=stats)
                out_key = sanitized_key
                if out_key in out and out_key != k:
                    suffix = 2
                    while f"{sanitized_key}_{suffix}" in out:
                        suffix += 1
                    out_key = f"{sanitized_key}_{suffix}"
                if is_sensitive_field_key(k) and v not in (None, "", [], {}):
                    if isinstance(v, str) and _PLACEHOLDER_PREFIX_RE.fullmatch(v):
                        out[out_key] = v
                    else:
                        token = self.placeholder_for("sensitive_field", f"{child_path}={repr(v)}")
                        stats["replacement_count"] += 1
                        stats["category_counts"]["sensitive_field"] = (
                            stats["category_counts"].get("sensitive_field", 0) + 1
                        )
                        stats["field_replacements"].append(child_path)
                        out[out_key] = token
                else:
                    out[out_key] = self._sanitize_node(v, field_path=child_path, stats=stats)
            return out
        if node is None or isinstance(node, (bool, int, float)):
            return node
        if isinstance(node, (set, frozenset)):
            items = list(node)
            try:
                items.sort(key=lambda item: repr(item))
            except TypeError:
                pass
            return [
                self._sanitize_node(item, field_path=f"{field_path}[{idx}]", stats=stats)
                for idx, item in enumerate(items)
            ]
        raise Refusal(
            "sanitization_unavailable",
            f"Unsupported payload node type ({type(node).__name__}); refusing to transmit unsanitized data.",
            3,
        )

    def _build_receipt(
        self,
        *,
        call_path: str,
        covered_components: list[str],
        stats: dict[str, Any],
    ) -> dict[str, Any]:
        replacement_count = int(stats["replacement_count"])
        return {
            "sanitizer_version": SANITIZER_VERSION,
            "policy": SANITIZER_POLICY,
            "mode": SANITIZER_MODE,
            "call_path": call_path,
            "status": "sanitized" if replacement_count > 0 else "clean",
            "covered_components": list(covered_components),
            "categories_checked": list(self._categories_checked),
            "category_counts": dict(sorted(stats["category_counts"].items())),
            "replacement_count": replacement_count,
            "distinct_placeholder_count": len(self._mapping),
            "field_replacements": list(stats["field_replacements"]),
            "limitations": LIMITATIONS_NOTE,
        }

    def sanitize_payload(
        self,
        payload: Any,
        *,
        call_path: str,
    ) -> tuple[Any, dict[str, Any]]:
        """Sanitize a payload without mutating the input and emit a non-sensitive receipt."""
        require(isinstance(call_path, str) and bool(call_path.strip()), "invalid_contract", "call_path must be nonempty text.")
        self._ensure_backend()
        stats: dict[str, Any] = {
            "replacement_count": 0,
            "category_counts": {},
            "field_replacements": [],
        }
        sanitized = self._sanitize_node(payload, field_path="", stats=stats)
        receipt = self._build_receipt(
            call_path=call_path,
            covered_components=["payload"],
            stats=stats,
        )
        return sanitized, receipt

    def sanitize_outbound_packet(
        self,
        *,
        system_prompt: str,
        method_guidance: list[dict[str, Any]] | None,
        envelope: dict[str, Any],
        repair_diagnostics: list[dict[str, Any]] | None = None,
        call_path: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Sanitize every outbound model-call component under one task-scoped session."""
        require(isinstance(call_path, str) and bool(call_path.strip()), "invalid_contract", "call_path must be nonempty text.")
        require(isinstance(system_prompt, str), "invalid_contract", "system_prompt must be text.")
        require(isinstance(envelope, dict), "invalid_contract", "envelope must be a JSON object.")
        self._ensure_backend()
        stats: dict[str, Any] = {
            "replacement_count": 0,
            "category_counts": {},
            "field_replacements": [],
        }
        covered: list[str] = ["system_prompt", "envelope"]
        sanitized_prompt = self._sanitize_node(system_prompt, field_path="system_prompt", stats=stats)
        sanitized_guidance = None
        if method_guidance is not None:
            covered.append("method_guidance")
            sanitized_guidance = self._sanitize_node(method_guidance, field_path="method_guidance", stats=stats)
        sanitized_envelope = self._sanitize_node(envelope, field_path="envelope", stats=stats)
        sanitized_diagnostics = None
        if repair_diagnostics is not None:
            covered.append("repair_diagnostics")
            sanitized_diagnostics = self._sanitize_node(
                repair_diagnostics,
                field_path="repair_diagnostics",
                stats=stats,
            )
        packet = {
            "system_prompt": sanitized_prompt,
            "method_guidance": sanitized_guidance,
            "envelope": sanitized_envelope,
            "repair_diagnostics": sanitized_diagnostics,
        }
        receipt = self._build_receipt(
            call_path=call_path,
            covered_components=covered,
            stats=stats,
        )
        return packet, receipt

    def __repr__(self) -> str:
        # Never expose raw values from self._mapping in repr/tracebacks/logs.
        return (
            f"SanitizerSession(version={SANITIZER_VERSION!r}, "
            f"placeholders={len(self._mapping)})"
        )


def unavailable_sanitizer_session() -> SanitizerSession:
    """Return a fail-closed session with no backend for negative-control testing."""
    session = SanitizerSession()
    session._backend = None
    return session


__all__ = [
    "COVERED_CATEGORIES",
    "LIMITATIONS_NOTE",
    "SANITIZER_MODE",
    "SANITIZER_POLICY",
    "SANITIZER_VERSION",
    "SENSITIVE_FIELD_KEYS",
    "LocalRegexSanitizerBackend",
    "PlaceholderAllocator",
    "SanitizerBackend",
    "SanitizerSession",
    "is_sensitive_field_key",
    "unavailable_sanitizer_session",
]
