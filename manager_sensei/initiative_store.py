"""Append-only SQLite v2 journal for initiative plans, approvals, and state."""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import stat
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

from .core import COMMIT, HEX, Refusal, behavior_digest, canonical, ident, now, require, sha, string
from .initiative_plan import derive_story_native_plan, preview_supersede, render_summary_markdown
from .initiative_schema import (
    DECISION_SCHEMA,
    INITIATIVE_DISABLED_ENV,
    STATUS_SCHEMA,
    effective_plan_digest,
    initiative_starts_enabled,
    revision_digest,
    validate_initiative_plan,
    with_computed_digests,
)

INITIATIVE_JOURNAL_VERSION = 2

APPROVAL_KINDS = frozenset({
    "behavior",
    "implementation",
    "baseline",
    "child_behavior",
    "child_implementation",
})
CHILD_APPROVAL_KINDS = frozenset({"child_behavior", "child_implementation"})

# MUST NOT create `workflow` or `native_workflow` tables so core.Journal
# always rejects initiative.sqlite with unsupported_journal (exit 3).
_SCHEMA_TABLES_SQL = (
    """
CREATE TABLE IF NOT EXISTS initiative_meta (
    id INTEGER PRIMARY KEY CHECK(id=1),
    initiative_id TEXT NOT NULL,
    active_revision INTEGER NOT NULL,
    active_effective_digest TEXT NOT NULL,
    active_revision_digest TEXT NOT NULL,
    seq INTEGER NOT NULL,
    original_max_handoffs INTEGER,
    created_at TEXT NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS plan_revision (
    plan_revision INTEGER PRIMARY KEY,
    parent_revision_digest TEXT,
    effective_plan_digest TEXT NOT NULL,
    revision_digest TEXT NOT NULL UNIQUE,
    plan_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS approval_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_revision INTEGER NOT NULL,
    kind TEXT NOT NULL,
    scope TEXT NOT NULL,
    target_digest TEXT NOT NULL,
    authority_ref TEXT NOT NULL,
    owner TEXT NOT NULL,
    baseline_digest TEXT,
    allow_deterministic_derivation INTEGER NOT NULL,
    status TEXT NOT NULL,
    decision_key TEXT UNIQUE NOT NULL,
    recorded_at TEXT NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS operation (
    command_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    result_json TEXT NOT NULL,
    seq INTEGER NOT NULL,
    recorded_at TEXT NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS event (
    seq INTEGER PRIMARY KEY,
    operation_id TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    payload_json TEXT NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS artifact (
    sha256 TEXT PRIMARY KEY,
    content BLOB NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS handoff (
    handoff_id TEXT PRIMARY KEY,
    story_id TEXT,
    story_revision INTEGER,
    obligation_id TEXT,
    role TEXT NOT NULL,
    purpose TEXT NOT NULL,
    state TEXT NOT NULL,
    dispatch_state TEXT NOT NULL,
    charged_handoffs INTEGER NOT NULL,
    command_id TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    request_json TEXT NOT NULL,
    producer_run_ref TEXT,
    receipt_sha256 TEXT,
    created_seq INTEGER NOT NULL,
    updated_seq INTEGER NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS child_binding (
    story_id TEXT NOT NULL,
    story_revision INTEGER NOT NULL,
    workflow_id TEXT NOT NULL UNIQUE,
    path TEXT NOT NULL,
    dev INTEGER,
    ino INTEGER,
    expected_child_digest TEXT NOT NULL,
    actual_child_digest TEXT,
    resolved_base_commit TEXT NOT NULL,
    pinned_identity TEXT,
    last_child_seq INTEGER NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY (story_id, story_revision)
)
""",
    """
CREATE TABLE IF NOT EXISTS evidence (
    evidence_id TEXT PRIMARY KEY,
    obligation_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    story_id TEXT,
    story_revision INTEGER,
    handoff_id TEXT,
    receipt_sha256 TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    outcome TEXT NOT NULL,
    recorded_seq INTEGER NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS budget_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handoff_id TEXT,
    logical_task_id TEXT,
    handoffs_delta INTEGER NOT NULL,
    attempt_delta INTEGER NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    recorded_seq INTEGER NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS writer_lock (
    id INTEGER PRIMARY KEY CHECK(id=1),
    story_id TEXT NOT NULL,
    story_revision INTEGER NOT NULL,
    handoff_id TEXT NOT NULL,
    acquired_seq INTEGER NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS input_resolution (
    story_id TEXT NOT NULL,
    story_revision INTEGER NOT NULL,
    input_ref TEXT NOT NULL,
    resolved_commit TEXT NOT NULL,
    predecessor_receipt_sha256 TEXT,
    resolved_seq INTEGER NOT NULL,
    PRIMARY KEY (story_id, story_revision, input_ref)
)
""",
)

