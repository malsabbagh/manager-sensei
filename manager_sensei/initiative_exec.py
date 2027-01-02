"""Two-file execution, receipt recording, crash recovery, and supersede commit for initiatives."""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import stat
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from .core import (
    COMMIT, HEX, Journal, Refusal, behavior_digest, canonical, ident, now, require, sha, string,
)
from .initiative_plan import (
    _derive_story_native_plan, _local_story_source_verified,
    preview_supersede, render_summary_markdown,
)
from .initiative_schema import (
    INITIATIVE_DISABLED_ENV, effective_plan_digest, initiative_starts_enabled,
    revision_digest, with_computed_digests,
)
from .initiative_store import (
    InitiativeJournal, _active_approval_rows, _baseline_required, _missing_authority,
    journal_user_version,
)
from .review_exchange import journal_identity

CHILD_JOURNAL_DIRNAME = "children"
_VALID_STEPS = frozenset({"baseline", "story", "obligation"})
_ALLOWED_HANDOFF_ACTIONS = frozenset({"observe", "cancel", "reconcile"})
_RELEASE_PURPOSES = frozenset({"verify_release", "build_provenance"})
_BASELINE_ALLOWED_EFFECTS = frozenset({"read_source", "local_test"})


class InjectedCrash(RuntimeError):
    """Deterministic fault-injection exception for crash-window tests."""


def _fire_fault(fault_hook: Callable[[str], None] | None, window: str) -> None:
    if fault_hook is not None:
        fault_hook(window)


def _require_seq(expected_seq: int) -> None:
    require(type(expected_seq) is int and expected_seq >= 0, "invalid_sequence", "expected_seq must be a nonnegative integer.")


def _require_commit(value: Any, where: str) -> str:
    require(type(value) is str and bool(COMMIT.fullmatch(value)), "invalid_commit", f"{where} must be a valid 40-hex commit SHA.")
    return value


def _require_hex64(value: Any, where: str) -> str:
    require(type(value) is str and bool(HEX.fullmatch(value)), "invalid_digest", f"{where} must be a 64-character lowercase hex SHA-256.")
    return value


def _append_event(journal: InitiativeJournal, seq: int, op_id: str, kind: str, payload: dict[str, Any], ts: str) -> None:
    journal.db.execute(
        "INSERT INTO event (seq, operation_id, kind, timestamp, payload_json) VALUES (?, ?, ?, ?, ?)",
        (seq, op_id, kind, ts, canonical(payload).decode()),
    )


def _bump_seq(journal: InitiativeJournal) -> tuple[int, str]:
    _, meta = journal._active_plan_locked()
    new_seq = meta["seq"] + 1
    journal.db.execute("UPDATE initiative_meta SET seq=? WHERE id=1", (new_seq,))
    return new_seq, now()


def pin_child_identity(path: str | Path) -> dict[str, Any]:
    """Pin canonical non-symlink identity (path, dev, ino, pinned_identity) for a child journal."""
    p = Path(path)
    try:
        st = os.lstat(p)
    except FileNotFoundError as exc:
        raise Refusal("child_missing", f"Child journal does not exist: {p}.", 3) from exc
    require(not stat.S_ISLNK(st.st_mode), "unsafe_path", "Child journal path must not be a symlink.", 3)
    require(stat.S_ISREG(st.st_mode), "unsafe_path", "Child journal path must be a regular file.", 3)
    resolved = p.resolve()
    rst = os.lstat(resolved)
    require(not stat.S_ISLNK(rst.st_mode) and stat.S_ISREG(rst.st_mode), "unsafe_path", "Resolved child journal must be a regular non-symlink file.", 3)
    return {"path": str(resolved), "dev": int(rst.st_dev), "ino": int(rst.st_ino), "pinned_identity": journal_identity(resolved)}


def verify_child_journal(binding: dict[str, Any]) -> dict[str, Any]:
    """Verify a child v1 journal matches its pinned filesystem identity, workflow_id, and digest."""
    require(type(binding) is dict and isinstance(binding.get("path"), str) and bool(binding.get("path")), "child_identity_mismatch", "Child binding is invalid.", 3)
    current = pin_child_identity(binding["path"])
    require(
        current["dev"] == binding.get("dev")
        and current["ino"] == binding.get("ino")
        and current["pinned_identity"] == binding.get("pinned_identity"),
        "child_identity_mismatch",
        "Child journal file identity does not match pinned binding.",
        3,
    )
    p = Path(current["path"])
    version = journal_user_version(p)
    require(version == 1, "unsupported_journal", f"Expected child journal user_version 1, got {version}.", 3)
    try:
        conn = sqlite3.connect(f"file:{urllib.parse.quote(str(p))}?mode=ro", uri=True, timeout=5)
        try:
            tbl = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_workflow'").fetchone()
            require(tbl is not None, "child_identity_mismatch", "Child journal lacks native_workflow table.", 3)
            row = conn.execute("SELECT plan, revision FROM native_workflow WHERE id=1").fetchone()
            require(row is not None, "child_identity_mismatch", "Child journal lacks initialized native workflow.", 3)
            plan, revision = json.loads(row[0]), int(row[1])
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise Refusal("unsupported_journal", "Child journal is not readable.", 3) from exc
    digest = behavior_digest(plan)
    require(plan.get("workflow_id") == binding.get("workflow_id"), "child_identity_mismatch", "Child workflow_id mismatch.", 3)
    require(digest == binding.get("expected_child_digest"), "child_identity_mismatch", "Child behavior_digest mismatch.", 3)
    return {"verified": True, "workflow_id": plan["workflow_id"], "child_behavior_digest": digest, "revision": revision, "identity": current}


def _baseline_passed_locked(journal: InitiativeJournal, plan: dict[str, Any]) -> bool:
    if not _baseline_required(plan):
        return True
    return journal.db.execute(
        "SELECT 1 FROM evidence WHERE (obligation_id='OB-baseline' OR scope='baseline') AND outcome='passed' LIMIT 1"
    ).fetchone() is not None


def _parent_approvals_missing(plan: dict[str, Any], eff_digest: str, approval_rows: list[dict[str, Any]]) -> list[str]:
    return [m for m in _missing_authority(plan, eff_digest, approval_rows) if m in ("behavior", "implementation")]


def _story_passed_locked(journal: InitiativeJournal, story_id: str, story_revision: int | None = None) -> bool:
    params: list[Any] = [story_id]
    clause = " AND story_revision=?" if story_revision is not None else ""
    if story_revision is not None:
        params.append(story_revision)
    if journal.db.execute(f"SELECT 1 FROM evidence WHERE story_id=?{clause} AND outcome='passed' LIMIT 1", params).fetchone() is None:
        return False
    return journal.db.execute(f"SELECT 1 FROM handoff WHERE story_id=?{clause} AND dispatch_state='unknown' LIMIT 1", params).fetchone() is None


def _source_evidence_qualified(evidence: dict[str, Any]) -> bool:
    return (
        all(evidence.get(key, "passed") in ("passed", "pass") for key in ("state", "outcome"))
        and all(evidence.get(key, "confirmed") == "confirmed" for key in ("effects", "effects_status"))
        and not any(evidence.get(flag) is True for flag in ("tampered", "stale", "partial", "skipped", "flaky"))
        and evidence.get("lineage_status") not in ("unverified", "mismatch")
        and evidence.get("artifact_verified") is not False
    )


def _receipt_source(receipt: dict[str, Any], story_id: str, output_name: str | None) -> tuple[str, str] | None:
    if "state" not in receipt and "outcome" not in receipt:
        return None
    if not _source_evidence_qualified(receipt):
        return None
    subject = receipt.get("subject")
    if not isinstance(subject, dict) or any(binding.get("story_id", story_id) != story_id for binding in (receipt, subject)):
        return None
    base = subject.get("base_commit")
    candidate = receipt.get("candidate_commit")
    if output_name is not None and "outputs" in receipt:
        outputs = receipt["outputs"]
        named = outputs.get(output_name) if isinstance(outputs, dict) else None
        if not isinstance(named, dict) or not _source_evidence_qualified(named):
            return None
        named_commit = named.get("commit")
        if "candidate_commit" in receipt and candidate != named_commit:
            return None
        candidate = named_commit
    if all(isinstance(commit, str) and COMMIT.fullmatch(commit) for commit in (candidate, base)):
        return candidate, base
    return None


