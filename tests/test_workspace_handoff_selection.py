"""Exact selection across approval changes and historical checkpoint exports."""
from __future__ import annotations

from contextlib import closing, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from manager_sensei import workspace_adapter
from manager_sensei.cli import main
from manager_sensei.core import Refusal, canonical
from manager_sensei.initiative_exec import (
    advance_initiative, commit_supersede, event_plan_bindings, handoff_step, record_initiative_receipt, resume_initiative,
)
from manager_sensei.initiative_plan import derive_story_native_plan
from manager_sensei.initiative_store import InitiativeJournal
from manager_sensei.workspace_adapter import (
    bind_manager_run, inspect_manager_run, resume_manager_run, sync_manager_exports,
)
from test_initiative_execution import _admit_notes
from test_workspace_manager_binding import COMMIT_O, _ready_journal, _story_rcpt


class HandoffSelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.db = Path(tmp) / "native.sqlite"
        self.root = Path(tmp) / "exports"

    def bind(self):
        result = bind_manager_run(
            self.root, repository_id="github:malsabbagh/notes-demo",
            native_run_id="select", journal_path=self.db, adopt=True,
        )
        self.ns = result["run_namespace"]

    def story(self):
        journal, seq, _ = _ready_journal(self.db)
        self.addCleanup(journal.close)
        s = advance_initiative(journal, command_id="story", expected_seq=seq,
                               handoff_id="H-story", step="story", story_id="S1", resolved_base_commit=COMMIT_O)
        receipt = record_initiative_receipt(journal, command_id="settle", expected_seq=s["seq"],
                                             handoff_id="H-story", receipt=_story_rcpt("H-story"))
        return journal, receipt["seq"]

    def test_pending_baseline_is_probed_and_held_without_a_receipt(self):
        journal, _, _ = _admit_notes(self.db)
        self.addCleanup(journal.close)
        advance_initiative(journal, command_id="baseline", expected_seq=1, handoff_id="H-base", step="baseline")
        self.bind()
        probes = []
        result = resume_manager_run(self.root, self.ns, stage_id="initiative:baseline", revision=1,
                                    probe_fn=lambda r: probes.append(r["handoff_id"]))
        self.assertEqual(probes, ["H-base"])
        self.assertEqual(result["native_resume"]["held_unknown"], ["H-base"])
        self.assertEqual(result["native_resume"]["already_settled"], [])

    def test_pending_obligation_retains_original_plan_after_another_approval(self):
        journal, seq = self.story()
        ack = advance_initiative(
            journal, command_id="review", expected_seq=seq, handoff_id="H-review",
            step="obligation", obligation_id="OB-S1-review", resolved_base_commit=COMMIT_O,
        )
        self.bind()
        select = dict(stage_id="initiative:obligation", story_id="S1")
        before = inspect_manager_run(self.root, self.ns, **select)["checkpoints"][0]
        plan, meta = journal._active_plan_locked()
        digest = derive_story_native_plan(plan, "S2", COMMIT_O)["child_behavior_digest"]
        approved = journal.approve("other", ack["seq"], "child_behavior", "auth:child:2", "product-owner", digest,
                                   story_id="S2", resolved_base_commit=COMMIT_O)
        new_plan, current = journal.active_plan()
        self.assertEqual(current["active_revision"], meta["active_revision"] + 1)
        advance_initiative(journal, command_id="qa", expected_seq=approved["seq"], handoff_id="H-qa",
                           step="obligation", obligation_id="OB-S1-qa", resolved_base_commit=COMMIT_O)
        sync_manager_exports(self.root, self.ns)
        rows = inspect_manager_run(self.root, self.ns, **select)["checkpoints"]
        inputs = {row["native_operation_id"]: row["input_refs"][0]["sha256"] for row in rows}
        for hid, original in (("H-review", plan), ("H-qa", new_plan)):
            self.assertEqual(inputs[hid], hashlib.sha256(canonical(original) + b"\n").hexdigest())
        self.assertNotEqual(inputs["H-review"], inputs["H-qa"])
        seen = []
        result = resume_manager_run(self.root, self.ns, **select, handoff_id="H-review",
                                    probe_fn=lambda row: seen.append(row["handoff_id"]))
        self.assertEqual((result["native_resume"]["held_unknown"], seen), (["H-review"], ["H-review"]))
        inspected = inspect_manager_run(self.root, self.ns, **select)["checkpoints"]
        after = next(row for row in inspected if row["native_operation_id"] == "H-review")
        for field in ("revision", "subject_ref", "input_refs"):
            self.assertEqual(after[field], before[field], field)

    def test_digest_only_change_between_selection_and_recovery_stops_before_probe(self):
        journal, seq = self.story()
        pending = advance_initiative(
            journal, command_id="review", expected_seq=seq, handoff_id="H-review",
            step="obligation", obligation_id="OB-S1-review", resolved_base_commit=COMMIT_O,
        )
        query = "SELECT dispatch_state, updated_seq FROM handoff WHERE handoff_id='H-review'"
        prior = tuple(journal.db.execute(query).fetchone())
        self.assertEqual(prior[1], pending["seq"])
        plan, current = journal.active_plan()
        original = current["active_effective_digest"]
        changed = dict(current, active_effective_digest="0" * 64)
        self.assertNotEqual(original, changed["active_effective_digest"])
        self.assertEqual(current["active_revision"], changed["active_revision"])
        missing = {key: value for key, value in current.items() if key != "active_effective_digest"}
        for before, after in ((current, changed), (current, missing), (missing, current)):
            with self.subTest(before=before.get("active_effective_digest"), after=after.get("active_effective_digest")):
                with patch.object(journal, "_active_plan_locked", side_effect=[(plan, before), (plan, after)]):
                    with self.assertRaises(Refusal) as refused:
                        resume_initiative(journal, handoff_id="H-review", expected_subject_ref=original, probe_fn=self.fail)
                self.assertEqual((refused.exception.code, refused.exception.exit_code), ("stale_subject_ref", 3))
                self.assertEqual(tuple(journal.db.execute(query).fetchone()), prior)

    def test_unusable_origin_is_distinct_from_duplicate_and_misdirected_events(self):
        journal, _ = self.story()
        rows = [dict(r) for r in journal.db.execute("SELECT * FROM handoff ORDER BY created_seq")]
        self.assertEqual(len(rows), 2)
        base, story = rows
        for selected, reason in (
            ([dict(base, created_seq=None)], "Missing or invalid handoff creation sequence"),
            ([dict(r, created_seq=None) for r in rows], "Missing or invalid handoff creation sequence"),
            ([dict(base, created_seq="unrecorded")], "Missing or invalid handoff creation sequence"),
            ([base, dict(story, created_seq=base["created_seq"])], "Duplicate handoff creation sequence"),
            ([dict(base, created_seq=story["created_seq"])], "Creation event does not match"),
            ([dict(base, command_id="other")], "Creation event does not match"),
            ([dict(base, created_seq=9999)], "no recorded creation event"),
        ):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(Refusal, reason) as refused:
                    event_plan_bindings(journal.db, selected)
                self.assertEqual((refused.exception.code, refused.exception.exit_code), ("stale_subject_ref", 3))

    def test_original_checkpoint_is_distinct_from_current_run_subject(self):
        journal, seq = self.story()
        self.bind()
        select = dict(stage_id="initiative:story", handoff_id="H-story")
        old = inspect_manager_run(self.root, self.ns, stage_id=select["stage_id"])["checkpoints"][0]
        first = resume_manager_run(self.root, self.ns, **select, expected_subject_ref=old["subject_ref"], probe_fn=self.fail)
        self.assertEqual(first["native_resume"]["already_settled"], ["H-story"])
        self.assertFalse(first["native_resume"]["held_unknown"])
        change = commit_supersede(journal, command_id="change", expected_seq=seq,
                                  change_request={"story_ids": ["S1"]}, decision_digest="2" * 64,
                                  reason="Fixture change after completion")
        self.assertTrue(change["committed"])
        stale_view = inspect_manager_run(self.root, self.ns)
        self.assertEqual(stale_view["subject_ref"], old["subject_ref"])
        self.assertEqual(stale_view["freshness"]["mode"], "last_seen_export")
        self.assertEqual(stale_view["next_safe_action"], "hold")
        self.assertEqual(stale_view["writer_eligibility"], "held_requires_reconcile")
        self.assertIs(stale_view["subject_stale"], True)
        self.assertIs(stale_view["native_locator_ok"], True)
        for guard in ({}, {"expected_subject_ref": old["subject_ref"]}):
            with self.assertRaises(Refusal) as stale:
                resume_manager_run(self.root, self.ns, **select, **guard)
            self.assertEqual((stale.exception.code, stale.exception.exit_code), ("stale_subject_ref", 3))
            self.assertIn("Native plan changed since workspace inspection", stale.exception.message)
        sync_manager_exports(self.root, self.ns)
        view = inspect_manager_run(self.root, self.ns, stage_id=select["stage_id"])
        self.assertIs(view["subject_stale"], False)
        self.assertEqual(view["freshness"]["mode"], "fresh_readback")
        self.assertNotEqual(old["subject_ref"], view["subject_ref"])
        self.assertEqual(view["checkpoints"][0]["subject_ref"], old["subject_ref"])
        with self.assertRaises(Refusal) as stale:
            resume_manager_run(self.root, self.ns, **select, expected_subject_ref=old["subject_ref"])
        self.assertEqual(stale.exception.code, "stale_subject_ref")
        for guard in ({}, {"expected_subject_ref": view["subject_ref"]}):
            ack = resume_manager_run(self.root, self.ns, **select, **guard, probe_fn=self.fail)
            self.assertEqual(ack["native_resume"]["already_settled"], ["H-story"])
            self.assertEqual(ack["native_resume"]["held_unknown"], [])
            self.assertEqual(ack["native_resume"]["promoted"], [])

    def test_malformed_history_refuses_sync_and_recovery_but_keeps_saved_export(self):
        journal, _, _ = _ready_journal(self.db)
        journal.close()
        self.bind()
        original = inspect_manager_run(self.root, self.ns)["checkpoints"]
        with closing(sqlite3.connect(self.db)) as conn:
            data = json.loads(conn.execute("SELECT payload_json FROM event WHERE seq=1").fetchone()[0])
        bad_revisions = tuple(json.dumps(dict(data, plan_revision=r)) for r in (True, False, 1.0))
        invalid = ("{", "[]", "null", "{}", b"{", b"\x80\xfe", b"null", *bad_revisions,
                   json.dumps(dict(data, effective_plan_digest="other")))
        for raw in invalid:
            with self.subTest(payload=raw):
                # Inject a read fault in a disposable connection. The native
                # append-only event table stays unchanged for every case.
                def broken_row(cursor, values):
                    row = sqlite3.Row(cursor, values)
                    if "payload_json" in row.keys() and row["kind"] == "initiative.admit.v1":
                        return dict(row, payload_json=raw)
                    return row

                open_reader = workspace_adapter._open_ro_sqlite

                def faulty_reader(path):
                    conn = open_reader(path)
                    conn.row_factory = broken_row
                    return conn

                with patch.object(workspace_adapter, "_open_ro_sqlite", faulty_reader):
                    with self.assertRaises(Refusal) as refused:
                        sync_manager_exports(self.root, self.ns)
                    self.assertEqual((refused.exception.code, refused.exception.exit_code),
                                     ("stale_subject_ref", 3))
                invalid_revision = raw in bad_revisions
                if invalid_revision:
                    self.assertIn("Invalid plan revision", refused.exception.message)
                owner = InitiativeJournal(self.db, create=False)
                try:
                    owner.db.row_factory = broken_row
                    with self.assertRaises(Refusal) as refused:
                        resume_initiative(owner, handoff_id="H-base", probe_fn=self.fail)
                    self.assertEqual((refused.exception.code, refused.exception.exit_code),
                                     ("stale_subject_ref", 3))
                    if invalid_revision:
                        self.assertIn("Invalid plan revision", refused.exception.message)
                finally:
                    owner.close()
                self.assertEqual(inspect_manager_run(self.root, self.ns)["checkpoints"], original)

    def test_missing_or_misdirected_creation_event_returns_cli_hold(self):
        self.story()
        self.bind()
        previous = inspect_manager_run(self.root, self.ns)["checkpoints"]
        self.assertEqual({r["native_operation_id"] for r in previous}, {"H-story", "H-base"})
        # Only the handoff pointer in this disposable fixture changes.
        # The admission event exists but cannot stand in for a handoff intent.
        for sequence in (1, 9999):
            con = sqlite3.connect(self.db)
            try:
                with con:
                    con.execute("UPDATE handoff SET created_seq=? WHERE handoff_id='H-base'", (sequence,))
            finally:
                con.close()
            for method, flags in (("sync", []), ("resume", ["--handoff-id", "H-base"])):
                with self.subTest(sequence=sequence, method=method):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        code = main(["workspace", method, "--sensei-dir", str(self.root),
                                     "--run-namespace", self.ns, *flags, "--json"])
                    self.assertEqual(code, 3)
                    error = json.loads(out.getvalue())["error"]
                    self.assertEqual(error["code"], "stale_subject_ref")
                    detail = "Creation event does not match" if sequence == 1 else "no recorded creation event"
                    self.assertIn(detail, error["message"])
                    self.assertEqual(inspect_manager_run(self.root, self.ns)["checkpoints"], previous)

    def test_no_handoff_needs_no_plan_history_lookup(self):
        j = InitiativeJournal(self.db, create=True)
        j.close()
        with patch("manager_sensei.workspace_adapter.event_plan_bindings",
                   side_effect=AssertionError("no handoff bindings needed")):
            self.bind()
            self.assertEqual(inspect_manager_run(self.root, self.ns)["checkpoints"], [])

    def test_missing_original_request_is_a_domain_refusal(self):
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.row_factory = sqlite3.Row
        missing_column = con.execute("SELECT 1 AS unrelated").fetchone()
        for row in ({}, missing_column, {"request_json": "["}, {"request_json": "null"}):
            with self.assertRaises(Refusal) as held:
                handoff_step(row)
            self.assertEqual(held.exception.code, "invalid_handoff")