_TRIGGERS_SQL = (
    "CREATE TRIGGER IF NOT EXISTS event_no_update BEFORE UPDATE ON event "
    "BEGIN SELECT RAISE(ABORT, 'append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS event_no_delete BEFORE DELETE ON event "
    "BEGIN SELECT RAISE(ABORT, 'append-only'); END",
)


def _check_journal_path(path: str | Path) -> tuple[Path, os.stat_result | None]:
    p = Path(path)
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return p, None
    require(not stat.S_ISLNK(st.st_mode), "unsafe_path", "Journal path must not be a symlink.", 3)
    require(stat.S_ISREG(st.st_mode), "unsafe_path", "Journal path must be a regular file.", 3)
    return p, st


check_journal_path = _check_journal_path


def journal_user_version(path: str | Path) -> int | None:
    """Read-only peek at a SQLite journal's PRAGMA user_version; rejects symlinks."""
    p, st = _check_journal_path(path)
    if st is None:
        return None
    if st.st_size == 0:
        return 0
    uri = f"file:{urllib.parse.quote(str(p.resolve()))}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            row = conn.execute("PRAGMA user_version").fetchone()
            return int(row[0]) if row is not None else 0
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise Refusal("unsupported_journal", "File is not a readable SQLite journal.", 3) from exc


def _require_hex64(value, code: str, where: str) -> None:
    require(type(value) is str and bool(HEX.fullmatch(value)), code, f"{where} must be a 64-character lowercase hex SHA-256.")


def _baseline_required(plan: dict) -> bool:
    policy = plan.get("policy_snapshot")
    if isinstance(policy, dict) and isinstance(policy.get("baseline_required"), bool):
        return policy["baseline_required"]
    return False


def _decision_key(kind: str, story_id: str | None, target_digest: str, authority_ref: str) -> str:
    return f"{kind}:{story_id or 'initiative'}:{target_digest}:{authority_ref}"


