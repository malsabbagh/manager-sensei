"""Command-specific recovery at the installed Manager boundary."""
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
import json
import signal
import sqlite3
from threading import Barrier
from contextlib import closing, redirect_stdout
from unittest.mock import patch

import qualify_transfer
import test_manager
from manager_sensei import cli, native
from manager_sensei.core import Journal, Refusal, sha as hash_json
import test_pilot
from test_native import CLI, pilot, save


class HandoffControls(CLI):
    def setUp(self):
        super().setUp()
        self.make_product()
        self.init(pilot(str(self.repo), self.base))
        self.settings = self.freeze_qa("baseline")
        test_pilot.InstalledPilot.instrument(self)
        self.request = save(self.root / "settings.json", self.settings)
        self.args = ["submit", "--task-id", "qualify", "--task-revision", "1",
                     "--command-id", "submit", "--handoff-operation-id", "qa-once",
                     "--expected-revision", "1", "--input", self.request]

    def interrupt(self):
        self.env["PILOT_LOSE_ACK"] = "qa-sensei"
        try:
            self.call([*self.manager, *self.args, "--db", self.db], expected=-signal.SIGKILL)
        finally:
            self.env.pop("PILOT_LOSE_ACK")
        return self.cli("status")["data"]

    def follow(self, action, command, revision, *, handoff="qa-once", submission="submit", expected=0):
        return self.cli("handoff", "--action", action, "--command-id", command,
                        "--handoff-operation-id", handoff, "--submission-id", submission,
                        "--expected-revision", revision, expected=expected)

    def test_cancel_does_not_clear_uncertainty_and_reconciliation_never_relaunches(self):
        pending = self.interrupt()
        before = self.calls.read_bytes()
        seen = self.follow("observe", "inspect", pending["revision"])["data"]
        self.assertTrue(seen["unresolved"])
        self.assertEqual(seen["effects"], "unknown")
        self.assertIsNone(seen["native_run_id"])
        self.assertIsNone(seen["receipt_sha256"])
        self.assertEqual(seen["request_sha256"], self.cli(*self.args)["data"]["request_sha256"])
        cancel = self.follow("cancel", "stop", seen["revision"], expected=3)["data"]
        self.assertEqual(cancel["outcome"], "cancellation_unsupported")
        self.assertFalse(cancel["cancellation_confirmed"])
        self.assertEqual(self.calls.read_bytes(), before)
        held = self.cli("gate", expected=3)["data"]
        self.assertEqual(held["unresolved_operations"], pending["unresolved_operations"])
        self.assertEqual(held["handoffs_used"], 1)
        self.assertEqual(held["limits"], pending["limits"])
        self.assertEqual(held["usage"], pending["usage"])

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.map(lambda _: self.follow("reconcile", "readback", held["revision"]), range(2))
        self.assertEqual(a, b)
        self.assertEqual(a["data"]["outcome"], "reconciliation_requested")
        recovered = self.cli("status")["data"]
        self.assertEqual(self.task(recovered, "qualify")["state"], "passed")
        self.assertEqual(recovered["unresolved_operations"], [])
        self.assertEqual(recovered["handoffs_used"], 1)
        self.assertEqual(recovered["limits"], pending["limits"])
        self.assertFalse(recovered["complete"])
        history = self.cli("events")
        calls = self.calls.read_bytes()
        self.assertEqual(self.follow("observe", "inspect", 0)["data"], seen)
        self.assertEqual(self.follow("cancel", "stop", 0, expected=3)["data"], cancel)
        self.assertEqual(self.follow("reconcile", "readback", 0), a)
        self.assertEqual(self.calls.read_bytes(), calls)
        self.assertEqual(self.cli("events"), history)
        self.assertEqual(self.cli("status")["data"], recovered)
        observed = self.follow("observe", "after", recovered["revision"])["data"]
        self.assertFalse(observed["unresolved"])
        self.assertEqual(observed["effects"], "confirmed")
        self.assertIsNone(observed["native_run_id"])  # a bundle path is not a native run ID
        self.assertEqual(len(observed["receipt_sha256"]), 64)
        argv = [json.loads(line) for line in calls.splitlines()]
        for operation in ("run", "export", "verify-export", "gate"):
            self.assertEqual(sum(tool == "qa-sensei" and args[0] == operation for tool, args in argv), 1)
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")

    def test_id_conflicts_and_changed_acknowledgements_cannot_observe_another_operation(self):
        self.cli(*self.args)
        before = self.cli("status")["data"]
        calls = self.calls.read_bytes()
        observed = self.follow("observe", "inspect", before["revision"])["data"]
        self.assertEqual(observed["handoff_operation_id"], "qa-once")
        self.assertEqual(observed["submission_id"], "submit")
        after = self.cli("status")["data"]
        for action, key, rev, extra, code in (
            ("cancel", "inspect", 0, {}, "operation_conflict"),
            ("observe", "inspect", 0, {"handoff": "changed"}, "operation_conflict"),
            ("observe", "inspect", 0, {"submission": "changed"}, "operation_conflict"),
            ("observe", "late", 1, {}, "revision_conflict"),
            ("observe", "new", after["revision"], {"handoff": "changed"}, "handoff_mismatch"),
            ("reconcile", "qa-once", after["revision"], {}, "operation_conflict"),
            ("reconcile", "capture.claim", after["revision"], {}, "reserved_operation"),
        ):
            with self.subTest(key=key, action=action, extra=extra):
                self.assertEqual(self.follow(action, key, rev, **extra, expected=3)["error"]["code"], code)
        self.assertEqual(self.cli("status")["data"], after)
        with closing(sqlite3.connect(self.db)) as db, db:
            old, = db.execute("SELECT result FROM operation WHERE id='inspect'").fetchone()
            fake = json.loads(old) | {"cancellation_confirmed": True}
            db.execute("UPDATE operation SET result=? WHERE id='inspect'",
                       (json.dumps(fake, separators=(",", ":"), sort_keys=True),))
        refusal = self.follow("observe", "inspect", 0, expected=3)
        self.assertEqual(refusal["error"]["code"], "operation_evidence_mismatch")
        self.assertEqual(self.calls.read_bytes(), calls)


    def test_no_run_id_is_not_a_statement_about_effects(self):
        # The read-only Code owner explicitly refuses a missing handoff.
        # There is no provider request or candidate in this control.
        missing = self.root / "absent.db"
        reply = json.loads(self.call(["code-sensei", "--state-dir", self.root / "empty", "--json",
                                     "manager-handoff", "freeze", "--run-id", "00000000-0000-4000-8000-000000000018",
                                     "--journal", missing, "--operation-id", "absent"], expected=3))
        self.assertIsNone(reply["run_id"])
        self.assertEqual(reply["errors"][0]["code"], "manager_evidence_unavailable")
        self.assertEqual(reply["errors"][0]["effect_outcome"], "not_sent")
        self.assertFalse(missing.exists())
        self.assertEqual(self.cli("status")["data"]["handoffs_used"], 0)

        # The other owner ran, but Manager lost the return and cannot yet say so.
        unknown = self.interrupt()
        observation = self.follow("observe", "read", unknown["revision"])["data"]
        self.assertIsNone(observation["native_run_id"])
        self.assertEqual(observation["effects"], "unknown")
        self.assertTrue(observation["unresolved"])
        self.assertEqual(self.cli("status")["data"]["handoffs_used"], 1)
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")

    def test_read_snapshot_never_commits_an_incidental_write(self):
        with closing(Journal(self.db)) as journal:
            for fails in (False, True):
                with self.subTest(fails=fails):
                    try:
                        with journal._read_transaction():
                            journal.db.execute("INSERT INTO artifact VALUES (?, ?)", ("sentinel-" + str(fails), b"test"))
                            if fails:
                                raise RuntimeError("original read error")
                    except RuntimeError as exc:
                        self.assertTrue(fails)
                        self.assertEqual(str(exc), "original read error")
                    else:
                        self.assertFalse(fails)
                    self.assertFalse(journal.db.in_transaction)
                    self.assertEqual(journal.db.execute("SELECT count(*) FROM artifact").fetchone()[0], 0)

    def test_failed_settlement_write_preserves_reconciliation_acknowledgement(self):
        pending = self.interrupt()
        # The child has completed. Let the follow-up commit and fail only the
        # subsequent settlement transaction in this disposable test journal.
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TRIGGER hold_settlement BEFORE INSERT ON event "
                       "WHEN NEW.kind='native_receipt.v1' BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        refused = self.follow("reconcile", "inspect", pending["revision"], expected=4)
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["error"]["code"], "reconciliation_io_failed")
        self.assertIn("saved the reconciliation request", refused["error"]["message"])
        self.assertNotIn("fixture", refused["error"]["message"])
        before = self.calls.read_bytes()
        retry = self.follow("reconcile", "inspect", pending["revision"])["data"]
        self.assertEqual(retry["outcome"], "reconciliation_requested")
        self.assertTrue(retry["unresolved"])
        self.assertEqual(before, self.calls.read_bytes())
        held = self.cli("status")["data"]
        self.assertEqual(held["unresolved_operations"], pending["unresolved_operations"])
        self.assertEqual(held["revision"], pending["revision"] + 1)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DROP TRIGGER hold_settlement")
        self.follow("reconcile", "recover", held["revision"])
        after = self.cli("status")["data"]
        self.assertEqual(self.task(after, "qualify")["state"], "passed")
        self.assertEqual(after["handoffs_used"], 1)
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")

    def test_post_commit_refusal_and_malformed_observation_are_distinct(self):
        pending = self.interrupt()
        for key, fault, code, expected in (
            ("held", Refusal("operation_conflict", "Retain the original operation.", 3), "operation_conflict", 3),
            ("shape", KeyError("private detail"), "reconciliation_invalid", 2),
        ):
            with self.subTest(key=key):
                revision = self.cli("status")["data"]["revision"]
                stream = StringIO()
                with patch.object(native, "collect", side_effect=fault), redirect_stdout(stream):
                    rc = cli.main(["handoff", "--action", "reconcile", "--db", str(self.db),
                                   "--command-id", key, "--submission-id", "submit",
                                   "--handoff-operation-id", "qa-once", "--expected-revision", str(revision)])
                self.assertEqual(rc, expected)
                result = json.loads(stream.getvalue())
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"]["code"], code)
                self.assertIn("saved the reconciliation request", result["error"]["message"])
                self.assertNotIn("private detail", stream.getvalue())
                replay = self.follow("reconcile", key, revision)["data"]
                self.assertEqual(replay["outcome"], "reconciliation_requested")
                self.assertEqual(self.cli("status")["data"]["unresolved_operations"],
                                 pending["unresolved_operations"])

    def test_two_absent_reads_recheck_in_the_write_transaction(self):
        pending = self.interrupt()
        readers = Barrier(2, timeout=10)
        before = self.calls.read_bytes()

        def contender(_):
            with closing(Journal(self.db)) as journal:
                read = journal._prior_followup
                seen = []

                def inspect(request):
                    result = read(request)
                    seen.append(result is not None)
                    if len(seen) == 1:
                        readers.wait()
                    return result

                journal._prior_followup = inspect
                ack, original = journal.handoff_command("race", "submit", "qa-once",
                                                        pending["revision"], "reconcile")
                return ack, original is not None, seen

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.map(contender, range(2))
        self.assertEqual(a[0], b[0])
        self.assertEqual(sorted([a[1:], b[1:]]), [(False, [False, True]), (True, [False, False])])
        self.assertEqual(self.follow("reconcile", "race", pending["revision"])["data"], a[0])
        self.assertEqual(before, self.calls.read_bytes())
        self.assertEqual(self.cli("status")["data"]["revision"], pending["revision"] + 1)

    def test_observation_replay_checks_the_original_evidence_even_alongside_another_writer(self):
        submit = self.cli(*self.args)["data"]
        now = self.cli("status")["data"]
        ack = self.follow("observe", "inspect", now["revision"])
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                self.assertEqual(self.follow("observe", "inspect", 0), ack)
            finally:
                db.rollback()
            db.execute("DELETE FROM artifact WHERE sha256=?", (submit["request_sha256"],))
            db.commit()
        refused = self.follow("observe", "inspect", 0, expected=3)
        self.assertEqual(refused["error"]["code"], "artifact_integrity")


