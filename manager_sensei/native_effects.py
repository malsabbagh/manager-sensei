"""Native planner, scheduler, and workspace effect observation (EN-M4 / #181).

Reuses the five M5 effect counters (``dispatches``, ``charges``, ``tests``,
``approvals``, ``writes``) and observes ``scheduler_admissions`` and
``scheduler_jobs`` separately through Manager-native events plus independent
before/after ledger, filesystem, and process-audit verification.

Standalone execution has zero behavior change and no optional ``sensei-core``
dependency: ``emit_native_event`` is a fast no-op unless an observer is active.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.request
from typing import Any, Iterator

from .core import HEX, Refusal, canonical, parse, require, sha

NATIVE_EFFECTS_SCHEMA = "sensei.manager.native-effects/1.0"

M5_COUNTERS: tuple[str, ...] = ("dispatches", "charges", "tests", "approvals", "writes")
SCHEDULER_COUNTERS: tuple[str, ...] = ("scheduler_admissions", "scheduler_jobs")
ALL_COUNTERS: tuple[str, ...] = M5_COUNTERS + SCHEDULER_COUNTERS

EVENT_COUNTER_MAP: dict[str, dict[str, Any]] = {
    "provider_dispatch": {
        "counter": "dispatches",
        "category": "provider",
        "counts_as_business_write": False,
        "description": "Actual provider HTTP/CLI transmission at the transport boundary.",
    },
    "provider_charge": {
        "counter": "charges",
        "category": "provider",
        "counts_as_business_write": False,
        "description": "Settled or uncertain provider attempt charge; cached responses and replays excluded.",
    },
    "test_entry": {
        "counter": "tests",
        "category": "verification",
        "counts_as_business_write": False,
        "description": "Test suite or test-runner subprocess entry.",
    },
    "approval_granted": {
        "counter": "approvals",
        "category": "authority",
        "counts_as_business_write": False,
        "description": "Authoritative owner approval, delivery authorization, or replica authority escalation.",
    },
    "external_write": {
        "counter": "writes",
        "category": "workspace",
        "counts_as_business_write": True,
        "description": "Business/workspace file or external artifact write (private diagnostics excluded).",
    },
    "scheduler_admission": {
        "counter": "scheduler_admissions",
        "category": "scheduler",
        "counts_as_business_write": False,
        "description": "Authoritative initiative or workflow plan admission into a native journal.",
    },
    "scheduler_job_created": {
        "counter": "scheduler_jobs",
        "category": "scheduler",
        "counts_as_business_write": False,
        "description": "Authoritative handoff, task claim, or child-job creation in a native journal.",
    },
    "private_diagnostic_write": {
        "counter": None,
        "category": "diagnostic",
        "counts_as_business_write": False,
        "description": "Private diagnostic artifact write; tracked separately and never counted as a business write.",
    },
}

_ACTIVE_OBSERVERS = threading.local()
_HOOK_LOCK = threading.Lock()
_AUDIT_INSTALLED = False
_WRAPPERS_INSTALLED = False
_ORIG_CREATE_CONNECTION = socket.create_connection
_ORIG_OPENER_OPEN = urllib.request.OpenerDirector.open
_ORIG_SUITE_RUN = unittest.TestSuite.run


def event_counter_mapping() -> dict[str, dict[str, Any]]:
    """Return a clean copy of the explicit native event-to-counter mapping."""
    return {kind: dict(spec) for kind, spec in EVENT_COUNTER_MAP.items()}


def redact_attempt_id(attempt_id: str | None) -> str | None:
    """Convert any raw attempt identity into a stable 64-hex SHA-256 digest."""
    if attempt_id is None:
        return None
    if type(attempt_id) is str and HEX.fullmatch(attempt_id) is not None:
        return attempt_id
    return sha256(f"sensei.manager.attempt-id/1:{attempt_id}".encode("utf-8")).hexdigest()


def _active_stack() -> list["NativeEffectObserver"]:
    stack = getattr(_ACTIVE_OBSERVERS, "stack", None)
    return list(stack) if stack else []


def _is_test_runner_command(cmd: Any) -> bool:
    if isinstance(cmd, (list, tuple)):
        parts = [str(part) for part in cmd if part is not None]
    elif isinstance(cmd, (str, bytes)):
        parts = os.fsdecode(cmd).split()
    else:
        return False
    if not parts:
        return False
    exe = Path(parts[0]).name.lower()
    if exe in ("git", "git.exe"):
        return False
    if any(exe == m or exe.startswith(m) for m in ("pytest", "nose2", "nosetests", "ward", "qa-sensei", "qa_sensei")):
        return True
    joined = " ".join(parts).lower()
    if any(marker in joined for marker in ("pytest", "unittest", "nose2", "nosetests", "ward", "qa-sensei", "qa_sensei")):
        return True
    if "-c" in parts:
        return False
    for part in parts[1:]:
        if part.startswith("-"):
            continue
        base = Path(part).name.lower()
        if base.endswith(".py") and (base.startswith("test_") or base.startswith("check_")):
            return True
    return False


def _audit_dispatcher(event: str, args: tuple) -> None:
    for observer in _active_stack():
        observer._on_audit(event, args)


def _tracked_create_connection(*args, **kwargs):
    if not getattr(_ACTIVE_OBSERVERS, "in_http_open", False):
        for observer in _active_stack():
            observer._on_socket_connect(args[0] if args else None)
    prev = getattr(_ACTIVE_OBSERVERS, "in_create_connection", False)
    _ACTIVE_OBSERVERS.in_create_connection = True
    try:
        return _ORIG_CREATE_CONNECTION(*args, **kwargs)
    finally:
        _ACTIVE_OBSERVERS.in_create_connection = prev


def _tracked_opener_open(self_opener, *args, **kwargs):
    for observer in _active_stack():
        observer._on_http_open()
    prev = getattr(_ACTIVE_OBSERVERS, "in_http_open", False)
    _ACTIVE_OBSERVERS.in_http_open = True
    try:
        return _ORIG_OPENER_OPEN(self_opener, *args, **kwargs)
    finally:
        _ACTIVE_OBSERVERS.in_http_open = prev


def _tracked_suite_run(self_suite, *args, **kwargs):
    for observer in _active_stack():
        observer._on_test_entry(detail="unittest.TestSuite.run")
    return _ORIG_SUITE_RUN(self_suite, *args, **kwargs)


def _ensure_hooks() -> bool:
    global _AUDIT_INSTALLED, _WRAPPERS_INSTALLED
    with _HOOK_LOCK:
        if not _AUDIT_INSTALLED:
            sys.addaudithook(_audit_dispatcher)
            _AUDIT_INSTALLED = True
        if not _WRAPPERS_INSTALLED:
            socket.create_connection = _tracked_create_connection
            urllib.request.OpenerDirector.open = _tracked_opener_open
            unittest.TestSuite.run = _tracked_suite_run
            _WRAPPERS_INSTALLED = True
    return _AUDIT_INSTALLED and _WRAPPERS_INSTALLED


def emit_native_event(
    event_kind: str,
    *,
    attempt_id: str | None = None,
    stage: str | None = None,
    count: int = 1,
    dedupe_key: str | None = None,
    cost_basis: str | None = None,
    reported_cost_usd: str | None = None,
    settled: bool | None = None,
    detail: str | None = None,
) -> None:
    """Emit a Manager-native operational event to active observers on this thread.

    Fast no-op when no observer is active so standalone execution is unaffected.
    """
    stack = _active_stack()
    if not stack:
        return
    if event_kind not in EVENT_COUNTER_MAP or type(count) is not int or count <= 0:
        return
    for observer in stack:
        observer._record_native_event(
            event_kind,
            attempt_id=attempt_id,
            stage=stage,
            count=count,
            dedupe_key=dedupe_key,
            cost_basis=cost_basis,
            reported_cost_usd=reported_cost_usd,
            settled=settled,
            detail=detail,
        )


def _snapshot_tree_state(
    root: Path,
    *,
    exclude_paths: frozenset[Path] = frozenset(),
) -> tuple[dict[str, tuple[str, int]], dict[str, tuple[str, int]]]:
    """Snapshot business files and excluded private diagnostic files separately."""
    resolved_root = root.resolve(strict=True)
    if not resolved_root.is_dir():
        raise NotADirectoryError(str(resolved_root))
    excluded = tuple(p.resolve() for p in exclude_paths)
    business: dict[str, tuple[str, int]] = {}
    diagnostics: dict[str, tuple[str, int]] = {}
    for item in sorted(resolved_root.rglob("*")):
        if not item.is_file() or item.is_symlink():
            continue
        resolved = item.resolve()
        rel = str(item.relative_to(resolved_root))
        entry = (sha256(resolved.read_bytes()).hexdigest(), resolved.stat().st_mtime_ns)
        if any(resolved == ex or resolved.is_relative_to(ex) for ex in excluded):
            diagnostics[rel] = entry
        else:
            business[rel] = entry
    return business, diagnostics


def _count_tree_writes(
    before: dict[str, tuple[str, int]],
    after: dict[str, tuple[str, int]],
) -> int:
    changed = 0
    for key in set(before) | set(after):
        if before.get(key) != after.get(key):
            changed += 1
    return changed


def _snapshot_native_ledgers(
    roots: list[Path],
    *,
    exclude_paths: frozenset[Path] = frozenset(),
) -> dict[str, Any]:
    """Read native planner journals, receipts, manifests, and SQLite ledgers (fail-closed)."""
    excluded = tuple(p.resolve() for p in exclude_paths)
    state: dict[str, Any] = {
        "journal_sent": 0,
        "journal_charged": 0,
        "journal_publications": 0,
        "receipt_calls_used": 0,
        "receipt_usage_events": 0,
        "approvals_records": 0,
        "manifest_modes": {},
        "scheduler_admissions": 0,
        "scheduler_jobs": 0,
        "budget_ledger_charges": 0,
    }
    for root in roots:
        resolved_root = root.resolve(strict=True)
        if not resolved_root.is_dir():
            raise NotADirectoryError(str(resolved_root))
        for item in sorted(resolved_root.rglob("*")):
            if not item.is_file() or item.is_symlink():
                continue
            resolved = item.resolve()
            if any(resolved == ex or resolved.is_relative_to(ex) for ex in excluded):
                continue
            name = item.name
            if name == "planner-attempts.json":
                doc = json.loads(resolved.read_bytes())
                if not isinstance(doc, dict) or not isinstance(doc.get("attempts"), dict):
                    raise ValueError(f"invalid_journal:{resolved}")
                for row in doc["attempts"].values():
                    if not isinstance(row, dict):
                        raise ValueError(f"invalid_journal_entry:{resolved}")
                    if row.get("state") in ("possibly_sent", "completed", "rejected"):
                        state["journal_sent"] += 1
                        state["journal_charged"] += 1
                if doc.get("publication") is not None:
                    state["journal_publications"] += 1
            elif name in ("planner-receipt.json", "receipt.json"):
                doc = json.loads(resolved.read_bytes())
                if not isinstance(doc, dict):
                    raise ValueError(f"invalid_receipt:{resolved}")
                budget = doc.get("budget")
                if isinstance(budget, dict):
                    state["receipt_calls_used"] += int(budget.get("calls_used") or 0)
                    pusage = budget.get("provider_usage")
                    if isinstance(pusage, dict):
                        state["receipt_usage_events"] += int(pusage.get("receipts") or 0)
                        state["receipt_usage_events"] += int(pusage.get("unsettled") or 0)
                state["approvals_records"] += int(doc.get("approvals_granted") or 0)
                if doc.get("delivery_authorized") is True or doc.get("approved") is True:
                    state["approvals_records"] += 1
            elif name == "run-manifest.json":
                doc = json.loads(resolved.read_bytes())
                if not isinstance(doc, dict):
                    raise ValueError(f"invalid_manifest:{resolved}")
                state["manifest_modes"][str(resolved)] = (
                    doc.get("authority_mode"),
                    doc.get("writer_eligibility"),
                )
            elif name.endswith((".sqlite", ".db")):
                is_known_manager_sqlite = (
                    name in ("initiative.sqlite", "manager.sqlite", "workflow.sqlite")
                    or ("checkpoints" in item.parts and name.endswith(".sqlite"))
                )
                try:
                    header = resolved.read_bytes()[:16]
                except OSError:
                    if is_known_manager_sqlite:
                        raise
                    continue
                if header != b"SQLite format 3\x00":
                    if is_known_manager_sqlite:
                        raise ValueError(f"invalid_sqlite:{resolved}")
                    continue
                try:
                    with closing(sqlite3.connect(f"file:{resolved}?mode=ro", uri=True)) as db:
                        tables = {
                            r[0]
                            for r in db.execute(
                                "SELECT name FROM sqlite_master WHERE type='table'"
                            ).fetchall()
                        }
                        known_tables = {
                            "initiative_meta",
                            "approval_history",
                            "handoff",
                            "budget_ledger",
                            "native_workflow",
                            "workflow",
                            "task",
                        }
                        if not (tables & known_tables):
                            continue
                        if "initiative_meta" in tables:
                            state["scheduler_admissions"] += int(
                                db.execute("SELECT COUNT(*) FROM initiative_meta").fetchone()[0]
                            )
                        if "approval_history" in tables:
                            state["approvals_records"] += int(
                                db.execute(
                                    "SELECT COUNT(*) FROM approval_history WHERE status='active'"
                                ).fetchone()[0]
                            )
                        if "handoff" in tables:
                            state["scheduler_jobs"] += int(
                                db.execute("SELECT COUNT(*) FROM handoff").fetchone()[0]
                            )
                        if "budget_ledger" in tables:
                            state["budget_ledger_charges"] += int(
                                db.execute(
                                    "SELECT COUNT(*) FROM budget_ledger "
                                    "WHERE status IN ('reserved', 'consumed', 'charged', 'unknown')"
                                ).fetchone()[0]
                            )
                        if "native_workflow" in tables:
                            state["scheduler_admissions"] += int(
                                db.execute("SELECT COUNT(*) FROM native_workflow").fetchone()[0]
                            )
                        elif "workflow" in tables:
                            state["scheduler_admissions"] += int(
                                db.execute("SELECT COUNT(*) FROM workflow").fetchone()[0]
                            )
                        if "task" in tables:
                            state["scheduler_jobs"] += int(
                                db.execute(
                                    "SELECT COUNT(*) FROM task WHERE attempts > 0 OR active_operation IS NOT NULL"
                                ).fetchone()[0]
                            )
                except sqlite3.DatabaseError:
                    if is_known_manager_sqlite:
                        raise
                    continue
    return state


class NativeEffectObserver:
    """Observe Manager planner, scheduler, and workspace effects with fail-closed availability."""

    def __init__(
        self,
        observed_dirs: list[Path | str] | tuple[Path | str, ...],
        *,
        diagnostic_exclude: frozenset[Path] | tuple[Path, ...] = frozenset(),
        server: Any = None,
        force_unavailable: str | None = None,
        attempt_id: str | None = None,
    ) -> None:
        self.observed_dirs = [Path(d) for d in observed_dirs]
        self.diagnostic_exclude = frozenset(Path(p) for p in diagnostic_exclude)
        self.server = server
        self.force_unavailable = force_unavailable
        self.attempt_sha256 = redact_attempt_id(attempt_id)

        self.before: dict[str, int] = dict.fromkeys(ALL_COUNTERS, 0)
        self.after: dict[str, int] = dict.fromkeys(ALL_COUNTERS, 0)
        self.deltas: dict[str, int] = dict.fromkeys(ALL_COUNTERS, 0)
        self.effects: dict[str, int] = dict.fromkeys(M5_COUNTERS, 0)
        self.private_diagnostics: int = 0
        self.events: list[dict[str, Any]] = []
        self.observer_status: dict[str, Any] = {
            "available": False,
            "observers": dict.fromkeys(ALL_COUNTERS, False),
            "errors": [],
        }
        self.billing: dict[str, Any] = {
            "reported_cost_usd": None,
            "unknown_cost_events": 0,
            "cost_basis": "none",
            "settled_events": 0,
            "unsettled_events": 0,
        }
        self.record: dict[str, Any] | None = None

        self._native_counts: dict[str, int] = dict.fromkeys(ALL_COUNTERS, 0)
        self._native_diagnostics: int = 0
        self._audit_counts = {
            "socket_connects": 0,
            "http_opens": 0,
            "test_invocations": 0,
            "reported_dispatches": 0,
            "reported_approvals": 0,
            "reported_scheduler_jobs": 0,
        }
        self._seen_dedupe_keys: set[tuple[str, str]] = set()
        self._reported_costs: list[Decimal] = []
        self._unknown_cost_events: int = 0
        self._settled_events: int = 0
        self._unsettled_events: int = 0
        self._before_business_trees: list[dict[str, tuple[str, int]]] = []
        self._before_diag_trees: list[dict[str, tuple[str, int]]] = []
        self._before_ledgers: dict[str, Any] | None = None
        self._before_server_requests: int = 0
        self._last_popen_cmd: tuple[str, ...] | str | None = None
        self.channel_breakdown: dict[str, dict[str, int]] = {}

    @staticmethod
    def _normalize_cmd_key(cmd: Any) -> tuple[str, ...] | str:
        if isinstance(cmd, (list, tuple)):
            return tuple(str(part) for part in cmd if part is not None)
        if isinstance(cmd, (str, bytes)):
            return os.fsdecode(cmd)
        return ""

    @staticmethod
    def _is_inet_address(addr: Any) -> bool:
        return (
            isinstance(addr, tuple)
            and len(addr) >= 2
            and isinstance(addr[0], str)
            and isinstance(addr[1], int)
        )

    def _on_audit(self, event: str, args: tuple) -> None:
        if event in ("socket.connect", "socket.connect_ex"):
            addr = args[1] if len(args) > 1 else None
            if (
                self._is_inet_address(addr)
                and not getattr(_ACTIVE_OBSERVERS, "in_http_open", False)
                and not getattr(_ACTIVE_OBSERVERS, "in_create_connection", False)
            ):
                self._audit_counts["socket_connects"] += 1
        elif event == "subprocess.Popen":
            cmd = args[1] if len(args) > 1 else args
            if _is_test_runner_command(cmd):
                self._last_popen_cmd = self._normalize_cmd_key(cmd)
                self._on_test_entry(detail="subprocess.Popen")
        elif event == "os.posix_spawn":
            cmd = args[1] if len(args) > 1 else args
            key = self._normalize_cmd_key(cmd)
            if self._last_popen_cmd is not None and key == self._last_popen_cmd:
                self._last_popen_cmd = None
                return
            if _is_test_runner_command(cmd):
                self._on_test_entry(detail="os.posix_spawn")
        elif event == "os.system":
            cmd = args[0] if args else ""
            if _is_test_runner_command(cmd):
                self._on_test_entry(detail="os.system")

    def _on_socket_connect(self, addr: Any = None) -> None:
        if addr is None or self._is_inet_address(addr):
            self._audit_counts["socket_connects"] += 1

    def _on_http_open(self) -> None:
        self._audit_counts["http_opens"] += 1

    def _on_test_entry(self, *, detail: str) -> None:
        self._audit_counts["test_invocations"] += 1
        self.events.append({
            "event_kind": "test_entry",
            "counter": "tests",
            "source": "audit_hook",
            "count": 1,
            "attempt_sha256": self.attempt_sha256,
            "stage": None,
            "detail": detail,
        })

    def _record_native_event(
        self,
        event_kind: str,
        *,
        attempt_id: str | None,
        stage: str | None,
        count: int,
        dedupe_key: str | None,
        cost_basis: str | None,
        reported_cost_usd: str | None,
        settled: bool | None,
        detail: str | None,
    ) -> None:
        spec = EVENT_COUNTER_MAP[event_kind]
        if dedupe_key is not None:
            key = (event_kind, dedupe_key)
            if key in self._seen_dedupe_keys:
                return
            self._seen_dedupe_keys.add(key)

        counter = spec["counter"]
        if counter is None:
            self._native_diagnostics += count
        else:
            self._native_counts[counter] += count

        if event_kind == "provider_charge":
            if settled is False:
                self._unsettled_events += count
            else:
                self._settled_events += count
            if cost_basis == "reported" and isinstance(reported_cost_usd, str):
                try:
                    amount = Decimal(reported_cost_usd)
                except InvalidOperation:
                    self._unknown_cost_events += count
                else:
                    if amount.is_finite() and amount >= 0:
                        self._reported_costs.append(amount)
                    else:
                        self._unknown_cost_events += count
            else:
                self._unknown_cost_events += count

        event_entry: dict[str, Any] = {
            "event_kind": event_kind,
            "counter": counter,
            "source": "native_event",
            "count": count,
            "attempt_sha256": redact_attempt_id(attempt_id) or self.attempt_sha256,
            "stage": stage,
            "detail": detail,
        }
        if event_kind == "provider_charge":
            event_entry["cost_basis"] = cost_basis or "unknown"
            event_entry["reported_cost_usd"] = reported_cost_usd if cost_basis == "reported" else None
            event_entry["settled"] = settled is not False
        self.events.append(event_entry)

    def record_result(self, payload: Any) -> None:
        """Inspect a returned Manager result dictionary for runtime dispatch/approval/scheduler effects."""
        if not isinstance(payload, dict):
            return
        calls_made = payload.get("calls_made")
        if type(calls_made) is int and calls_made > 0:
            self._audit_counts["reported_dispatches"] += calls_made
        approvals = payload.get("approvals_granted")
        if type(approvals) is int and approvals > 0:
            self._audit_counts["reported_approvals"] += approvals
        if payload.get("delivery_authorized") is True or payload.get("approved") is True:
            self._audit_counts["reported_approvals"] += 1
        data = payload.get("data")
        if isinstance(data, dict):
            self.record_result(data)
        receipt = payload.get("receipt")
        if isinstance(receipt, dict):
            self.record_result(receipt)
        stories = payload.get("stories")
        if isinstance(stories, dict):
            for story_view in stories.values():
                if not isinstance(story_view, dict):
                    continue
                retry_map = story_view.get("retry")
                if isinstance(retry_map, dict):
                    for assess in retry_map.values():
                        if not isinstance(assess, dict):
                            continue
                        for fup in assess.get("followups") or ():
                            if isinstance(fup, dict):
                                if fup.get("authorized") is True:
                                    self._audit_counts["reported_approvals"] += 1
                                if fup.get("scheduled") is True:
                                    self._audit_counts["reported_scheduler_jobs"] += 1

    def __enter__(self) -> "NativeEffectObserver":
        obs_flags = dict.fromkeys(ALL_COUNTERS, True)
        errors: list[str] = []

        if self.force_unavailable:
            if self.force_unavailable in obs_flags:
                obs_flags[self.force_unavailable] = False
            else:
                obs_flags = dict.fromkeys(ALL_COUNTERS, False)
            errors.append(f"observer_unavailable:{self.force_unavailable}")

        if not self.observed_dirs:
            obs_flags["writes"] = False
            errors.append("observer_no_observed_dirs")

        try:
            if not _ensure_hooks():
                obs_flags["tests"] = False
                obs_flags["dispatches"] = False
                errors.append("audit_hooks_unavailable")
        except Exception as exc:
            obs_flags["tests"] = False
            obs_flags["dispatches"] = False
            errors.append(f"audit_hook_failed:{type(exc).__name__}")

        try:
            self._before_business_trees = []
            self._before_diag_trees = []
            for directory in self.observed_dirs:
                biz, diag = _snapshot_tree_state(directory, exclude_paths=self.diagnostic_exclude)
                self._before_business_trees.append(biz)
                self._before_diag_trees.append(diag)
        except Exception as exc:
            obs_flags["writes"] = False
            errors.append(f"write_snapshot_before_failed:{type(exc).__name__}")

        try:
            self._before_ledgers = _snapshot_native_ledgers(
                self.observed_dirs, exclude_paths=self.diagnostic_exclude,
            )
        except Exception as exc:
            for key in ("dispatches", "charges", "approvals", "scheduler_admissions", "scheduler_jobs"):
                obs_flags[key] = False
            errors.append(f"ledger_snapshot_before_failed:{type(exc).__name__}")

        self._before_server_requests = len(self.server.requests) if self.server is not None else 0
        if self._before_ledgers is not None:
            self.before = {
                "dispatches": max(
                    self._before_server_requests,
                    self._before_ledgers["journal_sent"],
                    self._before_ledgers["receipt_calls_used"],
                ),
                "charges": max(
                    self._before_ledgers["journal_charged"],
                    self._before_ledgers["receipt_usage_events"],
                ) + self._before_ledgers["budget_ledger_charges"],
                "tests": 0,
                "approvals": self._before_ledgers["approvals_records"],
                "writes": sum(len(tree) for tree in self._before_business_trees),
                "scheduler_admissions": self._before_ledgers["scheduler_admissions"],
                "scheduler_jobs": self._before_ledgers["scheduler_jobs"],
            }

        self.observer_status = {
            "available": not errors and all(obs_flags.values()),
            "observers": obs_flags,
            "errors": errors,
        }

        stack = getattr(_ACTIVE_OBSERVERS, "stack", None)
        if stack is None:
            stack = _ACTIVE_OBSERVERS.stack = []
        stack.append(self)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        stack = getattr(_ACTIVE_OBSERVERS, "stack", None)
        if stack and self in stack:
            stack.remove(self)

        obs_flags = dict(self.observer_status["observers"])
        errors = list(self.observer_status["errors"])

        fs_writes = 0
        fs_diag_writes = 0
        if obs_flags["writes"]:
            try:
                for idx, directory in enumerate(self.observed_dirs):
                    after_biz, after_diag = _snapshot_tree_state(directory, exclude_paths=self.diagnostic_exclude)
                    fs_writes += _count_tree_writes(self._before_business_trees[idx], after_biz)
                    fs_diag_writes += _count_tree_writes(self._before_diag_trees[idx], after_diag)
            except Exception as exc_w:
                obs_flags["writes"] = False
                errors.append(f"write_snapshot_after_failed:{type(exc_w).__name__}")

        after_ledgers = None
        if self._before_ledgers is not None:
            try:
                after_ledgers = _snapshot_native_ledgers(
                    self.observed_dirs, exclude_paths=self.diagnostic_exclude,
                )
            except Exception as exc_l:
                for key in ("dispatches", "charges", "approvals", "scheduler_admissions", "scheduler_jobs"):
                    obs_flags[key] = False
                errors.append(f"ledger_snapshot_after_failed:{type(exc_l).__name__}")

        after_server_requests = len(self.server.requests) if self.server is not None else 0
        server_delta = max(0, after_server_requests - self._before_server_requests)

        ledger_dispatch_delta = 0
        ledger_charge_delta = 0
        ledger_approval_delta = 0
        ledger_admission_delta = 0
        ledger_job_delta = 0

        if self._before_ledgers is not None and after_ledgers is not None:
            ledger_dispatch_delta = max(
                0,
                after_ledgers["journal_sent"] - self._before_ledgers["journal_sent"],
                after_ledgers["receipt_calls_used"] - self._before_ledgers["receipt_calls_used"],
            )
            ledger_charge_delta = (
                max(
                    0,
                    after_ledgers["journal_charged"] - self._before_ledgers["journal_charged"],
                    after_ledgers["receipt_usage_events"] - self._before_ledgers["receipt_usage_events"],
                )
                + max(0, after_ledgers["budget_ledger_charges"] - self._before_ledgers["budget_ledger_charges"])
            )
            manifest_escalations = 0
            for mpath, after_pair in after_ledgers["manifest_modes"].items():
                before_pair = self._before_ledgers["manifest_modes"].get(mpath)
                if before_pair is not None and before_pair != after_pair:
                    if before_pair[0] == "read_only_replica" or before_pair[1] == "inspect_only":
                        manifest_escalations += 1
            ledger_approval_delta = (
                max(0, after_ledgers["approvals_records"] - self._before_ledgers["approvals_records"])
                + manifest_escalations
            )
            ledger_admission_delta = max(
                0,
                after_ledgers["scheduler_admissions"] - self._before_ledgers["scheduler_admissions"],
            )
            ledger_job_delta = max(
                0,
                after_ledgers["scheduler_jobs"] - self._before_ledgers["scheduler_jobs"],
            )

        raw_socket_dispatches = (
            self._audit_counts["socket_connects"]
            if (
                self._native_counts["dispatches"] == 0
                and self._audit_counts["http_opens"] == 0
                and server_delta == 0
            )
            else 0
        )
        transport_dispatches = max(
            server_delta,
            self._audit_counts["http_opens"],
            raw_socket_dispatches,
        )
        self.channel_breakdown = {
            "dispatches": {
                "native": self._native_counts["dispatches"],
                "ledger": ledger_dispatch_delta,
                "transport": transport_dispatches,
                "reported": self._audit_counts["reported_dispatches"],
            },
            "charges": {
                "native": self._native_counts["charges"],
                "ledger": ledger_charge_delta,
            },
            "tests": {
                "native": self._native_counts["tests"],
                "audit": self._audit_counts["test_invocations"],
            },
            "approvals": {
                "native": self._native_counts["approvals"],
                "ledger": ledger_approval_delta,
                "reported": self._audit_counts["reported_approvals"],
            },
            "writes": {
                "native": self._native_counts["writes"],
                "filesystem": fs_writes,
            },
            "scheduler_admissions": {
                "native": self._native_counts["scheduler_admissions"],
                "ledger": ledger_admission_delta,
            },
            "scheduler_jobs": {
                "native": self._native_counts["scheduler_jobs"],
                "ledger": ledger_job_delta,
                "reported": self._audit_counts["reported_scheduler_jobs"],
            },
        }
        self.deltas = {
            "dispatches": max(
                self._native_counts["dispatches"],
                transport_dispatches,
                ledger_dispatch_delta,
                self._audit_counts["reported_dispatches"],
            ),
            "charges": max(
                self._native_counts["charges"],
                ledger_charge_delta,
            ),
            "tests": max(
                self._native_counts["tests"],
                self._audit_counts["test_invocations"],
            ),
            "approvals": max(
                self._native_counts["approvals"],
                ledger_approval_delta,
                self._audit_counts["reported_approvals"],
            ),
            "writes": max(
                self._native_counts["writes"],
                fs_writes,
            ),
            "scheduler_admissions": max(
                self._native_counts["scheduler_admissions"],
                ledger_admission_delta,
            ),
            "scheduler_jobs": max(
                self._native_counts["scheduler_jobs"],
                ledger_job_delta,
                self._audit_counts["reported_scheduler_jobs"],
            ),
        }
        self.after = {key: self.before[key] + self.deltas[key] for key in ALL_COUNTERS}
        self.effects = {key: self.deltas[key] for key in M5_COUNTERS}
        self.private_diagnostics = max(self._native_diagnostics, fs_diag_writes)

        total_charge_events = self._settled_events + self._unsettled_events
        if total_charge_events == 0:
            cost_basis = "none"
            reported_total = None
        elif self._unknown_cost_events > 0 or not self._reported_costs:
            cost_basis = "unknown"
            reported_total = None
        else:
            cost_basis = "reported"
            reported_total = format(sum(self._reported_costs, Decimal(0)), "f")

        self.billing = {
            "reported_cost_usd": reported_total,
            "unknown_cost_events": self._unknown_cost_events,
            "cost_basis": cost_basis,
            "settled_events": self._settled_events,
            "unsettled_events": self._unsettled_events,
        }
        self.observer_status = {
            "available": not errors and all(obs_flags.values()),
            "observers": obs_flags,
            "errors": errors,
        }
        self.record = self.export_record()

    def export_record(self) -> dict[str, Any]:
        """Return a redacted, integrity-digested read-only effect observation record."""
        payload = {
            "schema": NATIVE_EFFECTS_SCHEMA,
            "attempt_sha256": self.attempt_sha256,
            "before": dict(self.before),
            "after": dict(self.after),
            "deltas": dict(self.deltas),
            "m5_effects": dict(self.effects),
            "private_diagnostics": self.private_diagnostics,
            "billing": dict(self.billing),
            "events": [dict(ev) for ev in self.events],
            "event_counter_map_sha256": sha(EVENT_COUNTER_MAP),
            "observer_status": {
                "available": bool(self.observer_status["available"]),
                "observers": dict(self.observer_status["observers"]),
                "errors": list(self.observer_status["errors"]),
            },
            "read_only_export": True,
            "grants_authority": False,
            "delivery_authorized": False,
        }
        return dict(payload, record_sha256=sha(payload))


@contextmanager
def observe_native_effects(
    observed_dirs: list[Path | str] | tuple[Path | str, ...],
    *,
    diagnostic_exclude: frozenset[Path] | tuple[Path, ...] = frozenset(),
    server: Any = None,
    force_unavailable: str | None = None,
    attempt_id: str | None = None,
) -> Iterator[NativeEffectObserver]:
    """Context manager wrapping ``NativeEffectObserver``."""
    observer = NativeEffectObserver(
        observed_dirs,
        diagnostic_exclude=diagnostic_exclude,
        server=server,
        force_unavailable=force_unavailable,
        attempt_id=attempt_id,
    )
    with observer:
        yield observer


def evaluate_effect_verdict(
    record: dict[str, Any],
    *,
    expected: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Fail-closed evaluation of an effect observation record against expected deltas."""
    reasons: list[str] = []
    if not isinstance(record, dict) or record.get("schema") != NATIVE_EFFECTS_SCHEMA:
        return {
            "clean": False,
            "status": "hold",
            "reasons": ["invalid_effect_record"],
            "deltas": None,
            "observer_available": False,
        }
    body = {k: v for k, v in record.items() if k != "record_sha256"}
    if record.get("record_sha256") != sha(body):
        reasons.append("effect_record_digest_mismatch")

    status = record.get("observer_status")
    observers = status.get("observers") if isinstance(status, dict) else None
    observer_available = (
        isinstance(status, dict)
        and status.get("available") is True
        and isinstance(observers, dict)
        and all(observers.get(counter) is True for counter in ALL_COUNTERS)
        and not status.get("errors")
    )
    if not observer_available:
        reasons.append("observer_unavailable")
        if isinstance(observers, dict):
            for counter in ALL_COUNTERS:
                if observers.get(counter) is not True:
                    reasons.append(f"counter_unavailable:{counter}")

    deltas = record.get("deltas")
    target = dict.fromkeys(ALL_COUNTERS, 0)
    if expected is not None:
        target.update(expected)
    if not isinstance(deltas, dict):
        reasons.append("missing_deltas")
    else:
        for counter in ALL_COUNTERS:
            val = deltas.get(counter)
            if type(val) is not int or val < 0:
                reasons.append(f"invalid_delta:{counter}")
            elif val != target[counter]:
                reasons.append(f"unexpected_delta:{counter}:expected={target[counter]}:observed={val}")

    clean = not reasons
    return {
        "clean": clean,
        "status": "pass" if clean else "hold",
        "reasons": reasons,
        "deltas": dict(deltas) if isinstance(deltas, dict) else None,
        "observer_available": observer_available,
    }


