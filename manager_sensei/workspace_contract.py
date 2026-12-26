"""Normative Sensei Durable Workspace v1 contract validator and read-only timeline engine.

Implements manager-sensei #124 (epic #123) using Python standard library only.
Strictly read-only over peer exports and SQLite stores; never writes another
product's database, never dispatches, and never confers approval or retry authority.
"""
from __future__ import annotations

import hashlib
import heapq
import json
import os
import re
import stat
from collections import defaultdict
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

from .core import HEX, Refusal, canonical, parse, require

CONTRACT_VERSION = "1.0.0"
WORKSPACE_LAYOUT_VERSION = 1

SCHEMA_ROOT = "sensei.workspace.root/1.0"
SCHEMA_RUN_MANIFEST = "sensei.workspace.run-manifest/1.0"
SCHEMA_ARTIFACT_REF = "sensei.workspace.artifact-ref/1.0"
SCHEMA_CHECKPOINT = "sensei.workspace.checkpoint/1.0"
SCHEMA_EVENT = "sensei.workspace.event/1.0"
SCHEMA_CAPABILITIES = "sensei.workspace.capabilities/1.0"
SCHEMA_DERIVED_STATUS = "sensei.workspace.derived-status/1.0"
SCHEMA_DESIGN = "sensei.workspace.design/1.0"
SCHEMA_STORY = "sensei.workspace.story/1.0"
SCHEMA_TICKET = "sensei.workspace.ticket/1.0"
SCHEMA_FIXTURE_MANIFEST = "sensei.workspace.fixture-manifest/1.0"

WORKSPACE_ROOT_FILENAME = "workspace.v1.json"
RUN_MANIFEST_FILENAME = "manifest.json"
DERIVED_STATUS_FILENAME = "derived-status.json"
TIMELINE_MARKDOWN_FILENAME = "timeline.md"

PRODUCTS = ("manager-sensei", "code-sensei", "review-sensei", "qa-sensei")
PRODUCT_SET = frozenset(PRODUCTS)

AUTHORITY_MODES = frozenset({
    "native_authoritative",
    "adopted_native",
    "projected_from_remote",
    "read_only_replica",
})
WRITER_ELIGIBILITIES = frozenset({
    "eligible_native_owner",
    "inspect_only",
    "held_requires_reconcile",
})
EXECUTION_STATES = frozenset({
    "not_started",
    "running",
    "completed",
    "failed",
    "cancelled",
    "unknown",
})
EFFECT_CERTAINTIES = frozenset({
    "not_requested",
    "not_sent",
    "pending",
    "confirmed",
    "unknown",
})
ACKNOWLEDGMENT_STATES = frozenset({
    "not_started",
    "intent_committed",
    "dispatched_unacknowledged",
    "receipt_staged",
    "acknowledged",
    "not_sent",
    "unknown",
    "superseded",
})
NEXT_SAFE_ACTIONS = frozenset({
    "inspect",
    "reconcile",
    "resume",
    "replay",
    "hold",
    "unsupported",
})
FRESHNESS_MODES = frozenset({
    "fresh_readback",
    "last_seen_export",
    "offline_archive",
})
STORAGE_BACKEND_KINDS = frozenset({
    "local_private_fs",
    "hosted_durable_private",
    "unavailable",
})
FORBIDDEN_AUTHORITATIVE_BACKENDS = frozenset({
    "actions_cache",
    "shared_network_sqlite",
    "ephemeral_tmp",
})
NATIVE_STORE_KINDS = frozenset({
    "sqlite_v2",
    "sqlite_v1",
    "sqlite_private",
    "frozen_bundle",
    "remote_pr_ledger",
    "planner_draft",
})
ARTIFACT_CLASSIFICATIONS = frozenset({
    "redacted_export",
    "immutable_snapshot",
    "native_receipt_export",
    "evidence_bundle_ref",
    "derived_view",
})
CAPABILITY_LEVELS = frozenset({"supported", "unsupported", "conditional"})
PRESENCE_STATES = frozenset({"present", "absent", "stale", "corrupt", "incompatible_version"})
SNAPSHOT_SCHEMAS = frozenset({SCHEMA_DESIGN, SCHEMA_STORY, SCHEMA_TICKET})
RUN_SUBDIRS = ("design", "stories", "tickets", "checkpoints", "artifacts", "events", "status")

WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
RUN_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}--[0-9a-f]{12}$")
SANITIZE_RUN_RE = re.compile(r"[^A-Za-z0-9._-]+")
MEDIA_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$", re.IGNORECASE)
RELATIVE_ARTIFACT_RE = re.compile(r"^artifacts/sha256/([0-9a-f]{64})$")

# Bounded high-confidence secret detector for shared redacted exports.
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{20,}"),
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)^(?:api_key|access_token|refresh_token|private_key|client_secret|password|authorization|raw_prompt)$"
)


def _check_closed(doc: Any, required: set[str], optional: set[str], where: str) -> None:
    require(type(doc) is dict, "invalid_workspace_contract", f"{where} must be a JSON object.")
    missing = required - set(doc.keys())
    require(not missing, "invalid_workspace_contract", f"{where} missing required field(s): {', '.join(sorted(missing))}.")
    extra = set(doc.keys()) - (required | optional)
    require(not extra, "invalid_workspace_contract", f"{where} contains unexpected field(s): {', '.join(sorted(extra))}.")


def _require_hex64(value: Any, where: str, code: str = "invalid_workspace_contract") -> str:
    require(type(value) is str and bool(HEX.fullmatch(value)), code, f"{where} must be 64 lowercase hex characters.")
    return value


def _require_nonempty_str(value: Any, where: str, *, max_len: int = 256, code: str = "invalid_workspace_contract") -> str:
    require(type(value) is str and 1 <= len(value) <= max_len and bool(value.strip()), code, f"{where} must be a nonempty string (<= {max_len}).")
    require("\x00" not in value, code, f"{where} must not contain NUL bytes.")
    return value


def _require_bounded_str(value: Any, where: str, *, max_len: int = 512) -> str:
    require(type(value) is str and len(value) <= max_len and "\x00" not in value, "invalid_workspace_contract", f"{where} must be a string (<= {max_len}).")
    return value


def _require_int_ge(value: Any, minimum: int, where: str) -> int:
    require(type(value) is int and value >= minimum, "invalid_workspace_contract", f"{where} must be an integer >= {minimum}.")
    return value