def _journal_predecessor_source_locked(
    journal: InitiativeJournal, plan: dict[str, Any], story: dict[str, Any], stories: dict[str, Any],
) -> tuple[str, str] | None:
    """Follow confirmed Code outputs back to the parent base or an explicit child decision."""
    repo = plan["source"]["repository"]
    child_approvals = plan["approvals"]["child_approvals"]
    if story["story_id"] in child_approvals or story["derivation_rule"]["require_explicit_child_approval"]:
        return None
    selected_source = None
    visited = set()
    required_candidate = None
    while story["derivation_rule"]["mode"] == "deterministic_predecessor_output":
        rule = story["derivation_rule"]
        pred_id = rule["predecessor_story_id"]
        if pred_id not in story["predecessor_story_ids"] or pred_id in visited:
            return None
        predecessor = stories[pred_id]
        if rule["output_name"] is not None and rule["output_name"] not in predecessor["expected_outputs"]:
            return None
        row = journal.db.execute(
            "SELECT h.handoff_id, h.request_json, e.receipt_json, e.receipt_sha256, "
            "b.resolved_base_commit, b.expected_child_digest "
            "FROM evidence e JOIN handoff h ON h.handoff_id=e.handoff_id AND h.receipt_sha256=e.receipt_sha256 "
            "JOIN child_binding b ON b.story_id=h.story_id AND b.story_revision=h.story_revision "
            "WHERE h.story_id=? AND h.story_revision=? AND e.outcome='passed' AND h.state='passed' "
            "AND h.dispatch_state='confirmed' AND h.role='code' AND h.purpose='propose_patch' "
            "AND json_extract(h.request_json, '$.step')='story' "
            "ORDER BY e.recorded_seq DESC LIMIT 1",
            (pred_id, predecessor["story_revision"]),
        ).fetchone()
        if row is None:
            return None
        try:
            receipt = json.loads(row["receipt_json"])
        except (ValueError, TypeError):
            return None
        if not isinstance(receipt, dict) or receipt.get("handoff_id") != row["handoff_id"] or sha(receipt) != row["receipt_sha256"]:
            return None
        lineage = _receipt_source(receipt, pred_id, rule["output_name"])
        if lineage is None:
            return None
        candidate, base = lineage
        subject = json.loads(row["request_json"])["subject"]
        if subject["repository"] != repo or receipt["subject"].get("repository", repo) != repo:
            return None
        if base != subject["base_commit"] or base != row["resolved_base_commit"]:
            return None
        if required_candidate is not None and (
            candidate != required_candidate or not _local_story_source_verified(repo, candidate, base)
        ):
            return None
        if selected_source is None:
            selected_source = lineage
        visited.add(pred_id)

        # Older journals can contain a confirmed output from a child started at
        # a different base. Confirm the predecessor's input authority as well.
        child = child_approvals.get(pred_id, {})
        child_digest = row["expected_child_digest"]
        if child.get("resolved_base_commit") == base and child.get("child_behavior_digest") == child_digest and all(
            decision and decision.get("status") == "active" and decision.get("digest") == child_digest
            for decision in (child.get("behavior"), child.get("implementation"))
        ):
            return selected_source
        if predecessor["derivation_rule"]["require_explicit_child_approval"]:
            return None
        if predecessor["derivation_rule"]["mode"] == "base_commit":
            return selected_source if base == plan["source"]["base_commit"] else None
        required_candidate = base
        story = predecessor
    return None


def _check_writer_lock_free_locked(journal: InitiativeJournal) -> None:
    lock = journal.db.execute("SELECT story_id, story_revision, handoff_id FROM writer_lock WHERE id=1").fetchone()
    if lock is not None:
        raise Refusal("writer_busy", f"Code writer lock is held by {lock['story_id']} rev{lock['story_revision']} ({lock['handoff_id']}).", 3)
    active = journal.db.execute(
        "SELECT handoff_id, story_id FROM handoff WHERE role='code' "
        "AND (state NOT IN ('passed', 'failed', 'cancelled') OR dispatch_state='unknown') LIMIT 1"
    ).fetchone()
    if active is not None:
        raise Refusal("writer_busy", f"Active or unresolved Code handoff {active['handoff_id']} ({active['story_id']}) holds writer exclusivity.", 3)


def _check_budget_locked(journal: InitiativeJournal, plan: dict[str, Any], charge: int, logical_task_id: str, max_attempts: int) -> None:
    used, reserved, unknown_usage = journal._budget_usage()
    require(not unknown_usage, "budget_unknown", "Remaining handoff budget is unknown due to unresolved operations.", 3)
    max_h = (plan.get("limits") or {}).get("max_handoffs")
    if type(max_h) is int:
        require(used + reserved + charge <= max_h, "budget_exceeded", f"Charge {charge} exceeds remaining budget ({max(0, max_h - used - reserved)} of {max_h}).", 3)
    att = journal.db.execute(
        "SELECT COALESCE(SUM(attempt_delta), 0) AS n FROM budget_ledger WHERE logical_task_id=? AND status IN ('reserved', 'consumed', 'charged', 'unknown')",
        (logical_task_id,),
    ).fetchone()
    require((int(att["n"]) if att else 0) + 1 <= max_attempts, "attempt_exhausted", f"Logical task {logical_task_id} exhausted max_attempts ({max_attempts}).", 3)


def _create_and_bind_child(
    journal: InitiativeJournal, *, command_id: str, story_id: str, story_revision: int,
    child_plan: dict[str, Any], resolved_base_commit: str,
) -> dict[str, Any]:
    child_dir = journal.path.parent / CHILD_JOURNAL_DIRNAME
    child_dir.mkdir(parents=True, exist_ok=True)
    child_path = child_dir / f"{story_id}.rev{story_revision}.sqlite"
    child_digest = behavior_digest(child_plan)
    if child_path.exists():
        row = journal.db.execute("SELECT * FROM child_binding WHERE story_id=? AND story_revision=?", (story_id, story_revision)).fetchone()
        require(row is not None, "child_exists", f"Unbound child journal already exists at {child_path}.", 3)
        verified = verify_child_journal(dict(row))
        return {
            "story_id": story_id, "story_revision": story_revision, "workflow_id": row["workflow_id"],
            "path": row["path"], "dev": row["dev"], "ino": row["ino"], "pinned_identity": row["pinned_identity"],
            "expected_child_digest": row["expected_child_digest"], "actual_child_digest": verified["child_behavior_digest"],
            "resolved_base_commit": row["resolved_base_commit"], "last_child_seq": verified["revision"], "state": row["state"],
        }
    cj = Journal(child_path, create=True)
    try:
        cj.init(child_plan, f"{command_id}-init", 0, native=True)
        cj._mutate(f"{command_id}-qualify", {"kind": "claim", "task_id": "qualify"}, 1,
                   lambda: cj._reserve("qualify", f"{command_id}-qualify", native=True))
    finally:
        cj.close()
    ident_info = pin_child_identity(child_path)
    return {
        "story_id": story_id, "story_revision": story_revision, "workflow_id": child_plan["workflow_id"],
        "path": ident_info["path"], "dev": ident_info["dev"], "ino": ident_info["ino"],
        "pinned_identity": ident_info["pinned_identity"], "expected_child_digest": child_digest,
        "actual_child_digest": child_digest, "resolved_base_commit": resolved_base_commit,
        "last_child_seq": 2, "state": "reserved",
    }


def _invalidated_obligations(plan: dict[str, Any]) -> set[str]:
    inv = (plan.get("history") or {}).get("invalidated_evidence")
    return {str(x) for x in inv} if isinstance(inv, list) else set()


