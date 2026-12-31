"""M5 journal export, import, retention, archival, and explicit migration with rollback.

Preserves round-trip byte identity, unknown effects, pending operations, and
budget allowances. Never silently rewrites old journals or removes recoverable
originals.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any, Callable

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from .core import HEX, ID, Refusal, canonical, closed, parse, require, sha, string
from .outbound_privacy import PrivacyRefusal, current_privacy
from .portable_v2 import DELIVERY_AUTHORIZED, FABRICATED_PASSES, PUBLICATION

JOURNAL_ARCHIVE_SCHEMA = "sensei.manager.journal-archive/2.0"
RETENTION_POLICY_SCHEMA = "sensei.manager.retention-policy/1.0"
ARCHIVAL_RECEIPT_SCHEMA = "sensei.manager.archival-receipt/1.0"
MIGRATION_RECORD_SCHEMA = "sensei.manager.journal-migration/1.0"

ARCHIVE_JOURNAL_FILENAME = "journal.sqlite"
ARCHIVE_MANIFEST_FILENAME = "archive-manifest.json"
ARCHIVE_COMPLETE_FILENAME = "COMPLETE"

ARCHIVE_MANIFEST_FIELDS = (
    "schema",
    "archive_id",
    "journal_version",
    "journal_sha256",
    "journal_bytes",
    "tables",
    "event_count",
    "artifact_count",
    "unknown_effect_count",
    "pending_operation_count",
    "allowance_snapshot",
    "retention_policy",
    "archive_sha256",
)

RETENTION_POLICY_FIELDS = (
    "schema",
    "keep_all_originals",
    "retain_unknown_effects",
    "retain_pending_operations",
    "retain_allowances",
    "min_retention_days",
)

_V2_PRESERVED_TABLES = (
    "initiative_meta",
    "plan_revision",
    "approval_history",
    "operation",
    "event",
    "artifact",
    "handoff",
    "child_binding",
    "evidence",
    "budget_ledger",
    "writer_lock",
    "input_resolution",
)

_V3_EVOLUTION_SQL = (
    """
