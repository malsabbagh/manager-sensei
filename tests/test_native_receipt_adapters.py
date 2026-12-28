"""Strict native receipt adapter and fail-closed delivery-ledger tests."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from initiative_fixtures import (
    BASE_COMMIT as BASE,
    CANDIDATE_COMMIT as CAND,
    plan_with_git_source,
)
from manager_sensei.core import sha
from manager_sensei.delivery_ledger import DELIVERY_LEDGER_SCHEMA
from manager_sensei.initiative_exec import advance_initiative, record_initiative_receipt
from manager_sensei.initiative_gate import evaluate_initiative_gate
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES
from manager_sensei.initiative_store import InitiativeJournal
from manager_sensei.native_receipt_adapters import (
    NATIVE_CODE_IMPORT_SCHEMA,
    NATIVE_QA_IMPORT_SCHEMA,
    NATIVE_REVIEW_IMPORT_SCHEMA,
    import_native_code_receipt,
    import_native_qa_export,
    import_native_review_receipt,
)

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "initiative"
REPO_ID = "malsabbagh/native-receipt-fixture"
TREE = "3" * 40
CAND_LAND = "4" * 40
TREE_LAND = "3" * 40
DIFF_SHA = "a" * 64
PLAN_SHA = "b" * 64
ORACLE_SHA = "c" * 64
EXPORT_SHA = "d" * 64
ART_SHA = "e" * 64


def _review_result(
    *,
    review_status: str | None = "complete",
    enumeration_complete: bool = True,
    fully_reviewed: bool = True,
    file_outcome: str = "reviewed",
    hunk_outcome: str = "reviewed",
    include_coverage: bool = True,
    comments: list[dict] | None = None,
    review_verdict: dict | None = None,
) -> dict:
    doc: dict = {
        "summary": "reviewed cleanly",
        "comments": comments if comments is not None else [],
        "provider": "cloud-ollama",
        "model": "test-model",
    }
    if review_status is not None:
        doc["review_status"] = review_status
    if include_coverage:
        doc["coverage"] = {
            "schema_version": "1.0",
            "enumeration_complete": enumeration_complete,
            "fully_reviewed": fully_reviewed,
            "enumerated_paths": ["src/app.py"],
            "files": [{"path": "src/app.py", "outcome": file_outcome}],
            "hunks": [{"index": 0, "path": "src/app.py", "outcome": hunk_outcome}],
        }
    if review_verdict is not None:
        doc["review_verdict"] = review_verdict
    return doc


def _review_outcome(
    *,
    status: str = "reviewed",
    base_sha: str = BASE,
    head_sha: str = CAND,
    repository: str = REPO_ID,
) -> dict:
    return {
        "schema_version": "1.0",
        "status": status,
        "repository": repository,
        "base_sha": base_sha,
        "head_sha": head_sha,
    }


def _qa_export(
    *,
    verdict: str = "passed",
    cleanup_status: str = "clean",
    commit: str = CAND,
    tree: str = TREE,
    criteria_results: dict | None = None,
    integration: dict | None = None,
    formal: dict | None = None,
) -> dict:
    doc: dict = {
        "schema": "sensei.qa/2.0",
        "verdict": verdict,
        "cleanup_status": cleanup_status,
        "plan_sha256": PLAN_SHA,
        "oracle_sha256": ORACLE_SHA,
        "export_sha256": EXPORT_SHA,
        "subject": {
            "repository": REPO_ID,
            "base_commit": BASE,
            "commit": commit,
            "tree": tree,
            "artifact": {"expected_sha256": ART_SHA},
        },
        "criteria_results": criteria_results if criteria_results is not None else {"C-1": "passed"},
        "checks": [{"check_id": "CHK-1", "criterion_id": "C-1", "status": "passed", "kind": "integration"}],
    }
    if integration is not None:
        doc["integration"] = integration
    if formal is not None:
        doc["formal"] = formal
    return doc


def _code_integrity(
    *,
    status: str = "verified_pass",
    changed_paths: list[str] | None = None,
    untracked_paths: list[str] | None = None,
    commit: str = CAND,
    tree: str = TREE,
) -> dict:
    return {
        "schema": "sensei.code.integrity-receipt/1.0",
        "status": status,
        "candidate": {
            "repository_id": REPO_ID,
            "base_commit": BASE,
            "commit": commit,
            "tree": tree,
            "diff_sha256": DIFF_SHA,
        },
        "changed_paths": changed_paths if changed_paths is not None else ["src/app.py"],
        "untracked_paths": untracked_paths if untracked_paths is not None else [],
    }


def _build_receipt_and_ver(*, stage: str = "pre_merge", op_id: str = "op-build-1", receipt_id: str = "br-1", commit: str = CAND, tree: str = TREE, lineage: str = "verified") -> tuple[dict, dict]:
    br = {
        "schema": "sensei.code.build-receipt/1.0",
        "receipt_id": receipt_id,
        "operation_id": op_id,
        "stage": stage,
        "scope": "release" if stage in ("release", "landed") else "integrated_feature",
        "source_commit": commit,
        "tree": tree,
        "recipe": "Dockerfile",
        "material_inputs": {"base_commit": BASE, "source_commit": commit, "tree": tree},
        "builder": "local-docker-engine",
        "platform": "linux/amd64",
        "output_sha256": ART_SHA,
        "representation": "oci-image-archive",
        "digest_scope": "archive",
        "provenance_verified": lineage == "verified",
    }
    ver = {
        "lineage_status": lineage,
        "artifact_match": True,
        "source_qualified": lineage == "verified",
    }
    return br, ver


class TestNativeReviewAdapter(unittest.TestCase):
    def test_positive_native_review(self) -> None:
        res = import_native_review_receipt(
            result_doc=_review_result(),
            outcome_doc=_review_outcome(),
            expected_subject={"repository": REPO_ID, "base_commit": BASE, "candidate_commit": CAND, "tree": TREE},
            exit_code=0,
            producer_version="0.9.11",
        )
        self.assertEqual(res["schema"], NATIVE_REVIEW_IMPORT_SCHEMA)
        self.assertEqual(res["verdict"], "approved")
        self.assertEqual(res["outcome"], "passed")
        self.assertTrue(res["coverage_complete"])
        self.assertFalse(res["coverage_inferred_from_inventory"])
        self.assertEqual(res["covered_paths"], ["src/app.py"])
        self.assertEqual(res["covered_hunks"], 1)
        self.assertEqual(res["reasons"], [])

    def test_review_preserves_complete_blocking_text_and_distinguishes_missing_findings(self):
        body = "a" * 750 + " decisive tail"
        complete = _review_result(comments=[{"severity": "high", "path": "src/app.py", "body": body}])
        result = import_native_review_receipt(result_doc=complete, outcome_doc=_review_outcome(), exit_code=0)
        self.assertEqual(result["findings"][0]["body"], body)
        for broken in (dict(complete, comments=None), dict(complete, comments=[{"severity": "high", "body": ""}]),
                       dict(complete, finish_reason="length")):
            with self.subTest(keys=list(broken)):
                result = import_native_review_receipt(result_doc=broken, outcome_doc=_review_outcome(), exit_code=0)
                self.assertEqual(result["verdict"], "incomplete")
        zero = import_native_review_receipt(result_doc=_review_result(comments=[]),
                                            outcome_doc=_review_outcome(), exit_code=0)
        self.assertEqual(zero["verdict"], "approved")
        for partial in ({"done": False}, {"finish_reason": "length"}, {"done_reason": "length"}):
            result = import_native_review_receipt(result_doc=_review_result(comments=[]),
                                                  outcome_doc=_review_outcome() | partial, exit_code=0)
            self.assertEqual(result["verdict"], "incomplete")
        long_id = "fingerprint-" + "a" * 270
        complete["comments"][0]["fingerprint"] = long_id
        findings = import_native_review_receipt(result_doc=complete, outcome_doc=_review_outcome())["findings"]
        self.assertEqual(findings[0]["fingerprint"], long_id)

    def test_incomplete_finish_metadata_overrides_zero_findings(self) -> None:
        for reason in ("response_byte_limit", "incomplete_http_body", "interrupted_http_body",
                       "invalid_envelope", "tool_calls", "content_filter"):
            for where in ("result", "outcome"):
                with self.subTest(reason=reason, where=where):
                    result, outcome = _review_result(), _review_outcome()
                    target = result if where == "result" else outcome
                    target["finish_reason"] = reason
                    receipt = import_native_review_receipt(result_doc=result, outcome_doc=outcome, exit_code=0)
                    self.assertEqual(receipt["verdict"], "incomplete")
                    self.assertIn("incomplete_provider_output", receipt["reasons"])

    def test_absent_verdict_with_exit_zero_fails_closed(self) -> None:
        res = import_native_review_receipt(
            result_doc=_review_result(),
            outcome_doc=None,
            exit_code=0,
        )
        self.assertEqual(res["verdict"], "incomplete")
        self.assertEqual(res["outcome"], "incomplete")
        self.assertIn("missing_native_review_verdict", res["reasons"])

    def test_absent_or_partial_coverage_with_exit_zero_fails_closed(self) -> None:
        no_cov = import_native_review_receipt(
            result_doc=_review_result(include_coverage=False),
            outcome_doc=_review_outcome(),
            exit_code=0,
        )
        self.assertEqual(no_cov["verdict"], "incomplete")
        self.assertFalse(no_cov["coverage_complete"])
        self.assertEqual(no_cov["covered_paths"], [])
        self.assertIn("missing_native_review_coverage", no_cov["reasons"])

        partial = import_native_review_receipt(
            result_doc=_review_result(fully_reviewed=False, hunk_outcome="skipped"),
            outcome_doc=_review_outcome(),
            exit_code=0,
        )
        self.assertEqual(partial["verdict"], "incomplete")
        self.assertFalse(partial["coverage_complete"])
        self.assertIn("coverage_incomplete", partial["reasons"])

        enum_inc = import_native_review_receipt(
            result_doc=_review_result(enumeration_complete=False),
            outcome_doc=_review_outcome(),
            exit_code=0,
        )
        self.assertEqual(enum_inc["verdict"], "incomplete")
        self.assertIn("coverage_enumeration_incomplete", enum_inc["reasons"])

    def test_outcome_partial_and_blocking_findings_and_subject_mismatch(self) -> None:
        part = import_native_review_receipt(
            result_doc=_review_result(),
            outcome_doc=_review_outcome(status="partial"),
            exit_code=0,
        )
        self.assertEqual(part["verdict"], "incomplete")
        self.assertIn("outcome_status:partial", part["reasons"])

        blocked = import_native_review_receipt(
            result_doc=_review_result(comments=[{"path": "src/app.py", "severity": "high", "blocking": True, "body": "bug"}]),
            outcome_doc=_review_outcome(),
            exit_code=1,
        )
        self.assertEqual(blocked["verdict"], "changes_requested")
        self.assertEqual(blocked["outcome"], "failed")
        self.assertEqual(blocked["unresolved_blocking"], 1)

        rv_blk = import_native_review_receipt(
            result_doc=_review_result(review_verdict={"unselected_blocking_defect": True, "unselected_human_decision": False, "selected_admission": ""}),
            outcome_doc=_review_outcome(),
            exit_code=0,
        )
        self.assertEqual(rv_blk["verdict"], "changes_requested")

        mismatch = import_native_review_receipt(
            result_doc=_review_result(),
            outcome_doc=_review_outcome(head_sha="9" * 40),
            expected_subject={"repository": REPO_ID, "base_commit": BASE, "candidate_commit": CAND},
            exit_code=0,
        )
        self.assertEqual(mismatch["verdict"], "incomplete")
        self.assertIn("subject_mismatch_candidate_commit", mismatch["reasons"])


class TestNativeQAAdapter(unittest.TestCase):
    def test_positive_qa_export(self) -> None:
        res = import_native_qa_export(
            export_doc=_qa_export(integration={"status": "passed"}, formal={"checked_by_tool": True, "status": "proved"}),
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            gate_doc={"verdict": "passed", "cleanup_status": "clean"},
            expected_subject={"repository": REPO_ID, "base_commit": BASE, "candidate_commit": CAND, "tree": TREE, "artifact_sha256": ART_SHA},
            expected_criterion_ids=["C-1"],
            require_integration=True,
            require_formal=True,
        )
        self.assertEqual(res["schema"], NATIVE_QA_IMPORT_SCHEMA)
        self.assertEqual(res["outcome"], "passed")
        self.assertTrue(res["integration_verified"])
        self.assertTrue(res["formal_verified"])

    def test_qa_negative_controls_fail_closed(self) -> None:
        unver = import_native_qa_export(
            export_doc=_qa_export(),
            verify_export_result={"verified": False},
        )
        self.assertEqual(unver["outcome"], "incomplete")
        self.assertIn("missing_or_unverified_qa_export", unver["reasons"])

        unclean = import_native_qa_export(
            export_doc=_qa_export(cleanup_status="leaked"),
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
        )
        self.assertEqual(unclean["outcome"], "incomplete")
        self.assertTrue(any("unclean_qa_cleanup" in r for r in unclean["reasons"]))

        miss_crit = import_native_qa_export(
            export_doc=_qa_export(criteria_results={}),
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            expected_criterion_ids=["C-missing"],
        )
        self.assertEqual(miss_crit["outcome"], "incomplete")
        self.assertIn("missing_criterion_observation:C-missing", miss_crit["reasons"])

        # Formal missing while integration kind check is present
        miss_int = import_native_qa_export(
            export_doc=_qa_export(),
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            require_integration=True,
            require_formal=True,
        )
        self.assertNotIn("missing_integration_evidence", miss_int["reasons"])
        self.assertIn("missing_formal_evidence", miss_int["reasons"])

        # Remove integration kind check so integration is truly absent
        exp_no_int = _qa_export()
        exp_no_int["checks"] = [{"check_id": "CHK-1", "criterion_id": "C-1", "status": "passed", "kind": "unit"}]
        miss_int2 = import_native_qa_export(
            export_doc=exp_no_int,
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            require_integration=True,
        )
        self.assertIn("missing_integration_evidence", miss_int2["reasons"])

        miss_sha_doc = _qa_export()
        del miss_sha_doc["export_sha256"]
        miss_sha = import_native_qa_export(
            export_doc=miss_sha_doc,
            verify_export_result={"verified": True},
        )
        self.assertEqual(miss_sha["outcome"], "incomplete")
        self.assertIn("missing_or_invalid_export_sha256", miss_sha["reasons"])
        self.assertIsNone(miss_sha["native_evidence"]["export_sha256"])

    def test_real_qa_v2_export_shape_with_external_pin_and_build_receipt(self) -> None:
        exp_v2 = {
            "schema": "sensei.qa/2.0",
            "plan_sha256": PLAN_SHA,
            "oracle_sha256": ORACLE_SHA,
            "observed_artifact_sha256": ART_SHA,
            "artifact_match": True,
            "lineage_status": "verified",
            "lineage_verified": True,
            "source_qualified": True,
            "cleanup_status": "clean",
            "verdict": "passed",
        }
        rep_v2 = {
            "schema": "sensei.qa.report/2.0",
            "criteria": [
                {"criterion_id": "C-1", "result": "passed", "check_ids": ["CHK-1"]},
            ],
            "checks": [
                {"id": "CHK-1", "required": True, "status": "passed", "criterion_ids": ["C-1"], "reason": None},
            ],
        }
        br = {
            "schema": "sensei.code.build-receipt/1.0",
            "repository": REPO_ID,
            "base_commit": BASE,
            "commit": CAND,
            "tree": TREE,
            "output_sha256": ART_SHA,
        }
        res = import_native_qa_export(
            export_doc=exp_v2,
            report_doc=rep_v2,
            build_receipt_doc=br,
            expected_export_sha256=EXPORT_SHA,
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            expected_subject={"repository": REPO_ID, "base_commit": BASE, "candidate_commit": CAND, "tree": TREE, "artifact_sha256": ART_SHA},
            expected_criterion_ids=["C-1"],
            producer_version="0.1.0a2",
        )
        self.assertEqual(res["outcome"], "passed", res["reasons"])
        self.assertEqual(res["criteria_results"], {"C-1": "passed"})
        self.assertEqual(res["subject"]["candidate_commit"], CAND)
        self.assertEqual(res["receipt_digests"]["export_sha256"], EXPORT_SHA)

        # Unverified lineage must NOT trust build_receipt_doc to supply subject identity.
        exp_unver = dict(exp_v2, lineage_verified=False)
        res_unver = import_native_qa_export(
            export_doc=exp_unver,
            report_doc=rep_v2,
            build_receipt_doc=br,
            expected_export_sha256=EXPORT_SHA,
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            expected_subject={"repository": REPO_ID, "base_commit": BASE, "candidate_commit": CAND, "tree": TREE, "artifact_sha256": ART_SHA},
            expected_criterion_ids=["C-1"],
        )
        self.assertEqual(res_unver["outcome"], "incomplete")
        self.assertIn("missing_subject_candidate_commit", res_unver["reasons"])

        # Mismatched build_receipt output_sha256 must fail closed.
        br_bad = dict(br, output_sha256="9" * 64)
        res_bad = import_native_qa_export(
            export_doc=exp_v2,
            report_doc=rep_v2,
            build_receipt_doc=br_bad,
            expected_export_sha256=EXPORT_SHA,
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            expected_subject={"repository": REPO_ID, "base_commit": BASE, "candidate_commit": CAND, "tree": TREE, "artifact_sha256": ART_SHA},
            expected_criterion_ids=["C-1"],
        )
        self.assertEqual(res_bad["outcome"], "incomplete")
        self.assertIn("qa_build_receipt_artifact_mismatch", res_bad["reasons"])

        # Missing build_receipt output_sha256 must fail closed rather than binding identity.
        br_missing_sha = dict(br)
        del br_missing_sha["output_sha256"]
        res_miss_sha = import_native_qa_export(
            export_doc=exp_v2,
            report_doc=rep_v2,
            build_receipt_doc=br_missing_sha,
            expected_export_sha256=EXPORT_SHA,
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            expected_subject={"repository": REPO_ID, "base_commit": BASE, "candidate_commit": CAND, "tree": TREE, "artifact_sha256": ART_SHA},
            expected_criterion_ids=["C-1"],
        )
        self.assertEqual(res_miss_sha["outcome"], "incomplete")
        self.assertIn("qa_build_receipt_artifact_mismatch", res_miss_sha["reasons"])
        self.assertIn("missing_subject_candidate_commit", res_miss_sha["reasons"])

        # Non-dict truthy artifact field must not raise AttributeError.
        exp_nondict_art = dict(exp_v2, artifact="not-a-dict")
        res_nondict = import_native_qa_export(
            export_doc=exp_nondict_art,
            report_doc=rep_v2,
            build_receipt_doc=br,
            expected_export_sha256=EXPORT_SHA,
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            expected_subject={"repository": REPO_ID, "base_commit": BASE, "candidate_commit": CAND, "tree": TREE, "artifact_sha256": ART_SHA},
            expected_criterion_ids=["C-1"],
        )
        self.assertEqual(res_nondict["outcome"], "passed", res_nondict["reasons"])

        # Omitted in-export export_sha256 MUST be bound to verify_export_result["export_sha256"].
        res_unbound_pin = import_native_qa_export(
            export_doc=exp_v2,
            report_doc=rep_v2,
            build_receipt_doc=br,
            expected_export_sha256=EXPORT_SHA,
            verify_export_result={"verified": True},
            expected_subject={"repository": REPO_ID, "base_commit": BASE, "candidate_commit": CAND, "tree": TREE, "artifact_sha256": ART_SHA},
            expected_criterion_ids=["C-1"],
        )
        self.assertEqual(res_unbound_pin["outcome"], "incomplete")
        self.assertIn("qa_export_sha256_mismatch", res_unbound_pin["reasons"])

        # Conflicting criterion status across report criteria list and checks must fail closed.
        rep_conflict = copy.deepcopy(rep_v2)
        rep_conflict["criteria"] = [{"criterion_id": "C-1", "result": "failed"}]
        rep_conflict["checks"] = [{"id": "CHK-1", "required": True, "status": "passed", "criterion_ids": ["C-1"]}]
        res_conflict = import_native_qa_export(
            export_doc=exp_v2,
            report_doc=rep_conflict,
            build_receipt_doc=br,
            expected_export_sha256=EXPORT_SHA,
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            expected_subject={"repository": REPO_ID, "base_commit": BASE, "candidate_commit": CAND, "tree": TREE, "artifact_sha256": ART_SHA},
            expected_criterion_ids=["C-1"],
        )
        self.assertIn("criteria_status_conflict:C-1", res_conflict["reasons"])
        self.assertNotEqual(res_conflict["outcome"], "passed")

        # Export-level criteria_results conflict with report criteria list fails closed too.
        exp_conflict = dict(exp_v2, criteria_results={"C-1": "passed"})
        rep_fail = copy.deepcopy(rep_v2)
        rep_fail["criteria"] = [{"criterion_id": "C-1", "result": "failed"}]
        rep_fail["checks"] = []
        res_exp_conflict = import_native_qa_export(
            export_doc=exp_conflict,
            report_doc=rep_fail,
            build_receipt_doc=br,
            expected_export_sha256=EXPORT_SHA,
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            expected_subject={"repository": REPO_ID, "base_commit": BASE, "candidate_commit": CAND, "tree": TREE, "artifact_sha256": ART_SHA},
            expected_criterion_ids=["C-1"],
        )
        self.assertIn("criteria_status_conflict:C-1", res_exp_conflict["reasons"])
        self.assertEqual(res_exp_conflict["criteria_results"]["C-1"], "failed")
        self.assertNotEqual(res_exp_conflict["outcome"], "passed")


        swap = import_native_qa_export(
            export_doc=_qa_export(commit="9" * 40),
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            expected_subject={"candidate_commit": CAND},
        )
        self.assertIn("subject_mismatch_candidate_commit", swap["reasons"])


class TestNativeCodeAdapter(unittest.TestCase):
    def test_positive_and_negative_code_receipt(self) -> None:
        br, ver = _build_receipt_and_ver()
        pos = import_native_code_receipt(
            integrity_receipt_doc=_code_integrity(),
            build_receipt_doc=br,
            build_verification_doc=ver,
            expected_subject={"repository": REPO_ID, "base_commit": BASE, "candidate_commit": CAND, "tree": TREE, "diff_sha256": DIFF_SHA},
            allowed_paths=["src/app.py"],
        )
        self.assertEqual(pos["schema"], NATIVE_CODE_IMPORT_SCHEMA)
        self.assertEqual(pos["outcome"], "passed")

        claim = _code_integrity()
        claim["all_green"] = True
        bad_claim = import_native_code_receipt(integrity_receipt_doc=claim)
        self.assertEqual(bad_claim["outcome"], "incomplete")
        self.assertIn("producer_self_claim_rejected", bad_claim["reasons"])

        oos = import_native_code_receipt(
            integrity_receipt_doc=_code_integrity(changed_paths=["src/app.py"], untracked_paths=["evil.py"]),
            allowed_paths=["src/app.py"],
        )
        self.assertIn("out_of_scope_path:evil.py", oos["reasons"])

        bad_br, bad_ver = _build_receipt_and_ver(lineage="mismatch")
        unver_br = import_native_code_receipt(
            integrity_receipt_doc=_code_integrity(),
            build_receipt_doc=bad_br,
            build_verification_doc=bad_ver,
        )
        self.assertIn("build_lineage_not_verified:mismatch", unver_br["reasons"])

    def test_real_code_sensei_integrity_and_handoff_shape(self) -> None:
        real_rec = {
            "schema": "sensei.code.integrity-receipt/1.0",
            "status": "verified_pass",
            "subject": {
                "repository_id": REPO_ID,
                "base_commit": BASE,
                "commit": CAND,
                "tree": TREE,
                "diff_sha256": DIFF_SHA,
            },
            "git_inventory": {
                "touched_paths": ["manager_sensei/initiative_cli.py"],
                "entries": [
                    {
                        "old_path": "manager_sensei/initiative_cli.py",
                        "new_path": "manager_sensei/initiative_cli.py",
                        "status": "M",
                    }
                ],
            },
            "working_inventory": {
                "untracked_product_files": [],
            },
        }
        real_handoff = {
            "schema": "sensei.code.candidate-handoff/1.0",
            "integrity_status": "verified_pass",
            "subject": {
                "repo": REPO_ID,
                "base": BASE,
                "head": CAND,
                "tree": TREE,
                "diff_sha256": DIFF_SHA,
            },
        }
        res = import_native_code_receipt(
            integrity_receipt_doc=real_rec,
            handoff_doc=real_handoff,
            expected_subject={
                "repository": REPO_ID,
                "base_commit": BASE,
                "candidate_commit": CAND,
                "tree": TREE,
                "diff_sha256": DIFF_SHA,
            },
            allowed_paths=["manager_sensei/initiative_cli.py"],
            producer_version="0.1.0a1",
        )
        self.assertEqual(res["outcome"], "passed", res["reasons"])
        self.assertEqual(res["changed_paths"], ["manager_sensei/initiative_cli.py"])
        self.assertEqual(res["subject"]["candidate_commit"], CAND)

        # Handoff-only subject binding (repo/base/head) also works cleanly.
        rec_no_subj = dict(real_rec)
        del rec_no_subj["subject"]
        res_ho = import_native_code_receipt(
            integrity_receipt_doc=rec_no_subj,
            handoff_doc=real_handoff,
            expected_subject={
                "repository": REPO_ID,
                "base_commit": BASE,
                "candidate_commit": CAND,
                "tree": TREE,
                "diff_sha256": DIFF_SHA,
            },
            allowed_paths=["manager_sensei/initiative_cli.py"],
        )
        self.assertEqual(res_ho["outcome"], "passed", res_ho["reasons"])

        # Out-of-scope rename old_path, uncommitted_tracked_changes, and untracked_product_files must fail closed.
        rec_bad = copy.deepcopy(real_rec)
        rec_bad["git_inventory"]["entries"][0]["old_path"] = "secret/other.py"
        rec_bad["working_inventory"]["untracked_product_files"] = ["evil.py"]
        rec_bad["working_inventory"]["uncommitted_tracked_changes"] = ["dirty.py"]
        res_bad = import_native_code_receipt(
            integrity_receipt_doc=rec_bad,
            handoff_doc=real_handoff,
            allowed_paths=["manager_sensei/initiative_cli.py"],
        )
        self.assertEqual(res_bad["outcome"], "incomplete")
        self.assertIn("out_of_scope_path:secret/other.py", res_bad["reasons"])
        self.assertIn("out_of_scope_path:evil.py", res_bad["reasons"])
        self.assertIn("out_of_scope_path:dirty.py", res_bad["reasons"])

        # Cross-document subject mismatch between integrity_receipt and handoff must fail closed.
        handoff_mismatch = copy.deepcopy(real_handoff)
        handoff_mismatch["subject"]["head"] = "9" * 40
        res_mismatch = import_native_code_receipt(
            integrity_receipt_doc=real_rec,
            handoff_doc=handoff_mismatch,
            allowed_paths=["manager_sensei/initiative_cli.py"],
        )
        self.assertEqual(res_mismatch["outcome"], "incomplete")
        self.assertEqual(res_mismatch["reasons"].count("subject_mismatch_candidate_commit"), 1)


class TestStrictNativeDeliveryLedger(unittest.TestCase):
    def _build_native_initiative(self, tmp: Path, mutate: str | None = None) -> tuple[InitiativeJournal, Path]:
        raw_plan = json.loads((EXAMPLES / "small-fix-plan.json").read_text(encoding="utf-8"))
        plan = plan_with_git_source(raw_plan, tmp / "checkout")
        repo_id = plan["source"]["repository"]
        db = tmp / "initiative.sqlite"
        j = InitiativeJournal(db, create=True)
        adm = j.admit(plan, "cmd-admit", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        eff = adm["effective_plan_digest"]
        adv_b = advance_initiative(j, command_id="cmd-b-adv", expected_seq=1, handoff_id="H-base", step="baseline")
        rec_b = record_initiative_receipt(
            j, command_id="cmd-b-rec", expected_seq=adv_b["seq"], handoff_id="H-base",
            receipt={
                "schema": "sensei.manager.initiative.receipt/1.0",
                "handoff_id": "H-base",
                "role": "qa",
                "purpose": "qualify_route",
                "obligation_id": "OB-baseline",
                "gate_stage": "baseline",
                "outcome": "passed",
                "artifacts": [{"kind": "native_receipt", "sha256": sha({"b": 1}), "bytes": 16}],
            },
        )
        seq = rec_b["seq"]
        bsha = rec_b["receipt_sha256"]
        seq = j.approve("cmd-app-base", seq, "baseline", "auth:base:1", plan["decision_owner"], eff, baseline_digest=bsha)["seq"]
        for kind in ("behavior", "implementation"):
            seq = j.approve(
                f"cmd-app-{kind}", seq, kind, f"auth:{kind}:1", plan["decision_owner"], eff,
                baseline_digest=bsha, allow_deterministic_derivation=True,
            )["seq"]

        with j._read_transaction():
            active_plan, active_meta = j._active_plan_locked()
        active_rev = int(active_meta["active_revision"])
        story = active_plan["stories"][0]
        sid = story["story_id"]
        cid = story["criterion_ids"][0]

        br_pre, ver_pre = _build_receipt_and_ver(stage="pre_merge", op_id="op-pre", receipt_id="br-pre", commit=CAND, tree=TREE)
        br_rel, ver_rel = _build_receipt_and_ver(
            stage="release",
            op_id="op-pre" if mutate == "duplicate_build_receipt_identity" else "op-land",
            receipt_id="br-pre" if mutate == "duplicate_build_receipt_identity" else "br-land",
            commit=CAND_LAND, tree=TREE_LAND,
        )
        code_imp = import_native_code_receipt(
            integrity_receipt_doc={
                **_code_integrity(changed_paths=["src/notes/title.py"]),
                "candidate": {"repository_id": repo_id, "base_commit": BASE, "commit": CAND, "tree": TREE, "diff_sha256": DIFF_SHA},
            },
            build_receipt_doc=br_pre,
            build_verification_doc=ver_pre,
        )
        rev_imp = import_native_review_receipt(
            result_doc=_review_result(),
            outcome_doc=_review_outcome(repository=repo_id),
            exit_code=0,
        )
        qa_imp = import_native_qa_export(
            export_doc=_qa_export(criteria_results={cid: "passed"}),
            verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
        )
        # Advance story handoff first.
        adv_s = advance_initiative(
            j, command_id=f"adv-{sid}", expected_seq=seq, handoff_id=f"H-{sid}",
            step="story", story_id=sid, resolved_base_commit=BASE,
        )
        code_rcpt: dict = {
            "schema": "sensei.manager.initiative.receipt/1.0",
            "handoff_id": f"H-{sid}",
            "role": "code",
            "purpose": "propose_patch",
            "story_id": sid,
            "plan_revision": active_rev,
            "effective_plan_digest": eff,
            "subject": {"repository": repo_id, "base_commit": BASE, "story_id": sid, "tree": TREE},
            "candidate_commit": CAND,
            "changed_paths": ["src/notes/title.py"],
            "outcome": "passed",
            "artifacts": [{"kind": "native_receipt", "sha256": sha({"s": sid}), "bytes": 16}],
            "native_evidence": copy.deepcopy(code_imp["native_evidence"]),
            "build_receipt": br_pre,
        }
        if mutate == "false_producer_claim":
            code_rcpt["producer_claim_only"] = True
        if mutate == "wrong_receipt":
            code_rcpt["native_evidence"]["producer"] = "qa-sensei"
        seq = record_initiative_receipt(
            j, command_id=f"rec-{sid}", expected_seq=adv_s["seq"], handoff_id=f"H-{sid}", receipt=code_rcpt,
        )["seq"]

        first_qa_oid = next((o["obligation_id"] for o in plan["obligations"] if o["role"] == "qa"), None)
        first_rev_oid = next((o["obligation_id"] for o in plan["obligations"] if o["role"] == "review"), None)
        first_code_oid = next((o["obligation_id"] for o in plan["obligations"] if o["role"] == "code"), None)
        for ob in plan["obligations"]:
            oid = ob["obligation_id"]
            role = ob["role"]
            if mutate == "missing_qa" and oid == first_qa_oid:
                continue
            target_c = CAND
            target_t = TREE
            if mutate == "stale_swapped_commit" and oid == first_qa_oid:
                target_c = "9" * 40
            if mutate == "stale_swapped_tree" and oid == first_qa_oid:
                target_t = "8" * 40
            adv = advance_initiative(
                j, command_id=f"adv-{oid}", expected_seq=seq, handoff_id=f"H-{oid}",
                step="obligation", obligation_id=oid, resolved_base_commit=BASE,
            )
            rcpt: dict = {
                "schema": "sensei.manager.initiative.receipt/1.0",
                "handoff_id": f"H-{oid}",
                "role": role,
                "purpose": ob["purpose"],
                "obligation_id": oid,
                "gate_stage": ob["gate_stage"],
                "plan_revision": active_rev,
                "effective_plan_digest": eff,
                "subject": {"repository": repo_id, "base_commit": BASE, "tree": target_t},
                "candidate_commit": target_c,
                "outcome": "passed",
                "artifacts": [{"kind": "native_receipt", "sha256": sha({"ob": oid, "r": role}), "bytes": 16}],
            }
            if role == "code":
                rcpt["changed_paths"] = ["src/notes/title.py"]
                rcpt["native_evidence"] = copy.deepcopy(code_imp["native_evidence"])
                rcpt["build_receipt"] = br_pre
                if oid == first_code_oid:
                    if mutate == "false_producer_claim":
                        rcpt["producer_claim_only"] = True
                    elif mutate == "wrong_receipt":
                        rcpt["native_evidence"]["producer"] = "qa-sensei"
            elif role == "review":
                rcpt["native_evidence"] = copy.deepcopy(rev_imp["native_evidence"])
                if oid == first_rev_oid:
                    if mutate == "missing_review_verdict":
                        del rcpt["native_evidence"]["native_verdict"]
                    elif mutate == "missing_review_coverage":
                        rcpt["native_evidence"]["coverage_complete"] = False
                    elif mutate == "unapproved_review":
                        rcpt["native_evidence"]["native_verdict"] = "changes_requested"
                    elif mutate == "harness_constructed":
                        rcpt["harness_constructed"] = True
                    elif mutate == "wrong_receipt" and first_code_oid is None:
                        rcpt["native_evidence"]["producer"] = "code-sensei"
            elif role == "qa":
                rcpt["verify_export"] = {"verified": True, "export_sha256": EXPORT_SHA}
                rcpt["observed_paths"] = ["src/notes/title.py"]
                rcpt["checks"] = [] if (mutate == "omitted_required_behavior" and oid == first_qa_oid) else [{"criterion_id": cid, "status": "passed"}]
                rcpt["native_evidence"] = copy.deepcopy(qa_imp["native_evidence"])
                if oid == first_qa_oid:
                    rcpt["build_receipt"] = br_pre
                    if mutate == "false_producer_claim" and first_code_oid is None:
                        rcpt["native_evidence"]["producer"] = "code-sensei"
                        rcpt["producer_claim_only"] = True
                elif mutate == "duplicate_build_receipt_identity":
                    rcpt["build_receipt"] = br_rel
            seq = record_initiative_receipt(
                j, command_id=f"rec-{oid}", expected_seq=adv["seq"], handoff_id=f"H-{oid}", receipt=rcpt,
            )["seq"]

        if mutate == "duplicate_build_receipt_identity":
            # Ensure at least one release-stage build_receipt collides directly via build_ledger check.
            from manager_sensei.delivery_ledger import build_delivery_ledger
            with j._read_transaction():
                ap, am = j._active_plan_locked()
                evs = [dict(r) for r in j.db.execute("SELECT * FROM evidence ORDER BY recorded_seq ASC").fetchall()]
            rel_ob = {"obligation_id": "OB-rel-dup", "role": "qa", "owning_scope": "initiative", "gate_stage": "release", "criterion_id": cid, "purpose": "verify_release"}
            ap_dup = copy.deepcopy(ap)
            ap_dup["obligations"] = list(ap_dup["obligations"]) + [rel_ob]
            evs_dup = list(evs) + [{
                "obligation_id": "OB-rel-dup",
                "outcome": "passed",
                "receipt_sha256": sha({"dup": 1}),
                "receipt_json": json.dumps({
                    "subject": {"repository": repo_id, "base_commit": BASE, "tree": TREE_LAND},
                    "candidate_commit": CAND_LAND,
                    "plan_revision": active_rev,
                    "effective_plan_digest": eff,
                    "verify_export": {"verified": True, "export_sha256": EXPORT_SHA},
                    "checks": [{"criterion_id": cid, "status": "passed"}],
                    "native_evidence": copy.deepcopy(qa_imp["native_evidence"]),
                    "build_receipt": br_rel,
                }),
            }]
            ledger = build_delivery_ledger(
                ap_dup, am, [], evs_dup, {}, {},
                scope="initiative",
                selected_obligations=[o["obligation_id"] for o in ap_dup["obligations"]],
                ob_eval={o["obligation_id"]: ([], [], [], []) for o in ap_dup["obligations"]},
                require_native_evidence=True,
            )
            self.assertIn("ledger_duplicate_build_receipt_identity", ledger["ledger_blockers"])
        return j, db

    def test_positive_and_replay_and_cli(self) -> None:
        with TemporaryDirectory() as td:
            j, db = self._build_native_initiative(Path(td))
            try:
                g1, rc1 = evaluate_initiative_gate(j, scope="pre-merge", require_native_evidence=True)
                g2, rc2 = evaluate_initiative_gate(j, scope="pre-merge", require_native_evidence=True)
            finally:
                j.close()
            self.assertEqual(rc1, 0, json.dumps(g1, indent=2))
            self.assertEqual(rc2, 0)
            self.assertEqual(g1["decision"], "passed")
            self.assertEqual(g1["delivery_ledger"]["schema"], DELIVERY_LEDGER_SCHEMA)
            self.assertTrue(g1["delivery_ledger"]["require_native_evidence"])
            self.assertEqual(g1["delivery_ledger"]["ledger_sha256"], g2["delivery_ledger"]["ledger_sha256"])
            self.assertIs(g1["delivery_authorized"], False)

            proc = subprocess.run(
                [sys.executable, "-m", "manager_sensei", "initiative", "gate", "--db", str(db), "--scope", "pre-merge", "--require-native-evidence", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            out = json.loads(proc.stdout)
            self.assertTrue(out["ok"])
            self.assertEqual(out["data"]["decision"], "passed")
            self.assertTrue(out["data"]["delivery_ledger"]["require_native_evidence"])

    def test_all_native_negative_controls_blocked(self) -> None:
        cases = (
            ("missing_qa", "missing_evidence:"),
            ("stale_swapped_commit", "ledger_cross_receipt_commit_mismatch"),
            ("stale_swapped_tree", "ledger_cross_receipt_tree_mismatch"),
            ("omitted_required_behavior", "ledger_missing_criterion_observation:"),
            ("wrong_receipt", "ledger_unverifiable_producer:"),
            ("false_producer_claim", "ledger_"),
            ("missing_review_verdict", "ledger_missing_native_review_verdict:"),
            ("missing_review_coverage", "ledger_missing_native_review_coverage:"),
            ("unapproved_review", "ledger_unapproved_native_review:"),
            ("harness_constructed", "ledger_unverifiable_producer:"),
        )
        for mutate, expected_fragment in cases:
            with self.subTest(mutate=mutate), TemporaryDirectory() as td:
                j, _ = self._build_native_initiative(Path(td), mutate=mutate)
                try:
                    gate, rc = evaluate_initiative_gate(j, scope="pre-merge", require_native_evidence=True)
                finally:
                    j.close()
                self.assertNotEqual(rc, 0, mutate)
                self.assertNotEqual(gate["decision"], "passed", mutate)
                sel = next((s for s in (gate.get("scopes") or []) if s.get("scope_id") == "pre-merge"), {})
                all_issues = (
                    list(gate.get("blockers") or [])
                    + list(sel.get("blockers") or [])
                    + list(sel.get("missing_evidence") or [])
                    + list(gate.get("delivery_ledger", {}).get("ledger_blockers") or [])
                )
                self.assertTrue(
                    any(expected_fragment in item for item in all_issues),
                    f"{mutate}: expected {expected_fragment!r} in {all_issues}",
                )

    def test_duplicate_build_receipt_identity_blocked(self) -> None:
        from manager_sensei.delivery_ledger import build_delivery_ledger
        with TemporaryDirectory() as td:
            j, _ = self._build_native_initiative(Path(td))
            try:
                with j._read_transaction():
                    ap, am = j._active_plan_locked()
                    evs = [dict(r) for r in j.db.execute("SELECT * FROM evidence ORDER BY recorded_seq ASC").fetchall()]
            finally:
                j.close()
            cid = ap["stories"][0]["criterion_ids"][0]
            repo_id = ap["source"]["repository"]
            active_rev = int(am["active_revision"])
            eff = str(am["active_effective_digest"])
            br_rel, _ = _build_receipt_and_ver(
                stage="release", op_id="op-pre", receipt_id="br-pre", commit=CAND_LAND, tree=TREE_LAND,
            )
            qa_land_imp = import_native_qa_export(
                export_doc=_qa_export(commit=CAND_LAND, tree=TREE_LAND, criteria_results={cid: "passed"}),
                verify_export_result={"verified": True, "export_sha256": EXPORT_SHA},
            )
            rel_ob = {
                "obligation_id": "OB-rel-dup",
                "role": "qa",
                "owning_scope": "initiative",
                "gate_stage": "release",
                "criterion_id": cid,
                "purpose": "verify_release",
            }
            ap_dup = copy.deepcopy(ap)
            ap_dup["obligations"] = list(ap_dup["obligations"]) + [rel_ob]
            evs_dup = list(evs) + [{
                "obligation_id": "OB-rel-dup",
                "outcome": "passed",
                "receipt_sha256": sha({"dup": 1}),
                "receipt_json": json.dumps({
                    "subject": {"repository": repo_id, "base_commit": BASE, "tree": TREE_LAND},
                    "candidate_commit": CAND_LAND,
                    "plan_revision": active_rev,
                    "effective_plan_digest": eff,
                    "verify_export": {"verified": True, "export_sha256": EXPORT_SHA},
                    "checks": [{"criterion_id": cid, "status": "passed"}],
                    "native_evidence": copy.deepcopy(qa_land_imp["native_evidence"]),
                    "build_receipt": br_rel,
                }),
            }]
            ledger = build_delivery_ledger(
                ap_dup, am, [], evs_dup, {}, {},
                scope="initiative",
                selected_obligations=[o["obligation_id"] for o in ap_dup["obligations"]],
                ob_eval={o["obligation_id"]: ([], [], [], []) for o in ap_dup["obligations"]},
                require_native_evidence=True,
            )
            self.assertIn("ledger_duplicate_build_receipt_identity", ledger["ledger_blockers"])

    def test_code_role_missing_subject_and_digest_blocked(self) -> None:
        from manager_sensei.delivery_ledger import build_delivery_ledger
        with TemporaryDirectory() as td:
            j, _ = self._build_native_initiative(Path(td))
            try:
                with j._read_transaction():
                    ap, am = j._active_plan_locked()
            finally:
                j.close()
            cid = ap["stories"][0]["criterion_ids"][0]
            sid = ap["stories"][0]["story_id"]
            active_rev = int(am["active_revision"])
            eff = str(am["active_effective_digest"])
            code_ob = {"obligation_id": "OB-code-nosubj", "role": "code", "owning_scope": sid, "gate_stage": "story", "criterion_id": cid, "purpose": "implement"}
            ap_c = copy.deepcopy(ap)
            ap_c["obligations"] = [code_ob]
            evs_c = [{
                "obligation_id": "OB-code-nosubj",
                "outcome": "passed",
                "receipt_sha256": sha({"c": 1}),
                "receipt_json": json.dumps({
                    "plan_revision": active_rev,
                    "effective_plan_digest": eff,
                    "subject": {"repository": ap["source"]["repository"]},
                    "native_evidence": {
                        "producer": "code-sensei",
                        "adapter_schema": NATIVE_CODE_IMPORT_SCHEMA,
                        "integrity_status": "verified_pass",
                        "outcome": "passed",
                        "receipt_digests": {},
                    },
                }),
            }]
            ledger = build_delivery_ledger(
                ap_c, am, [], evs_c, {}, {},
                scope="initiative",
                selected_obligations=["OB-code-nosubj"],
                ob_eval={"OB-code-nosubj": ([], [], [], [])},
                require_native_evidence=True,
            )
            self.assertIn("ledger_missing_subject:OB-code-nosubj", ledger["ledger_blockers"])
            self.assertIn("ledger_missing_receipt_digest:OB-code-nosubj", ledger["ledger_blockers"])

    def test_qa_export_digest_mismatch_blocked(self) -> None:
        from manager_sensei.delivery_ledger import build_delivery_ledger
        with TemporaryDirectory() as td:
            j, _ = self._build_native_initiative(Path(td))
            try:
                with j._read_transaction():
                    ap, am = j._active_plan_locked()
            finally:
                j.close()
            cid = ap["stories"][0]["criterion_ids"][0]
            sid = ap["stories"][0]["story_id"]
            qa_ob = {"obligation_id": "OB-qa-swap", "role": "qa", "owning_scope": sid, "gate_stage": "integration", "criterion_id": cid, "purpose": "verify_behavior"}
            ap_q = copy.deepcopy(ap)
            ap_q["obligations"] = [qa_ob]
            evs_q = [{
                "obligation_id": "OB-qa-swap",
                "outcome": "passed",
                "receipt_sha256": sha({"q": 1}),
                "receipt_json": json.dumps({
                    "plan_revision": int(am["active_revision"]),
                    "effective_plan_digest": str(am["active_effective_digest"]),
                    "subject": {"repository": ap["source"]["repository"], "base_commit": BASE, "tree": TREE},
                    "candidate_commit": CAND,
                    "verify_export": {"verified": True, "export_sha256": "f" * 64},
                    "checks": [{"criterion_id": cid, "status": "passed"}],
                    "native_evidence": {
                        "producer": "qa-sensei",
                        "adapter_schema": NATIVE_QA_IMPORT_SCHEMA,
                        "native_verdict": "passed",
                        "cleanup_status": "clean",
                        "export_sha256": EXPORT_SHA,
                        "plan_sha256": PLAN_SHA,
                        "oracle_sha256": ORACLE_SHA,
                    },
                }),
            }]
            ledger = build_delivery_ledger(
                ap_q, am, [], evs_q, {}, {},
                scope="initiative",
                selected_obligations=["OB-qa-swap"],
                ob_eval={"OB-qa-swap": ([], [], [], [])},
                require_native_evidence=True,
            )
            self.assertIn("ledger_qa_export_digest_mismatch:OB-qa-swap", ledger["ledger_blockers"])


if __name__ == "__main__":
    unittest.main()