def _active_approval_rows(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT id, plan_revision, kind, scope, target_digest, authority_ref, owner, "
        "baseline_digest, allow_deterministic_derivation, status, decision_key, recorded_at "
        "FROM approval_history WHERE status='active' ORDER BY id ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def _approval_matches(plan: dict, entry: dict, eff_digest: str) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("status") != "active":
        return False
    digest = entry.get("digest")
    ref = entry.get("authority_ref")
    return isinstance(ref, str) and bool(ref.strip()) and digest == eff_digest


def _missing_authority(plan: dict, eff_digest: str, approval_rows: list[dict] | None = None) -> list[str]:
    rows = approval_rows or []
    active_by_kind_scope: set[tuple[str, str]] = set()
    for row in rows:
        if row.get("status") != "active":
            continue
        if row["kind"] in {"behavior", "implementation", "baseline"} and row["target_digest"] == eff_digest:
            active_by_kind_scope.add((row["kind"], "initiative"))
        elif row["kind"] in CHILD_APPROVAL_KINDS:
            row_scope = row.get("scope")
            if isinstance(row_scope, str) and row_scope.startswith("story:"):
                active_by_kind_scope.add((row["kind"], row_scope.removeprefix("story:")))

    approvals = plan.get("approvals") if isinstance(plan.get("approvals"), dict) else {}
    missing: list[str] = []

    if _baseline_required(plan):
        has_baseline = (
            ("baseline", "initiative") in active_by_kind_scope
            or _approval_matches(plan, approvals.get("baseline"), eff_digest)
        )
        if not has_baseline:
            missing.append("baseline")

    for kind in ("behavior", "implementation"):
        has_parent = (
            (kind, "initiative") in active_by_kind_scope
            or _approval_matches(plan, approvals.get(kind), eff_digest)
        )
        if not has_parent:
            missing.append(kind)

    return missing


def _initiative_state(missing_authority: list[str]) -> str:
    return "awaiting_approval" if missing_authority else "ready"


def _apply_approval_to_plan(
    plan: dict,
    *,
    new_revision: int,
    parent_revision_digest: str,
    kind: str,
    scope: str,
    target_digest: str,
    authority_ref: str,
    owner: str,
    baseline_digest: str | None,
    allow_deterministic_derivation: bool,
    story_id: str | None,
    resolved_base_commit: str | None,
    recorded_at: str,
) -> dict:
    updated = copy.deepcopy(plan)
    updated["plan_revision"] = new_revision
    updated["parent_revision_digest"] = parent_revision_digest

    # Closed approval shape matching schemas/initiative-v1.schema.json.
    record = {
        "digest": target_digest,
        "authority_ref": authority_ref,
        "scope": scope,
        "owner": owner,
        "baseline_digest": baseline_digest,
        "allow_deterministic_derivation": allow_deterministic_derivation,
        "status": "active",
    }

    approvals = updated.setdefault("approvals", {
        "behavior": None,
        "implementation": None,
        "baseline": None,
        "child_approvals": {},
    })
    if not isinstance(approvals, dict):
        approvals = {
            "behavior": None,
            "implementation": None,
            "baseline": None,
            "child_approvals": {},
        }
        updated["approvals"] = approvals

    if kind in {"behavior", "implementation", "baseline"}:
        approvals[kind] = record
    else:
        child_map = approvals.setdefault("child_approvals", {})
        if isinstance(child_map, dict):
            story_slot = child_map.get(story_id)
            if not isinstance(story_slot, dict):
                story_slot = {
                    "behavior": None,
                    "implementation": None,
                    "resolved_base_commit": resolved_base_commit,
                    "child_behavior_digest": target_digest,
                }
                child_map[story_id] = story_slot
            else:
                # approve() already re-derived child_plan for (story_id, resolved_base_commit)
                # and verified target_digest == behavior_digest(child_plan).
                require(
                    story_slot.get("resolved_base_commit") == resolved_base_commit,
                    "stale_approval",
                    f"Existing child approval slot for {story_id} is bound to a different resolved_base_commit.",
                    3,
                )
                require(
                    story_slot.get("child_behavior_digest") == target_digest,
                    "stale_approval",
                    f"Existing child approval slot for {story_id} is bound to a different child_behavior_digest.",
                    3,
                )
            story_slot[kind.removeprefix("child_")] = record

    history = updated.get("history")
    if isinstance(history, dict):
        history["recorded_at"] = recorded_at
        history["change_summary"] = f"Recorded {kind} approval ({authority_ref}) for {scope}."

    return updated


class InitiativeJournal:
    """SQLite v2 journal for initiative plans, approvals, and forward-compatible tables."""

    def __init__(self, path: str | Path, *, create: bool = False):
        p, st = _check_journal_path(path)
        if not create:
            require(st is not None, "initiative_missing", "Initialize an initiative journal first.")
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p, st = _check_journal_path(p)

        self.path = p
        if st is not None and st.st_size > 0:
            # Fast pre-flight version check before opening read-write.
            version = journal_user_version(p)
            require(
                version == INITIATIVE_JOURNAL_VERSION,
                "unsupported_journal",
                f"Unsupported journal user_version {version}; expected {INITIATIVE_JOURNAL_VERSION}.",
                3,
            )

        self.db = sqlite3.connect(str(p), timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA synchronous=FULL")
            self._init_or_verify_schema(create=create)
        except BaseException:
            self.db.close()
            raise

    def _init_or_verify_schema(self, *, create: bool) -> None:
        with self._write_transaction() if create else self._read_transaction():
            version = int(self.db.execute("PRAGMA user_version").fetchone()[0])
            if version == INITIATIVE_JOURNAL_VERSION:
                return
            if not create:
                raise Refusal(
                    "unsupported_journal",
                    f"Unsupported journal user_version {version}; expected {INITIATIVE_JOURNAL_VERSION}.",
                    3,
                )
            existing = self.db.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view', 'index', 'trigger') LIMIT 1"
            ).fetchone()
            if version != 0 or existing is not None:
                raise Refusal(
                    "unsupported_journal",
                    f"Existing journal is not an initiative v{INITIATIVE_JOURNAL_VERSION} journal.",
                    3,
                )
            for sql in _SCHEMA_TABLES_SQL:
                self.db.execute(sql)
            for sql in _TRIGGERS_SQL:
                self.db.execute(sql)
            self.db.execute(f"PRAGMA user_version = {INITIATIVE_JOURNAL_VERSION}")

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def _read_transaction(self):
        self.db.execute("BEGIN")
        try:
            yield
        finally:
            self.db.rollback()

    @contextmanager
    def _write_transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _replay_operation(self, command_id: str, payload_digest: str) -> dict | None:
        row = self.db.execute(
            "SELECT payload_digest, result_json FROM operation WHERE command_id=?",
            (command_id,),
        ).fetchone()
        if row is None:
            return None
        require(
            row["payload_digest"] == payload_digest,
            "idempotency_conflict",
            "Command ID was already used with a different payload.",
            3,
        )
        saved = json.loads(row["result_json"])
        saved["replayed"] = True
        return saved

    def _active_plan_locked(self) -> tuple[dict, dict]:
        meta = self.db.execute("SELECT * FROM initiative_meta WHERE id=1").fetchone()
        require(meta is not None, "initiative_missing", "No initiative has been admitted to this journal.")
        rev = self.db.execute(
            "SELECT plan_json FROM plan_revision WHERE plan_revision=?",
            (meta["active_revision"],),
        ).fetchone()
        require(rev is not None, "journal_corrupt", "Active plan revision is missing from the journal.", 3)
        return json.loads(rev["plan_json"]), dict(meta)

    def active_plan(self) -> tuple[dict, dict]:
        with self._read_transaction():
            return self._active_plan_locked()

    def get_revision(self, plan_revision: int) -> dict:
        require(type(plan_revision) is int and plan_revision >= 1, "invalid_revision", "Plan revision must be >= 1.")
        with self._read_transaction():
            row = self.db.execute(
                "SELECT plan_json FROM plan_revision WHERE plan_revision=?",
                (plan_revision,),
            ).fetchone()
            require(row is not None, "revision_missing", f"Plan revision {plan_revision} does not exist.", 3)
            return json.loads(row["plan_json"])

    def list_revisions(self) -> list[dict]:
        with self._read_transaction():
            rows = self.db.execute(
                "SELECT plan_revision, parent_revision_digest, effective_plan_digest, revision_digest, recorded_at "
                "FROM plan_revision ORDER BY plan_revision ASC"
            ).fetchall()
            return [dict(row) for row in rows]

    def admit(
        self,
        plan: dict,
        command_id: str,
        *,
        expected_seq: int = 0,
        expected_digest: str | None = None,
        trusted_profiles: dict | None = None,
    ) -> dict:
        ident(command_id, "command ID")
        require(type(expected_seq) is int and expected_seq >= 0, "invalid_sequence", "Expected sequence must be nonnegative.")
        if expected_digest is not None:
            _require_hex64(expected_digest, "invalid_digest", "expected_digest")

        payload = {
            "kind": "initiative.admit.v1",
            "plan": plan,
            "expected_seq": expected_seq,
            "expected_digest": expected_digest,
        }
        payload_digest = sha(payload)

        with self._write_transaction():
            replayed = self._replay_operation(command_id, payload_digest)
            if replayed is not None:
                return replayed

            require(
                initiative_starts_enabled(),
                "initiative_disabled",
                f"Initiative starts are disabled via {INITIATIVE_DISABLED_ENV}.",
                3,
            )

            report = validate_initiative_plan(
                plan,
                trusted_profiles=trusted_profiles,
                for_admission=True,
            )
            if not report.get("valid", False):
                first = next(iter(report.get("diagnostics") or ()), None)
                if isinstance(first, dict):
                    code = first.get("code", "invalid_initiative_plan")
                    reason = first.get("reason") or first.get("message") or "Initiative plan failed admission validation."
                    rule = first.get("rule")
                    field_or_id = first.get("field_or_id")
                    detail = f" ({rule}: {field_or_id})" if rule and field_or_id else ""
                    message = f"{reason}{detail}"
                    exit_code = 2 if first.get("category") == "malformed" or first.get("exit_code") == 2 else 3
                else:
                    code = "invalid_initiative_plan"
                    message = "Initiative plan failed admission validation."
                    exit_code = 3
                raise Refusal(code, message, exit_code)
            admitted = with_computed_digests(copy.deepcopy(plan))
            require(
                admitted.get("plan_revision") == 1,
                "invalid_revision",
                "Initial admission requires plan_revision == 1.",
                3,
            )
            require(
                admitted.get("parent_revision_digest") is None,
                "invalid_revision",
                "Initial admission requires parent_revision_digest == null.",
                3,
            )
            eff_digest = effective_plan_digest(admitted)
            rev_digest = revision_digest(admitted)

            if expected_digest is not None:
                require(
                    expected_digest == eff_digest,
                    "digest_mismatch",
                    "Plan effective_plan_digest does not match expected_digest.",
                    3,
                )

            existing_meta = self.db.execute("SELECT 1 FROM initiative_meta WHERE id=1").fetchone()
            require(
                existing_meta is None,
                "already_admitted",
                "An initiative has already been admitted to this journal.",
                3,
            )
            require(
                expected_seq == 0,
                "stale_sequence",
                "Initial admission requires expected_seq == 0.",
                3,
            )

            recorded_at = now()
            initiative_id = admitted["initiative_id"]
            limits = admitted.get("limits") if isinstance(admitted.get("limits"), dict) else {}
            orig_max_handoffs = limits.get("max_handoffs")
            if type(orig_max_handoffs) is not int:
                orig_max_handoffs = None

            missing = _missing_authority(admitted, eff_digest, [])
            state = _initiative_state(missing)
            summary_md = render_summary_markdown(
                admitted,
                status={
                    "schema": STATUS_SCHEMA,
                    "initiative_id": initiative_id,
                    "plan_revision": 1,
                    "journal_sequence": 1,
                    "state": state,
                    "missing_authority": missing,
                    "active_effective_digest": eff_digest,
                    "active_revision_digest": rev_digest,
                },
            )

            result = {
                "schema": STATUS_SCHEMA,
                "initiative_id": initiative_id,
                "plan_revision": 1,
                "effective_plan_digest": eff_digest,
                "revision_digest": rev_digest,
                "seq": 1,
                "state": state,
                "missing_authority": missing,
                "summary_markdown": summary_md,
                "replayed": False,
            }

            try:
                self.db.execute(
                    "INSERT INTO plan_revision (plan_revision, parent_revision_digest, effective_plan_digest, "
                    "revision_digest, plan_json, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (1, None, eff_digest, rev_digest, canonical(admitted).decode(), recorded_at),
                )
                self.db.execute(
                    "INSERT INTO initiative_meta (id, initiative_id, active_revision, active_effective_digest, "
                    "active_revision_digest, seq, original_max_handoffs, created_at) VALUES (1, ?, 1, ?, ?, 1, ?, ?)",
                    (initiative_id, eff_digest, rev_digest, orig_max_handoffs, recorded_at),
                )
                self.db.execute(
                    "INSERT INTO operation (command_id, kind, payload_digest, result_json, seq, recorded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (command_id, "initiative.admit.v1", payload_digest, canonical(result).decode(), 1, recorded_at),
                )
                self.db.execute(
                    "INSERT INTO event (seq, operation_id, kind, timestamp, payload_json) VALUES (?, ?, ?, ?, ?)",
                    (1, command_id, "initiative.admit.v1", recorded_at, canonical({
                        "kind": "initiative.admit.v1",
                        "initiative_id": initiative_id,
                        "plan_revision": 1,
                        "effective_plan_digest": eff_digest,
                        "revision_digest": rev_digest,
                        "state": state,
                        "missing_authority": missing,
                    }).decode()),
                )
            except sqlite3.IntegrityError as exc:
                raise Refusal(
                    "already_admitted",
                    "An initiative has already been admitted to this journal.",
                    3,
                ) from exc

        from .native_effects import emit_native_event
        emit_native_event(
            "scheduler_admission",
            attempt_id=command_id,
            stage="initiative:admit",
            dedupe_key=f"initiative_v2_admit:{command_id}",
            detail="initiative_v2_admit",
        )
        return result

    def approve(
        self,
        command_id: str,
        expected_seq: int,
        kind: str,
        authority_ref: str,
        owner: str,
        target_digest: str,
        *,
        baseline_digest: str | None = None,
        allow_deterministic_derivation: bool = False,
        story_id: str | None = None,
        resolved_base_commit: str | None = None,
        scope: str | None = None,
    ) -> dict:
        ident(command_id, "command ID")
        require(type(expected_seq) is int and expected_seq >= 0, "invalid_sequence", "Expected sequence must be nonnegative.")
        require(kind in APPROVAL_KINDS, "invalid_approval_kind", f"Unsupported approval kind: {kind!r}.")
        string(authority_ref, "authority_ref")
        string(owner, "owner")
        _require_hex64(target_digest, "invalid_digest", "target_digest")
        if baseline_digest is not None:
            _require_hex64(baseline_digest, "invalid_digest", "baseline_digest")
        require(type(allow_deterministic_derivation) is bool, "invalid_approval", "allow_deterministic_derivation must be boolean.")

        is_child = kind in CHILD_APPROVAL_KINDS
        if is_child:
            ident(story_id, "story_id")
            require(
                type(resolved_base_commit) is str and bool(COMMIT.fullmatch(resolved_base_commit)),
                "invalid_approval",
                "Child approvals require a valid resolved_base_commit SHA.",
            )
        else:
            require(story_id is None, "invalid_approval", "Parent approvals must not specify story_id.")

        effective_scope = scope if scope is not None else (f"story:{story_id}" if is_child else "initiative")
        string(effective_scope, "scope")
        if is_child:
            require(
                effective_scope == f"story:{story_id}",
                "invalid_approval",
                f"Child approval scope must be 'story:{story_id}', got {effective_scope!r}.",
            )

        payload = {
            "kind": "initiative.approve.v1",
            "expected_seq": expected_seq,
            "approval_kind": kind,
            "authority_ref": authority_ref,
            "owner": owner,
            "target_digest": target_digest,
            "baseline_digest": baseline_digest,
            "allow_deterministic_derivation": allow_deterministic_derivation,
            "story_id": story_id,
            "resolved_base_commit": resolved_base_commit,
            "scope": effective_scope,
        }
        payload_digest = sha(payload)

        with self._write_transaction():
            replayed = self._replay_operation(command_id, payload_digest)
            if replayed is not None:
                return replayed

            require(
                initiative_starts_enabled(),
                "initiative_disabled",
                f"Initiative mutations are disabled via {INITIATIVE_DISABLED_ENV}.",
                3,
            )

            plan, meta = self._active_plan_locked()
            require(
                expected_seq == meta["seq"],
                "stale_sequence",
                f"Expected sequence {expected_seq}, current sequence is {meta['seq']}.",
                3,
            )

            if is_child:
                derived = derive_story_native_plan(plan, story_id, resolved_base_commit)
                child_plan = derived["child_plan"] if isinstance(derived, dict) and "child_plan" in derived else derived
                expected_target = behavior_digest(child_plan)
                require(
                    target_digest == expected_target,
                    "stale_approval",
                    "Child approval digest does not match derived story native plan behavior digest.",
                    3,
                )
            else:
                require(
                    target_digest == meta["active_effective_digest"],
                    "stale_approval",
                    "Approval digest does not match active effective_plan_digest.",
                    3,
                )

            dkey = _decision_key(kind, story_id, target_digest, authority_ref)
            existing_by_key = self.db.execute(
                "SELECT * FROM approval_history WHERE decision_key=?",
                (dkey,),
            ).fetchone()
            if existing_by_key is not None:
                raise Refusal(
                    "conflicting_decision",
                    "Decision key has already been recorded in approval history.",
                    3,
                )

            target_prefix = f"{kind}:{story_id or 'initiative'}:"
            active_rows = _active_approval_rows(self.db)
            for row in active_rows:
                if row["kind"] == kind and row["decision_key"].startswith(target_prefix):
                    if row["authority_ref"] != authority_ref or row["target_digest"] != target_digest:
                        raise Refusal(
                            "conflicting_decision",
                            f"An active {kind} approval already exists for {story_id or 'initiative'} with a different authority_ref.",
                            3,
                        )

            if _baseline_required(plan) and kind in {"behavior", "implementation"} and baseline_digest is not None:
                evidence_rows = self.db.execute(
                    "SELECT receipt_sha256, receipt_json FROM evidence "
                    "WHERE obligation_id='OB-baseline' OR scope='baseline' ORDER BY recorded_seq DESC"
                ).fetchall()
                baseline_approval_digests = [
                    row["baseline_digest"]
                    for row in active_rows
                    if row["kind"] == "baseline" and row["baseline_digest"] is not None
                ]
                verified_digests: set[str] = set()
                for er in evidence_rows:
                    if er["receipt_sha256"]:
                        verified_digests.add(er["receipt_sha256"])
                    try:
                        rdata = json.loads(er["receipt_json"])
                    except (ValueError, TypeError):
                        rdata = None
                    if isinstance(rdata, dict) and isinstance(rdata.get("baseline_digest"), str):
                        verified_digests.add(rdata["baseline_digest"])
                if not verified_digests and not baseline_approval_digests:
                    raise Refusal(
                        "baseline_unverified",
                        "baseline_digest cannot be accepted without recorded baseline evidence or an active baseline approval.",
                        3,
                    )
                if verified_digests:
                    require(
                        baseline_digest in verified_digests,
                        "stale_approval",
                        "baseline_digest does not match recorded baseline evidence.",
                        3,
                    )
                if baseline_approval_digests:
                    require(
                        baseline_digest in baseline_approval_digests,
                        "stale_approval",
                        "baseline_digest does not match the recorded baseline approval.",
                        3,
                    )

            recorded_at = now()
            new_revision = meta["active_revision"] + 1
            new_seq = meta["seq"] + 1
            parent_rev_digest = meta["active_revision_digest"]

            updated_plan = _apply_approval_to_plan(
                plan,
                new_revision=new_revision,
                parent_revision_digest=parent_rev_digest,
                kind=kind,
                scope=effective_scope,
                target_digest=target_digest,
                authority_ref=authority_ref,
                owner=owner,
                baseline_digest=baseline_digest,
                allow_deterministic_derivation=allow_deterministic_derivation,
                story_id=story_id,
                resolved_base_commit=resolved_base_commit,
                recorded_at=recorded_at,
            )
            updated_plan = with_computed_digests(updated_plan)
            new_eff_digest = effective_plan_digest(updated_plan)
            require(
                new_eff_digest == meta["active_effective_digest"],
                "internal_digest_error",
                "Approval-only revision must not change effective_plan_digest.",
                3,
            )
            new_rev_digest = revision_digest(updated_plan)

            self.db.execute(
                "INSERT INTO approval_history (plan_revision, kind, scope, target_digest, authority_ref, "
                "owner, baseline_digest, allow_deterministic_derivation, status, decision_key, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)",
                (
                    new_revision,
                    kind,
                    effective_scope,
                    target_digest,
                    authority_ref,
                    owner,
                    baseline_digest,
                    1 if allow_deterministic_derivation else 0,
                    dkey,
                    recorded_at,
                ),
            )
            new_active_rows = _active_approval_rows(self.db)
            missing = _missing_authority(updated_plan, new_eff_digest, new_active_rows)
            state = _initiative_state(missing)
            summary_md = render_summary_markdown(
                updated_plan,
                status={
                    "schema": STATUS_SCHEMA,
                    "initiative_id": meta["initiative_id"],
                    "plan_revision": new_revision,
                    "journal_sequence": new_seq,
                    "state": state,
                    "missing_authority": missing,
                    "active_effective_digest": new_eff_digest,
                    "active_revision_digest": new_rev_digest,
                },
            )

            result = {
                "schema": DECISION_SCHEMA,
                "initiative_id": meta["initiative_id"],
                "plan_revision": new_revision,
                "parent_revision_digest": parent_rev_digest,
                "effective_plan_digest": new_eff_digest,
                "revision_digest": new_rev_digest,
                "seq": new_seq,
                "kind": kind,
                "scope": effective_scope,
                "story_id": story_id,
                "authority_ref": authority_ref,
                "owner": owner,
                "target_digest": target_digest,
                "baseline_digest": baseline_digest,
                "allow_deterministic_derivation": allow_deterministic_derivation,
                "decision_key": dkey,
                "missing_authority": missing,
                "state": state,
                "summary_markdown": summary_md,
                "replayed": False,
            }

            self.db.execute(
                "INSERT INTO plan_revision (plan_revision, parent_revision_digest, effective_plan_digest, "
                "revision_digest, plan_json, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (new_revision, parent_rev_digest, new_eff_digest, new_rev_digest, canonical(updated_plan).decode(), recorded_at),
            )
            self.db.execute(
                "UPDATE initiative_meta SET active_revision=?, active_effective_digest=?, active_revision_digest=?, seq=? WHERE id=1",
                (new_revision, new_eff_digest, new_rev_digest, new_seq),
            )
            self.db.execute(
                "INSERT INTO operation (command_id, kind, payload_digest, result_json, seq, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (command_id, "initiative.approve.v1", payload_digest, canonical(result).decode(), new_seq, recorded_at),
            )
            self.db.execute(
                "INSERT INTO event (seq, operation_id, kind, timestamp, payload_json) VALUES (?, ?, ?, ?, ?)",
                (new_seq, command_id, "initiative.approve.v1", recorded_at, canonical({
                    "kind": "initiative.approve.v1",
                    "initiative_id": meta["initiative_id"],
                    "plan_revision": new_revision,
                    "parent_revision_digest": parent_rev_digest,
                    "effective_plan_digest": new_eff_digest,
                    "revision_digest": new_rev_digest,
                    "approval_kind": kind,
                    "scope": effective_scope,
                    "story_id": story_id,
                    "target_digest": target_digest,
                    "authority_ref": authority_ref,
                    "owner": owner,
                    "baseline_digest": baseline_digest,
                    "allow_deterministic_derivation": allow_deterministic_derivation,
                    "decision_key": dkey,
                    "state": state,
                    "missing_authority": missing,
                }).decode()),
            )
        from .native_effects import emit_native_event
        emit_native_event(
            "approval_granted",
            attempt_id=command_id,
            stage="initiative:approve",
            dedupe_key=f"initiative_v2_approve:{command_id}:{kind}",
            detail=f"approval:{kind}",
        )
        return result

    def _budget_usage(self) -> tuple[int, int, bool]:
        """Compute (used_handoffs, reserved_handoffs, unknown_usage) consistently."""
        used_row = self.db.execute(
            "SELECT COALESCE(SUM(handoffs_delta), 0) AS used FROM budget_ledger WHERE status IN ('consumed', 'charged')"
        ).fetchone()
        reserved_row = self.db.execute(
            "SELECT COALESCE(SUM(handoffs_delta), 0) AS reserved FROM budget_ledger WHERE status = 'reserved'"
        ).fetchone()
        unknown_ledger = self.db.execute(
            "SELECT 1 FROM budget_ledger WHERE status = 'unknown' LIMIT 1"
        ).fetchone()
        unknown_handoff = self.db.execute(
            "SELECT 1 FROM handoff WHERE dispatch_state = 'unknown' LIMIT 1"
        ).fetchone()
        used = int(used_row["used"]) if used_row is not None else 0
        reserved = max(0, int(reserved_row["reserved"]) if reserved_row is not None else 0)
        return used, reserved, (unknown_ledger is not None or unknown_handoff is not None)

    def preview_supersede_plan(self, change_request: dict) -> dict:
        with self._read_transaction():
            plan, _meta = self._active_plan_locked()
            evidence_rows = self.db.execute(
                "SELECT obligation_id, outcome, receipt_sha256 FROM evidence"
            ).fetchall()
            used_handoffs, reserved_handoffs, unknown_usage = self._budget_usage()
        evidence_by_obligation: dict[str, list[dict]] = {}
        for row in evidence_rows:
            evidence_by_obligation.setdefault(row["obligation_id"], []).append(dict(row))
        existing_state = {
            "evidence_by_obligation": evidence_by_obligation,
            "used_handoffs": used_handoffs,
            "reserved_handoffs": reserved_handoffs,
            "unknown_usage": unknown_usage,
        }
        return preview_supersede(plan, change_request, existing_state=existing_state)

    def events(self, after_seq: int = 0) -> list[dict]:
        require(type(after_seq) is int and after_seq >= 0, "invalid_sequence", "after_seq must be nonnegative.")
        with self._read_transaction():
            rows = self.db.execute(
                "SELECT seq, operation_id, kind, timestamp, payload_json FROM event WHERE seq > ? ORDER BY seq ASC",
                (after_seq,),
            ).fetchall()
            return [
                {
                    "seq": row["seq"],
                    "operation_id": row["operation_id"],
                    "kind": row["kind"],
                    "timestamp": row["timestamp"],
                    "payload": json.loads(row["payload_json"]),
                }
                for row in rows
            ]

    def artifact(self, sha256_hex: str) -> bytes:
        _require_hex64(sha256_hex, "invalid_artifact", "sha256")
        with self._read_transaction():
            row = self.db.execute("SELECT content FROM artifact WHERE sha256=?", (sha256_hex,)).fetchone()
            require(row is not None, "artifact_missing", f"Artifact {sha256_hex} is not present in the journal.", 3)
            return bytes(row["content"])

    def status_summary(self) -> dict:
        with self._read_transaction():
            plan, meta = self._active_plan_locked()
            approvals = _active_approval_rows(self.db)
            active_handoffs = [
                dict(r) for r in self.db.execute(
                    "SELECT handoff_id, story_id, role, purpose, state, dispatch_state FROM handoff "
                    "WHERE state NOT IN ('passed', 'failed', 'cancelled') ORDER BY created_seq ASC"
                ).fetchall()
            ]
            handoffs_used, handoffs_reserved, unknown_usage = self._budget_usage()

        eff_digest = meta["active_effective_digest"]
        missing = _missing_authority(plan, eff_digest, approvals)
        state = _initiative_state(missing)
        limits = plan.get("limits") if isinstance(plan.get("limits"), dict) else {}
        max_handoffs = limits.get("max_handoffs")
        remaining = (
            None if (type(max_handoffs) is not int or unknown_usage)
            else max(0, max_handoffs - handoffs_used - handoffs_reserved)
        )
        baseline_status = "pending" if _baseline_required(plan) else "not_required"
        pending_effects = [
            {
                "operation_id": h["handoff_id"],
                "scope": f"story:{h['story_id']}" if h["story_id"] else "initiative",
                "role": h["role"],
                "state": h["state"],
                "effects": "pending" if h["dispatch_state"] in ("pending", "intent_committed") else "unknown",
            }
            for h in active_handoffs
        ]
        unresolved_ops = [
            {
                "operation_id": h["handoff_id"],
                "scope": f"story:{h['story_id']}" if h["story_id"] else "initiative",
                "role": h["role"],
                "reason": h["dispatch_state"],
                "effects": "unknown",
            }
            for h in active_handoffs
            if h["dispatch_state"] == "unknown"
        ]
        story_scopes = [
            f"story:{s['story_id']}"
            for s in (plan.get("stories") or ())
            if isinstance(s, dict) and isinstance(s.get("story_id"), str)
        ]
        next_actions = (
            [f"approve:{kind}" for kind in missing]
            if missing
            else ["await_execution_runtime"]
        )
        status = {
            "schema": STATUS_SCHEMA,
            "initiative_id": meta["initiative_id"],
            "plan_revision": meta["active_revision"],
            "active_effective_digest": eff_digest,
            "active_revision_digest": meta["active_revision_digest"],
            "journal_sequence": meta["seq"],
            "state": state,
            "completed_scopes": [],
            "ready_scopes": [] if missing else story_scopes[:1],
            "waiting_scopes": story_scopes if missing else story_scopes[1:],
            "held_scopes": [],
            "missing_authority": missing,
            "baseline_status": baseline_status,
            "allowances": {
                "max_handoffs": max_handoffs,
                "used_handoffs": handoffs_used,
                "reserved_handoffs": handoffs_reserved,
                "remaining_handoffs": remaining,
                "unknown_usage": unknown_usage,
                "tokens": None,
                "provider_cost": None,
                "provider_time": None,
            },
            "pending_effects": pending_effects,
            "unresolved_operations": unresolved_ops,
            "next_actions": next_actions,
            "summary_markdown": "",
        }
        status["summary_markdown"] = render_summary_markdown(plan, status=status)
        return status