def _scan_no_secrets(value: Any, where: str) -> None:
    """Fail closed if shared redacted export fields contain obvious secrets or raw prompts."""
    if isinstance(value, str):
        for pat in _SECRET_PATTERNS:
            if pat.search(value):
                raise Refusal("secret_leak_detected", f"Potential secret material detected in {where}.", 3)
    elif isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and _SENSITIVE_KEY_RE.fullmatch(k) and v not in (None, "", False):
                raise Refusal("secret_leak_detected", f"Forbidden sensitive field '{k}' in {where}.", 3)
            _scan_no_secrets(v, f"{where}.{k}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _scan_no_secrets(item, f"{where}[{idx}]")


_OS_SYMLINK_ALIASES = frozenset({
    ("/var", "/private/var"),
    ("/tmp", "/private/tmp"),
    ("/etc", "/private/etc"),
})
MAX_UNRELATED_PAIRS = 256


def _is_os_symlink_alias(component_path: Path) -> bool:
    """Allow only canonical Darwin root aliases (/var, /tmp, /etc -> /private/*)."""
    try:
        target = os.readlink(component_path)
    except OSError:
        return False
    cur = os.path.normpath(str(component_path))
    resolved = os.path.normpath(os.path.join(os.path.dirname(cur), target))
    return (cur, resolved) in _OS_SYMLINK_ALIASES


def _reject_intermediate_symlinks(path: Path, *, anchor: Path | None = None) -> None:
    """Reject symlink components along path (walking every component from anchor or root)."""
    raw_str = str(path)
    require("\x00" not in raw_str, "unsafe_workspace_path", "Path must not contain NUL bytes.", 3)
    if anchor is not None:
        raw_anchor = Path(anchor)
        # Check relative components beneath anchor without crossing '..' or symlinks.
        cur = raw_anchor
        try:
            rel_parts = path.relative_to(raw_anchor).parts
        except ValueError as exc:
            raise Refusal("unsafe_workspace_path", f"Path escapes anchor directory: {path}.", 3) from exc
        for part in rel_parts:
            if part == ".":
                continue
            if part == "..":
                raise Refusal("unsafe_workspace_path", f"Path traversal component '..' refused: {path}.", 3)
            cur = cur / part
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                break
            require(not stat.S_ISLNK(st.st_mode), "unsafe_workspace_path", f"Symlink path component is refused: {cur}.", 3)
        return

    # Walk raw unresolved components in order so 'base/link/../file' is caught before normpath.
    abs_raw = path if path.is_absolute() else (Path.cwd() / path)
    cur = Path(abs_raw.anchor) if abs_raw.anchor else Path(".")
    for part in abs_raw.parts[1:] if abs_raw.anchor else abs_raw.parts:
        if part == ".":
            continue
        if part == "..":
            cur = cur.parent
            continue
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        if stat.S_ISLNK(st.st_mode) and not _is_os_symlink_alias(cur):
            raise Refusal("unsafe_workspace_path", f"Symlink path component is refused: {cur}.", 3)


def _require_regular_non_symlink_path(
    path: Path,
    *,
    allow_missing: bool = False,
    expect_dir: bool = False,
    anchor: Path | None = None,
) -> os.stat_result | None:
    """Reject symlink components on intermediates and on the target path itself."""
    _reject_intermediate_symlinks(path, anchor=anchor)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if allow_missing:
            return None
        raise Refusal("invalid_workspace_root", f"Path does not exist: {path}.", 3)
    require(not stat.S_ISLNK(st.st_mode), "unsafe_workspace_path", f"Symlink path is refused: {path}.", 3)
    if expect_dir:
        require(stat.S_ISDIR(st.st_mode), "unsafe_workspace_path", f"Expected directory path: {path}.", 3)
    else:
        require(stat.S_ISREG(st.st_mode), "unsafe_workspace_path", f"Expected regular file path: {path}.", 3)
    return st


def _read_bytes_no_symlink(
    path: Path,
    *,
    max_bytes: int = 16 * 1024 * 1024,
    anchor: Path | None = None,
    size_error_code: str = "invalid_workspace_contract",
) -> bytes:
    st = _require_regular_non_symlink_path(path, allow_missing=False, expect_dir=False, anchor=anchor)
    assert st is not None
    size_exit = 3 if size_error_code == "corrupt_event_log" else 2
    require(st.st_size <= max_bytes, size_error_code, f"File exceeds byte limit: {path.name}.", size_exit)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(max_bytes + 1)
    except OSError as exc:
        raise Refusal("unsafe_workspace_path", f"Cannot safely read {path.name}.", 3) from exc
    require(len(raw) <= max_bytes, size_error_code, f"File exceeds byte limit: {path.name}.", size_exit)
    return raw


def _load_json_no_symlink(path: Path, *, max_bytes: int = 16 * 1024 * 1024, anchor: Path | None = None) -> Any:
    return parse(_read_bytes_no_symlink(path, max_bytes=max_bytes, anchor=anchor))


def _resolve_anchored_relpath(base: Path, rel: Any, *, where: str) -> Path:
    require(type(rel) is str and bool(rel), "invalid_workspace_contract", f"{where} must be a non-empty relative path.")
    require("\x00" not in rel and "\\" not in rel, "unsafe_workspace_path", f"{where} contains forbidden path characters.", 3)
    p = PurePosixPath(rel)
    require(not p.is_absolute() and ".." not in p.parts, "unsafe_workspace_path", f"{where} escapes anchor directory: {rel!r}.", 3)
    return base / rel


def _check_schema_version(doc: Any, expected: str, where: str) -> None:
    require(type(doc) is dict, "invalid_workspace_contract", f"{where} must be a JSON object.")
    schema = doc.get("schema")
    require(
        type(schema) is str and schema == expected,
        "unsupported_schema_version",
        f"{where} schema {schema!r} is unsupported; expected {expected!r}.",
        3,
    )


def _check_storage_backend(backend: Any, where: str) -> dict[str, Any]:
    _check_closed(
        backend,
        {"kind", "durable_across_job_loss", "single_writer_fenced", "authoritative_eligible"},
        {"backend_ref"},
        where,
    )
    kind = backend["kind"]
    if kind in FORBIDDEN_AUTHORITATIVE_BACKENDS:
        raise Refusal(
            "unsupported_storage_backend",
            f"{where}.kind {kind!r} is forbidden as a Sensei durable workspace backend.",
            3,
        )
    require(kind in STORAGE_BACKEND_KINDS, "unsupported_storage_backend", f"{where}.kind {kind!r} is unsupported.", 3)
    for flag in ("durable_across_job_loss", "single_writer_fenced", "authoritative_eligible"):
        require(type(backend[flag]) is bool, "invalid_workspace_contract", f"{where}.{flag} must be boolean.")
    if "backend_ref" in backend and backend["backend_ref"] is not None:
        _require_nonempty_str(backend["backend_ref"], f"{where}.backend_ref", max_len=256)
    if kind == "unavailable":
        require(
            backend["authoritative_eligible"] is False and backend["durable_across_job_loss"] is False,
            "unsupported_storage_backend",
            f"{where}: unavailable backend cannot be authoritative_eligible or durable_across_job_loss.",
            3,
        )
    if kind == "hosted_durable_private" and backend["authoritative_eligible"]:
        require(
            backend["durable_across_job_loss"] and backend["single_writer_fenced"],
            "unsupported_storage_backend",
            f"{where}: authoritative hosted backend must be durable_across_job_loss and single_writer_fenced.",
            3,
        )
    return backend


def _check_freshness(freshness: Any, where: str) -> None:
    _check_closed(freshness, {"mode", "observed_at"}, set(), where)
    require(freshness["mode"] in FRESHNESS_MODES, "invalid_workspace_contract", f"{where}.mode is invalid.")
    _require_nonempty_str(freshness["observed_at"], f"{where}.observed_at", max_len=64)


def _check_root_value(raw: Any, source: str) -> str:
    require(type(raw) is str, "invalid_workspace_root", f"Workspace root from {source} must be a string.", 2)
    require("\x00" not in raw and bool(raw.strip()), "invalid_workspace_root", f"Workspace root from {source} must be nonempty and contain no NUL bytes.", 2)
    return raw


def _validate_resolved_root_path(path: Path) -> Path:
    _reject_intermediate_symlinks(path)
    if path.exists() or path.is_symlink():
        _require_regular_non_symlink_path(path, allow_missing=False, expect_dir=True)
    return path.resolve(strict=False)


def resolve_sensei_root(
    *,
    cli_sensei_dir: str | None = None,
    env: Mapping[str, str] | None = None,
    config_path: str | Path | None = None,
    config_data: Mapping[str, Any] | None = None,
    explicit_roots: Sequence[str] | None = None,
    check_filesystem: bool = True,
) -> dict[str, Any]:
    """Resolve the opt-in Sensei workspace root following normative precedence.

    Precedence: --sensei-dir PATH > SENSEI_DIR > project config workspace.root > unset.
    Conflicting explicit roots or invalid explicit settings fail closed.
    """
    env_map = os.environ if env is None else env

    # Detect conflicting repeated explicit CLI roots.
    cli_candidates: list[str] = []
    if explicit_roots is not None:
        for val in explicit_roots:
            cli_candidates.append(_check_root_value(val, "--sensei-dir"))
    if cli_sensei_dir is not None:
        cli_candidates.append(_check_root_value(cli_sensei_dir, "--sensei-dir"))

    if cli_candidates:
        normalized = [os.path.normpath(os.path.abspath(os.path.expanduser(c))) for c in cli_candidates]
        if len(set(normalized)) > 1:
            raise Refusal(
                "conflicting_workspace_root",
                "Conflicting explicit --sensei-dir values were provided.",
                2,
            )
        raw_path = Path(os.path.expanduser(cli_candidates[0]))
        candidate = raw_path if raw_path.is_absolute() else (Path.cwd() / raw_path)
        resolved = _validate_resolved_root_path(candidate) if check_filesystem else Path(os.path.normpath(str(candidate)))
        return {
            "configured": True,
            "root": str(resolved),
            "source": "cli",
            "config_anchor": None,
        }

    if "SENSEI_DIR" in env_map:
        raw_env = env_map.get("SENSEI_DIR")
        # Treat explicitly set empty/whitespace SENSEI_DIR as invalid, never silent fallback.
        checked = _check_root_value(raw_env, "SENSEI_DIR")
        raw_path = Path(os.path.expanduser(checked))
        candidate = raw_path if raw_path.is_absolute() else (Path.cwd() / raw_path)
        resolved = _validate_resolved_root_path(candidate) if check_filesystem else Path(os.path.normpath(str(candidate)))
        return {
            "configured": True,
            "root": str(resolved),
            "source": "env",
            "config_anchor": None,
        }

    cfg_obj: Mapping[str, Any] | None = config_data
    cfg_anchor: Path | None = None
    if config_path is not None:
        cfg_file = Path(config_path)
        cfg_anchor = cfg_file.parent.resolve(strict=False)
        if cfg_obj is None:
            loaded = _load_json_no_symlink(cfg_file)
            require(type(loaded) is dict, "invalid_workspace_root", "Project config must be a JSON object.", 2)
            cfg_obj = loaded

    if cfg_obj is not None:
        workspace_section = cfg_obj.get("workspace")
        if workspace_section is not None:
            require(type(workspace_section) is dict, "invalid_workspace_root", "Config field 'workspace' must be an object.", 2)
            if "root" in workspace_section and workspace_section["root"] is not None:
                checked = _check_root_value(workspace_section["root"], "config.workspace.root")
                raw_path = Path(os.path.expanduser(checked))
                if not raw_path.is_absolute():
                    require(
                        cfg_anchor is not None,
                        "invalid_workspace_root",
                        "Relative config workspace.root requires config_path anchor.",
                        2,
                    )
                    assert cfg_anchor is not None
                    candidate = cfg_anchor / raw_path
                else:
                    candidate = raw_path
                resolved = _validate_resolved_root_path(candidate) if check_filesystem else Path(os.path.normpath(str(candidate)))
                return {
                    "configured": True,
                    "root": str(resolved),
                    "source": "config",
                    "config_anchor": str(cfg_anchor) if cfg_anchor is not None else None,
                }

    return {
        "configured": False,
        "root": None,
        "source": "unset",
        "config_anchor": str(cfg_anchor) if cfg_anchor is not None else None,
    }


def validate_run_namespace(namespace: Any) -> str:
    require(type(namespace) is str, "invalid_run_namespace", "run_namespace must be a string.")
    require("\x00" not in namespace and "/" not in namespace and "\\" not in namespace and ".." not in namespace, "invalid_run_namespace", "run_namespace contains forbidden path characters.")
    require(not namespace.startswith("."), "invalid_run_namespace", "run_namespace must not start with '.'.")
    require(bool(RUN_NAMESPACE_RE.fullmatch(namespace)), "invalid_run_namespace", f"run_namespace {namespace!r} does not match normative pattern.")
    return namespace


def derive_run_namespace(native_run_id: str, repository_id: str, *, explicit_namespace: str | None = None) -> str:
    """Derive a collision-free, path-safe namespace bound to (repository_id, native_run_id)."""
    rid = _require_nonempty_str(native_run_id, "native_run_id", max_len=128, code="invalid_run_namespace")
    repo = _require_nonempty_str(repository_id, "repository_id", max_len=256, code="invalid_run_namespace")
    digest12 = hashlib.sha256(f"{repo}\0{rid}".encode("utf-8")).hexdigest()[:12]
    if explicit_namespace is not None:
        ns = validate_run_namespace(explicit_namespace)
        require(
            ns.endswith(f"--{digest12}"),
            "run_namespace_collision",
            f"Explicit run_namespace {ns!r} hash suffix does not match ({repo!r}, {rid!r}).",
            3,
        )
        return ns
    prefix = SANITIZE_RUN_RE.sub("-", rid).strip("._-")
    if not prefix:
        prefix = "run"
    prefix = prefix[:48].rstrip("._-") or "run"
    return validate_run_namespace(f"{prefix}--{digest12}")


def run_directory(sensei_root: str | Path, product: str, run_namespace: str) -> Path:
    require(product in PRODUCT_SET, "invalid_workspace_contract", f"Unknown product {product!r}.")
    ns = validate_run_namespace(run_namespace)
    root = Path(sensei_root)
    return root / product / f"v{WORKSPACE_LAYOUT_VERSION}" / "runs" / ns


def validate_workspace_root_manifest(doc: Any) -> dict[str, Any]:
    _check_schema_version(doc, SCHEMA_ROOT, "workspace_root")
    _check_closed(
        doc,
        {
            "schema",
            "contract_version",
            "layout_version",
            "workspace_id",
            "created_at",
            "authority_model",
            "storage_backend",
            "privacy_policy",
            "retention_policy",
        },
        set(),
        "workspace_root",
    )
    require(doc["contract_version"] == CONTRACT_VERSION, "unsupported_schema_version", f"Unsupported contract_version {doc['contract_version']!r}.", 3)
    require(type(doc["layout_version"]) is int and doc["layout_version"] == WORKSPACE_LAYOUT_VERSION, "unsupported_layout_version", f"Unsupported layout_version {doc['layout_version']!r}; expected {WORKSPACE_LAYOUT_VERSION}.", 3)
    require(type(doc["workspace_id"]) is str and bool(WORKSPACE_ID_RE.fullmatch(doc["workspace_id"])), "invalid_workspace_contract", "Invalid workspace_id.")
    _require_nonempty_str(doc["created_at"], "workspace_root.created_at", max_len=64)
    require(doc["authority_model"] == "per_product_native_owner", "invalid_workspace_contract", "authority_model must be 'per_product_native_owner'.")
    _check_storage_backend(doc["storage_backend"], "workspace_root.storage_backend")
    priv = doc["privacy_policy"]
    _check_closed(priv, {"shared_exports_redacted", "forbid_secrets", "forbid_raw_prompts", "allow_private_logs"}, set(), "workspace_root.privacy_policy")
    require(priv["shared_exports_redacted"] is True and priv["forbid_secrets"] is True and priv["forbid_raw_prompts"] is True and priv["allow_private_logs"] is False, "invalid_workspace_contract", "privacy_policy violates normative redaction rules.")
    ret = doc["retention_policy"]
    _check_closed(ret, {"keep_all_originals", "retain_unknown_effects", "retain_pending_operations", "retain_allowances", "min_retention_days"}, set(), "workspace_root.retention_policy")
    require(ret["keep_all_originals"] is True and ret["retain_unknown_effects"] is True and ret["retain_pending_operations"] is True and ret["retain_allowances"] is True, "invalid_workspace_contract", "retention_policy must preserve originals, unknown effects, pending ops, and allowances.")
    _require_int_ge(ret["min_retention_days"], 1, "workspace_root.retention_policy.min_retention_days")
    _scan_no_secrets(doc, "workspace_root")
    return doc


def validate_artifact_ref(doc: Any, *, run_dir: str | Path | None = None, verify_bytes: bool = False) -> dict[str, Any]:
    _check_schema_version(doc, SCHEMA_ARTIFACT_REF, "artifact_ref")
    _check_closed(
        doc,
        {
            "schema",
            "sha256",
            "bytes",
            "media_type",
            "relative_path",
            "kind",
            "producer",
            "producer_run_id",
            "schema_version",
            "subject_ref",
            "classification",
            "provenance",
            "contains_secrets",
            "contains_raw_prompt",
        },
        set(),
        "artifact_ref",
    )
    digest = _require_hex64(doc["sha256"], "artifact_ref.sha256")
    size = _require_int_ge(doc["bytes"], 0, "artifact_ref.bytes")
    media_type = _require_nonempty_str(doc["media_type"], "artifact_ref.media_type", max_len=128)
    require(bool(MEDIA_TYPE_RE.fullmatch(media_type)), "artifact_media_type_mismatch", f"Invalid media_type {media_type!r}.", 3)
    rel = _require_nonempty_str(doc["relative_path"], "artifact_ref.relative_path", max_len=128)
    m = RELATIVE_ARTIFACT_RE.fullmatch(rel)
    require(m is not None and m.group(1) == digest, "invalid_workspace_contract", "artifact_ref.relative_path must be artifacts/sha256/<sha256>.")
    _require_nonempty_str(doc["kind"], "artifact_ref.kind", max_len=64)
    require(doc["producer"] in PRODUCT_SET, "invalid_workspace_contract", f"Invalid producer {doc['producer']!r}.")
    _require_nonempty_str(doc["producer_run_id"], "artifact_ref.producer_run_id", max_len=128)
    _require_nonempty_str(doc["schema_version"], "artifact_ref.schema_version", max_len=128)
    _require_hex64(doc["subject_ref"], "artifact_ref.subject_ref")
    require(doc["classification"] in ARTIFACT_CLASSIFICATIONS, "invalid_workspace_contract", f"Invalid classification {doc['classification']!r}.")
    _require_nonempty_str(doc["provenance"], "artifact_ref.provenance", max_len=128)
    require(doc["contains_secrets"] is False, "secret_leak_detected", "artifact_ref.contains_secrets must be false.", 3)
    require(doc["contains_raw_prompt"] is False, "secret_leak_detected", "artifact_ref.contains_raw_prompt must be false.", 3)
    _scan_no_secrets(doc, "artifact_ref")

    if verify_bytes:
        require(run_dir is not None, "artifact_missing", "run_dir is required when verify_bytes=True.", 3)
        assert run_dir is not None
        anchor_dir = Path(run_dir)
        blob_path = anchor_dir / rel
        _reject_intermediate_symlinks(blob_path, anchor=anchor_dir)
        if not blob_path.exists() and not blob_path.is_symlink():
            raise Refusal("artifact_missing", f"Artifact blob missing: {rel}.", 3)
        st = _require_regular_non_symlink_path(blob_path, allow_missing=False, expect_dir=False, anchor=anchor_dir)
        assert st is not None
        fd = os.open(blob_path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            with os.fdopen(fd, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            raise Refusal("unsafe_workspace_path", f"Cannot safely read artifact blob: {digest}.", 3) from exc
        require(len(raw) == size, "artifact_size_mismatch", f"Artifact size mismatch for {digest}: expected {size}, got {len(raw)}.", 3)
        actual_sha = hashlib.sha256(raw).hexdigest()
        require(actual_sha == digest, "artifact_digest_mismatch", f"Artifact SHA-256 mismatch: expected {digest}, got {actual_sha}.", 3)
        # Validate media type matches JSON payload when declared application/json.
        if media_type.lower() == "application/json":
            try:
                parse(raw)
            except Refusal as exc:
                raise Refusal("artifact_media_type_mismatch", f"Artifact declared application/json is not valid JSON: {digest}.", 3) from exc
    return doc


def validate_run_manifest(doc: Any) -> dict[str, Any]:
    _check_schema_version(doc, SCHEMA_RUN_MANIFEST, "run_manifest")
    _check_closed(
        doc,
        {
            "schema",
            "contract_version",
            "layout_version",
            "workspace_id",
            "product",
            "repository_id",
            "native_run_id",
            "run_namespace",
            "subject_ref",
            "admitted_revision",
            "authority_mode",
            "writer_eligibility",
            "freshness",
            "storage_backend",
            "native_store",
            "schema_versions",
            "created_at",
            "updated_at",
            "record_authority",
            "contains_secrets",
            "contains_raw_prompt",
        },
        {"story_id", "initiative_id", "ticket_refs"},
        "run_manifest",
    )
    require(doc["contract_version"] == CONTRACT_VERSION, "unsupported_schema_version", f"Unsupported contract_version {doc['contract_version']!r}.", 3)
    require(type(doc["layout_version"]) is int and doc["layout_version"] == WORKSPACE_LAYOUT_VERSION, "unsupported_layout_version", f"Unsupported layout_version {doc['layout_version']!r}.", 3)
    require(type(doc["workspace_id"]) is str and bool(WORKSPACE_ID_RE.fullmatch(doc["workspace_id"])), "invalid_workspace_contract", "Invalid workspace_id.")
    require(doc["product"] in PRODUCT_SET, "invalid_workspace_contract", f"Invalid product {doc['product']!r}.")
    repo_id = _require_nonempty_str(doc["repository_id"], "run_manifest.repository_id", max_len=256)
    run_id = _require_nonempty_str(doc["native_run_id"], "run_manifest.native_run_id", max_len=128)
    ns = validate_run_namespace(doc["run_namespace"])
    expected_suffix = hashlib.sha256(f"{repo_id}\0{run_id}".encode("utf-8")).hexdigest()[:12]
    require(ns.endswith(f"--{expected_suffix}"), "run_namespace_collision", "run_namespace does not bind repository_id and native_run_id.", 3)
    _require_hex64(doc["subject_ref"], "run_manifest.subject_ref")
    _require_int_ge(doc["admitted_revision"], 0, "run_manifest.admitted_revision")
    require(doc["authority_mode"] in AUTHORITY_MODES, "invalid_workspace_contract", "Invalid authority_mode.")
    require(doc["writer_eligibility"] in WRITER_ELIGIBILITIES, "invalid_workspace_contract", "Invalid writer_eligibility.")
    if doc["authority_mode"] == "read_only_replica":
        require(
            doc["writer_eligibility"] != "eligible_native_owner",
            "readonly_copy_cannot_write",
            "A read_only_replica cannot claim eligible_native_owner writer_eligibility.",
            3,
        )
    _check_freshness(doc["freshness"], "run_manifest.freshness")
    backend = _check_storage_backend(doc["storage_backend"], "run_manifest.storage_backend")
    if backend["kind"] == "unavailable" or not backend["authoritative_eligible"]:
        require(
            doc["writer_eligibility"] != "eligible_native_owner",
            "unsupported_storage_backend",
            "Unavailable or non-authoritative storage backend cannot be eligible_native_owner.",
            3,
        )
    ns_store = doc["native_store"]
    _check_closed(
        ns_store,
        {"kind", "locator", "native_schema_version", "identity_sha256"},
        {"inode", "device", "adopted_from"},
        "run_manifest.native_store",
    )
    require(ns_store["kind"] in NATIVE_STORE_KINDS, "invalid_workspace_contract", "Invalid native_store.kind.")
    _require_nonempty_str(ns_store["locator"], "run_manifest.native_store.locator", max_len=512)
    _require_nonempty_str(ns_store["native_schema_version"], "run_manifest.native_store.native_schema_version", max_len=128)
    _require_hex64(ns_store["identity_sha256"], "run_manifest.native_store.identity_sha256")
    for int_opt in ("inode", "device"):
        if int_opt in ns_store and ns_store[int_opt] is not None:
            _require_int_ge(ns_store[int_opt], 0, f"run_manifest.native_store.{int_opt}")
    sv = doc["schema_versions"]
    _check_closed(sv, {"checkpoint", "event", "artifact_ref"}, {"native_receipt"}, "run_manifest.schema_versions")
    require(sv["checkpoint"] == SCHEMA_CHECKPOINT, "unsupported_schema_version", "Unsupported checkpoint schema version.", 3)
    require(sv["event"] == SCHEMA_EVENT, "unsupported_schema_version", "Unsupported event schema version.", 3)
    require(sv["artifact_ref"] == SCHEMA_ARTIFACT_REF, "unsupported_schema_version", "Unsupported artifact_ref schema version.", 3)
    if "story_id" in doc and doc["story_id"] is not None:
        _require_nonempty_str(doc["story_id"], "run_manifest.story_id", max_len=128)
    if "initiative_id" in doc and doc["initiative_id"] is not None:
        _require_nonempty_str(doc["initiative_id"], "run_manifest.initiative_id", max_len=128)
    if "ticket_refs" in doc:
        require(type(doc["ticket_refs"]) is list, "invalid_workspace_contract", "run_manifest.ticket_refs must be a list.")
        for idx, t in enumerate(doc["ticket_refs"]):
            _require_nonempty_str(t, f"run_manifest.ticket_refs[{idx}]", max_len=128)
    _require_nonempty_str(doc["created_at"], "run_manifest.created_at", max_len=64)
    _require_nonempty_str(doc["updated_at"], "run_manifest.updated_at", max_len=64)
    require(doc["record_authority"] == "immutable_export", "authority_escalation_refused", "run_manifest.record_authority must be 'immutable_export'.", 3)
    require(doc["contains_secrets"] is False and doc["contains_raw_prompt"] is False, "secret_leak_detected", "run_manifest must not contain secrets or raw prompts.", 3)
    _scan_no_secrets(doc, "run_manifest")
    return doc


def validate_checkpoint(doc: Any, *, run_dir: str | Path | None = None, verify_bytes: bool = False) -> dict[str, Any]:
    _check_schema_version(doc, SCHEMA_CHECKPOINT, "checkpoint")
    _check_closed(
        doc,
        {
            "schema",
            "contract_version",
            "workspace_id",
            "product",
            "repository_id",
            "run_id",
            "run_namespace",
            "stage_id",
            "revision",
            "subject_ref",
            "input_refs",
            "output_refs",
            "native_operation_id",
            "native_sequence",
            "correlation_id",
            "execution_state",
            "effect_certainty",
            "acknowledgment_state",
            "next_safe_action",
            "authority_mode",
            "writer_eligibility",
            "freshness",
            "record_authority",
            "redacted_reason",
            "contains_secrets",
            "contains_raw_prompt",
            "recorded_at",
        },
        {"story_id"},
        "checkpoint",
    )
    require(doc["contract_version"] == CONTRACT_VERSION, "unsupported_schema_version", f"Unsupported contract_version {doc['contract_version']!r}.", 3)
    require(type(doc["workspace_id"]) is str and bool(WORKSPACE_ID_RE.fullmatch(doc["workspace_id"])), "invalid_workspace_contract", "Invalid workspace_id.")
    require(doc["product"] in PRODUCT_SET, "invalid_workspace_contract", f"Invalid product {doc['product']!r}.")
    repo_id = _require_nonempty_str(doc["repository_id"], "checkpoint.repository_id", max_len=256)
    run_id = _require_nonempty_str(doc["run_id"], "checkpoint.run_id", max_len=128)
    ns = validate_run_namespace(doc["run_namespace"])
    expected_suffix = hashlib.sha256(f"{repo_id}\0{run_id}".encode("utf-8")).hexdigest()[:12]
    require(ns.endswith(f"--{expected_suffix}"), "run_namespace_collision", "checkpoint.run_namespace does not bind repository_id and run_id.", 3)
    _require_nonempty_str(doc["stage_id"], "checkpoint.stage_id", max_len=128)
    if "story_id" in doc and doc["story_id"] is not None:
        _require_nonempty_str(doc["story_id"], "checkpoint.story_id", max_len=128)
    _require_int_ge(doc["revision"], 0, "checkpoint.revision")
    _require_hex64(doc["subject_ref"], "checkpoint.subject_ref")
    for list_key in ("input_refs", "output_refs"):
        require(type(doc[list_key]) is list, "invalid_workspace_contract", f"checkpoint.{list_key} must be a list.")
        for ref in doc[list_key]:
            validate_artifact_ref(ref, run_dir=run_dir, verify_bytes=verify_bytes)
    if doc["native_operation_id"] is not None:
        _require_nonempty_str(doc["native_operation_id"], "checkpoint.native_operation_id", max_len=128)
    _require_int_ge(doc["native_sequence"], 0, "checkpoint.native_sequence")
    _require_nonempty_str(doc["correlation_id"], "checkpoint.correlation_id", max_len=128)
    require(doc["execution_state"] in EXECUTION_STATES, "invalid_workspace_contract", "Invalid execution_state.")
    require(doc["effect_certainty"] in EFFECT_CERTAINTIES, "invalid_workspace_contract", "Invalid effect_certainty.")
    require(doc["acknowledgment_state"] in ACKNOWLEDGMENT_STATES, "invalid_workspace_contract", "Invalid acknowledgment_state.")
    require(doc["next_safe_action"] in NEXT_SAFE_ACTIONS, "invalid_workspace_contract", f"Invalid next_safe_action {doc['next_safe_action']!r}.")
    require(doc["authority_mode"] in AUTHORITY_MODES, "invalid_workspace_contract", "Invalid authority_mode.")
    require(doc["writer_eligibility"] in WRITER_ELIGIBILITIES, "invalid_workspace_contract", "Invalid writer_eligibility.")
    if doc["authority_mode"] == "read_only_replica":
        require(doc["writer_eligibility"] != "eligible_native_owner", "readonly_copy_cannot_write", "read_only_replica checkpoint cannot claim eligible_native_owner.", 3)
        require(doc["next_safe_action"] != "resume", "readonly_copy_cannot_write", "read_only_replica checkpoint cannot declare next_safe_action='resume'.", 3)
    if doc["acknowledgment_state"] == "unknown" or doc["effect_certainty"] == "unknown":
        require(doc["next_safe_action"] in {"hold", "reconcile", "inspect"}, "unsafe_next_action", "Unknown ack/effect state cannot declare resume or replay.", 3)
    _check_freshness(doc["freshness"], "checkpoint.freshness")
    require(doc["record_authority"] == "immutable_export", "authority_escalation_refused", "checkpoint.record_authority must be 'immutable_export'.", 3)
    _require_bounded_str(doc["redacted_reason"], "checkpoint.redacted_reason", max_len=512)
    require(doc["contains_secrets"] is False and doc["contains_raw_prompt"] is False, "secret_leak_detected", "checkpoint must not contain secrets or raw prompts.", 3)
    _require_nonempty_str(doc["recorded_at"], "checkpoint.recorded_at", max_len=64)
    _scan_no_secrets(doc, "checkpoint")
    return doc


def validate_event(doc: Any) -> dict[str, Any]:
    _check_schema_version(doc, SCHEMA_EVENT, "event")
    _check_closed(
        doc,
        {
            "schema",
            "contract_version",
            "workspace_id",
            "product",
            "run_id",
            "run_namespace",
            "event_id",
            "native_sequence",
            "event_kind",
            "stage_id",
            "revision",
            "subject_ref",
            "correlation_id",
            "causal_parent_event_ids",
            "native_operation_id",
            "artifact_refs",
            "acknowledgment_state",
            "next_safe_action",
            "summary",
            "emitted_at",
            "record_authority",
            "contains_secrets",
            "contains_raw_prompt",
        },
        set(),
        "event",
    )
    require(doc["contract_version"] == CONTRACT_VERSION, "unsupported_schema_version", f"Unsupported contract_version {doc['contract_version']!r}.", 3)
    require(type(doc["workspace_id"]) is str and bool(WORKSPACE_ID_RE.fullmatch(doc["workspace_id"])), "invalid_workspace_contract", "Invalid workspace_id.")
    require(doc["product"] in PRODUCT_SET, "invalid_workspace_contract", f"Invalid product {doc['product']!r}.")
    _require_nonempty_str(doc["run_id"], "event.run_id", max_len=128)
    validate_run_namespace(doc["run_namespace"])
    _require_nonempty_str(doc["event_id"], "event.event_id", max_len=128)
    _require_int_ge(doc["native_sequence"], 0, "event.native_sequence")
    _require_nonempty_str(doc["event_kind"], "event.event_kind", max_len=128)
    _require_nonempty_str(doc["stage_id"], "event.stage_id", max_len=128)
    _require_int_ge(doc["revision"], 0, "event.revision")
    _require_hex64(doc["subject_ref"], "event.subject_ref")
    _require_nonempty_str(doc["correlation_id"], "event.correlation_id", max_len=128)
    require(type(doc["causal_parent_event_ids"]) is list, "invalid_workspace_contract", "event.causal_parent_event_ids must be a list.")
    for idx, pid in enumerate(doc["causal_parent_event_ids"]):
        _require_nonempty_str(pid, f"event.causal_parent_event_ids[{idx}]", max_len=256)
    if doc["native_operation_id"] is not None:
        _require_nonempty_str(doc["native_operation_id"], "event.native_operation_id", max_len=128)
    require(type(doc["artifact_refs"]) is list, "invalid_workspace_contract", "event.artifact_refs must be a list.")
    for idx, aref in enumerate(doc["artifact_refs"]):
        _require_hex64(aref, f"event.artifact_refs[{idx}]")
    require(doc["acknowledgment_state"] in ACKNOWLEDGMENT_STATES, "invalid_workspace_contract", "Invalid acknowledgment_state.")
    require(doc["next_safe_action"] in NEXT_SAFE_ACTIONS, "invalid_workspace_contract", "Invalid next_safe_action.")
    _require_bounded_str(doc["summary"], "event.summary", max_len=512)
    _require_nonempty_str(doc["emitted_at"], "event.emitted_at", max_len=64)
    require(doc["record_authority"] == "immutable_export", "authority_escalation_refused", "event.record_authority must be 'immutable_export'.", 3)
    require(doc["contains_secrets"] is False and doc["contains_raw_prompt"] is False, "secret_leak_detected", "event must not contain secrets or raw prompts.", 3)
    _scan_no_secrets(doc, "event")
    return doc


def validate_capability_matrix(doc: Any) -> dict[str, Any]:
    _check_schema_version(doc, SCHEMA_CAPABILITIES, "capability_matrix")
    _check_closed(
        doc,
        {
            "schema",
            "contract_version",
            "product",
            "product_version",
            "authoritative_store",
            "supports_standalone_without_peers",
            "stages",
            "unsupported_lanes",
        },
        set(),
        "capability_matrix",
    )
    require(doc["contract_version"] == CONTRACT_VERSION, "unsupported_schema_version", f"Unsupported contract_version {doc['contract_version']!r}.", 3)
    require(doc["product"] in PRODUCT_SET, "invalid_workspace_contract", f"Invalid product {doc['product']!r}.")
    _require_nonempty_str(doc["product_version"], "capability_matrix.product_version", max_len=64)
    _require_nonempty_str(doc["authoritative_store"], "capability_matrix.authoritative_store", max_len=128)
    require(doc["supports_standalone_without_peers"] is True, "invalid_workspace_contract", "supports_standalone_without_peers must be true.")
    stages = doc["stages"]
    require(type(stages) is list and len(stages) >= 1, "invalid_workspace_contract", "capability_matrix.stages must be a nonempty list.")
    seen: set[str] = set()
    for idx, st in enumerate(stages):
        _check_closed(
            st,
            {"stage_id", "inspect", "reconcile", "resume", "replay", "hold", "read_only_copy_resumable", "notes"},
            set(),
            f"capability_matrix.stages[{idx}]",
        )
        sid = _require_nonempty_str(st["stage_id"], f"stages[{idx}].stage_id", max_len=128)
        require(sid not in seen, "invalid_workspace_contract", f"Duplicate stage_id {sid!r} in capability matrix.")
        seen.add(sid)
        for cap in ("inspect", "reconcile", "resume", "replay"):
            require(st[cap] in CAPABILITY_LEVELS, "invalid_workspace_contract", f"Invalid capability value for {sid}.{cap}.")
        require(st["hold"] == "supported", "invalid_workspace_contract", f"Stage {sid} must declare hold='supported'.")
        require(st["read_only_copy_resumable"] is False, "readonly_copy_cannot_write", f"Stage {sid} must declare read_only_copy_resumable=false.", 3)
        _require_bounded_str(st["notes"], f"stages[{idx}].notes", max_len=512)
    require(type(doc["unsupported_lanes"]) is list, "invalid_workspace_contract", "unsupported_lanes must be a list.")
    for idx, lane in enumerate(doc["unsupported_lanes"]):
        _require_nonempty_str(lane, f"unsupported_lanes[{idx}]", max_len=256)
    _scan_no_secrets(doc, "capability_matrix")
    return doc


def validate_snapshot_record(doc: Any, *, run_dir: str | Path | None = None, verify_bytes: bool = False) -> dict[str, Any]:
    require(type(doc) is dict, "invalid_workspace_contract", "snapshot must be a JSON object.")
    schema = doc.get("schema")
    require(schema in SNAPSHOT_SCHEMAS, "unsupported_schema_version", f"Unsupported snapshot schema {schema!r}.", 3)
    _check_closed(
        doc,
        {
            "schema",
            "contract_version",
            "workspace_id",
            "product",
            "run_namespace",
            "record_id",
            "revision",
            "subject_ref",
            "provenance",
            "artifact_ref",
            "mutates_native_authority",
            "redacted",
            "recorded_at",
        },
        {"title", "external_ref"},
        "snapshot",
    )
    require(doc["contract_version"] == CONTRACT_VERSION, "unsupported_schema_version", f"Unsupported contract_version {doc['contract_version']!r}.", 3)
    require(type(doc["workspace_id"]) is str and bool(WORKSPACE_ID_RE.fullmatch(doc["workspace_id"])), "invalid_workspace_contract", "Invalid workspace_id.")
    require(doc["product"] in PRODUCT_SET, "invalid_workspace_contract", "Invalid snapshot product.")
    validate_run_namespace(doc["run_namespace"])
    _require_nonempty_str(doc["record_id"], "snapshot.record_id", max_len=128)
    _require_int_ge(doc["revision"], 1, "snapshot.revision")
    _require_hex64(doc["subject_ref"], "snapshot.subject_ref")
    _require_nonempty_str(doc["provenance"], "snapshot.provenance", max_len=256)
    if "title" in doc and doc["title"] is not None:
        _require_bounded_str(doc["title"], "snapshot.title", max_len=256)
    if "external_ref" in doc and doc["external_ref"] is not None:
        _require_bounded_str(doc["external_ref"], "snapshot.external_ref", max_len=256)
    validate_artifact_ref(doc["artifact_ref"], run_dir=run_dir, verify_bytes=verify_bytes)
    require(doc["mutates_native_authority"] is False, "authority_escalation_refused", "Snapshot cannot mutate native authority.", 3)
    require(doc["redacted"] is True, "secret_leak_detected", "Snapshot must be redacted.", 3)
    _require_nonempty_str(doc["recorded_at"], "snapshot.recorded_at", max_len=64)
    _scan_no_secrets(doc, "snapshot")
    return doc


def validate_derived_status(doc: Any) -> dict[str, Any]:
    _check_schema_version(doc, SCHEMA_DERIVED_STATUS, "derived_status")
    _check_closed(
        doc,
        {
            "schema",
            "contract_version",
            "workspace_id",
            "authoritative",
            "disposable",
            "dispatch_authority",
            "causal_order_status",
            "products",
            "timeline",
            "unrelated_pairs",
            "issues",
        },
        set(),
        "derived_status",
    )
    require(doc["contract_version"] == CONTRACT_VERSION, "unsupported_schema_version", f"Unsupported contract_version {doc['contract_version']!r}.", 3)
    require(type(doc["workspace_id"]) is str and bool(WORKSPACE_ID_RE.fullmatch(doc["workspace_id"])), "invalid_workspace_contract", "Invalid workspace_id.")
    require(doc["authoritative"] is False, "authority_escalation_refused", "derived_status.authoritative must be false.", 3)
    require(doc["disposable"] is True, "invalid_workspace_contract", "derived_status.disposable must be true.")
    require(doc["dispatch_authority"] is False, "authority_escalation_refused", "derived_status.dispatch_authority must be false.", 3)
    require(doc["causal_order_status"] in {"total_causal_order", "partial_order_unknown_concurrent", "empty"}, "invalid_workspace_contract", "Invalid causal_order_status.")
    prods = doc["products"]
    _check_closed(prods, set(PRODUCTS), set(), "derived_status.products")
    for p in PRODUCTS:
        ps = prods[p]
        _check_closed(ps, {"presence", "failed_gate", "run_count", "runs"}, set(), f"derived_status.products.{p}")
        require(ps["presence"] in PRESENCE_STATES, "invalid_workspace_contract", f"Invalid presence for {p}.")
        require(type(ps["failed_gate"]) is bool, "invalid_workspace_contract", f"failed_gate must be boolean for {p}.")
        if ps["presence"] == "absent":
            require(ps["failed_gate"] is False, "invalid_workspace_contract", f"Absent peer {p} must not be marked failed_gate=true.")
        _require_int_ge(ps["run_count"], 0, f"{p}.run_count")
        require(type(ps["runs"]) is list and len(ps["runs"]) == ps["run_count"], "invalid_workspace_contract", f"{p}.run_count must match runs length.")
    require(type(doc["timeline"]) is list, "invalid_workspace_contract", "derived_status.timeline must be a list.")
    require(type(doc["unrelated_pairs"]) is list, "invalid_workspace_contract", "derived_status.unrelated_pairs must be a list.")
    require(type(doc["issues"]) is list, "invalid_workspace_contract", "derived_status.issues must be a list.")
    _scan_no_secrets(doc, "derived_status")
    return doc


def _event_key(ev: dict[str, Any]) -> str:
    return f"{ev['product']}/{ev['run_id']}/{ev['event_id']}"


def order_events_causally(raw_events: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Deduplicate, validate sequence monotonicity, and compute deterministic causal order.

    Never uses wall-clock timestamps (`emitted_at`) to invent global event order.
    """
    deduped: dict[str, dict[str, Any]] = {}
    key_to_digest: dict[str, str] = {}
    event_id_to_keys: dict[str, list[str]] = defaultdict(list)
    by_producer: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    for ev in raw_events:
        validate_event(ev)
        key = _event_key(ev)
        digest = hashlib.sha256(canonical(ev)).hexdigest()
        if key in deduped:
            require(
                key_to_digest[key] == digest,
                "corrupt_event_log",
                f"Conflicting duplicate event payload for {key}.",
                3,
            )
            continue
        deduped[key] = ev
        key_to_digest[key] = digest
        event_id_to_keys[ev["event_id"]].append(key)
        by_producer[(ev["product"], ev["run_id"])].append(ev)

    if not deduped:
        return {"events": [], "causal_order_status": "empty", "unrelated_pairs": [], "deduped_duplicates": 0}

    # Check per-producer native_sequence uniqueness (no duplicate sequence with different event_id).
    edges: dict[str, set[str]] = {k: set() for k in deduped}
    indegree: dict[str, int] = {k: 0 for k in deduped}
    for (prod, rid), evs in by_producer.items():
        evs.sort(key=lambda e: e["native_sequence"])
        seen_seqs: set[int] = set()
        for idx, ev in enumerate(evs):
            seq = ev["native_sequence"]
            require(
                seq not in seen_seqs,
                "corrupt_event_log",
                f"Duplicate native_sequence {seq} for {prod}/{rid}.",
                3,
            )
            seen_seqs.add(seq)
            if idx > 0:
                prev_key = _event_key(evs[idx - 1])
                curr_key = _event_key(ev)
                if curr_key not in edges[prev_key]:
                    edges[prev_key].add(curr_key)
                    indegree[curr_key] += 1

    # Add explicit causal_parent_event_ids edges (supports both full key and unique event_id).
    for key, ev in deduped.items():
        for parent_ref in ev["causal_parent_event_ids"]:
            if parent_ref in deduped:
                parent_key = parent_ref
            else:
                matches = event_id_to_keys.get(parent_ref, [])
                if len(matches) == 1:
                    parent_key = matches[0]
                else:
                    continue
            if parent_key == key:
                raise Refusal("corrupt_event_log", f"Event {key} references itself as causal parent.", 3)
            # Check same-producer backward sequence regression via causal parent link.
            pev = deduped[parent_key]
            if (pev["product"], pev["run_id"]) == (ev["product"], ev["run_id"]):
                require(
                    pev["native_sequence"] < ev["native_sequence"],
                    "corrupt_event_log",
                    f"Causal sequence regression in {ev['product']}/{ev['run_id']}: {pev['event_id']} (seq {pev['native_sequence']}) -> {ev['event_id']} (seq {ev['native_sequence']}).",
                    3,
                )
            if key not in edges[parent_key]:
                edges[parent_key].add(key)
                indegree[key] += 1

    # Deterministic Kahn topological sort (lexicographical tie-break for stability only, never wall clock).
    heap: list[str] = [k for k, deg in indegree.items() if deg == 0]
    heapq.heapify(heap)
    ordered_keys: list[str] = []
    while heap:
        cur = heapq.heappop(heap)
        ordered_keys.append(cur)
        for nxt in sorted(edges[cur]):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(heap, nxt)
    require(len(ordered_keys) == len(deduped), "corrupt_event_log", "Cycle detected in causal event graph.", 3)

    # Compute reachability to identify unrelated concurrent event pairs.
    reachable: dict[str, set[str]] = {k: set() for k in ordered_keys}
    for k in reversed(ordered_keys):
        for nxt in edges[k]:
            reachable[k].add(nxt)
            reachable[k].update(reachable[nxt])

    unrelated_pairs: list[list[str]] = []
    sorted_keys = sorted(deduped.keys())
    for i in range(len(sorted_keys)):
        if len(unrelated_pairs) >= MAX_UNRELATED_PAIRS:
            break
        for j in range(i + 1, len(sorted_keys)):
            a, b = sorted_keys[i], sorted_keys[j]
            if b not in reachable[a] and a not in reachable[b]:
                unrelated_pairs.append([a, b])
                if len(unrelated_pairs) >= MAX_UNRELATED_PAIRS:
                    break

    timeline = [
        {
            "product": deduped[k]["product"],
            "run_id": deduped[k]["run_id"],
            "run_namespace": deduped[k]["run_namespace"],
            "event_id": deduped[k]["event_id"],
            "native_sequence": deduped[k]["native_sequence"],
            "event_kind": deduped[k]["event_kind"],
            "stage_id": deduped[k]["stage_id"],
            "revision": deduped[k]["revision"],
            "subject_ref": deduped[k]["subject_ref"],
            "correlation_id": deduped[k]["correlation_id"],
            "causal_parent_event_ids": list(deduped[k]["causal_parent_event_ids"]),
            "acknowledgment_state": deduped[k]["acknowledgment_state"],
            "next_safe_action": deduped[k]["next_safe_action"],
            "summary": deduped[k]["summary"],
        }
        for k in ordered_keys
    ]
    status = "partial_order_unknown_concurrent" if unrelated_pairs else "total_causal_order"
    return {
        "events": timeline,
        "causal_order_status": status,
        "unrelated_pairs": unrelated_pairs,
        "deduped_duplicates": len(raw_events) - len(deduped),
    }


def _read_jsonl_events(events_dir: Path) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    if not events_dir.exists():
        return collected
    _require_regular_non_symlink_path(events_dir, allow_missing=False, expect_dir=True)
    for entry in sorted(events_dir.iterdir(), key=lambda p: p.name):
        if entry.name.startswith("."):
            continue
        _require_regular_non_symlink_path(entry, allow_missing=False, expect_dir=False)
        if entry.suffix == ".jsonl":
            try:
                raw_text = _read_bytes_no_symlink(
                    entry,
                    max_bytes=16 * 1024 * 1024,
                    anchor=events_dir,
                    size_error_code="corrupt_event_log",
                ).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise Refusal("corrupt_event_log", f"Event file {entry.name} contains invalid UTF-8.", 3) from exc
            for lineno, line in enumerate(raw_text.splitlines(), 1):
                if not line.strip():
                    continue
                obj = parse(line.encode("utf-8"))
                require(type(obj) is dict, "corrupt_event_log", f"{entry.name}:{lineno} must be a JSON object.", 3)
                collected.append(obj)
        elif entry.suffix == ".json":
            obj = _load_json_no_symlink(entry)
            if type(obj) is list:
                for item in obj:
                    require(type(item) is dict, "corrupt_event_log", f"{entry.name} elements must be JSON objects.", 3)
                    collected.append(item)
            elif type(obj) is dict:
                collected.append(obj)
            else:
                raise Refusal("corrupt_event_log", f"{entry.name} must be a JSON object or list.", 3)
    return collected


def rebuild_derived_status(
    sensei_root: str | Path,
    *,
    expected_workspace_id: str | None = None,
    verify_artifacts: bool = True,
) -> dict[str, Any]:
    """Strictly read-only rebuild of derived status and causal timeline from immutable exports."""
    root = Path(sensei_root)
    _require_regular_non_symlink_path(root, allow_missing=False, expect_dir=True)
    root_manifest = validate_workspace_root_manifest(_load_json_no_symlink(root / WORKSPACE_ROOT_FILENAME))
    ws_id = root_manifest["workspace_id"]
    if expected_workspace_id is not None:
        require(ws_id == expected_workspace_id, "workspace_id_mismatch", f"Expected workspace_id {expected_workspace_id!r}, got {ws_id!r}.", 3)

    products_summary: dict[str, dict[str, Any]] = {}
    all_events: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []

    for product in PRODUCTS:
        runs_dir = root / product / f"v{WORKSPACE_LAYOUT_VERSION}" / "runs"
        if not runs_dir.exists() and not runs_dir.is_symlink():
            # Check for incompatible version directory (e.g. v2/) without falsely treating as absent.
            prod_dir = root / product
            incompat = False
            if prod_dir.exists() and not prod_dir.is_symlink() and prod_dir.is_dir():
                for child in sorted(prod_dir.iterdir(), key=lambda p: p.name):
                    if child.name.startswith("v") and child.name != f"v{WORKSPACE_LAYOUT_VERSION}":
                        incompat = True
                        issues.append({
                            "code": "unsupported_layout_version",
                            "product": product,
                            "run_namespace": None,
                            "message": f"Found unsupported layout directory {product}/{child.name}.",
                        })
            products_summary[product] = {
                "presence": "incompatible_version" if incompat else "absent",
                "failed_gate": False,
                "run_count": 0,
                "runs": [],
            }
            continue

        _require_regular_non_symlink_path(runs_dir, allow_missing=False, expect_dir=True)
        run_entries = [p for p in sorted(runs_dir.iterdir(), key=lambda p: p.name) if not p.name.startswith(".")]
        if not run_entries:
            products_summary[product] = {"presence": "absent", "failed_gate": False, "run_count": 0, "runs": []}
            continue

        run_summaries: list[dict[str, Any]] = []
        prod_presence = "present"

        for rdir in run_entries:
            if not rdir.is_dir() or rdir.is_symlink():
                prod_presence = "corrupt"
                issues.append({"code": "unsafe_workspace_path", "product": product, "run_namespace": rdir.name, "message": "Run directory is not a regular directory."})
                run_summaries.append({
                    "run_namespace": rdir.name,
                    "native_run_id": None,
                    "repository_id": None,
                    "subject_ref": None,
                    "admitted_revision": None,
                    "authority_mode": None,
                    "writer_eligibility": None,
                    "freshness_mode": None,
                    "presence": "corrupt",
                    "last_stage_id": None,
                    "last_safe_action": "hold",
                    "event_count": 0,
                    "verified_artifact_count": 0,
                    "missing_or_corrupt_artifacts": 0,
                })
                continue

            manifest_path = rdir / RUN_MANIFEST_FILENAME
            try:
                manifest = validate_run_manifest(_load_json_no_symlink(manifest_path))
                require(manifest["workspace_id"] == ws_id, "workspace_id_mismatch", "Run manifest workspace_id does not match root.", 3)
                require(manifest["product"] == product, "invalid_workspace_contract", "Run manifest product does not match directory.", 3)
                require(manifest["run_namespace"] == rdir.name, "run_namespace_collision", "Run manifest run_namespace does not match directory name.", 3)
            except Refusal as exc:
                rp = "incompatible_version" if exc.code in {"unsupported_schema_version", "unsupported_layout_version"} else "corrupt"
                if prod_presence == "present":
                    prod_presence = rp
                issues.append({"code": exc.code, "product": product, "run_namespace": rdir.name, "message": exc.message[:512]})
                run_summaries.append({
                    "run_namespace": rdir.name,
                    "native_run_id": None,
                    "repository_id": None,
                    "subject_ref": None,
                    "admitted_revision": None,
                    "authority_mode": None,
                    "writer_eligibility": None,
                    "freshness_mode": None,
                    "presence": rp,
                    "last_stage_id": None,
                    "last_safe_action": "unsupported" if rp == "incompatible_version" else "hold",
                    "event_count": 0,
                    "verified_artifact_count": 0,
                    "missing_or_corrupt_artifacts": 0,
                })
                continue

            run_presence = "present"
            verified_artifacts = 0
            bad_artifacts = 0
            seen_artifact_digests: set[str] = set()
            last_stage_id: str | None = None
            last_safe_action = "inspect"
            last_seq = -1

            ckpt_dir = rdir / "checkpoints"
            if ckpt_dir.exists() and not ckpt_dir.is_symlink() and ckpt_dir.is_dir():
                for cfile in sorted(ckpt_dir.iterdir(), key=lambda p: p.name):
                    if not cfile.name.endswith(".checkpoint.json"):
                        continue
                    try:
                        ckpt = validate_checkpoint(_load_json_no_symlink(cfile), run_dir=rdir, verify_bytes=False)
                        if ckpt["native_sequence"] >= last_seq:
                            last_seq = ckpt["native_sequence"]
                            last_stage_id = ckpt["stage_id"]
                            last_safe_action = ckpt["next_safe_action"]
                        if verify_artifacts:
                            for ref in (*ckpt["input_refs"], *ckpt["output_refs"]):
                                if ref["sha256"] in seen_artifact_digests:
                                    continue
                                seen_artifact_digests.add(ref["sha256"])
                                try:
                                    validate_artifact_ref(ref, run_dir=rdir, verify_bytes=True)
                                    verified_artifacts += 1
                                except Refusal as exc:
                                    bad_artifacts += 1
                                    run_presence = "corrupt"
                                    issues.append({"code": exc.code, "product": product, "run_namespace": rdir.name, "message": exc.message[:512]})
                    except Refusal as exc:
                        run_presence = "corrupt"
                        last_safe_action = "hold"
                        issues.append({"code": exc.code, "product": product, "run_namespace": rdir.name, "message": exc.message[:512]})

            if manifest["freshness"]["mode"] in {"last_seen_export", "offline_archive"} and run_presence == "present":
                run_presence = "stale"

            run_events: list[dict[str, Any]] = []
            try:
                run_events = _read_jsonl_events(rdir / "events")
                for ev in run_events:
                    require(
                        ev["workspace_id"] == ws_id
                        and ev["product"] == product
                        and ev["run_namespace"] == rdir.name
                        and ev["run_id"] == manifest["native_run_id"],
                        "corrupt_event_log",
                        "Event identity does not match run manifest.",
                        3,
                    )
                    all_events.append(ev)
            except Refusal as exc:
                run_presence = "corrupt"
                last_safe_action = "hold"
                issues.append({"code": exc.code, "product": product, "run_namespace": rdir.name, "message": exc.message[:512]})

            if run_presence == "corrupt":
                prod_presence = "corrupt"
            elif run_presence == "stale" and prod_presence == "present":
                prod_presence = "stale"

            run_summaries.append({
                "run_namespace": rdir.name,
                "native_run_id": manifest["native_run_id"],
                "repository_id": manifest["repository_id"],
                "subject_ref": manifest["subject_ref"],
                "admitted_revision": manifest["admitted_revision"],
                "authority_mode": manifest["authority_mode"],
                "writer_eligibility": manifest["writer_eligibility"],
                "freshness_mode": manifest["freshness"]["mode"],
                "presence": run_presence,
                "last_stage_id": last_stage_id,
                "last_safe_action": last_safe_action,
                "event_count": len(run_events),
                "verified_artifact_count": verified_artifacts,
                "missing_or_corrupt_artifacts": bad_artifacts,
            })

        products_summary[product] = {
            "presence": prod_presence,
            "failed_gate": False,
            "run_count": len(run_summaries),
            "runs": run_summaries,
        }

    try:
        ordered = order_events_causally(all_events)
    except Refusal as exc:
        ordered = {"events": [], "causal_order_status": "empty", "unrelated_pairs": []}
        issues.append({"code": exc.code, "product": None, "run_namespace": None, "message": exc.message[:512]})

    derived = {
        "schema": SCHEMA_DERIVED_STATUS,
        "contract_version": CONTRACT_VERSION,
        "workspace_id": ws_id,
        "authoritative": False,
        "disposable": True,
        "dispatch_authority": False,
        "causal_order_status": ordered["causal_order_status"],
        "products": products_summary,
        "timeline": ordered["events"],
        "unrelated_pairs": ordered["unrelated_pairs"],
        "issues": issues,
    }
    return validate_derived_status(derived)


def render_timeline_markdown(derived_status: dict[str, Any]) -> str:
    """Render a deterministic, bounded human-readable Markdown view of derived status."""
    validate_derived_status(derived_status)
    lines = [
        f"# Sensei Workspace Timeline ({derived_status['workspace_id']})",
        "",
        "> Derived, disposable read-only view (`authoritative: false`, `dispatch_authority: false`).",
        f"> Causal order status: `{derived_status['causal_order_status']}`",
        "",
        "## Products",
        "",
        "| Product | Presence | Runs | Last Stage | Freshness | Writer Eligibility | Next Safe Action |",
        "| --- | --- | ---: | --- | --- | --- | --- |",
    ]
    for product in PRODUCTS:
        ps = derived_status["products"][product]
        if not ps["runs"]:
            lines.append(f"| `{product}` | `{ps['presence']}` | 0 | - | - | - | - |")
            continue
        for run in ps["runs"]:
            lines.append(
                f"| `{product}` | `{run['presence']}` | {ps['run_count']} | "
                f"`{run['last_stage_id'] or '-'}` | `{run['freshness_mode'] or '-'}` | "
                f"`{run['writer_eligibility'] or '-'}` | `{run['last_safe_action']}` |"
            )
    lines.extend(["", "## Causal Event Timeline", ""])
    if not derived_status["timeline"]:
        lines.append("_No events exported._")
    else:
        for ev in derived_status["timeline"]:
            parents = ", ".join(ev["causal_parent_event_ids"]) or "root"
            lines.append(
                f"- `{ev['product']}` / `{ev['event_id']}` (seq `{ev['native_sequence']}`, "
                f"stage `{ev['stage_id']}`, rev `{ev['revision']}`, "
                f"ack `{ev['acknowledgment_state']}`, next `{ev['next_safe_action']}`, "
                f"parents: `{parents}`): {ev['summary']}"
            )
    if derived_status["unrelated_pairs"]:
        lines.extend(["", "## Unknown Concurrent Order Pairs", ""])
        for a, b in derived_status["unrelated_pairs"]:
            lines.append(f"- `{a}` || `{b}` (no causal link; wall clock ignored)")
    if derived_status["issues"]:
        lines.extend(["", "## Issues", ""])
        for iss in derived_status["issues"]:
            lines.append(f"- `{iss['code']}` ({iss['product'] or 'workspace'}/{iss['run_namespace'] or '-'}): {iss['message']}")
    lines.append("")
    return "\n".join(lines)


def _validate_fixture_entry(entry: dict[str, Any], base_dir: Path) -> None:
    kind = entry["kind"]
    rel_path = entry["path"]
    target = _resolve_anchored_relpath(base_dir, rel_path, where="fixture.path")
    expect = entry["expected"]
    expected_code = entry.get("expected_error_code")

    def run_check() -> None:
        if entry.get("run_dir"):
            artifact_root = _resolve_anchored_relpath(base_dir, entry["run_dir"], where="fixture.run_dir")
            _require_regular_non_symlink_path(artifact_root, allow_missing=False, expect_dir=True, anchor=base_dir)
        else:
            artifact_root = base_dir
        if kind == "root_resolution_cases":
            cases = _load_json_no_symlink(target, anchor=base_dir)
            require(type(cases) is list, "invalid_workspace_contract", "root_resolution_cases must be a list.")
            for case in cases:
                require(type(case) is dict, "invalid_workspace_contract", "root_resolution_cases entry must be an object.")
                case_name = case.get("name", "<unnamed>")
                case_expected = case.get("expected")
                require(case_expected in {"valid", "invalid"}, "invalid_workspace_contract", f"Case {case_name} has invalid expected value {case_expected!r}.")
                if case_expected == "valid":
                    res = resolve_sensei_root(
                        cli_sensei_dir=case.get("cli_sensei_dir"),
                        env=case.get("env", {}),
                        config_path=case.get("config_path"),
                        config_data=case.get("config_data"),
                        explicit_roots=case.get("explicit_roots"),
                        check_filesystem=False,
                    )
                    require(res["configured"] == case["expect_configured"], "invalid_workspace_contract", f"Case {case_name} configured mismatch.")
                    require(res["source"] == case["expect_source"], "invalid_workspace_contract", f"Case {case_name} source mismatch.")
                    if case.get("expect_root") is not None:
                        require(res["root"] == case["expect_root"], "invalid_workspace_contract", f"Case {case_name} root mismatch: {res['root']} != {case['expect_root']}.")
                else:
                    case_err_code = case.get("expected_error_code")
                    require(
                        isinstance(case_err_code, str) and bool(case_err_code),
                        "invalid_workspace_contract",
                        f"Case {case_name} with expected='invalid' must declare expected_error_code.",
                    )
                    try:
                        resolve_sensei_root(
                            cli_sensei_dir=case.get("cli_sensei_dir"),
                            env=case.get("env", {}),
                            config_path=case.get("config_path"),
                            config_data=case.get("config_data"),
                            explicit_roots=case.get("explicit_roots"),
                            check_filesystem=False,
                        )
                    except Refusal as exc:
                        require(exc.code == case_err_code, "invalid_workspace_contract", f"Case {case_name} expected {case_err_code}, got {exc.code}.")
                    else:
                        raise Refusal("invalid_workspace_contract", f"Case {case_name} unexpectedly succeeded.")
        elif kind == "workspace_root":
            validate_workspace_root_manifest(_load_json_no_symlink(target, anchor=base_dir))
        elif kind == "run_namespaces":
            doc = _load_json_no_symlink(target, anchor=base_dir)
            if isinstance(doc, list):
                for item in doc:
                    ns = derive_run_namespace(item["native_run_id"], item["repository_id"], explicit_namespace=item.get("explicit_namespace"))
                    if "expected_namespace" in item:
                        require(ns == item["expected_namespace"], "run_namespace_collision", f"Namespace mismatch: {ns} != {item['expected_namespace']}.")
            else:
                validate_run_namespace(doc["run_namespace"])
        elif kind == "run_manifest":
            validate_run_manifest(_load_json_no_symlink(target, anchor=base_dir))
        elif kind == "snapshot":
            validate_snapshot_record(_load_json_no_symlink(target, anchor=base_dir), run_dir=artifact_root, verify_bytes=True)
        elif kind == "artifact_ref":
            doc = _load_json_no_symlink(target, anchor=base_dir)
            if isinstance(doc, list):
                for item in doc:
                    validate_artifact_ref(item, run_dir=artifact_root, verify_bytes=True)
            else:
                validate_artifact_ref(doc, run_dir=artifact_root, verify_bytes=True)
        elif kind == "checkpoint":
            doc = _load_json_no_symlink(target, anchor=base_dir)
            if isinstance(doc, list):
                for item in doc:
                    validate_checkpoint(item, run_dir=artifact_root, verify_bytes=True)
            else:
                validate_checkpoint(doc, run_dir=artifact_root, verify_bytes=True)
        elif kind == "events_jsonl":
            try:
                raw_text = _read_bytes_no_symlink(
                    target,
                    max_bytes=16 * 1024 * 1024,
                    anchor=base_dir,
                    size_error_code="corrupt_event_log",
                ).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise Refusal("corrupt_event_log", f"Event fixture {rel_path} contains invalid UTF-8.", 3) from exc
            evs = [parse(line.encode("utf-8")) for line in raw_text.splitlines() if line.strip()]
            order_events_causally(evs)
        elif kind == "capability_matrix":
            doc = _load_json_no_symlink(target, anchor=base_dir)
            if isinstance(doc, list):
                for item in doc:
                    validate_capability_matrix(item)
            else:
                validate_capability_matrix(doc)
        elif kind == "derived_status":
            validate_derived_status(_load_json_no_symlink(target, anchor=base_dir))
        elif kind in {"schema", "blob", "document"}:
            return
        else:
            raise Refusal("invalid_workspace_contract", f"Unknown fixture kind {kind!r}.")

    if expect == "valid":
        run_check()
    elif expect == "invalid":
        require(
            isinstance(expected_code, str) and bool(expected_code),
            "invalid_workspace_contract",
            f"Invalid fixture {rel_path} must declare expected_error_code.",
        )
        try:
            run_check()
        except Refusal as exc:
            require(
                exc.code == expected_code,
                "invalid_workspace_contract",
                f"Fixture {rel_path}: expected error {expected_code!r}, got {exc.code!r} ({exc.message}).",
            )
        else:
            raise Refusal("invalid_workspace_contract", f"Invalid fixture {rel_path} unexpectedly passed validation.")
    else:
        raise Refusal("invalid_workspace_contract", f"Unknown fixture expectation {expect!r}.")


def verify_fixture_manifest(manifest_path: str | Path) -> dict[str, Any]:
    """Verify SHA-256 checksums, byte lengths, and validation outcomes for golden fixtures."""
    mpath = Path(manifest_path).resolve()
    manifest_raw = _read_bytes_no_symlink(mpath)
    manifest = parse(manifest_raw)
    _check_schema_version(manifest, SCHEMA_FIXTURE_MANIFEST, "fixture_manifest")
    require(manifest.get("contract_version") == CONTRACT_VERSION, "unsupported_schema_version", "Fixture manifest contract_version mismatch.", 3)
    base_dir = mpath.parent
    repo_root = base_dir.parent.parent
    checked = 0
    valid_count = 0
    invalid_count = 0
    for entry in manifest["entries"]:
        rel = entry["path"]
        anchor = repo_root if entry.get("root_relative") else base_dir
        target = _resolve_anchored_relpath(anchor, rel, where="fixture.path")
        raw = _read_bytes_no_symlink(target, anchor=anchor)
        actual_sha = hashlib.sha256(raw).hexdigest()
        require(len(raw) == entry["bytes"], "artifact_size_mismatch", f"Fixture {rel} byte count mismatch: expected {entry['bytes']}, got {len(raw)}.", 3)
        require(actual_sha == entry["sha256"], "artifact_digest_mismatch", f"Fixture {rel} SHA-256 mismatch: expected {entry['sha256']}, got {actual_sha}.", 3)
        if not entry.get("root_relative"):
            _validate_fixture_entry(entry, base_dir)
        checked += 1
        if entry["expected"] == "valid":
            valid_count += 1
        else:
            invalid_count += 1
    manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
    return {
        "schema": SCHEMA_FIXTURE_MANIFEST,
        "contract_version": CONTRACT_VERSION,
        "layout_version": WORKSPACE_LAYOUT_VERSION,
        "manifest_sha256": manifest_sha,
        "checked": checked,
        "valid_count": valid_count,
        "invalid_count": invalid_count,
        "verified": True,
    }


__all__ = [
    "ACKNOWLEDGMENT_STATES",
    "ARTIFACT_CLASSIFICATIONS",
    "AUTHORITY_MODES",
    "CONTRACT_VERSION",
    "DERIVED_STATUS_FILENAME",
    "EFFECT_CERTAINTIES",
    "EXECUTION_STATES",
    "FRESHNESS_MODES",
    "NEXT_SAFE_ACTIONS",
    "PRESENCE_STATES",
    "PRODUCTS",
    "PRODUCT_SET",
    "RUN_MANIFEST_FILENAME",
    "RUN_SUBDIRS",
    "SCHEMA_ARTIFACT_REF",
    "SCHEMA_CAPABILITIES",
    "SCHEMA_CHECKPOINT",
    "SCHEMA_DERIVED_STATUS",
    "SCHEMA_DESIGN",
    "SCHEMA_EVENT",
    "SCHEMA_FIXTURE_MANIFEST",
    "SCHEMA_ROOT",
    "SCHEMA_RUN_MANIFEST",
    "SCHEMA_STORY",
    "SCHEMA_TICKET",
    "TIMELINE_MARKDOWN_FILENAME",
    "WORKSPACE_LAYOUT_VERSION",
    "WORKSPACE_ROOT_FILENAME",
    "WRITER_ELIGIBILITIES",
    "derive_run_namespace",
    "order_events_causally",
    "rebuild_derived_status",
    "render_timeline_markdown",
    "resolve_sensei_root",
    "run_directory",
    "validate_artifact_ref",
    "validate_capability_matrix",
    "validate_checkpoint",
    "validate_derived_status",
    "validate_event",
    "validate_run_manifest",
    "validate_run_namespace",
    "validate_snapshot_record",
    "validate_workspace_root_manifest",
    "verify_fixture_manifest",
]
