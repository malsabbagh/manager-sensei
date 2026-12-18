"""Public submission receipts across fresh installed Manager and QA processes."""
import hashlib
import json
import signal
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import test_pilot
from qualify_transfer import TransferFixture
from test_native import CLI, pilot, save


class InstalledSubmission(CLI):
    def setUp(self):
        super().setUp()
        self.make_product()
        self.init(pilot(str(self.repo), self.base))
        self.settings = self.freeze_qa("baseline")
        self.path = self.root / "submit.json"
        self.raw = (json.dumps(self.settings, indent=2) + "\n").encode()
        self.path.write_bytes(self.raw)

    def submit(self, command="submit-before", handoff="qualify-once", revision=1, version=1, expected=0):
        return self.cli("submit", "--task-id", "qualify", "--task-revision", version,
                        "--handoff-operation-id", handoff, "--command-id", command,
                        "--expected-revision", revision, "--input", self.path, expected=expected)

    def test_lost_response_replays_the_same_request_and_only_one_qa_run(self):
        first = self.submit()
        receipt = first["data"]
        self.assertEqual(receipt["command_id"], "submit-before")
        self.assertEqual(receipt["handoff_operation_id"], "qualify-once")
        self.assertEqual(receipt["task_revision"], 1)
        self.assertEqual(receipt["request_sha256"], hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(receipt["acknowledgement"], "reserved")
        report = self.cli("status")["data"]
        self.assertEqual(self.task(report, "qualify")["state"], "passed")
        self.assertEqual(report["handoffs_used"], 1)
        self.assertGreater(report["revision"], receipt["revision"])
        history = self.cli("events")
        restored = self.root / "request-copy.json"
        self.cli("export-artifact", "--sha256", receipt["request_sha256"], "--output", restored)
        self.assertEqual(restored.read_bytes(), self.raw)
        self.assertEqual(self.submit(revision=0), first)
        self.assertEqual(self.cli("status")["data"], report)
        self.assertEqual(self.cli("events"), history)
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")

    def test_valid_json_over_one_mib_is_rejected_before_reserving(self):
        before = self.cli("status")
        self.path.write_bytes(self.raw.ljust(1024 * 1024 + 1, b" "))
        self.assertEqual(self.submit(expected=2)["error"]["code"], "input_too_large")
        self.assertEqual(self.cli("status"), before)
        self.assertFalse((self.repo / ".qa-observations").exists())
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM artifact").fetchone(), (0,))

    def test_exact_replay_can_read_during_a_pending_write(self):
        first = self.submit()
        before = self.cli("events")
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                self.assertEqual(self.submit(), first)
            finally:
                db.rollback()
        self.assertEqual(self.cli("events"), before)
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")

    def test_an_inconsistent_original_reservation_is_not_an_acknowledgement(self):
        self.submit()
        before = self.cli("events")
        with closing(sqlite3.connect(self.db)) as db, db:
            value, = db.execute("SELECT result FROM operation WHERE id='qualify-once'").fetchone()
            altered = json.loads(value)
            altered["native"]["run_ref"] = "different"
            db.execute("UPDATE operation SET result=? WHERE id='qualify-once'",
                       (json.dumps(altered, separators=(",", ":"), sort_keys=True),))
        self.assertEqual(self.submit(expected=3)["error"]["code"], "operation_evidence_mismatch")
        self.assertEqual(self.cli("events"), before)
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")

    def test_changed_bytes_stale_revisions_and_new_claims_are_fenced(self):
        initial = self.cli("status")
        for args, reason in (({"version": 2}, "task_revision_conflict"), ({"revision": 0}, "revision_conflict"),
                             ({"command": "qualify-once"}, "operation_conflict")):
            with self.subTest(case=args):
                self.assertEqual(self.submit(**args, expected=3)["error"]["code"], reason)
        self.assertEqual(self.cli("status"), initial)
        self.assertFalse((self.repo / ".qa-observations").exists())
        with ThreadPoolExecutor(max_workers=2) as pool:
            receipts = list(pool.map(lambda _: self.submit(), range(2)))
        self.assertEqual(receipts[0], receipts[1])
        after = self.cli("status")["data"]
        # Vary exactly one identity at a time. An existing command must
        # match its bytes and handoff even when its old revision is stale.
        self.path.write_bytes(self.raw + b"\n")
        self.assertEqual(self.submit(expected=3)["error"]["code"], "operation_conflict")
        self.path.write_bytes(self.raw)
        self.assertEqual(self.submit(command="new", revision=after["revision"], expected=3)["error"]["code"],
                         "handoff_conflict")
        self.assertEqual(self.submit(handoff="new", revision=after["revision"], expected=3)["error"]["code"],
                         "operation_conflict")
        self.assertEqual(self.submit(command="new", handoff="other", revision=after["revision"],
                                     expected=3)["error"]["code"], "task_not_claimable")
        self.assertEqual(self.cli("status")["data"], after)
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")

    def test_stale_command_syntax_and_native_ids_cannot_consume_the_reservation(self):
        before = self.cli("status")
        reserved = "capture." + hashlib.sha256(b'"qualify-once"').hexdigest()
        for args in ({"command": reserved}, {"handoff": "receipt." + "a" * 64},
                     {"command": "capture..bad"}, {"handoff": "Receipt." + "A" * 64}):
            with self.subTest(case=args):
                self.assertEqual(self.submit(**args, expected=3)["error"]["code"], "reserved_operation")
                self.assertEqual(self.cli("status"), before)
                self.assertFalse((self.repo / ".qa-observations").exists())
        self.submit()
        before = self.cli("status")["data"]["revision"]
        invalid_syntax_exit = 2
        self.assertEqual(self.submit(revision=-1, expected=invalid_syntax_exit)["error"]["code"], "invalid_revision")
        self.assertEqual(self.cli("status")["data"]["revision"], before)
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")

    def test_failure_between_intent_and_receipt_rolls_back_both(self):
        initial = self.cli("status")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TRIGGER refuse_submit BEFORE INSERT ON event WHEN NEW.kind='native_submit.v1' "
                       "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END")
        self.submit(expected=4)
        self.assertEqual(self.cli("status"), initial)
        self.assertFalse((self.repo / ".qa-observations").exists())
        with closing(sqlite3.connect(self.db)) as db, db:
            self.assertEqual(db.execute("SELECT count(*) FROM operation").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT count(*) FROM artifact").fetchone(), (0,))
            db.execute("DROP TRIGGER refuse_submit")
        self.submit()
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")

    def test_interrupted_after_qa_only_reconciles_the_original_bundle(self):
        test_pilot.InstalledPilot.instrument(self)
        self.env["PILOT_LOSE_ACK"] = "qa-sensei"
        try:
            self.call([*self.manager, "submit", "--task-id", "qualify", "--task-revision", "1",
                       "--handoff-operation-id", "qualify-once", "--command-id", "submit-before",
                       "--expected-revision", "1", "--db", self.db, "--input", self.path],
                      expected=-signal.SIGKILL)
        finally:
            self.env.pop("PILOT_LOSE_ACK")
        pending = self.cli("status")["data"]
        self.assertEqual([op["operation_id"] for op in pending["unresolved_operations"]], ["qualify-once"])
        calls = self.calls.read_bytes()
        saved = self.submit()
        self.assertEqual(self.calls.read_bytes(), calls)
        self.assertEqual(saved["data"]["revision"], pending["revision"])
        self.assertEqual(self.cli("gate", expected=3)["data"], pending)
        recovered = self.cli("resume")["data"]
        self.assertEqual(self.task(recovered, "qualify")["state"], "passed")
        self.assertEqual(recovered["handoffs_used"], 1)
        self.assertEqual(recovered["unresolved_operations"], [])
        self.assertEqual(self.submit(), saved)
        self.assertEqual(self.cli("resume")["data"], recovered)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(sum(tool == "qa-sensei" and args[0] == "run" for tool, args in calls), 1)
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")


class InstalledKeyedSubmission(TransferFixture):
    def test_replay_of_settled_implementation_and_review_returns_the_original_reservations(self):
        self.prepare()
        requests = []
        for task, settings in (("implement", self.settings), ("review", self.review)):
            revision = self.cli("status")["data"]["revision"]
            args = ("submit", "--task-id", task, "--task-revision", "1", "--command-id", "submit-" + task,
                    "--handoff-operation-id", "op-" + task, "--expected-revision", revision,
                    "--input", save(self.root / (task + "-request.json"), settings))
            ack = self.cli(*args)
            requests.append((args, ack))
            self.assertEqual(self.cli(*args), ack)
        accepted = self.cli("resume")["data"]
        self.assertEqual(self.task(accepted, "implement")["state"], "passed")
        self.assertEqual(self.task(accepted, "implement")["receipt"]["component_run_ref"], self.run)
        self.assertEqual(self.task(accepted, "review")["state"], "passed")
        self.assertFalse(accepted["complete"])
        before = self.calls.read_bytes()
        for args, ack in requests:
            self.assertEqual(self.cli(*args), ack)
        self.assertEqual(self.calls.read_bytes(), before)
        self.assertEqual(self.cli("gate", expected=3)["data"], accepted)
        self.assertEqual(len(self.provider_calls.read_text().splitlines()), 1)
        calls = [json.loads(line) for line in before.splitlines()]
        self.assertEqual(sum(name == "review-sensei" and "--outcome" in argv for name, argv in calls), 1)
        self.assertEqual(sum(name == "qa-sensei" and argv[0] == "run" for name, argv in calls), 1)
