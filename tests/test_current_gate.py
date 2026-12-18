"""The opt-in live check may not advance or settle the workflow."""
from contextlib import nullcontext
from unittest.mock import Mock, patch

from manager_sensei import current_gate
from test_native import CLI


class CurrentGateControls(CLI):
    def test_no_native_proof_refuses_without_starting_a_probe(self):
        initial = {"revision": 2, "native_evidence_complete": False, "candidate": None}
        with patch.object(current_gate, "observe_candidate") as probe:
            data, code = current_gate.current_gate(Mock(report=Mock(return_value=initial)))
        probe.assert_not_called()
        self.assertEqual(code, 3)
        self.assertEqual(data["current_candidate"]["reason"], "no_complete_native_candidate")

    def test_fresh_journal_reads_reject_a_different_revision_or_proof(self):
        self.db.touch()
        initial = {"revision": 5, "native_evidence_complete": True, "candidate": {"commit": "a" * 40}}
        proof = current_gate.QAProof({"path": "/fixture/qa-sensei", "sha256": "a" * 64}, b"plan")
        for report, final_proof in (
            (initial | {"revision": 6}, proof),
            (initial, current_gate.QAProof(proof.tool, b"changed plan")),
        ):
            original = Mock(path=self.db, report=Mock(return_value=initial))
            fresh = Mock(path=self.db, report=Mock(return_value=report))
            with (
                self.subTest(revision=report["revision"]),
                patch.object(current_gate, "Journal", return_value=fresh) as reopen,
                patch.object(current_gate, "observe_candidate", return_value=None) as probe,
                patch.object(current_gate, "retained_qa_proof", side_effect=[proof, final_proof]),
            ):
                data, code = current_gate.current_gate(original)
                reopen.assert_called_once_with(self.db)
                probe.assert_called_once_with(proof, initial["candidate"])
            self.assertEqual(code, 3)
            self.assertEqual(data["current_candidate"]["reason"], "workflow_changed")
            self.assertEqual(data["revision"], report["revision"])

    def test_replacement_with_identical_content_is_not_the_same_journal(self):
        self.db.write_bytes(b"snapshot")
        initial = {"revision": 5, "native_evidence_complete": True, "candidate": {"commit": "a" * 40}}
        journal = Mock(path=self.db, report=Mock(return_value=initial))
        proof = current_gate.QAProof({"path": "/fixture/qa-sensei", "sha256": "a" * 64}, b"plan")

        def replace_journal(_proof, _candidate):
            old = self.db.rename(self.root / "original.db")
            self.db.write_bytes(old.read_bytes())
            return None

        with (
            patch.object(current_gate, "Journal", return_value=journal),
            patch.object(current_gate, "observe_candidate", side_effect=replace_journal),
            patch.object(current_gate, "retained_qa_proof", return_value=proof),
        ):
            data, code = current_gate.current_gate(journal)
        self.assertEqual(code, 3)
        self.assertEqual(data["current_candidate"]["reason"], "workflow_changed")

    def test_decision_rejects_a_different_authority_even_with_the_same_report(self):
        self.db.touch()
        report = {"revision": 5, "native_evidence_complete": True, "candidate": {"commit": "a" * 40}}
        initial = {"approvals": {"behavior": {"authority_ref": "first"}}}
        changed = {"approvals": {"behavior": {"authority_ref": "second"}}}
        journal = Mock(path=self.db)
        fresh = Mock(path=self.db, snapshot=Mock(return_value=nullcontext((changed, report))))
        proof = current_gate.QAProof({"path": "/fixture/qa-sensei", "sha256": "a" * 64}, b"plan")
        with (
            patch.object(current_gate, "Journal", return_value=fresh),
            patch.object(current_gate, "observe_candidate", return_value=None),
            patch.object(current_gate, "retained_qa_proof", return_value=proof),
        ):
            data, code = current_gate.current_gate(journal, snapshot=(initial, report, self.db.stat()))
        self.assertEqual(code, 3)
        self.assertEqual(data["current_candidate"], {"status": "not_verified", "reason": "workflow_changed"})