def advance_initiative(
    journal: InitiativeJournal, *, command_id: str, expected_seq: int, handoff_id: str, step: str,
    story_id: str | None = None, obligation_id: str | None = None, resolved_base_commit: str | None = None,
    predecessor_receipts: dict[str, Any] | None = None,
    launch_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    fault_hook: Callable[[str], None] | None = None, code_admission_sha256: str | None = None,
) -> dict[str, Any]:
    """Advance an initiative step with 4-step crash-safe ordering and single-charge accounting."""
    ident(command_id, "command_id")
    ident(handoff_id, "handoff_id")
    _require_seq(expected_seq)
    require(step in _VALID_STEPS, "invalid_step", f"Unsupported step {step!r}; expected one of {sorted(_VALID_STEPS)}.", 2)
    # Retain the supplied receipts in the operation identity for exact replay.
    # Only the journal's confirmed Code evidence can grant predecessor authority.
    payload_digest = sha({
        "kind": "initiative.advance.v1", "expected_seq": expected_seq, "handoff_id": handoff_id,
        "step": step, "story_id": story_id, "obligation_id": obligation_id,
        "resolved_base_commit": resolved_base_commit, "predecessor_receipts": predecessor_receipts,
        "code_admission_sha256": code_admission_sha256,
    })

    child_plan: dict[str, Any] | None = None
    story_rev: int | None = None
    effective_base_commit = ""
    role = purpose = logical_task_id = ""
    resolved_ob_id: str | None = None
    charge = 1
    req_doc: dict[str, Any] = {}
    ack: dict[str, Any] = {}

    # Step 1: replay check, prerequisites, parent intent + single budget reservation.
    with journal._write_transaction():
        replayed = journal._replay_operation(command_id, payload_digest)
        if replayed is not None:
            return replayed
        require(initiative_starts_enabled(), "initiative_disabled", f"Initiative execution is disabled via {INITIATIVE_DISABLED_ENV}.", 3)
        plan, meta = journal._active_plan_locked()
        require(expected_seq == meta["seq"], "stale_sequence", f"Expected sequence {expected_seq}, current sequence is {meta['seq']}.", 3)
        require(journal.db.execute("SELECT 1 FROM handoff WHERE handoff_id=?", (handoff_id,)).fetchone() is None,
                "conflicting_handoff", f"Handoff ID {handoff_id!r} already exists.", 3)

        approvals = _active_approval_rows(journal.db)
        eff_digest = meta["active_effective_digest"]
        repo, default_base = plan["source"]["repository"], plan["source"]["base_commit"]
        stories = {s["story_id"]: s for s in plan.get("stories", ())}
        obs = {o["obligation_id"]: o for o in plan.get("obligations", ())}

        if step == "baseline":
            bp = plan.get("baseline_plan")
            require(_baseline_required(plan) and isinstance(bp, dict), "baseline_not_planned", "Baseline requires baseline_required and baseline_plan.", 3)
            require(bp.get("role") == "qa" and bp.get("capability") == "qualify_route" and bp.get("write_paths") == []
                    and set(bp.get("permitted_effects", ())) <= _BASELINE_ALLOWED_EFFECTS,
                    "invalid_baseline", "Baseline plan must be QA qualify_route with no write paths and read_source/local_test effects.", 3)
            role, purpose = "qa", "qualify_route"
            resolved_ob_id = obligation_id or bp.get("obligation_id") or "OB-baseline"
            charge, logical_task_id = int(bp.get("budget_handoffs", 1)), "initiative:baseline"
            effective_base_commit = _require_commit(resolved_base_commit or default_base, "resolved_base_commit")
            _check_budget_locked(journal, plan, charge, logical_task_id, 1)
            subject = {"repository": repo, "base_commit": effective_base_commit, "scope": "baseline"}
        elif step == "story":
            require(story_id in stories, "unknown_story", f"Unknown story_id: {story_id!r}.", 2)
            story = stories[story_id]
            story_rev = int(story["story_revision"])
            require(_baseline_passed_locked(journal, plan), "baseline_required", "Baseline verification must pass before story execution.", 3)
            missing_parent = _parent_approvals_missing(plan, eff_digest, approvals)
            require(not missing_parent, "missing_approval", f"Missing active parent approval(s): {', '.join(missing_parent)}.", 3)
            for pred_id in story.get("predecessor_story_ids", ()):
                pred_rev = int(stories[pred_id]["story_revision"]) if pred_id in stories else None
                require(_story_passed_locked(journal, pred_id, pred_rev), "predecessor_incomplete", f"Predecessor story {pred_id} has not passed with confirmed effects.", 3)
            effective_base_commit = _require_commit(
                default_base if resolved_base_commit is None else resolved_base_commit, "resolved_base_commit",
            )
            derived = _derive_story_native_plan(
                plan, story_id, effective_base_commit,
                predecessor_source=_journal_predecessor_source_locked(journal, plan, story, stories),
                code_admission_sha256=code_admission_sha256,
            )
            if not derived.get("eligible"):
                reason = derived.get("reason") or "missing_child_approval"
                raise Refusal(reason, f"Story {story_id} cannot be derived: {reason}.", 3)
            child_plan = derived["child_plan"]
            _check_writer_lock_free_locked(journal)
            existing_child = journal.db.execute(
                "SELECT resolved_base_commit, expected_child_digest FROM child_binding WHERE story_id=? AND story_revision=?",
                (story_id, story_rev),
            ).fetchone()
            if existing_child is not None:
                require(existing_child["resolved_base_commit"] == effective_base_commit
                        and existing_child["expected_child_digest"] == derived["child_behavior_digest"],
                        "child_source_mismatch", "The existing child binds another plan. Supersede this story before advancing.", 3)
            role, purpose, resolved_ob_id = "code", "propose_patch", obligation_id
            hcp = story.get("handoff_charge_plan") or ()
            charge = int(hcp[0].get("charged_handoffs", 1)) if hcp and isinstance(hcp[0], dict) else 1
            logical_task_id = f"story:{story_id}:implement" if story_rev == 1 else f"story:{story_id}:rev{story_rev}:implement"
            _check_budget_locked(journal, plan, charge, logical_task_id, int(story.get("max_attempts", 1)))
            subject = {"repository": repo, "base_commit": effective_base_commit, "story_id": story_id, "story_revision": story_rev, "scope": f"story:{story_id}"}
        else:
            require(obligation_id in obs, "unknown_obligation", f"Unknown obligation_id: {obligation_id!r}.", 2)
            ob = obs[obligation_id]
            require(_baseline_passed_locked(journal, plan), "baseline_required", "Baseline verification must pass before obligation execution.", 3)
            missing_parent = _parent_approvals_missing(plan, eff_digest, approvals)
            require(not missing_parent, "missing_approval", f"Missing active parent approval(s): {', '.join(missing_parent)}.", 3)
            role, purpose, resolved_ob_id = ob["role"], ob["purpose"], obligation_id
            gate_stage, owning = ob.get("gate_stage", "pre-merge"), ob.get("owning_scope", "initiative")
            if owning in stories:
                story_id, story_rev = owning, int(stories[owning]["story_revision"])
            effective_base_commit = _require_commit(resolved_base_commit or default_base, "resolved_base_commit")
            if purpose in _RELEASE_PURPOSES or gate_stage == "release":
                invalidated = _invalidated_obligations(plan)
                for oid, other in obs.items():
                    if oid in (obligation_id, "OB-baseline") or other.get("gate_stage") == "release" or other.get("purpose") in _RELEASE_PURPOSES:
                        continue
                    if other.get("mandatory", True) and oid not in invalidated:
                        require(journal.db.execute("SELECT 1 FROM evidence WHERE obligation_id=? AND outcome='passed' LIMIT 1", (oid,)).fetchone() is not None,
                                "pre_merge_incomplete", f"Release step requires pre-merge obligation {oid} to pass first.", 3)
            else:
                deps = [s for s in ob.get("shared_scopes", ()) if s in stories]
                if owning in stories:
                    deps = list(dict.fromkeys([owning, *deps]))
                elif owning == "initiative" and not deps:
                    deps = list(stories.keys())
                for sid in deps:
                    srev = int(stories[sid]["story_revision"])
                    require(_story_passed_locked(journal, sid, srev), "predecessor_incomplete", f"Obligation {obligation_id} requires story {sid} rev{srev} to pass first.", 3)
            if role == "code":
                _check_writer_lock_free_locked(journal)
            charge = int(ob.get("handoff_charge", 1))
            logical_task_id = f"obligation:{obligation_id}" if story_rev in (None, 1) else f"obligation:{obligation_id}:rev{story_rev}"
            max_att = int(stories[owning].get("max_attempts", 1)) if owning in stories else max(1, int((plan.get("limits") or {}).get("max_handoffs") or 1))
            _check_budget_locked(journal, plan, charge, logical_task_id, max_att)
            subject = {"repository": repo, "base_commit": effective_base_commit, "obligation_id": obligation_id, "gate_stage": gate_stage, "scope": owning}

        req_doc = {
            "handoff_id": handoff_id, "step": step, "story_id": story_id, "story_revision": story_rev,
            "obligation_id": resolved_ob_id, "role": role, "purpose": purpose,
            "logical_task_id": logical_task_id, "subject": subject,
            "plan_revision": meta["active_revision"],
        }
        new_seq, ts = _bump_seq(journal)
        journal.db.execute(
            "INSERT INTO handoff VALUES (?, ?, ?, ?, ?, ?, 'running', 'intent_committed', ?, ?, ?, ?, NULL, NULL, ?, ?)",
            (handoff_id, story_id, story_rev, resolved_ob_id, role, purpose, charge, command_id, sha(req_doc), canonical(req_doc).decode(), new_seq, new_seq),
        )
        journal.db.execute(
            "INSERT INTO budget_ledger (handoff_id, logical_task_id, handoffs_delta, attempt_delta, status, reason, recorded_seq) "
            "VALUES (?, ?, ?, 1, 'reserved', 'advance_reserve', ?)",
            (handoff_id, logical_task_id, charge, new_seq),
        )
        if role == "code":
            journal.db.execute("INSERT INTO writer_lock (id, story_id, story_revision, handoff_id, acquired_seq) VALUES (1, ?, ?, ?, ?)",
                               (story_id or "initiative", story_rev or meta["active_revision"], handoff_id, new_seq))
        ack = {
            "command_id": command_id, "handoff_id": handoff_id, "step": step, "story_id": story_id,
            "story_revision": story_rev, "obligation_id": resolved_ob_id, "role": role, "purpose": purpose,
            "charged_handoffs": charge, "dispatch_state": "intent_committed", "state": "running",
            "child_binding": None, "producer_run_ref": None, "seq": new_seq, "replayed": False,
        }
        journal.db.execute("INSERT INTO operation VALUES (?, 'initiative.advance.v1', ?, ?, ?, ?)",
                           (command_id, payload_digest, canonical(ack).decode(), new_seq, ts))
        _append_event(journal, new_seq, command_id, "initiative.advance.intent.v1",
                      {"handoff_id": handoff_id, "step": step, "story_id": story_id, "obligation_id": resolved_ob_id,
                       "role": role, "purpose": purpose, "charged_handoffs": charge, "dispatch_state": "intent_committed"}, ts)

    from .native_effects import emit_native_event
    emit_native_event(
        "scheduler_job_created",
        attempt_id=f"{command_id}:{handoff_id}",
        stage=f"initiative:{step}",
        dedupe_key=f"initiative_advance:{command_id}:{handoff_id}",
        detail=f"handoff:{purpose}",
    )

    _fire_fault(fault_hook, "1a")

    # Step 2: create/pin child v1 journal + reserve first native task linked to same parent charge.
    child_binding: dict[str, Any] | None = None
    if step == "story" and child_plan is not None and story_id is not None and story_rev is not None:
        child_binding = _create_and_bind_child(
            journal, command_id=command_id, story_id=story_id, story_revision=story_rev,
            child_plan=child_plan, resolved_base_commit=effective_base_commit,
        )
        with journal._write_transaction():
            new_seq, ts = _bump_seq(journal)
            journal.db.execute(
                "INSERT OR REPLACE INTO child_binding VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (child_binding["story_id"], child_binding["story_revision"], child_binding["workflow_id"],
                 child_binding["path"], child_binding["dev"], child_binding["ino"],
                 child_binding["expected_child_digest"], child_binding["actual_child_digest"],
                 child_binding["resolved_base_commit"], child_binding["pinned_identity"],
                 child_binding["last_child_seq"], child_binding["state"]),
            )
            journal.db.execute("UPDATE handoff SET dispatch_state='child_reserved', updated_seq=? WHERE handoff_id=?", (new_seq, handoff_id))
            ack.update(dispatch_state="child_reserved", child_binding=child_binding, seq=new_seq)
            journal.db.execute("UPDATE operation SET result_json=?, seq=? WHERE command_id=?", (canonical(ack).decode(), new_seq, command_id))
            _append_event(journal, new_seq, f"{command_id}:child", "initiative.child_bound.v1",
                          {"handoff_id": handoff_id, "story_id": story_id, "story_revision": story_rev,
                           "workflow_id": child_binding["workflow_id"], "pinned_identity": child_binding["pinned_identity"]}, ts)

    _fire_fault(fault_hook, "1b")

    # Step 3: one-use launch claim + optional launch_fn.
    with journal._write_transaction():
        hrow = journal.db.execute("SELECT dispatch_state FROM handoff WHERE handoff_id=?", (handoff_id,)).fetchone()
        require(hrow is not None and hrow["dispatch_state"] in ("intent_committed", "child_reserved"), "launch_already_claimed", "Launch claim already consumed.", 3)
        new_seq, ts = _bump_seq(journal)
        journal.db.execute("UPDATE handoff SET dispatch_state='launch_claimed', updated_seq=? WHERE handoff_id=?", (new_seq, handoff_id))
        ack.update(dispatch_state="launch_claimed", seq=new_seq)
        journal.db.execute("UPDATE operation SET result_json=?, seq=? WHERE command_id=?", (canonical(ack).decode(), new_seq, command_id))
        _append_event(journal, new_seq, f"{command_id}:launch", "initiative.launch_claimed.v1", {"handoff_id": handoff_id, "dispatch_state": "launch_claimed"}, ts)

    if launch_fn is not None:
        try:
            launch_res = launch_fn(dict(req_doc, child_binding=child_binding))
        except Exception:
            with journal._write_transaction():
                new_seq, ts = _bump_seq(journal)
                journal.db.execute("UPDATE handoff SET dispatch_state='unknown', updated_seq=? WHERE handoff_id=?", (new_seq, handoff_id))
                journal.db.execute("UPDATE budget_ledger SET status='unknown', reason='launch_ambiguous' WHERE handoff_id=?", (handoff_id,))
                ack.update(dispatch_state="unknown", seq=new_seq)
                journal.db.execute("UPDATE operation SET result_json=?, seq=? WHERE command_id=?", (canonical(ack).decode(), new_seq, command_id))
                _append_event(journal, new_seq, f"{command_id}:unknown", "initiative.launch_unknown.v1", {"handoff_id": handoff_id}, ts)
            raise
        if isinstance(launch_res, dict) and launch_res.get("not_sent") is True and launch_res.get("status") == "not_sent":
            with journal._write_transaction():
                new_seq, ts = _bump_seq(journal)
                journal.db.execute("UPDATE handoff SET state='failed', dispatch_state='not_sent', updated_seq=? WHERE handoff_id=?", (new_seq, handoff_id))
                journal.db.execute("UPDATE budget_ledger SET status='released', reason='not_sent' WHERE handoff_id=?", (handoff_id,))
                if story_id is not None and story_rev is not None:
                    journal.db.execute("UPDATE child_binding SET state='not_sent' WHERE story_id=? AND story_revision=?", (story_id, story_rev))
                journal.db.execute("DELETE FROM writer_lock WHERE handoff_id=?", (handoff_id,))
                ack.update(state="failed", dispatch_state="not_sent", seq=new_seq)
                journal.db.execute("UPDATE operation SET result_json=?, seq=? WHERE command_id=?", (canonical(ack).decode(), new_seq, command_id))
                _append_event(journal, new_seq, f"{command_id}:not_sent", "initiative.launch_not_sent.v1", {"handoff_id": handoff_id}, ts)
        elif isinstance(launch_res, dict):
            ref = launch_res.get("producer_run_ref") or launch_res.get("run_ref")
            if isinstance(ref, str) and ref:
                with journal._write_transaction():
                    journal.db.execute("UPDATE handoff SET producer_run_ref=? WHERE handoff_id=?", (ref, handoff_id))
                    ack["producer_run_ref"] = ref
                    journal.db.execute("UPDATE operation SET result_json=? WHERE command_id=?", (canonical(ack).decode(), command_id))

    _fire_fault(fault_hook, "2")
    _fire_fault(fault_hook, "5")
    return ack