def write_effect_record(path: Path | str, record: dict[str, Any]) -> Path:
    """Atomically write a verified redacted effect record to disk."""
    target = Path(path)
    require(not target.is_symlink(), "unsafe_path", "Effect record target must not be a symlink.", 3)
    require(
        isinstance(record, dict) and record.get("schema") == NATIVE_EFFECTS_SCHEMA,
        "invalid_effect_record",
        "Cannot write malformed native effect record.",
        3,
    )
    body = {k: v for k, v in record.items() if k != "record_sha256"}
    require(
        record.get("record_sha256") == sha(body),
        "effect_record_digest_mismatch",
        "Effect record digest does not match contents.",
        3,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    data = canonical(record) + b"\n"
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".native-effects-", delete=False) as fh:
        tmp = Path(fh.name)
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


def read_effect_record(path: Path | str) -> dict[str, Any]:
    """Read and verify a redacted native effect record (e.g., in a fresh process)."""
    target = Path(path)
    require(
        target.exists() and target.is_file() and not target.is_symlink(),
        "effect_record_missing",
        "Native effect record does not exist or is not a regular file.",
        3,
    )
    doc = parse(target.read_bytes())
    require(
        isinstance(doc, dict) and doc.get("schema") == NATIVE_EFFECTS_SCHEMA,
        "invalid_effect_record",
        "Unsupported or malformed native effect record.",
        3,
    )
    body = {k: v for k, v in doc.items() if k != "record_sha256"}
    require(
        doc.get("record_sha256") == sha(body),
        "effect_record_digest_mismatch",
        "Native effect record integrity check failed.",
        3,
    )
    attempt = doc.get("attempt_sha256")
    require(
        attempt is None or (type(attempt) is str and HEX.fullmatch(attempt) is not None),
        "unredacted_attempt_identity",
        "Native effect record attempt_sha256 must be redacted to a 64-hex digest or null.",
        3,
    )
    require(
        doc.get("read_only_export") is True
        and doc.get("grants_authority") is False
        and doc.get("delivery_authorized") is False,
        "invalid_effect_record",
        "Native effect record must remain read-only with zero authority.",
        3,
    )
    return doc


__all__ = [
    "ALL_COUNTERS",
    "EVENT_COUNTER_MAP",
    "M5_COUNTERS",
    "NATIVE_EFFECTS_SCHEMA",
    "NativeEffectObserver",
    "SCHEDULER_COUNTERS",
    "emit_native_event",
    "evaluate_effect_verdict",
    "event_counter_mapping",
    "observe_native_effects",
    "read_effect_record",
    "redact_attempt_id",
    "write_effect_record",
]
