"""Negative controls for the candidate and completeness claims in a native review."""
from copy import deepcopy
import unittest
from unittest.mock import Mock

from manager_sensei.core import Refusal, canonical
from manager_sensei.native import Evidence, digest
from manager_sensei.review_adapter import observe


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
        for change in (
            lambda r, o: o.update(head_sha="e" * 40),
            lambda r, o: r.update(review_status="partial"),
            lambda r, o: r["coverage"].update(hunks=[]),
            lambda r, o: r["coverage"]["files"][0].update(outcome="excluded-by-policy"),
            lambda r, o: o["stage_summary"].update(second="incomplete"),
            lambda r, o: r.update(finding_lifecycles=[{"state": "uncertain"}]),
            lambda r, o: r.update(review_verdict={"unselected_blocking_defect": True}),
            lambda r, o: r.update(review_verdict=verdict | {"selected_admission": []}),
            lambda r, o: r.update(review_verdict=verdict | {"policy_digest": None}),
            lambda r, o: r.pop("coverage"),
            lambda r, o: o.pop("stage_summary"),
            lambda r, o: r.update(comments=[{"blocking": True}]),
            lambda r, o: r.update(provider="another"),
        ):
            r, o = deepcopy(result), deepcopy(outcome)
            change(r, o)
            blobs = {digest(b): b for b in (patch, canonical(r), canonical(o))}
            journal = Mock()
            journal.artifact.side_effect = blobs.__getitem__
            journal.operation.return_value = {"result": digest(canonical(r)), "outcome": digest(canonical(o)), "exit_code": 0}
            with self.subTest(result=r, outcome=o), self.assertRaises(Refusal):
                observe(handoff, journal, Evidence(handoff))