def _validate_receipt_binding(
    journal: InitiativeJournal, hrow: sqlite3.Row, req_doc: dict[str, Any], receipt: dict[str, Any], receipt_sha: str,
) -> dict[str, Any]:
    require(type(receipt) is dict, "invalid_receipt", "Receipt must be a JSON object.", 2)
    require(receipt.get("role") == hrow["role"], "receipt_mismatch", f"Receipt role {receipt.get('role')!r} != handoff role {hrow['role']!r}.", 3)
    for key in ("purpose", "obligation_id", "story_id"):
        if key in receipt and hrow[key] is not None:
            require(receipt[key] == hrow[key], "receipt_mismatch", f"Receipt {key} mismatch.", 3)
    req_sub = req_doc.get("subject") if isinstance(req_doc.get("subject"), dict) else {}
    rec_sub = receipt.get("subject") if isinstance(receipt.get("subject"), dict) else {}
    expected_story = hrow["story_id"] or (
        req_sub.get("scope").removeprefix("story:")
        if isinstance(req_sub.get("scope"), str) and req_sub.get("scope").startswith("story:")
        else req_sub.get("owning_scope") if isinstance(req_sub.get("owning_scope"), str) and req_sub.get("owning_scope") in {s["story_id"] for s in journal._active_plan_locked()[0].get("stories", ())} else None
    )
    if expected_story is not None and receipt.get("story_id") is not None:
        require(receipt["story_id"] == expected_story, "receipt_mismatch", "Receipt story_id mismatch.", 3)
    for key in ("base_commit", "story_id"):
        if key in rec_sub and key in req_sub:
            require(rec_sub[key] == req_sub[key], "receipt_mismatch", f"Receipt subject {key} mismatch.", 3)
    req_criteria = req_doc.get("criteria")
    if isinstance(req_criteria, list) and req_criteria:
        rec_criteria = receipt.get("criteria")
        require(isinstance(rec_criteria, list) and set(req_criteria) <= set(rec_criteria), "receipt_mismatch", "Receipt omits required criteria.", 3)
    gate_stage = req_sub.get("gate_stage")
    rec_stage = receipt.get("gate_stage") or rec_sub.get("gate_stage")
    if hrow["purpose"] in _RELEASE_PURPOSES or gate_stage == "release":
        require(rec_stage != "pre-merge", "receipt_mismatch", "Copied pre-merge receipt cannot satisfy release.", 3)
        dup = journal.db.execute("SELECT obligation_id FROM evidence WHERE receipt_sha256=? AND obligation_id!=? LIMIT 1",
                                 (receipt_sha, hrow["obligation_id"] or "")).fetchone()
        require(dup is None, "receipt_mismatch", f"Receipt duplicates prior evidence from {dup['obligation_id'] if dup else ''}.", 3)
    if gate_stage and rec_stage:
        require(rec_stage == gate_stage, "receipt_mismatch", f"Receipt gate_stage {rec_stage!r} != expected {gate_stage!r}.", 3)

    from .initiative_profiles import validate_evidence_bounds, verify_build_provenance
    # A pre-revision handoff can outlive its issuing plan. Recover that plan
    # from the last revision event before dispatch, never from today's limits.
    if "plan_revision" in req_doc:
        revision = req_doc["plan_revision"]
    else:
        event = journal.db.execute(
            "SELECT payload_json FROM event WHERE seq < ? AND kind IN "
            "('initiative.admit.v1', 'initiative.approve.v1', 'initiative.supersede.v1') "
            "ORDER BY seq DESC LIMIT 1", (hrow["created_seq"],),
        ).fetchone()
        require(event is not None, "journal_corrupt", "Handoff has no issuing revision event.", 3)
        revision = json.loads(event["payload_json"]).get("plan_revision")
    require(type(revision) is int and revision > 0, "journal_corrupt", "Invalid handoff plan revision.", 3)
    row = journal.db.execute("SELECT plan_json FROM plan_revision WHERE plan_revision=?", (revision,)).fetchone()
    require(row is not None, "journal_corrupt", "Handoff plan revision is missing.", 3)
    limits = json.loads(row["plan_json"])["limits"]
    bounds = validate_evidence_bounds(receipt, limits=limits)
    info = {"dropped_optional": bounds["dropped_optional"]} if bounds["dropped_optional"] else {}
    if hrow["purpose"] in _RELEASE_PURPOSES and isinstance(receipt.get("build_provenance"), dict):
        bp = receipt["build_provenance"]
        res = verify_build_provenance(
            bp.get("build_record") or bp,
            receipt.get("qa_observation") or bp.get("qa_observation") or {},
            expected_commit=req_sub.get("base_commit"),
            expected_stage=gate_stage,
        )
        if isinstance(res, dict):
            info.update(artifact_match=res.get("artifact_match"), lineage_status=res.get("lineage_status"))
    return info


