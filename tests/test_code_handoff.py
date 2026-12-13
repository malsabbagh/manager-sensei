"""Consumer expectations for the proposed Code handoff. No adapter dispatch."""
from pathlib import Path
import unittest

from manager_sensei.core import Refusal, canonical, parse, sha, validate_receipt
from manager_sensei.native import digest
from code_handoff_example import assess

ROOT = Path(__file__).resolve().parents[1] / "examples" / "code-handoff"


class CodeHandoffExamples(unittest.TestCase):
    def setUp(self):
        self.inputs = parse((ROOT / "observations.json").read_bytes())
        self.frozen = (ROOT / "frozen.json").read_bytes()
        self.accepted = (ROOT / "accepted.json").read_bytes()

    def test_freeze_unlocks_inspection_without_passing_code(self):
        observed = assess(self.inputs, self.frozen)
        self.assertTrue(observed.can_inspect)
        self.assertFalse(observed.code_accepted)
        self.assertEqual(observed.outstanding, {"review", "code", "qa", "continuity"})
        reviewed = assess(self.inputs, self.frozen, review=self.inputs["review"])
        self.assertFalse(reviewed.code_accepted)
        self.assertEqual(reviewed.outstanding, {"code", "qa", "continuity"})

    def test_acceptance_requires_the_original_review_and_qa_remains_independent(self):
        review, qa = self.inputs["review"], self.inputs["qa"]
        with self.assertRaises(Refusal):
            assess(self.inputs, self.frozen, accepted=self.accepted)
        accepted = assess(self.inputs, self.frozen, accepted=self.accepted, review=review)
        self.assertTrue(accepted.code_accepted)
        self.assertEqual(accepted.outstanding, {"qa", "continuity"})
        full = assess(self.inputs, self.frozen, accepted=self.accepted, review=review, qa=qa)
        self.assertEqual(full.outstanding, {"continuity"})
        self.assertEqual(full, assess(self.inputs, self.frozen, accepted=self.accepted, review=review, qa=qa))

    def test_a_new_hash_cannot_repair_an_unqualified_review(self):
        for edit in ({"verdict": "failed"}, {"coverage": "partial"}, {"effects": "unknown"},
                     {"invoker": "code"}, {"request_id": "other"}, {"role": "qa"},
                     {"candidate_sha256": "b" * 64}, {"component_run_ref": "other"}):
            review = self.inputs["review"] | edit
            gate = self.inputs["code_gate"] | {"review_sha256": sha(review)}
            updated = parse(self.accepted) | {"review_sha256": sha(review), "code_gate_sha256": sha(gate)}
            with self.subTest(edit=edit), self.assertRaises(Refusal):
                assess(self.inputs | {"code_gate": gate}, self.frozen, accepted=canonical(updated), review=review)

    def test_qa_cannot_be_substituted_or_decided_by_exit_code(self):
        review, qa = self.inputs["review"], self.inputs["qa"]
        for invalid in (review, qa | {"verdict": "failed", "exit_code": 0}, qa | {"role": "code"},
                        qa | {"candidate_sha256": "c" * 64}, qa | {"criterion": "different"}):
            with self.subTest(qa=invalid), self.assertRaises(Refusal):
                assess(self.inputs, self.frozen, accepted=self.accepted, review=review, qa=invalid)

    def test_same_commit_with_different_candidate_or_proposal_refuses(self):
        for key, value in (("repository", "/fixture/other"), ("base_commit", "e" * 40),
                           ("tree", "1" * 40), ("diff_sha256", "2" * 64), ("dirty", True),
                           ("fixture_sha256", "3" * 64), ("environment_sha256", "4" * 64),
                           ("untracked_sha256", "5" * 64)):
            frozen = parse(self.frozen)
            frozen["candidate"][key] = value
            with self.subTest(field=key), self.assertRaises(Refusal):
                assess(self.inputs, canonical(frozen))
        for change in ({"proposal": "different patch"}, {"developer_checks": []},
                       {"developer_checks": [self.inputs["developer_checks"][0] | {"outcome": "failed"}]}):
            with self.subTest(change=change), self.assertRaises(Refusal):
                assess(self.inputs | change, self.frozen)

    def test_either_receipt_must_bind_the_original_run_and_task(self):
        for edit in ({"task_revision": 2}, {"task_revision": True}, {"component_run_ref": "another"},
                     {"handoff_operation_id": "unrelated"}, {"command_id": "retry"}, {"publication": {}},
                     {"effects": "unknown"}, {"extra": True}):
            with self.subTest(edit=edit, stage="freeze"), self.assertRaises(Refusal):
                assess(self.inputs, canonical(parse(self.frozen) | edit))
            with self.subTest(edit=edit, stage="accept"), self.assertRaises(Refusal):
                assess(self.inputs, self.frozen, review=self.inputs["review"],
                       accepted=canonical(parse(self.accepted) | edit))

    def test_exact_bytes_and_independent_acceptance_are_required(self):
        final = parse(self.accepted)
        self.assertEqual(final["frozen_sha256"], digest(self.frozen))
        self.assertNotEqual(final["frozen_sha256"], sha(parse(self.frozen)))
        for freeze, accepted in (
            (self.frozen + b" ", self.accepted),
            (self.frozen, canonical(final | {"independently_accepted": False})),
            (self.frozen, canonical(final | {"review_sha256": "d" * 64})),
            (self.frozen, canonical(final | {"native_app_approval": "approved"})),
            (canonical(parse(self.frozen) | {"independently_accepted": True}), self.accepted),
        ):
            with self.subTest(final_digest=digest(accepted)), self.assertRaises(Refusal):
                assess(self.inputs, freeze, accepted=accepted, review=self.inputs["review"])

    def test_rehashing_a_failed_code_gate_cannot_approve_the_run(self):
        gate = self.inputs["code_gate"] | {"state": "failed", "independently_accepted": False}
        accepted = parse(self.accepted) | {"code_gate_sha256": sha(gate)}
        with self.assertRaises(Refusal):
            assess(self.inputs | {"code_gate": gate}, self.frozen,
                   accepted=canonical(accepted), review=self.inputs["review"])

    def test_rejects_malformed_or_ambiguous_freeze_documents(self):
        for raw in (b"[]", b"null", b'{"candidate":{},"candidate":{}}', b'{"task_revision":NaN}'):
            with self.subTest(raw=raw), self.assertRaises(Refusal):
                assess(self.inputs, raw)

    def test_example_projection_has_no_native_receipt_authority(self):
        for raw in (self.frozen, self.accepted):
            with self.assertRaises(Refusal) as error:
                validate_receipt(parse(raw))
            self.assertEqual(error.exception.code, "invalid_contract")
