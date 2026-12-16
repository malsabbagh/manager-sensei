"""Exercise retained acknowledgements without launching a native component."""
from contextlib import closing
import sys
from unittest.mock import Mock, patch

from manager_sensei.core import Journal, Refusal, canonical, sha
from manager_sensei.native import Evidence
from test_native import CLI, pilot, save


class OperationReplayTests(CLI):
    def setUp(self):
        super().setUp()
        self.init(pilot(str(self.root), "a" * 40))

    def test_public_observe_acknowledgement_retries_without_a_new_handoff(self):
        invoked = self.root / "component-started"
        sentinel = self.root / "qa-sensei"
        sentinel.write_text(f"#!{sys.executable}\n"
                            f"from pathlib import Path\nPath({str(invoked)!r}).touch()\n"
                            "raise SystemExit(99)\n")
        sentinel.chmod(0o700)
        self.env["PATH"] = str(self.root) + ":" + self.env["PATH"]
        handoff = {"workflow_id": "addition-pilot", "task_id": "qualify", "operation_id": "original",
                   "native": {"run_ref": "fixture"}, "task": {"acceptance": ["sum"]}}
        document = Evidence(handoff).receipt("blocked", "The original handoff is still unresolved.",
                                             effects="unknown", obligations=["reconcile original"])
        receipt = self.root / "observed.json"

        def observe(value, revision, *, expected=0):
            return self.cli("observe", "--operation-id", "ack", "--receipt", save(receipt, value),
                            "--expected-revision", revision, expected=expected)

        ack = observe(document, 1)
        before = self.db.read_bytes()
        history = self.cli("events")
        self.assertEqual(observe(document, 0), ack)
        refusal = observe(document | {"reason": "A changed response."}, 0, expected=3)
        self.assertEqual(refusal["error"]["code"], "operation_conflict")
        for revision, expected in ((1, "revision_conflict"), (2, "task_not_claimable")):
            refusal = self.cli("dispatch", "--task-id", "qualify", "--operation-id", "another",
                               "--expected-revision", revision, "--input", save(self.root / "settings.json", {}),
                               expected=3)
            self.assertEqual(refusal["error"]["code"], expected)
        report = self.cli("report")["data"]
        self.assertEqual(report["handoffs_used"], 1)
        self.assertEqual([item["operation_id"] for item in report["unresolved_operations"]], ["original"])
        self.assertFalse(invoked.exists())
        self.assertEqual(self.cli("events"), history)
        self.assertEqual(self.db.read_bytes(), before)

    def test_retry_and_capture_reader_refuse_an_inconsistent_projection(self):
        # This is an acknowledgement unit, not a simulated provider response.
        # The writer owns the exact bounded exit and digests. Only its
        # in-memory read projection is varied below; the journal stays intact.
        original = "original-review"
        key = "capture." + sha(original)
        captured = {"exit_code": 1, "result": "1" * 64, "outcome": "2" * 64}
        command = {"kind": "native_capture.v1", "operation": original, "result": captured}
        with closing(Journal(self.db)) as journal:
            committed = journal._mutate(key, command, 1, captured.copy)
            no_action = Mock(side_effect=AssertionError("A replay must not run its mutation."))
            self.assertEqual(journal._mutate(key, command, 0, no_action), committed)
            self.assertEqual(journal.operation(key, kind=command["kind"]), committed)
            before = self.db.read_bytes()
            row = {"seq": 2, "kind": command["kind"], "payload": canonical(command).decode(),
                   "payload_digest": sha(command), "result": canonical(committed).decode()}
            for change in (
                {"result": canonical(committed | {"exit_code": 0}).decode()},
                {"result": canonical(committed | {"result": "3" * 64}).decode()},
                {"result": canonical(committed | {"revision": 1}).decode()},
                {"result": "[]"}, {"result": b"{}"}, {"seq": None}, {"kind": "native_receipt.v1"},
            ):
                with (self.subTest(change=change),
                      patch.object(journal, "_operation_row", return_value=row | change, create=True)):
                    self.assertIsNone(journal.operation(key, kind=command["kind"]))
                    with self.assertRaises(Refusal) as refusal:
                        journal._mutate(key, command, 0, no_action)
                    self.assertEqual((refusal.exception.code, refusal.exception.exit_code),
                                     ("operation_evidence_mismatch", 3))
            no_action.assert_not_called()
            self.assertEqual(journal.operation(key, kind=command["kind"]), committed)
            self.assertEqual(self.db.read_bytes(), before)

    def test_replayed_receipt_acknowledges_its_own_task_outcome_and_digest(self):
        handoff = {"workflow_id": "addition-pilot", "task_id": "qualify", "operation_id": "original",
                   "native": {"run_ref": "fixture"}, "task": {"acceptance": ["sum"]}}
        receipt = Evidence(handoff).receipt("blocked", "Original effect is unconfirmed.", effects="unknown",
                                            obligations=["reconcile original"])
        with closing(Journal(self.db)) as journal:
            settled = journal.record(receipt, "observed", 1, external_observation=True)
            before = self.db.read_bytes()
            row = dict(journal._operation_row("observed"))
            for change in ({"state": "passed"}, {"receipt_digest": "0" * 64}, {"task_id": "implement"}):
                with (self.subTest(change=change), patch.object(journal, "_operation_row", return_value=row | {
                        "result": canonical(settled | change).decode()})):
                    self.assertIsNone(journal.operation("observed", kind="observe_external"))
                    with self.assertRaises(Refusal) as refusal:
                        journal.record(receipt, "observed", 0, external_observation=True)
                    self.assertEqual(refusal.exception.code, "operation_evidence_mismatch")
            self.assertEqual(journal.record(receipt, "observed", 0, external_observation=True), settled)
            self.assertEqual(self.db.read_bytes(), before)