def _promote_receipt_locked(
    journal: InitiativeJournal, *, command_id: str, handoff_id: str, receipt: dict[str, Any],
    receipt_sha: str, prov_info: dict[str, Any], ts: str,
) -> dict[str, Any]:
    hrow = journal.db.execute("SELECT * FROM handoff WHERE handoff_id=?", (handoff_id,)).fetchone()
    require(hrow is not None, "handoff_missing", f"Unknown handoff_id: {handoff_id!r}.", 3)
    if hrow["dispatch_state"] == "confirmed" and hrow["receipt_sha256"] == receipt_sha:
        return {
            "handoff_id": handoff_id, "evidence_id": f"EV-{handoff_id}", "obligation_id": hrow["obligation_id"],
            "story_id": hrow["story_id"], "outcome": hrow["state"], "dispatch_state": "confirmed",
            "receipt_sha256": receipt_sha, "seq": hrow["updated_seq"], "state": hrow["state"],
        }
    new_seq, _ = _bump_seq(journal)
    cleanup_status = receipt.get("cleanup_status", "resolved")
    effects_status = receipt.get("effects_status", "confirmed")
    raw_outcome = receipt.get("outcome") or receipt.get("state")
    if raw_outcome in ("failed", "fail"):
        outcome = "failed"
    elif raw_outcome == "needs_decision":
        outcome = "needs_decision"
    elif raw_outcome in ("passed", "pass") and cleanup_status != "unresolved":
        outcome = "passed"
    else:
        outcome = "blocked"
    hstate = outcome if effects_status == "confirmed" else "running"
    disp = "confirmed" if effects_status == "confirmed" else "unknown"
    enriched = dict(receipt, provenance_verification=prov_info) if prov_info else copy.deepcopy(receipt)
    ev_id = f"EV-{handoff_id}"
    ob_id = hrow["obligation_id"] or ("OB-baseline" if hrow["purpose"] == "qualify_route" and not hrow["story_id"] else f"OB-{handoff_id}")
    scope = f"story:{hrow['story_id']}" if hrow["story_id"] else ("baseline" if ob_id == "OB-baseline" else "initiative")

    journal.db.execute("INSERT OR REPLACE INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (ev_id, ob_id, scope, hrow["story_id"], hrow["story_revision"], handoff_id, receipt_sha, canonical(enriched).decode(), outcome, new_seq))
    journal.db.execute("UPDATE handoff SET state=?, dispatch_state=?, receipt_sha256=?, updated_seq=? WHERE handoff_id=?",
                       (hstate, disp, receipt_sha, new_seq, handoff_id))
    journal.db.execute("UPDATE budget_ledger SET status=?, reason=? WHERE handoff_id=?",
                       ("consumed" if effects_status == "confirmed" else "unknown",
                        "receipt_confirmed" if effects_status == "confirmed" else "effects_unknown", handoff_id))
    lock_released = False
    if hrow["role"] == "code" and cleanup_status != "unresolved" and effects_status == "confirmed":
        lock_released = journal.db.execute("DELETE FROM writer_lock WHERE handoff_id=?", (handoff_id,)).rowcount > 0
    if hrow["story_id"] is not None and hrow["story_revision"] is not None:
        journal.db.execute("UPDATE child_binding SET state=? WHERE story_id=? AND story_revision=?", (outcome, hrow["story_id"], hrow["story_revision"]))
    payload = {
        "handoff_id": handoff_id, "evidence_id": ev_id, "obligation_id": ob_id, "story_id": hrow["story_id"],
        "outcome": outcome, "dispatch_state": disp, "cleanup_status": cleanup_status,
        "effects_status": effects_status, "writer_lock_released": lock_released, "receipt_sha256": receipt_sha,
    }
    payload.update(prov_info)
    _append_event(journal, new_seq, command_id, "initiative.receipt_recorded.v1", payload, ts)
    return dict(payload, seq=new_seq, state=hstate)


def record_initiative_receipt(
    journal: InitiativeJournal, *, command_id: str, expected_seq: int, handoff_id: str,
    receipt: dict[str, Any], child_snapshot: dict[str, Any] | None = None,
    fault_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Validate and record a handoff receipt with staged child-before-parent promotion."""
    ident(command_id, "command_id")
    ident(handoff_id, "handoff_id")
    _require_seq(expected_seq)
    receipt_sha = sha(receipt) if type(receipt) is dict else ""
    payload_digest = sha({"kind": "initiative.record.v1", "expected_seq": expected_seq,
                          "handoff_id": handoff_id, "receipt": receipt, "child_snapshot": child_snapshot})

    with journal._write_transaction():
        replayed = journal._replay_operation(command_id, payload_digest)
        if replayed is not None:
            return replayed
        _, meta = journal._active_plan_locked()
        require(expected_seq == meta["seq"], "stale_sequence", f"Expected sequence {expected_seq}, current sequence is {meta['seq']}.", 3)
        hrow = journal.db.execute("SELECT * FROM handoff WHERE handoff_id=?", (handoff_id,)).fetchone()
        require(hrow is not None, "handoff_missing", f"Unknown handoff_id: {handoff_id!r}.", 3)
        if hrow["receipt_sha256"] is not None:
            require(hrow["receipt_sha256"] == receipt_sha and hrow["dispatch_state"] != "confirmed",
                    "conflicting_receipt", f"Handoff {handoff_id} already recorded a conflicting or confirmed receipt.", 3)
        prov_info = _validate_receipt_binding(journal, hrow, json.loads(hrow["request_json"]), receipt, receipt_sha)
        binding_row = None
        if hrow["story_id"] is not None and hrow["story_revision"] is not None:
            binding_row = journal.db.execute("SELECT * FROM child_binding WHERE story_id=? AND story_revision=?",
                                             (hrow["story_id"], hrow["story_revision"])).fetchone()
            if binding_row is not None:
                verify_child_journal(dict(binding_row))

    _fire_fault(fault_hook, "3")

    if binding_row is not None or child_snapshot is not None:
        with journal._write_transaction():
            new_seq, ts = _bump_seq(journal)
            journal.db.execute("INSERT OR IGNORE INTO artifact (sha256, content) VALUES (?, ?)", (receipt_sha, canonical(receipt)))
            journal.db.execute("UPDATE handoff SET receipt_sha256=?, dispatch_state='child_receipt_recorded', updated_seq=? WHERE handoff_id=?",
                               (receipt_sha, new_seq, handoff_id))
            if binding_row is not None:
                snap_seq = int(child_snapshot["revision"]) if isinstance(child_snapshot, dict) and type(child_snapshot.get("revision")) is int else binding_row["last_child_seq"]
                journal.db.execute("UPDATE child_binding SET state='receipt_recorded', last_child_seq=? WHERE story_id=? AND story_revision=?",
                                   (snap_seq, binding_row["story_id"], binding_row["story_revision"]))
            _append_event(journal, new_seq, f"{command_id}:stage", "initiative.child_receipt_staged.v1",
                          {"handoff_id": handoff_id, "receipt_sha256": receipt_sha}, ts)

    _fire_fault(fault_hook, "4")

    with journal._write_transaction():
        ts = now()
        promoted = _promote_receipt_locked(journal, command_id=command_id, handoff_id=handoff_id,
                                           receipt=receipt, receipt_sha=receipt_sha, prov_info=prov_info, ts=ts)
        promoted["replayed"] = False
        journal.db.execute("INSERT INTO operation VALUES (?, 'initiative.record.v1', ?, ?, ?, ?)",
                           (command_id, payload_digest, canonical(promoted).decode(), promoted["seq"], ts))
        return promoted


def handoff_action(journal: InitiativeJournal, *, command_id: str, expected_seq: int, handoff_id: str, action: str) -> tuple[dict[str, Any], int]:
    """Perform observe, cancel, or reconcile on a handoff without launching or refunding."""
    ident(command_id, "command_id")
    ident(handoff_id, "handoff_id")
    _require_seq(expected_seq)
    require(action in _ALLOWED_HANDOFF_ACTIONS, "invalid_action", f"Unsupported handoff action: {action!r}.", 2)
    payload_digest = sha({"kind": "initiative.handoff.v1", "expected_seq": expected_seq, "handoff_id": handoff_id, "action": action})
    with journal._write_transaction():
        replayed = journal._replay_operation(command_id, payload_digest)
        if replayed is not None:
            return replayed, 3 if replayed.get("outcome") == "cancellation_unsupported" else 0
        _, meta = journal._active_plan_locked()
        require(expected_seq == meta["seq"], "stale_sequence", f"Expected sequence {expected_seq}, current sequence is {meta['seq']}.", 3)
        hrow = journal.db.execute("SELECT * FROM handoff WHERE handoff_id=?", (handoff_id,)).fetchone()
        require(hrow is not None, "handoff_missing", f"Unknown handoff_id: {handoff_id!r}.", 3)
        new_seq, ts = _bump_seq(journal)
        outcome = "cancellation_unsupported" if action == "cancel" else (
            hrow["dispatch_state"] if action == "observe" else ("reconciled" if hrow["dispatch_state"] == "confirmed" else "unresolved")
        )
        result = {
            "command_id": command_id, "handoff_id": handoff_id, "action": action,
            "state": hrow["state"], "dispatch_state": hrow["dispatch_state"], "outcome": outcome,
            "effects": "confirmed" if hrow["dispatch_state"] == "confirmed" else "unknown",
            "seq": new_seq, "replayed": False,
        }
        journal.db.execute("INSERT INTO operation VALUES (?, 'initiative.handoff.v1', ?, ?, ?, ?)",
                           (command_id, payload_digest, canonical(result).decode(), new_seq, ts))
        _append_event(journal, new_seq, command_id, "initiative.handoff_action.v1", result, ts)
        return result, 3 if action == "cancel" else 0


_PENDING_STATES = ("intent_committed", "child_reserved", "launch_claimed", "unknown", "child_receipt_recorded")


def initiative_event_payload(raw: str | bytes) -> dict[str, Any]:
    """Malformed recorded history is a recovery hold, including on read-only export."""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, RecursionError) as exc:
        raise Refusal("stale_subject_ref", "Cannot read the original initiative event.", 3) from exc
    require(isinstance(payload, dict), "stale_subject_ref", "Invalid initiative event payload.", 3)
    return payload


def event_plan_bindings(
    db: sqlite3.Connection, handoffs: list[dict[str, Any]],
) -> dict[int, tuple[int, str]]:
    """Match each selected handoff to its own intent and the last plan preceding it."""
    if not handoffs:
        return {}
    selected = {}
    for handoff in handoffs:
        seq = handoff.get("created_seq")
        require(type(seq) is int and seq > 0, "stale_subject_ref", "Missing or invalid handoff creation sequence.", 3)
        require(seq not in selected, "stale_subject_ref", "Duplicate handoff creation sequence.", 3)
        selected[seq] = handoff
    history = {}
    latest_plan = None
    plans = {r["plan_revision"]: r["effective_plan_digest"] for r in
             db.execute("SELECT plan_revision, effective_plan_digest FROM plan_revision")}
    for row in db.execute(
        "SELECT seq, operation_id, kind, payload_json FROM event WHERE seq<=? ORDER BY seq", (max(selected),),
    ):
        if row["kind"] in {"initiative.admit.v1", "initiative.approve.v1", "initiative.supersede.v1"}:
            latest_plan = row["payload_json"]
        intent = selected.get(row["seq"])
        if intent is None:
            continue
        payload = initiative_event_payload(row["payload_json"])
        require(row["kind"] == "initiative.advance.intent.v1"
                and row["operation_id"] == intent["command_id"]
                and payload.get("step") == handoff_step(intent)
                and all(payload.get(k) == intent[k] for k in (
                    "handoff_id", "story_id", "obligation_id", "role", "purpose",
                )), "stale_subject_ref", "Creation event does not match the selected handoff.", 3)
        require(latest_plan is not None, "stale_subject_ref", "No plan preceded the selected handoff.", 3)
        plan = initiative_event_payload(latest_plan)
        revision = plan.get("plan_revision")
        require(type(revision) is int and revision > 0, "stale_subject_ref",
                "Invalid plan revision in the original initiative event.", 3)
        require(revision in plans and plan.get("effective_plan_digest") == plans[revision],
                "stale_subject_ref", "Cannot prove the selected handoff's original plan revision.", 3)
        history[row["seq"]] = (revision, plans[revision])
    require(history.keys() == selected.keys(), "stale_subject_ref",
            "The original handoff has no recorded creation event.", 3)
    return history


def handoff_step(row: dict[str, Any] | sqlite3.Row) -> str:
    """Selection filters native SQLite rows. Export reads materialized dictionaries."""
    try:
        request = json.loads(row["request_json"])
    except (IndexError, KeyError, TypeError, ValueError, RecursionError) as exc:
        raise Refusal("invalid_handoff", "Cannot read the original handoff request.", 3) from exc
    step = request.get("step") if isinstance(request, dict) else None
    require(isinstance(step, str) and step in _VALID_STEPS, "invalid_handoff", "Missing native step.", 3)
    return step


def _recovery_plan_key(meta: dict[str, Any]) -> tuple[str, int]:
    """Capture the same subject and revision at selection and at each write."""
    digest, revision = meta.get("active_effective_digest"), meta.get("active_revision")
    require(isinstance(digest, str) and digest and type(revision) is int and revision > 0,
            "stale_subject_ref", "Active initiative plan metadata is incomplete.", 3)
    return digest, revision


def resume_initiative(
    journal: InitiativeJournal, *,
    probe_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    step: str | None = None,
    story_id: str | None = None,
    revision: int | None = None,
    handoff_id: str | None = None,
    expected_subject_ref: str | None = None,
) -> dict[str, Any]:
    """Reconcile the selected native handoff, or all pending work when unfiltered."""
    promoted: list[str] = []
    held_unknown: list[str] = []
    already_settled: list[str] = []
    scoped = any(v is not None for v in (step, story_id, revision, handoff_id))
    require(step is None or step in _VALID_STEPS, "stage_mismatch", "Select a native handoff stage.", 3)
    with journal._read_transaction():
        if scoped or expected_subject_ref is not None:
            _, meta = journal._active_plan_locked()
            selected_plan = _recovery_plan_key(meta)
            require(expected_subject_ref is None or selected_plan[0] == expected_subject_ref,
                    "stale_subject_ref", "Native plan changed since workspace inspection.", 3)
        if scoped:
            rows = [
                dict(row) for row in journal.db.execute("SELECT * FROM handoff ORDER BY created_seq")
                if (handoff_id is None or row["handoff_id"] == handoff_id)
                and (story_id is None or row["story_id"] == story_id)
                and (step is None or handoff_step(row) == step)
            ]
            origins = event_plan_bindings(journal.db, rows)
            if revision is not None:
                rows = [row for row in rows
                        if (row["story_revision"] or origins[row["created_seq"]][0]) == revision]
            require(rows, "stale_subject_ref", "No native handoff matches all supplied selectors.", 3)
            candidates = [row for row in rows if row["dispatch_state"] in _PENDING_STATES]
            if not candidates:
                already_settled.extend(row["handoff_id"] for row in rows
                                       if row["dispatch_state"] in ("confirmed", "not_sent"))
            require(len(candidates) <= 1, "ambiguous_handoff",
                    "Several pending handoffs match. Use --handoff-id from workspace inspect.", 3)
        else:
            candidates = [dict(row) for row in journal.db.execute(
                "SELECT * FROM handoff WHERE dispatch_state IN (?, ?, ?, ?, ?) ORDER BY created_seq", _PENDING_STATES,
            )]

    for cand in candidates:
        hid = cand["handoff_id"]
        with journal._write_transaction():
            if scoped or expected_subject_ref is not None:
                _, current = journal._active_plan_locked()
                require(_recovery_plan_key(current) == selected_plan,
                        "stale_subject_ref", "Native plan changed before handoff reconciliation.", 3)
            hrow = journal.db.execute("SELECT * FROM handoff WHERE handoff_id=?", (hid,)).fetchone()
            if hrow is None or hrow["dispatch_state"] in ("confirmed", "not_sent"):
                already_settled.append(hid)
                continue
            ds = hrow["dispatch_state"]
            if ds == "child_receipt_recorded" and hrow["receipt_sha256"]:
                if hrow["story_id"] is not None and hrow["story_revision"] is not None:
                    brow = journal.db.execute("SELECT * FROM child_binding WHERE story_id=? AND story_revision=?",
                                              (hrow["story_id"], hrow["story_revision"])).fetchone()
                    if brow is not None:
                        verify_child_journal(dict(brow))
                arow = journal.db.execute("SELECT content FROM artifact WHERE sha256=?", (hrow["receipt_sha256"],)).fetchone()
                if arow is not None:
                    try:
                        receipt = json.loads(bytes(arow["content"]).decode())
                        prov = _validate_receipt_binding(journal, hrow, json.loads(hrow["request_json"]), receipt, hrow["receipt_sha256"])
                        _promote_receipt_locked(journal, command_id=f"resume-promote-{hid}-{hrow['updated_seq']}", handoff_id=hid,
                                                receipt=receipt, receipt_sha=hrow["receipt_sha256"], prov_info=prov, ts=now())
                        promoted.append(hid)
                        continue
                    except (Refusal, ValueError, TypeError):
                        held_unknown.append(hid)
                        continue

            probed = probe_fn(dict(hrow)) if probe_fn is not None else None
            if isinstance(probed, dict) and probed.get("not_sent") is True and probed.get("status") == "not_sent":
                new_seq, ts = _bump_seq(journal)
                journal.db.execute("UPDATE handoff SET state='failed', dispatch_state='not_sent', updated_seq=? WHERE handoff_id=?", (new_seq, hid))
                journal.db.execute("UPDATE budget_ledger SET status='released', reason='not_sent' WHERE handoff_id=?", (hid,))
                if hrow["story_id"] is not None and hrow["story_revision"] is not None:
                    journal.db.execute("UPDATE child_binding SET state='not_sent' WHERE story_id=? AND story_revision=?", (hrow["story_id"], hrow["story_revision"]))
                journal.db.execute("DELETE FROM writer_lock WHERE handoff_id=?", (hid,))
                _append_event(journal, new_seq, f"resume-not-sent-{hid}-{new_seq}", "initiative.resume_not_sent.v1", {"handoff_id": hid}, ts)
                already_settled.append(hid)
                continue
            if isinstance(probed, dict) and isinstance(probed.get("receipt"), dict):
                try:
                    receipt = probed["receipt"]
                    rsha = sha(receipt)
                    prov = _validate_receipt_binding(journal, hrow, json.loads(hrow["request_json"]), receipt, rsha)
                    _promote_receipt_locked(journal, command_id=f"resume-probe-{hid}-{hrow['updated_seq']}", handoff_id=hid,
                                            receipt=receipt, receipt_sha=rsha, prov_info=prov, ts=now())
                    promoted.append(hid)
                    continue
                except (Refusal, ValueError, TypeError):
                    held_unknown.append(hid)
                    continue
                continue

            if ds != "unknown":
                new_seq, ts = _bump_seq(journal)
                journal.db.execute("UPDATE handoff SET dispatch_state='unknown', updated_seq=? WHERE handoff_id=?", (new_seq, hid))
                journal.db.execute("UPDATE budget_ledger SET status='unknown', reason='resume_unverified' WHERE handoff_id=?", (hid,))
                _append_event(journal, new_seq, f"resume-hold-{hid}-{new_seq}", "initiative.resume_held.v1", {"handoff_id": hid, "prior_state": ds}, ts)
            held_unknown.append(hid)

    return {"promoted": promoted, "held_unknown": held_unknown, "already_settled": already_settled, "status": journal.status_summary()}


def commit_supersede(
    journal: InitiativeJournal, *, command_id: str, expected_seq: int, change_request: dict[str, Any],
    decision_digest: str, reason: str, new_story_ids: list[str] | None = None,
    parent_revision_digest: str | None = None,
) -> dict[str, Any]:
    """Atomically commit a superseding plan revision while preserving prior revisions and usage."""
    ident(command_id, "command_id")
    _require_seq(expected_seq)
    require(type(change_request) is dict, "invalid_contract", "change_request must be a JSON object.", 2)
    _require_hex64(decision_digest, "decision_digest")
    string(reason, "reason")
    if parent_revision_digest is not None:
        _require_hex64(parent_revision_digest, "parent_revision_digest")
    payload_digest = sha({
        "kind": "initiative.supersede_commit.v1", "expected_seq": expected_seq,
        "change_request": change_request, "decision_digest": decision_digest,
        "reason": reason, "new_story_ids": list(new_story_ids or ()),
        "parent_revision_digest": parent_revision_digest,
    })
    with journal._write_transaction():
        replayed = journal._replay_operation(command_id, payload_digest)
        if replayed is not None:
            return replayed
        require(initiative_starts_enabled(), "initiative_disabled", f"Initiative supersede is disabled via {INITIATIVE_DISABLED_ENV}.", 3)
        plan, meta = journal._active_plan_locked()
        active_rev_digest = meta["active_revision_digest"]
        target_parent = parent_revision_digest if parent_revision_digest is not None else active_rev_digest
        require(expected_seq == meta["seq"], "stale_sequence", f"Expected sequence {expected_seq}, current sequence is {meta['seq']}.", 3)
        dedup = journal.db.execute(
            "SELECT payload_json FROM event WHERE kind='initiative.supersede.v1' "
            "AND json_extract(payload_json, '$.decision_digest')=? "
            "AND (json_extract(payload_json, '$.parent_revision_digest')=? "
            "OR json_extract(payload_json, '$.revision_digest')=?) LIMIT 1",
            (decision_digest, target_parent, active_rev_digest),
        ).fetchone()
        if dedup is not None:
            return dict(json.loads(dedup["payload_json"]), committed=True, deduplicated=True, replayed=False)
        parent_rev_digest = active_rev_digest

        lock = journal.db.execute("SELECT handoff_id FROM writer_lock WHERE id=1").fetchone()
        require(lock is None, "supersede_held", f"Cannot supersede while writer lock is held by {lock['handoff_id'] if lock else ''}.", 3)
        unk = journal.db.execute("SELECT handoff_id FROM handoff WHERE dispatch_state='unknown' OR state='running' LIMIT 1").fetchone()
        require(unk is None, "supersede_held", f"Cannot supersede while handoff {unk['handoff_id'] if unk else ''} has unresolved effects.", 3)
        used, reserved, unknown_usage = journal._budget_usage()
        require(not unknown_usage, "supersede_held", "Cannot supersede while handoff usage is unknown.", 3)

        ev_by_ob: dict[str, list[dict[str, Any]]] = {}
        for er in journal.db.execute("SELECT obligation_id, outcome, receipt_sha256 FROM evidence").fetchall():
            ev_by_ob.setdefault(er["obligation_id"], []).append(dict(er))
        blast = preview_supersede(plan, change_request, existing_state={
            "evidence_by_obligation": ev_by_ob, "used_handoffs": used,
            "reserved_handoffs": reserved, "unknown_usage": unknown_usage,
        })
        new_max = change_request.get("max_handoffs", (plan.get("limits") or {}).get("max_handoffs"))
        require(not (type(new_max) is int and new_max < used + reserved), "supersede_held",
                f"Proposed max_handoffs ({new_max}) is below consumed+reserved usage ({used + reserved}).", 3)

        updated = copy.deepcopy(plan)
        new_revision, new_seq, ts = meta["active_revision"] + 1, meta["seq"] + 1, now()
        updated["plan_revision"], updated["parent_revision_digest"] = new_revision, parent_rev_digest
        if change_request.get("base_commit"):
            updated["source"]["base_commit"] = _require_commit(change_request["base_commit"], "change_request.base_commit")
        if "max_handoffs" in change_request and (change_request["max_handoffs"] is None or type(change_request["max_handoffs"]) is int):
            updated["limits"]["max_handoffs"] = change_request["max_handoffs"]

        affected_stories = set(blast["affected_story_ids"])
        for st in updated.get("stories", ()):
            if st["story_id"] in affected_stories:
                st["story_revision"] = int(st["story_revision"]) + 1
        updated = with_computed_digests(updated)
        new_eff = effective_plan_digest(updated)
        prev_eff = meta["active_effective_digest"]
        eff_changed = new_eff != prev_eff
        approvals = updated.setdefault("approvals", {"behavior": None, "implementation": None, "baseline": None, "child_approvals": {}})
        rebind = set(blast["approvals_to_rebind"])
        for k in ("baseline", "behavior", "implementation"):
            if f"approvals.{k}" in rebind or eff_changed:
                approvals[k] = None
                journal.db.execute(
                    "UPDATE approval_history SET status='superseded' WHERE status='active' AND kind=? AND target_digest=?",
                    (k, prev_eff),
                )
        if isinstance(approvals.get("child_approvals"), dict):
            for sid in affected_stories:
                approvals["child_approvals"].pop(sid, None)
                journal.db.execute(
                    "UPDATE approval_history SET status='superseded' "
                    "WHERE status='active' AND kind IN ('child_behavior', 'child_implementation') AND scope=?",
                    (f"story:{sid}",),
                )
        if isinstance(updated.get("history"), dict):
            updated["history"].update(
                recorded_at=ts, change_summary=reason,
                carried_obligations=list(blast["carried_obligations"]),
                invalidated_evidence=list(blast["invalidated_evidence"]),
            )

        updated = with_computed_digests(updated)
        new_eff, new_rev_digest = effective_plan_digest(updated), revision_digest(updated)
        remaining_active = [dict(r) for r in journal.db.execute(
            "SELECT kind, scope, target_digest, status FROM approval_history WHERE status='active'"
        ).fetchall()]
        missing_after = _missing_authority(updated, new_eff, remaining_active)
        result = {
            "command_id": command_id, "initiative_id": meta["initiative_id"], "plan_revision": new_revision,
            "parent_revision_digest": parent_rev_digest, "effective_plan_digest": new_eff, "revision_digest": new_rev_digest,
            "decision_digest": decision_digest, "reason": reason,
            "affected_story_ids": blast["affected_story_ids"], "carried_obligations": blast["carried_obligations"],
            "preserved_evidence": blast["preserved_evidence"], "invalidated_evidence": blast["invalidated_evidence"],
            "approvals_to_rebind": blast["approvals_to_rebind"], "remaining_allowances": blast["remaining_allowances"],
            "new_story_ids": list(new_story_ids or ()), "committed": True, "deduplicated": False, "seq": new_seq, "replayed": False,
        }
        result["summary_markdown"] = render_summary_markdown(updated, status={
            "initiative_id": meta["initiative_id"], "plan_revision": new_revision, "journal_sequence": new_seq,
            "state": "awaiting_approval" if missing_after else "ready", "missing_authority": missing_after,
            "active_effective_digest": new_eff, "active_revision_digest": new_rev_digest,
        })
        journal.db.execute("INSERT INTO plan_revision VALUES (?, ?, ?, ?, ?, ?)",
                           (new_revision, parent_rev_digest, new_eff, new_rev_digest, canonical(updated).decode(), ts))
        journal.db.execute("UPDATE initiative_meta SET active_revision=?, active_effective_digest=?, active_revision_digest=?, seq=? WHERE id=1",
                           (new_revision, new_eff, new_rev_digest, new_seq))
        journal.db.execute("INSERT INTO operation VALUES (?, 'initiative.supersede.v1', ?, ?, ?, ?)",
                           (command_id, payload_digest, canonical(result).decode(), new_seq, ts))
        _append_event(journal, new_seq, command_id, "initiative.supersede.v1", {
            "initiative_id": meta["initiative_id"], "plan_revision": new_revision,
            "parent_revision_digest": parent_rev_digest, "effective_plan_digest": new_eff,
            "revision_digest": new_rev_digest, "decision_digest": decision_digest, "reason": reason,
            "affected_story_ids": blast["affected_story_ids"], "carried_obligations": blast["carried_obligations"],
            "invalidated_evidence": blast["invalidated_evidence"],
        }, ts)
        return result


__all__ = [
    "CHILD_JOURNAL_DIRNAME", "InjectedCrash", "advance_initiative", "commit_supersede",
    "handoff_action", "pin_child_identity", "record_initiative_receipt", "resume_initiative",
    "verify_child_journal",
]