class KeyedControls(qualify_transfer.TransferFixture):
    def test_code_id_and_effects_survive_cancel_and_a_pending_inspection(self):
        self.prepare()
        before = self.cli("status")["data"]
        first = self.cli("submit", "--task-id", "implement", "--task-revision", "1",
                         "--command-id", "implement-once", "--handoff-operation-id", "op-implement",
                         "--expected-revision", before["revision"],
                         "--input", save(self.root / "implementation.json", self.settings))["data"]
        calls = self.calls.read_bytes()
        for action in ("observe", "cancel", "reconcile"):
            revision = self.cli("status")["data"]["revision"]
            result = self.cli("handoff", "--action", action, "--command-id", "check-" + action,
                              "--handoff-operation-id", "op-implement", "--submission-id", "implement-once",
                              "--expected-revision", revision, expected=3 if action == "cancel" else 0)["data"]
            self.assertEqual(result["handoff_sha256"], first["handoff_sha256"])
            self.assertEqual(result["native_run_id"], self.run)
            self.assertEqual(result["effects"], "confirmed")
            self.assertTrue(result["unresolved"])
            pending = self.cli("status")["data"]["unresolved_operations"]
            self.assertEqual([op["operation_id"] for op in pending], ["op-implement"])
            self.assertFalse(result["cancellation_confirmed"])
        after = self.cli("gate", expected=3)["data"]
        self.assertEqual(self.task(after, "implement")["next_action"], "awaiting_independent_review")
        self.assertEqual(after["handoffs_used"], before["handoffs_used"] + 1)
        self.assertEqual(len(self.provider_calls.read_bytes().splitlines()), 1)
        self.assertEqual(self.calls.read_bytes(), calls)


