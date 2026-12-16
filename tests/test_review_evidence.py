"""Negative controls for the candidate and completeness claims in a native review."""
from copy import deepcopy
import unittest
from unittest.mock import Mock

from manager_sensei.core import Refusal, canonical
from manager_sensei.native import Evidence, digest
from manager_sensei.review_adapter import observe
from manager_sensei.review_install import provenance


class ReviewEvidenceTests(unittest.TestCase):
    def test_contradictory_native_documents_cannot_pass(self):
        patch = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
        c = {"diff_sha256": digest(patch), "base_commit": "b" * 40, "commit": "a" * 40}
        handoff = {"native": {"component": "review-sensei", "created_at": "fixture", "root": "/fixture",
                              "run_ref": "/fixture", "provider": "fixture"}, "task_id": "review",
                   "workflow_id": "fixture", "operation_id": "op", "task": {"acceptance": ["sum"]}, "candidate": c}
        result = {"review_status": "complete", "evidence_policy": "legacy", "comments": [], "provider": "fixture",
                  "coverage": {"schema_version": "1.0", "enumeration_complete": True, "fully_reviewed": True,
                               "enumerated_paths": ["a.py"], "files": [{"path": "a.py", "outcome": "reviewed"}],
                               "hunks": [{"index": 1, "path": "a.py", "outcome": "reviewed"}]}}
        outcome = {"schema_version": "1.0", "status": "reviewed", "base_sha": c["base_commit"], "head_sha": c["commit"],
                   "stage_summary": {"default": "complete"}}
        verdict = {"schema_version": "1.0", "policy_digest": "f" * 64,
                   "unselected_blocking_defect": False, "unselected_human_decision": False,
                   "selected_comments_sha256": digest(b"[]"), "selected_admission": ""}
        def assess(r, o, exit_code=0):
            blobs = {digest(b): b for b in (patch, canonical(r), canonical(o))}
            journal = Mock()
            journal.artifact.side_effect = blobs.__getitem__
            journal.operation.return_value = {"result": digest(canonical(r)), "outcome": digest(canonical(o)), "exit_code": exit_code}
            return observe(handoff, journal, Evidence(handoff))

        self.assertEqual(assess(result, outcome)["state"], "passed")
        self.assertEqual(assess(result | {"review_verdict": verdict}, outcome)["state"], "passed")
        handoff["native"]["provider"] = "deep-verification"
        cloud = result | {"provider": "ollama", "model": "deepseek-v4.1-flash:cloud"}
        self.assertEqual(assess(cloud, outcome)["state"], "passed")
        with self.assertRaisesRegex(Refusal, "review model"):
            assess(cloud | {"model": "different"}, outcome)
        with self.assertRaisesRegex(Refusal, "conflicting provider"):
            assess(cloud | {"provider": "fixture"}, outcome)
        negative = cloud | {"comments": [{"blocking": True}], "finding_lifecycles": [{"state":"new"}]}
        rejected = assess(negative, outcome, exit_code=1)
        self.assertEqual((rejected["state"], rejected["effects"], rejected["candidate"]), ("failed", "confirmed", c))
        with self.assertRaisesRegex(Refusal, "supplied no blocking decision"):
            assess(cloud, outcome, exit_code=1)

        with self.assertRaisesRegex(Refusal, "finding dispositions"):
            assess(negative, outcome)
        note = {"path": "a.py", "line": 1, "body": "Consider more tests.", "severity": "low", "blocking": False}
        fingerprint = digest(canonical({"path": "a.py", "evidence_id": "", "symbol": "", "defect_kind": "unknown", "evidence": ""}))
        advisory = cloud | {"comments": [note], "finding_lifecycles": [{"state": "new", "fingerprint": fingerprint}]}
        self.assertEqual(assess(advisory, outcome)["state"], "passed")
        with self.assertRaisesRegex(Refusal, "finding dispositions"):
            assess(advisory | {"finding_lifecycles": [{"state": "new", "fingerprint": "0" * 64}]}, outcome)
        with self.assertRaisesRegex(Refusal, "finding dispositions"):
            assess(advisory | {"comments": []}, outcome)
        with self.assertRaisesRegex(Refusal, "finding dispositions"):
            assess(advisory | {"comments": [note | {"line": 2}]}, outcome)
        with self.assertRaisesRegex(Refusal, "finding dispositions"):
            assess(advisory | {"comments": [note | {"path": "elsewhere.py"}]}, outcome)
        with self.assertRaisesRegex(Refusal, "finding dispositions"):
            assess(advisory | {"finding_lifecycles": []}, outcome)
        selection = verdict | {"selected_comments_sha256": digest(canonical([note])), "selected_admission": "A"}
        self.assertEqual(assess(advisory | {"review_verdict": selection}, outcome)["state"], "passed")
        selection = verdict | {"selected_comments_sha256": digest(canonical([note]))}
        with self.assertRaisesRegex(Refusal, "Conflicting native review verdict"):
            assess(advisory | {"review_verdict": selection}, outcome)
        for mark in ("H", "B"):
            with self.subTest(admission=mark), self.assertRaisesRegex(Refusal, "requires a decision"):
                assess(advisory | {"review_verdict": selection | {"selected_admission": mark}}, outcome)
        with self.assertRaisesRegex(Refusal, "finding dispositions"):
            assess(advisory | {"finding_lifecycles": advisory["finding_lifecycles"] * 2}, outcome)
        with self.assertRaisesRegex(Refusal, "finding dispositions"):
            assess(advisory | {"comments": [note, note]}, outcome)
        for field in ("unselected_blocking_defect", "unselected_human_decision"):
            with self.subTest(unselected=field), self.assertRaisesRegex(Refusal, "requires a decision"):
                assess(cloud | {"review_verdict": verdict | {field: True}}, outcome)
        handoff["native"]["provider"] = "fixture"
        for reason, change in (
            ("conflicting provider or candidate", lambda r, o: o.update(head_sha="e" * 40)),
            ("incomplete assessment work", lambda r, o: r.update(review_status="partial")),
            ("cover every candidate", lambda r, o: r["coverage"].update(hunks=[])),
            ("cover every candidate", lambda r, o: r["coverage"]["files"][0].update(outcome="excluded-by-policy")),
            ("incomplete assessment work", lambda r, o: o["stage_summary"].update(second="incomplete")),
            ("finding dispositions", lambda r, o: r.update(finding_lifecycles=[{"state": "uncertain"}])),
            ("verdict requires exactly", lambda r, o: r.update(review_verdict={"unselected_blocking_defect": True})),
            ("Conflicting native review verdict", lambda r, o: r.update(review_verdict=verdict | {"selected_admission": []})),
            ("Conflicting native review verdict", lambda r, o: r.update(review_verdict=verdict | {"policy_digest": None})),
            ("Incomplete ReviewSensei result", lambda r, o: r.pop("coverage")),
            ("Incomplete ReviewSensei outcome", lambda r, o: o.pop("stage_summary")),
            ("requires a decision", lambda r, o: r.update(comments=[{"blocking": True}])),
            ("conflicting provider or candidate", lambda r, o: r.update(provider="another")),
        ):
            r, o = deepcopy(result), deepcopy(outcome)
            change(r, o)
            with self.subTest(result=r, outcome=o), self.assertRaisesRegex(Refusal, reason):
                assess(r, o)

        for name, provider, model in (("fixture", "fixture", "fixture-v1"),
                                      ("local-ollama", "ollama", "fixture-model")):
            native = handoff["native"]
            native["provider"] = name
            policy = {"provider": provider, "model": model, "profile": None, "inference_location": "local"}
            qualified = {**provenance(), "diff_sha256": c["diff_sha256"], "inventory_sha256": "f" * 64,
                         "policy": policy}
            native["review_qualification"] = qualified
            admitted = result | {"model": model, "provider": provider}
            with self.subTest(route=name):
                self.assertEqual(assess(admitted, outcome)["state"], "passed")
                with self.assertRaisesRegex(Refusal, "effective provider policy"):
                    assess(admitted | {"provider": "other"}, outcome)
                native["review_qualification"] = qualified | {"policy": policy | {"profile": "different"}}
                with self.assertRaisesRegex(Refusal, "effective provider policy"):
                    assess(admitted, outcome)