CREATE TABLE IF NOT EXISTS journal_evolution_meta (
    migration_id TEXT PRIMARY KEY,
    from_version INTEGER NOT NULL,
    to_version INTEGER NOT NULL,
    before_sha256 TEXT NOT NULL,
    authority_ref TEXT NOT NULL,
    migrated_at TEXT NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS portable_binding (
    binding_id TEXT PRIMARY KEY,
    portable_identity_sha256 TEXT NOT NULL,
    source_subject_sha256 TEXT NOT NULL,
    verification_contract_sha256 TEXT NOT NULL,
    execution_binding_sha256 TEXT NOT NULL
)
""",
)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _require_regular_non_symlink(path: Path, code: str = "unsafe_path") -> os.stat_result:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise Refusal("journal_missing", f"File does not exist: {path.name}.", 3) from exc
    require(not stat.S_ISLNK(st.st_mode), code, "Symlink paths are refused.", 3)
    require(stat.S_ISREG(st.st_mode), code, "Path must be a regular file.", 3)
    return st


def _require_quiescent_sqlite(path: Path) -> None:
    """Refuse if any SQLite sidecar (-wal, -shm, -journal) exists, even zero-length or symlink."""
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        try:
            st = os.lstat(sidecar)
        except FileNotFoundError:
            continue
        require(
            not stat.S_ISLNK(st.st_mode),
            "journal_active_wal",
            f"Refusing SQLite journal with symlink {suffix} sidecar.",
            3,
        )
        raise Refusal(
            "journal_active_wal",
            f"Refusing SQLite journal with existing {suffix} sidecar (size={st.st_size}).",
            3,
        )


def _require_hex64(value: Any, where: str) -> str:
    require(
        type(value) is str and bool(HEX.fullmatch(value)),
        "invalid_journal_evolution",
        f"{where} must be a 64-character lowercase hex SHA-256.",
    )
    return value


def _require_ident(value: Any, where: str) -> str:
    require(
        type(value) is str and bool(ID.fullmatch(value)),
        "invalid_journal_evolution",
        f"{where} must be a valid identifier.",
    )
    return value


def _fire_fault(fault_hook: Callable[[str], None] | None, stage: str) -> None:
    if fault_hook is not None:
        fault_hook(stage)


def _open_readonly(path: Path) -> sqlite3.Connection:
    uri = f"file:{urllib.parse.quote(str(path.resolve()))}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.DatabaseError as exc:
        raise Refusal("unsupported_journal", "File is not a readable SQLite journal.", 3) from exc


def default_retention_policy(min_retention_days: int = 365) -> dict[str, Any]:
    """Build the default lossless M5 retention policy."""
    return validate_retention_policy(
        {
            "schema": RETENTION_POLICY_SCHEMA,
            "keep_all_originals": True,
            "retain_unknown_effects": True,
            "retain_pending_operations": True,
            "retain_allowances": True,
            "min_retention_days": min_retention_days,
        }
    )


def validate_retention_policy(policy: Any) -> dict[str, Any]:
    """Validate a closed retention policy; refuse any lossy pruning rule."""
    closed(policy, RETENTION_POLICY_FIELDS, "RetentionPolicy")
    require(
        policy["schema"] == RETENTION_POLICY_SCHEMA,
        "unsupported_schema",
        f"Expected schema {RETENTION_POLICY_SCHEMA}.",
    )
    for flag in (
        "keep_all_originals",
        "retain_unknown_effects",
        "retain_pending_operations",
        "retain_allowances",
    ):
        require(
            type(policy[flag]) is bool and policy[flag] is True,
            "unsafe_retention_policy",
            f"Retention policy must set {flag}=true.",
            3,
        )
    days = policy["min_retention_days"]
    require(
        type(days) is int and days >= 1,
        "unsafe_retention_policy",
        "min_retention_days must be a positive integer.",
        3,
    )
    return dict(policy)


def _table_digest(conn: sqlite3.Connection, table: str) -> str:
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    rows = []
    for row in conn.execute(f"SELECT * FROM {table}").fetchall():
        serialized = []
        for col in cols:
            val = row[col]
            if isinstance(val, (bytes, bytearray)):
                serialized.append({"__bytes_sha256__": hashlib.sha256(bytes(val)).hexdigest(), "len": len(val)})
            else:
                serialized.append(val)
        rows.append(serialized)
    rows.sort(key=lambda item: canonical(item))
    return sha({"columns": cols, "rows": rows})


def inspect_journal(path: str | Path) -> dict[str, Any]:
    """Read-only inspection of a v0, v1, v2, or v3 SQLite journal."""
    p = Path(path)
    st = _require_regular_non_symlink(p)
    _require_quiescent_sqlite(p)
    journal_sha = _file_sha256(p)
    conn = _open_readonly(p)
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        tables = sorted(
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        event_count = (
            int(conn.execute("SELECT COUNT(*) FROM event").fetchone()[0]) if "event" in tables else 0
        )
        artifact_count = (
            int(conn.execute("SELECT COUNT(*) FROM artifact").fetchone()[0]) if "artifact" in tables else 0
        )

        unknown_effects = 0
        pending_ops = 0
        allowance_snapshot: dict[str, Any]

        if "initiative_meta" in tables:
            meta = conn.execute("SELECT * FROM initiative_meta WHERE id=1").fetchone()
            plan = None
            if meta is not None:
                rev = conn.execute(
                    "SELECT plan_json FROM plan_revision WHERE plan_revision=?",
                    (meta["active_revision"],),
                ).fetchone()
                plan = json.loads(rev["plan_json"]) if rev is not None else None
            max_h = (plan.get("limits") or {}).get("max_handoffs") if isinstance(plan, dict) else None
            used_h = int(
                conn.execute(
                    "SELECT COALESCE(SUM(handoffs_delta), 0) FROM budget_ledger WHERE status IN ('consumed', 'charged')"
                ).fetchone()[0]
            )
            reserved_h = max(
                0,
                int(
                    conn.execute(
                        "SELECT COALESCE(SUM(handoffs_delta), 0) FROM budget_ledger WHERE status='reserved'"
                    ).fetchone()[0]
                ),
            )
            unk_ledger = int(
                conn.execute("SELECT COUNT(*) FROM budget_ledger WHERE status='unknown'").fetchone()[0]
            )
            unk_handoff = int(
                conn.execute("SELECT COUNT(*) FROM handoff WHERE dispatch_state='unknown'").fetchone()[0]
            )
            pending_ops = int(
                conn.execute(
                    "SELECT COUNT(*) FROM handoff WHERE state NOT IN ('passed', 'failed', 'cancelled') OR dispatch_state='unknown'"
                ).fetchone()[0]
            )
            unknown_effects = unk_ledger + unk_handoff
            allowance_snapshot = {
                "kind": "initiative_v2",
                "max_handoffs": max_h,
                "used_handoffs": used_h,
                "reserved_handoffs": reserved_h,
                "unknown_usage": unknown_effects > 0,
                "ledger_row_count": int(conn.execute("SELECT COUNT(*) FROM budget_ledger").fetchone()[0]),
                "ledger_sha256": _table_digest(conn, "budget_ledger"),
            }
        else:
            wf_table = "native_workflow" if "native_workflow" in tables else ("workflow" if "workflow" in tables else None)
            max_h = None
            if wf_table is not None:
                row = conn.execute(f"SELECT plan FROM {wf_table} WHERE id=1").fetchone()
                if row is not None:
                    wf_plan = json.loads(row["plan"])
                    max_h = (wf_plan.get("limits") or {}).get("max_handoffs") if isinstance(wf_plan, dict) else None
            used_h = 0
            attempts_hash = sha([])
            if "task" in tables:
                trows = conn.execute("SELECT id, state, attempts, active_operation, receipt FROM task ORDER BY id").fetchall()
                used_h = sum(int(r["attempts"]) for r in trows)
                attempts_hash = sha([[r["id"], int(r["attempts"])] for r in trows])
                for r in trows:
                    if r["active_operation"] is not None:
                        pending_ops += 1
                    if r["receipt"] is not None:
                        try:
                            rcpt = json.loads(r["receipt"])
                            if isinstance(rcpt, dict) and rcpt.get("effects") == "unknown":
                                unknown_effects += 1
                        except ValueError:
                            unknown_effects += 1
            allowance_snapshot = {
                "kind": "workflow_v0_v1",
                "max_handoffs": max_h,
                "handoffs_used": used_h,
                "task_attempts_sha256": attempts_hash,
            }
    except (sqlite3.DatabaseError, ValueError, TypeError, KeyError, IndexError) as exc:
        raise Refusal("invalid_journal", "Journal structure or retained JSON is malformed.", 3) from exc
    finally:
        conn.close()

    return {
        "journal_version": version,
        "journal_sha256": journal_sha,
        "journal_bytes": int(st.st_size),
        "tables": tables,
        "event_count": event_count,
        "artifact_count": artifact_count,
        "unknown_effect_count": unknown_effects,
        "pending_operation_count": pending_ops,
        "allowance_snapshot": allowance_snapshot,
    }


def _archive_digest(manifest: dict[str, Any]) -> str:
    return sha({k: v for k, v in manifest.items() if k != "archive_sha256"})


def export_journal_archive(
    journal_path: str | Path,
    archive_dir: str | Path,
    *,
    archive_id: str,
    retention_policy: dict[str, Any] | None = None,
    fault_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Export a byte-identical recoverable archive of a SQLite journal without mutating it."""
    if current_privacy() is not None:
        raise PrivacyRefusal()
    _require_ident(archive_id, "archive_id")
    policy = default_retention_policy() if retention_policy is None else validate_retention_policy(retention_policy)
    src = Path(journal_path)
    _require_regular_non_symlink(src)
    _require_quiescent_sqlite(src)
    dest = Path(archive_dir)
    require(
        not dest.is_symlink() and (not dest.exists() or (dest.is_dir() and not any(dest.iterdir()))),
        "archive_exists",
        "Archive destination must not already contain files or be a symlink.",
        3,
    )
    dest.mkdir(parents=True, exist_ok=True)

    # Read source exactly once and inspect the staged snapshot to eliminate double-read races.
    fd_src = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        with os.fdopen(fd_src, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise Refusal("unsafe_path", "Unable to safely read source journal.", 3) from exc

    tmp_journal = dest / f".{ARCHIVE_JOURNAL_FILENAME}.tmp"
    tmp_journal.write_bytes(raw)
    _fire_fault(fault_hook, "after_temp_write")

    info = inspect_journal(tmp_journal)
    single_sha = hashlib.sha256(raw).hexdigest()
    require(
        info["journal_sha256"] == single_sha and info["journal_bytes"] == len(raw),
        "artifact_integrity",
        "Staged archive snapshot does not match single-read source buffer.",
        3,
    )

    manifest: dict[str, Any] = {
        "schema": JOURNAL_ARCHIVE_SCHEMA,
        "archive_id": archive_id,
        **info,
        "retention_policy": policy,
        "archive_sha256": "",
    }
    manifest["archive_sha256"] = _archive_digest(manifest)
    manifest_bytes = canonical(manifest)
    marker_bytes = canonical(
        {
            "version": 1,
            "kind": "journal_archive_marker",
            "state": "complete",
            "archive_sha256": manifest["archive_sha256"],
            "journal_sha256": manifest["journal_sha256"],
        }
    )

    tmp_manifest = dest / f".{ARCHIVE_MANIFEST_FILENAME}.tmp"
    tmp_manifest.write_bytes(manifest_bytes)
    _fire_fault(fault_hook, "before_manifest_commit")

    os.replace(tmp_journal, dest / ARCHIVE_JOURNAL_FILENAME)
    os.replace(tmp_manifest, dest / ARCHIVE_MANIFEST_FILENAME)
    tmp_marker = dest / f".{ARCHIVE_COMPLETE_FILENAME}.tmp"
    tmp_marker.write_bytes(marker_bytes)
    os.replace(tmp_marker, dest / ARCHIVE_COMPLETE_FILENAME)

    return manifest


def import_journal_archive(
    archive_dir: str | Path,
    dest_path: str | Path,
    *,
    expected_archive_sha256: str | None = None,
    fault_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Verify and import a complete journal archive with round-trip byte identity."""
    if expected_archive_sha256 is not None:
        _require_hex64(expected_archive_sha256, "expected_archive_sha256")
    adir = Path(archive_dir)
    require(adir.is_dir() and not adir.is_symlink(), "unsafe_path", "archive_dir must be a regular directory.", 3)

    expected_files = {ARCHIVE_JOURNAL_FILENAME, ARCHIVE_MANIFEST_FILENAME, ARCHIVE_COMPLETE_FILENAME}
    actual_entries = {p.name for p in adir.iterdir()}
    require(
        ARCHIVE_COMPLETE_FILENAME in actual_entries,
        "incomplete_archive",
        "Archive lacks COMPLETE marker (possible interrupted export).",
        3,
    )
    extra = actual_entries - expected_files
    require(
        not extra,
        "extra_artifact",
        f"Archive contains unexpected extra file(s): {sorted(extra)}.",
        3,
    )
    missing = expected_files - actual_entries
    require(
        not missing,
        "missing_artifact",
        f"Archive is missing required file(s): {sorted(missing)}.",
        3,
    )

    journal_file = adir / ARCHIVE_JOURNAL_FILENAME
    manifest_file = adir / ARCHIVE_MANIFEST_FILENAME
    marker_file = adir / ARCHIVE_COMPLETE_FILENAME
    for f in (journal_file, manifest_file, marker_file):
        _require_regular_non_symlink(f)

    manifest = parse(manifest_file.read_bytes())
    closed(manifest, ARCHIVE_MANIFEST_FIELDS, "JournalArchive manifest")
    require(manifest["schema"] == JOURNAL_ARCHIVE_SCHEMA, "unsupported_schema", f"Expected schema {JOURNAL_ARCHIVE_SCHEMA}.")
    _require_hex64(manifest["archive_sha256"], "archive_sha256")
    _require_hex64(manifest["journal_sha256"], "journal_sha256")
    require(
        manifest["archive_sha256"] == _archive_digest(manifest),
        "digest_mismatch",
        "archive_sha256 does not match archive manifest.",
        3,
    )
    if expected_archive_sha256 is not None:
        require(
            manifest["archive_sha256"] == expected_archive_sha256,
            "digest_mismatch",
            "Archive digest differs from expected_archive_sha256.",
            3,
        )
    validate_retention_policy(manifest["retention_policy"])

    marker = parse(marker_file.read_bytes())
    closed(marker, ("version", "kind", "state", "archive_sha256", "journal_sha256"), "JournalArchive marker")
    require(
        type(marker["version"]) is int
        and marker["version"] == 1
        and marker["kind"] == "journal_archive_marker"
        and marker["state"] == "complete"
        and marker["archive_sha256"] == manifest["archive_sha256"]
        and marker["journal_sha256"] == manifest["journal_sha256"],
        "incomplete_archive",
        "Archive COMPLETE marker does not match archive manifest.",
        3,
    )

    raw = journal_file.read_bytes()
    require(
        len(raw) == manifest["journal_bytes"] and hashlib.sha256(raw).hexdigest() == manifest["journal_sha256"],
        "artifact_integrity",
        "Archived journal bytes or SHA-256 do not match manifest.",
        3,
    )

    inspected = inspect_journal(journal_file)
    for key in (
        "journal_version",
        "journal_sha256",
        "journal_bytes",
        "tables",
        "event_count",
        "artifact_count",
        "unknown_effect_count",
        "pending_operation_count",
        "allowance_snapshot",
    ):
        require(
            canonical(inspected[key]) == canonical(manifest[key]),
            "artifact_integrity",
            f"Archived journal metadata mismatch on field {key}.",
            3,
        )

    dest = Path(dest_path)
    if dest.exists() or dest.is_symlink():
        _require_regular_non_symlink(dest)
        require(
            _file_sha256(dest) == manifest["journal_sha256"],
            "destination_exists",
            "Refusing to overwrite an existing different journal at destination.",
            3,
        )
    dest.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(prefix=".import-journal-", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        _fire_fault(fault_hook, "after_stage_write")
        _fire_fault(fault_hook, "before_atomic_install")
        os.replace(tmp_path, dest)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    require(
        _file_sha256(dest) == manifest["journal_sha256"],
        "artifact_integrity",
        "Imported journal failed round-trip byte identity check.",
        3,
    )
    return {
        "imported": True,
        "archive_id": manifest["archive_id"],
        "archive_sha256": manifest["archive_sha256"],
        "journal_version": manifest["journal_version"],
        "journal_sha256": manifest["journal_sha256"],
        "byte_identical": True,
        "unknown_effect_count": manifest["unknown_effect_count"],
        "pending_operation_count": manifest["pending_operation_count"],
        "allowances_preserved": True,
        "delivery_authorized": DELIVERY_AUTHORIZED,
        "publication": PUBLICATION,
        "fabricated_passes": FABRICATED_PASSES,
    }


def archive_journal(
    journal_path: str | Path,
    archive_root: str | Path,
    *,
    archive_id: str,
    retention_policy: dict[str, Any] | None = None,
    remove_original: bool = False,
) -> dict[str, Any]:
    """Archive a journal under a lossless retention policy while keeping the original."""
    policy = default_retention_policy() if retention_policy is None else validate_retention_policy(retention_policy)
    require(
        not remove_original,
        "original_preservation_required",
        "Refusing to remove original journal; M5 requires a recoverable original.",
        3,
    )
    _require_ident(archive_id, "archive_id")
    src = Path(journal_path)
    archive_dir = Path(archive_root) / archive_id
    manifest = export_journal_archive(src, archive_dir, archive_id=archive_id, retention_policy=policy)
    archived_file = archive_dir / ARCHIVE_JOURNAL_FILENAME
    require(
        archived_file.is_file() and _file_sha256(archived_file) == manifest["journal_sha256"],
        "artifact_integrity",
        "Archived journal file bytes do not match manifest journal_sha256.",
        3,
    )
    require(
        src.exists() and _file_sha256(src) == manifest["journal_sha256"],
        "original_missing",
        "Original journal must remain intact after archival.",
        3,
    )
    return {
        "schema": ARCHIVAL_RECEIPT_SCHEMA,
        "archive_id": archive_id,
        "archive_sha256": manifest["archive_sha256"],
        "journal_version": manifest["journal_version"],
        "original_sha256": manifest["journal_sha256"],
        "original_preserved": True,
        "unknown_effect_count": manifest["unknown_effect_count"],
        "pending_operation_count": manifest["pending_operation_count"],
        "allowances_preserved": True,
        "retention_policy": policy,
        "delivery_authorized": DELIVERY_AUTHORIZED,
        "publication": PUBLICATION,
        "fabricated_passes": FABRICATED_PASSES,
    }


def migrate_journal_explicit(
    journal_path: str | Path,
    backup_path: str | Path,
    *,
    migration_id: str,
    from_version: int,
    to_version: int,
    authority_ref: str,
    migrated_at: str,
    fault_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Explicitly migrate a v2 initiative journal to additive v3 with verified backup & rollback."""
    _require_ident(migration_id, "migration_id")
    string(authority_ref, "authority_ref")
    string(migrated_at, "migrated_at")
    require(
        type(from_version) is int and type(to_version) is int,
        "unsupported_migration",
        "Migration versions must be integers.",
        3,
    )
    require(
        (from_version, to_version) == (2, 3),
        "unsupported_migration",
        f"Unsupported explicit migration {from_version} -> {to_version}; only v2 -> v3 additive migration is defined.",
        3,
    )

    src = Path(journal_path)
    backup = Path(backup_path)
    before = inspect_journal(src)
    require(
        before["journal_version"] == from_version,
        "unsupported_migration",
        f"Source journal user_version is {before['journal_version']}, expected {from_version}.",
        3,
    )
    require(
        not backup.exists() and not backup.is_symlink(),
        "backup_exists",
        "Refusing to overwrite an existing migration backup or symlink.",
        3,
    )

    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, backup)
    backup_sha = _file_sha256(backup)
    require(
        backup_sha == before["journal_sha256"],
        "backup_integrity",
        "Backup copy does not match source journal bytes.",
        3,
    )

    # Snapshot every pre-existing v2 table digest before staging migration.
    conn_before = _open_readonly(src)
    try:
        table_digests_before = {
            t: _table_digest(conn_before, t) for t in _V2_PRESERVED_TABLES if t in before["tables"]
        }
    finally:
        conn_before.close()

    # Copy-on-migrate into a staging temp file so interruptions never corrupt the original.
    fd, tmp_name = tempfile.mkstemp(prefix=".migrate-journal-", dir=str(src.parent))
    os.close(fd)
    staged = Path(tmp_name)
    try:
        shutil.copyfile(src, staged)
        _fire_fault(fault_hook, "after_backup_and_stage")

        conn = sqlite3.connect(str(staged), timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("BEGIN IMMEDIATE")
            try:
                for sql in _V3_EVOLUTION_SQL:
                    conn.execute(sql)
                conn.execute(
                    "INSERT INTO journal_evolution_meta (migration_id, from_version, to_version, before_sha256, authority_ref, migrated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (migration_id, from_version, to_version, before["journal_sha256"], authority_ref, migrated_at),
                )
                conn.execute(f"PRAGMA user_version = {to_version}")
                _fire_fault(fault_hook, "before_migration_commit")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        after = inspect_journal(staged)
        require(
            after["journal_version"] == to_version,
            "migration_verification_failed",
            "Migrated journal has unexpected user_version.",
            3,
        )
        conn_after = _open_readonly(staged)
        try:
            for tbl, digest_before in table_digests_before.items():
                require(
                    _table_digest(conn_after, tbl) == digest_before,
                    "migration_verification_failed",
                    f"Migration altered pre-existing table {tbl}.",
                    3,
                )
        finally:
            conn_after.close()

        require(
            after["unknown_effect_count"] == before["unknown_effect_count"]
            and after["pending_operation_count"] == before["pending_operation_count"]
            and canonical(after["allowance_snapshot"]) == canonical(before["allowance_snapshot"]),
            "migration_verification_failed",
            "Migration must preserve unknown effects, pending operations, and allowances verbatim.",
            3,
        )
        _fire_fault(fault_hook, "before_atomic_swap")
        _require_regular_non_symlink(src)
        _require_quiescent_sqlite(src)
        lock_fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            if fcntl is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise Refusal(
                        "journal_busy",
                        "Source journal is locked by another process; refusing migration swap.",
                        3,
                    ) from exc
            h = hashlib.sha256()
            os.lseek(lock_fd, 0, os.SEEK_SET)
            while True:
                chunk = os.read(lock_fd, 65536)
                if not chunk:
                    break
                h.update(chunk)
            require(
                h.hexdigest() == before["journal_sha256"],
                "journal_changed",
                "Source journal changed during migration; refusing to overwrite concurrent edits.",
                3,
            )
            _require_quiescent_sqlite(src)
            os.replace(staged, src)
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(lock_fd)
    except BaseException:
        if staged.exists():
            staged.unlink()
        raise

    return {
        "schema": MIGRATION_RECORD_SCHEMA,
        "migration_id": migration_id,
        "from_version": from_version,
        "to_version": to_version,
        "authority_ref": authority_ref,
        "migrated_at": migrated_at,
        "backup_path": str(backup),
        "backup_sha256": backup_sha,
        "before_sha256": before["journal_sha256"],
        "after_sha256": after["journal_sha256"],
        "unknown_effects_preserved": True,
        "pending_operations_preserved": True,
        "allowances_preserved": True,
        "rollback_available": True,
        "delivery_authorized": DELIVERY_AUTHORIZED,
        "publication": PUBLICATION,
        "fabricated_passes": FABRICATED_PASSES,
    }


def rollback_migration(migration_receipt: dict[str, Any], target_path: str | Path) -> dict[str, Any]:
    """Restore the exact pre-migration journal bytes from the verified backup."""
    require(
        type(migration_receipt) is dict and migration_receipt.get("schema") == MIGRATION_RECORD_SCHEMA,
        "invalid_migration_receipt",
        "Expected a valid sensei.manager.journal-migration/1.0 receipt.",
        3,
    )
    for req_key in ("migration_id", "backup_path", "backup_sha256", "before_sha256", "from_version"):
        require(
            req_key in migration_receipt,
            "invalid_migration_receipt",
            f"Migration receipt is missing required field {req_key}.",
            3,
        )
    _require_hex64(migration_receipt["backup_sha256"], "migration_receipt.backup_sha256")
    _require_hex64(migration_receipt["before_sha256"], "migration_receipt.before_sha256")
    require(
        type(migration_receipt["from_version"]) is int,
        "invalid_migration_receipt",
        "migration_receipt.from_version must be an integer.",
        3,
    )
    backup = Path(migration_receipt["backup_path"])
    _require_regular_non_symlink(backup)
    _require_quiescent_sqlite(backup)
    actual_backup_sha = _file_sha256(backup)
    require(
        actual_backup_sha == migration_receipt["backup_sha256"] == migration_receipt["before_sha256"],
        "backup_integrity",
        "Migration backup bytes changed; refusing unsafe rollback.",
        3,
    )
    backup_info = inspect_journal(backup)
    require(
        backup_info["journal_version"] == migration_receipt["from_version"]
        and backup_info["journal_sha256"] == migration_receipt["before_sha256"],
        "backup_integrity",
        "Migration backup is not a valid journal matching from_version and before_sha256.",
        3,
    )
    target = Path(target_path)
    require(not target.is_symlink(), "unsafe_path", "Rollback target must not be a symlink.", 3)
    # Refuse rollback if target has any active/stale SQLite sidecar rather than silently discarding data.
    _require_quiescent_sqlite(target)
    if target.exists():
        _require_regular_non_symlink(target)
        target_info = inspect_journal(target)
        if "journal_evolution_meta" in target_info["tables"]:
            conn_t = _open_readonly(target)
            try:
                meta_row = conn_t.execute(
                    "SELECT migration_id, from_version, before_sha256 FROM journal_evolution_meta WHERE migration_id=?",
                    (migration_receipt["migration_id"],),
                ).fetchone()
            except sqlite3.DatabaseError as exc:
                raise Refusal("invalid_migration_receipt", "Target migration metadata is unreadable.", 3) from exc
            finally:
                conn_t.close()
            require(
                meta_row is not None
                and int(meta_row["from_version"]) == migration_receipt["from_version"]
                and meta_row["before_sha256"] == migration_receipt["before_sha256"],
                "invalid_migration_receipt",
                "Migration receipt does not match the target journal's recorded migration metadata.",
                3,
            )

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".rollback-journal-", dir=str(target.parent))
    os.close(fd)
    staged = Path(tmp_name)
    try:
        shutil.copyfile(backup, staged)
        os.replace(staged, target)
    except BaseException:
        if staged.exists():
            staged.unlink()
        raise

    _require_quiescent_sqlite(target)
    restored = inspect_journal(target)
    require(
        restored["journal_sha256"] == migration_receipt["before_sha256"]
        and restored["journal_version"] == migration_receipt["from_version"],
        "rollback_verification_failed",
        "Rollback did not restore exact original bytes and user_version.",
        3,
    )
    return {
        "rolled_back": True,
        "migration_id": migration_receipt["migration_id"],
        "restored_version": restored["journal_version"],
        "restored_sha256": restored["journal_sha256"],
        "byte_identical": True,
        "unknown_effect_count": restored["unknown_effect_count"],
        "pending_operation_count": restored["pending_operation_count"],
        "allowances_preserved": True,
    }


__all__ = [
    "ARCHIVAL_RECEIPT_SCHEMA",
    "ARCHIVE_COMPLETE_FILENAME",
    "ARCHIVE_JOURNAL_FILENAME",
    "ARCHIVE_MANIFEST_FIELDS",
    "ARCHIVE_MANIFEST_FILENAME",
    "JOURNAL_ARCHIVE_SCHEMA",
    "MIGRATION_RECORD_SCHEMA",
    "RETENTION_POLICY_FIELDS",
    "RETENTION_POLICY_SCHEMA",
    "archive_journal",
    "default_retention_policy",
    "export_journal_archive",
    "import_journal_archive",
    "inspect_journal",
    "migrate_journal_explicit",
    "rollback_migration",
    "validate_retention_policy",
]