class RecordControls(CLI):
    def test_record_replay_after_response_loss_preserves_the_same_operator_bytes(self):
        # This public operator command can retain evidence but cannot pass a native gate.
        plan = test_manager.approved_plan()
        self.cli("init", "--plan", save(self.root / "operator.json", plan), "--operation-id", "init")
        self.cli("claim", "--task-id", "qualify", "--operation-id", "handoff-qualify", "--expected-revision", 1)
        self.plan = plan
        receipt = test_manager.ManagerTests.receipt(self, "qualify")
        path = save(self.root / "receipt.json", receipt)
        args = ["record", "--receipt", path, "--operation-id", "ingest", "--expected-revision", "2"]
        self.call([*self.manager, *args, "--db", self.db])  # deliberately lose the response
        original = self.db.read_bytes()
        status = self.cli("status")["data"]
        self.assertEqual(status["handoffs_used"], 1)
        self.assertEqual(status["revision"], 3)
        self.assertEqual(self.task(status, "qualify")["receipt"], receipt)
        self.assertEqual(self.cli(*args)["data"]["receipt_digest"], hash_json(receipt))
        save(self.root / "receipt.json", receipt | {"reason": "different"})
        self.assertEqual(self.cli(*args, expected=3)["error"]["code"], "operation_conflict")
        self.assertEqual(self.cli("record", "--receipt", path, "--operation-id", "conflicting",
                                  "--expected-revision", 3, expected=3)["error"]["code"], "handoff_mismatch")
        self.assertEqual(self.db.read_bytes(), original)
        self.assertEqual(self.cli("status")["data"], status)
