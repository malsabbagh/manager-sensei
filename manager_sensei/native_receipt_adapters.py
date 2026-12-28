"""Strict, fail-closed importers for native peer Sensei CLI receipts.

Reconciles authentic outputs from independently installed ``review-sensei``,
``qa-sensei``, and ``code-sensei`` CLIs without inferring missing verdicts,
fabricating coverage from diff inventories, or treating producer self-claims
as verification evidence.
"""
from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from .core import COMMIT, HEX, sha

NATIVE_REVIEW_IMPORT_SCHEMA = "sensei.manager.native-review-import/1.0"
NATIVE_QA_IMPORT_SCHEMA = "sensei.manager.native-qa-import/1.0"
NATIVE_CODE_IMPORT_SCHEMA = "sensei.manager.native-code-import/1.0"

REVIEW_COMPLETED_STATUSES = frozenset({"reviewed"})
REVIEW_INCOMPLETE_STATUSES = frozenset({
    "partial",
    "skipped_stale",
    "skipped_policy",
    "provider_failed",
    "budget_exhausted",
    "publication_failed",
    "already_published",
    "action_required",
})


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and bool(HEX.fullmatch(value))


def _is_commit(value: object) -> bool:
    return isinstance(value, str) and bool(COMMIT.fullmatch(value))


def _norm_path(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip().replace("\\", "/")
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned.startswith("/") or (cleaned.endswith("/") and cleaned == "/"):
        return None
    p = PurePosixPath(cleaned)
    if p.is_absolute() or ".." in p.parts:
        return None
    return p.as_posix()


def _path_allowed(path: str, allowed_prefixes: list[str] | tuple[str, ...]) -> bool:
    norm = _norm_path(path)
    if norm is None:
        return False
    target = PurePosixPath(norm)
    for raw_prefix in allowed_prefixes:
        ap = _norm_path(raw_prefix)
        if ap is None:
            continue
        parent = PurePosixPath(ap)
        if target == parent or parent in target.parents:
            return True
    return False


def _path_excluded(path: str, excluded_paths: list[str] | tuple[str, ...]) -> bool:
    norm = _norm_path(path)
    if norm is None:
        return False
    target = PurePosixPath(norm)
    for raw_ex in excluded_paths:
        ep = _norm_path(raw_ex)
        if ep is None:
            continue
        ex = PurePosixPath(ep)
        if target == ex or ex in target.parents:
            return True
    return False


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _check_expected_subject(
    observed: dict[str, Any],
    expected: dict[str, Any] | None,
    reasons: list[str],
    *,
    require_fields: tuple[str, ...] = (),
) -> None:
    if expected is None:
        return
    for key in require_fields:
        exp_val = expected.get(key)
        if not exp_val:
            continue
        obs_val = observed.get(key)
        if not obs_val:
            reasons.append(f"missing_subject_{key}")
        elif obs_val != exp_val:
            reasons.append(f"subject_mismatch_{key}")


def _extract_review_coverage(
    result_doc: dict[str, Any] | None,
    envelope_doc: dict[str, Any] | None,
    reasons: list[str],
) -> tuple[bool, list[str], int]:
    """Extract affirmative coverage strictly from native CoverageManifest or verified envelope.

    Never infers covered paths or hunks from a diff inventory alone.
    """
    if isinstance(result_doc, dict):
        cov = result_doc.get("coverage")
        if isinstance(cov, dict):
            enum_ok = cov.get("enumeration_complete") is True
            fully_ok = cov.get("fully_reviewed") is True
            files = cov.get("files")
            hunks = cov.get("hunks")
            if not enum_ok:
                reasons.append("coverage_enumeration_incomplete")
            if not isinstance(files, list) or not files:
                reasons.append("coverage_files_missing")
                return False, [], 0
            reviewed_paths: list[str] = []
            files_all_reviewed = True
            for entry in files:
                if not isinstance(entry, dict):
                    files_all_reviewed = False
                    reasons.append("coverage_file_entry_invalid")
                    continue
                if entry.get("outcome") != "reviewed":
                    files_all_reviewed = False
                elif isinstance(entry.get("path"), str) and entry["path"]:
                    reviewed_paths.append(entry["path"])
            hunks_all_reviewed = True
            reviewed_hunks = 0
            if hunks is None:
                hunks_all_reviewed = False
                reasons.append("coverage_hunks_missing")
            elif not isinstance(hunks, list):
                hunks_all_reviewed = False
                reasons.append("coverage_hunks_invalid")
            else:
                for hentry in hunks:
                    if not isinstance(hentry, dict):
                        hunks_all_reviewed = False
                        reasons.append("coverage_hunk_entry_invalid")
                        continue
                    if hentry.get("outcome") == "reviewed":
                        reviewed_hunks += 1
                    else:
                        hunks_all_reviewed = False
            if not fully_ok or not files_all_reviewed or not hunks_all_reviewed:
                reasons.append("coverage_incomplete")
                return False, _dedupe(reviewed_paths), reviewed_hunks
            return True, _dedupe(reviewed_paths), reviewed_hunks

        # Explicit flat boolean only accepted if paired with affirmative path list? No —
        # require CoverageManifest dict from native review-sensei result JSON.
        reasons.append("missing_native_review_coverage")
        return False, [], 0

    if isinstance(envelope_doc, dict) and envelope_doc.get("schema") == "sensei.review/1.0":
        if envelope_doc.get("coverage_complete") is True:
            c_paths = envelope_doc.get("covered_paths")
            c_hunks = envelope_doc.get("covered_hunks")
            if isinstance(c_paths, list) and all(isinstance(p, str) and p for p in c_paths) and type(c_hunks) is int and c_hunks >= 0:
                return True, _dedupe(list(c_paths)), c_hunks
        reasons.append("coverage_incomplete")
        return False, [], 0

    reasons.append("missing_native_review_coverage")
    return False, [], 0


def import_native_review_receipt(
    *,
    result_doc: dict[str, Any] | None,
    outcome_doc: dict[str, Any] | None = None,
    envelope_doc: dict[str, Any] | None = None,
    delivery_assessment_doc: dict[str, Any] | None = None,
    expected_subject: dict[str, Any] | None = None,
    expected_diff_sha256: str | None = None,
    exit_code: int | None = None,
    producer_version: str | None = None,
) -> dict[str, Any]:
    """Strictly validate and normalize native ReviewSensei outputs (fail closed).

    ``exit_code == 0`` alone never implies approval or complete coverage. Both
    an explicit native completion/verdict signal and affirmative coverage
    manifest are required before ``verdict == "approved"`` is emitted.
    """
    reasons: list[str] = []
    if not isinstance(result_doc, dict):
        reasons.append("missing_native_review_result")

    # 1. Explicit native review_status on ReviewResult JSON.
    review_status = result_doc.get("review_status") if isinstance(result_doc, dict) else None
    if isinstance(result_doc, dict):
        if not isinstance(review_status, str) or not review_status.strip():
            reasons.append("missing_native_review_status")
        elif review_status.strip().lower() != "complete":
            reasons.append(f"review_status_not_complete:{review_status.strip().lower()}")

    # 2. Explicit native verdict / completion signal (RunOutcome or verified sensei.review/1.0 envelope).
    outcome_status: str | None = None
    has_explicit_verdict = False
    envelope_verdict: str | None = None
    if isinstance(outcome_doc, dict):
        raw_status = outcome_doc.get("status")
        if isinstance(raw_status, str) and raw_status.strip():
            outcome_status = raw_status.strip().lower()
            has_explicit_verdict = True
            if outcome_status not in REVIEW_COMPLETED_STATUSES:
                reasons.append(f"outcome_status:{outcome_status}")
        else:
            reasons.append("missing_native_review_verdict")
    elif isinstance(envelope_doc, dict) and envelope_doc.get("schema") == "sensei.review/1.0":
        raw_env_verdict = envelope_doc.get("verdict")
        if isinstance(raw_env_verdict, str) and raw_env_verdict.strip().lower() in ("approved", "changes_requested", "incomplete"):
            envelope_verdict = raw_env_verdict.strip().lower()
            has_explicit_verdict = True
        else:
            reasons.append("missing_native_review_verdict")
    else:
        reasons.append("missing_native_review_verdict")

    # 3. Affirmative coverage (never inferred from diff inventory alone).
    coverage_complete, covered_paths, covered_hunks = _extract_review_coverage(result_doc, envelope_doc, reasons)

    # 4. Findings & ReviewVerdict inspection.
    findings: list[dict[str, Any]] = []
    blocking_count = 0
    for report in (result_doc, outcome_doc):
        if not isinstance(report, dict):
            continue
        if (any(key in report and report[key] != "stop" for key in ("finish_reason", "done_reason"))
                or ("done" in report and report["done"] is not True)):
            reasons.append("incomplete_provider_output")
    if isinstance(result_doc, dict):
        raw_comments = result_doc.get("comments")
        if not isinstance(raw_comments, list):
            reasons.append("invalid_comments_shape")
        else:
            for idx, cm in enumerate(raw_comments):
                if not isinstance(cm, dict):
                    reasons.append("invalid_comment_entry")
                    continue
                sev = str(cm.get("severity") or "medium").lower()
                if "blocking" in cm:
                    if type(cm["blocking"]) is not bool:
                        reasons.append("invalid_comment_blocking_flag")
                        is_blocking = True
                    else:
                        is_blocking = cm["blocking"]
                else:
                    is_blocking = bool(cm.get("category") == "required_fix" or sev in ("critical", "high"))
                if is_blocking:
                    blocking_count += 1
                    if not isinstance(cm.get("body"), str) or not cm["body"].strip():
                        reasons.append("missing_blocking_feedback")
                findings.append({
                    "fingerprint": str(cm.get("fingerprint") or f"finding-{idx}"),
                    "path": str(cm.get("path") or "unknown"),
                    "line": cm.get("line"),
                    "severity": sev,
                    "blocking": is_blocking,
                    "status": "open" if is_blocking else "advisory",
                    "body": str(cm.get("body") or ""),
                })

        rv = result_doc.get("review_verdict")
        if rv is not None:
            if not isinstance(rv, dict):
                reasons.append("invalid_review_verdict_object")
            else:
                if rv.get("unselected_blocking_defect") is True:
                    blocking_count += 1
                    reasons.append("unselected_blocking_defect")
                if rv.get("unselected_human_decision") is True:
                    reasons.append("unselected_human_decision")
                admission = rv.get("selected_admission")
                if isinstance(admission, str):
                    if "B" in admission:
                        blocking_count += 1
                    if "H" in admission:
                        reasons.append("selected_human_decision")

    # 5. Optional delivery-assessment reconciliation (Review #864).
    if delivery_assessment_doc is not None:
        if not isinstance(delivery_assessment_doc, dict) or delivery_assessment_doc.get("schema") != "sensei.review.delivery-assessment/1.0":
            reasons.append("invalid_delivery_assessment")
        else:
            da_status = str(delivery_assessment_doc.get("overall_status") or delivery_assessment_doc.get("status") or "").lower()
            if da_status not in ("supported", "verified", "passed"):
                reasons.append(f"delivery_assessment_not_supported:{da_status or 'missing'}")

    # 6. Subject and diff digest binding.
    observed_subject: dict[str, Any] = {
        "repository": None,
        "base_commit": None,
        "candidate_commit": None,
        "tree": None,
        "diff_sha256": None,
    }
    if isinstance(outcome_doc, dict):
        observed_subject["repository"] = outcome_doc.get("repository") or observed_subject["repository"]
        observed_subject["base_commit"] = outcome_doc.get("base_sha") or observed_subject["base_commit"]
        observed_subject["candidate_commit"] = outcome_doc.get("head_sha") or observed_subject["candidate_commit"]
    if isinstance(envelope_doc, dict) and isinstance(envelope_doc.get("candidate"), dict):
        cand = envelope_doc["candidate"]
        if observed_subject["base_commit"] and cand.get("base_sha") and observed_subject["base_commit"] != cand.get("base_sha"):
            reasons.append("subject_mismatch_base_commit")
        if observed_subject["candidate_commit"] and cand.get("head_sha") and observed_subject["candidate_commit"] != cand.get("head_sha"):
            reasons.append("subject_mismatch_candidate_commit")
        observed_subject["base_commit"] = observed_subject["base_commit"] or cand.get("base_sha")
        observed_subject["candidate_commit"] = observed_subject["candidate_commit"] or cand.get("head_sha")
        observed_subject["diff_sha256"] = cand.get("diff_sha256")
    if isinstance(expected_subject, dict):
        if expected_subject.get("tree"):
            observed_subject["tree"] = expected_subject.get("tree") if observed_subject["candidate_commit"] == expected_subject.get("candidate_commit") else None
        _check_expected_subject(
            observed_subject,
            expected_subject,
            reasons,
            require_fields=("base_commit", "candidate_commit"),
        )
        if expected_subject.get("repository") and observed_subject.get("repository") and observed_subject["repository"] != expected_subject["repository"]:
            reasons.append("subject_mismatch_repository")
    if expected_diff_sha256 is not None and observed_subject.get("diff_sha256") is not None:
        if observed_subject["diff_sha256"] != expected_diff_sha256:
            reasons.append("diff_digest_mismatch")

    # 7. Process exit code check (never grants approval on 0).
    if exit_code is not None and exit_code != 0:
        if exit_code == 1 and blocking_count > 0:
            reasons.append("exit_code_required_fixes")
        else:
            reasons.append(f"nonzero_exit_code:{exit_code}")

    # 8. Final fail-closed verdict classification.
    reasons = _dedupe(reasons)
    blocking_only_reasons = {"exit_code_required_fixes", "unselected_blocking_defect"}
    hard_incomplete_reasons = [r for r in reasons if r not in blocking_only_reasons]
    if not has_explicit_verdict or not coverage_complete or hard_incomplete_reasons:
        verdict = "incomplete"
        outcome = "incomplete"
    elif blocking_count > 0 or envelope_verdict == "changes_requested":
        verdict = "changes_requested"
        outcome = "failed"
    elif envelope_verdict == "incomplete":
        verdict = "incomplete"
        outcome = "incomplete"
    elif exit_code in (None, 0):
        verdict = "approved"
        outcome = "passed"
    else:
        verdict = "incomplete"
        outcome = "incomplete"

    result_sha = sha(result_doc) if isinstance(result_doc, dict) else None
    outcome_sha = sha(outcome_doc) if isinstance(outcome_doc, dict) else None
    envelope_sha = sha(envelope_doc) if isinstance(envelope_doc, dict) else None
    receipt_digests = {
        k: v for k, v in (
            ("result_sha256", result_sha),
            ("outcome_sha256", outcome_sha),
            ("envelope_sha256", envelope_sha),
        )
        if v is not None
    }
    return {
        "schema": NATIVE_REVIEW_IMPORT_SCHEMA,
        "producer": "review-sensei",
        "producer_version": producer_version,
        "verdict": verdict,
        "outcome": outcome,
        "review_status": review_status,
        "outcome_status": outcome_status,
        "coverage_complete": coverage_complete,
        "coverage_inferred_from_inventory": False,
        "covered_paths": covered_paths,
        "covered_hunks": covered_hunks,
        "unresolved_blocking": blocking_count,
        "findings": findings,
        "subject": observed_subject,
        "receipt_digests": receipt_digests,
        "reasons": reasons,
        "native_evidence": {
            "producer": "review-sensei",
            "adapter_schema": NATIVE_REVIEW_IMPORT_SCHEMA,
            "producer_version": producer_version,
            "native_verdict": verdict,
            "review_status": review_status,
            "outcome_status": outcome_status,
            "coverage_complete": coverage_complete,
            "coverage_inferred_from_inventory": False,
            "unresolved_blocking": blocking_count,
            "receipt_digests": receipt_digests,
            "reasons": reasons,
        },
    }


def _extract_qa_criteria(
    export_doc: dict[str, Any] | None,
    report_doc: dict[str, Any] | None,
    reasons: list[str] | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    obs: dict[str, str] = {}
    checks_out: list[dict[str, Any]] = []

    def _record(cid: str, raw_st: str) -> None:
        norm_st = raw_st.strip().lower()
        if cid in obs and obs[cid] != norm_st:
            if reasons is not None:
                reasons.append(f"criteria_status_conflict:{cid}")
            if norm_st in ("failed", "fail"):
                obs[cid] = norm_st
            return
        obs[cid] = norm_st

    for doc in (export_doc, report_doc):
        if not isinstance(doc, dict):
            continue
        cr = doc.get("criteria_results") or doc.get("criterion_results")
        if isinstance(cr, dict):
            for cid, val in cr.items():
                if not isinstance(cid, str):
                    continue
                if isinstance(val, str):
                    _record(cid, val)
                elif isinstance(val, dict):
                    st = val.get("status") or val.get("outcome") or val.get("verdict")
                    if isinstance(st, str):
                        _record(cid, st)
        crit_list = doc.get("criteria")
        if isinstance(crit_list, list):
            for entry in crit_list:
                if not isinstance(entry, dict):
                    continue
                cid = entry.get("criterion_id")
                st = entry.get("result") or entry.get("status") or entry.get("outcome") or entry.get("verdict")
                if isinstance(cid, str) and isinstance(st, str):
                    _record(cid, st)
        checks = doc.get("checks")
        if isinstance(checks, list):
            for chk in checks:
                if not isinstance(chk, dict):
                    continue
                st = chk.get("status") or chk.get("outcome") or chk.get("verdict")
                if not isinstance(st, str):
                    continue
                cid = chk.get("criterion_id")
                cids = chk.get("criterion_ids")
                if isinstance(cid, str):
                    _record(cid, st)
                if isinstance(cids, list):
                    for item in cids:
                        if isinstance(item, str):
                            _record(item, st)
                checks_out.append(dict(chk))
    return obs, checks_out


def import_native_qa_export(
    *,
    export_doc: dict[str, Any] | None,
    verify_export_result: dict[str, Any] | None,
    gate_doc: dict[str, Any] | None = None,
    report_doc: dict[str, Any] | None = None,
    build_receipt_doc: dict[str, Any] | None = None,
    expected_export_sha256: str | None = None,
    expected_subject: dict[str, Any] | None = None,
    expected_criterion_ids: tuple[str, ...] | list[str] = (),
    require_integration: bool = False,
    require_formal: bool = False,
    producer_version: str | None = None,
) -> dict[str, Any]:
    """Strictly validate and normalize a native QASensei export bundle (fail closed)."""
    reasons: list[str] = []
    if not isinstance(export_doc, dict):
        reasons.append("missing_qa_export")
        export_schema = None
        raw_verdict = None
        cleanup_status = None
        plan_sha = None
        oracle_sha = None
        export_sha = None
    else:
        export_schema = export_doc.get("schema")
        if export_schema not in ("sensei.qa/2.0", "sensei.qa/1.0"):
            reasons.append("invalid_qa_export_schema")
        raw_verdict = export_doc.get("verdict")
        if not isinstance(raw_verdict, str) or not raw_verdict.strip():
            reasons.append("missing_qa_verdict")
            raw_verdict = None
        else:
            raw_verdict = raw_verdict.strip().lower()
        cleanup_status = export_doc.get("cleanup_status")
        if cleanup_status != "clean":
            reasons.append(f"unclean_qa_cleanup:{cleanup_status or 'missing'}")
        plan_sha = export_doc.get("plan_sha256")
        oracle_sha = export_doc.get("oracle_sha256")
        raw_export_sha = export_doc.get("export_sha256")
        if raw_export_sha is not None and expected_export_sha256 is not None and raw_export_sha != expected_export_sha256:
            reasons.append("qa_export_sha256_mismatch")
        export_sha = raw_export_sha if raw_export_sha is not None else expected_export_sha256
        if not _is_hex64(plan_sha):
            reasons.append("missing_or_invalid_plan_sha256")
        if not _is_hex64(oracle_sha):
            reasons.append("missing_or_invalid_oracle_sha256")
        if not _is_hex64(export_sha):
            reasons.append("missing_or_invalid_export_sha256")
            export_sha = None

    # Independent verify-export proof is mandatory.
    verify_ok = False
    if not isinstance(verify_export_result, dict) or verify_export_result.get("verified") is not True:
        reasons.append("missing_or_unverified_qa_export")
    else:
        verify_ok = True
        v_sha = verify_export_result.get("export_sha256")
        if (
            isinstance(export_doc, dict)
            and export_doc.get("export_sha256") is None
            and expected_export_sha256 is not None
        ):
            if not _is_hex64(v_sha) or v_sha != expected_export_sha256:
                reasons.append("qa_export_sha256_mismatch")
                verify_ok = False
        elif v_sha is not None and export_sha is not None and v_sha != export_sha:
            reasons.append("qa_export_sha256_mismatch")
            verify_ok = False

    # Optional gate doc cross-check.
    if gate_doc is not None:
        if not isinstance(gate_doc, dict):
            reasons.append("invalid_qa_gate_doc")
        else:
            gv = str(gate_doc.get("verdict") or "").strip().lower()
            gc = gate_doc.get("cleanup_status")
            if gv != raw_verdict:
                reasons.append("qa_gate_verdict_mismatch")
            if gv != "passed":
                reasons.append(f"qa_gate_not_passed:{gv or 'missing'}")
            if gc != "clean":
                reasons.append(f"qa_gate_unclean_cleanup:{gc or 'missing'}")

    # Subject validation.
    observed_subject: dict[str, Any] = {
        "repository": None,
        "base_commit": None,
        "candidate_commit": None,
        "tree": None,
        "artifact_sha256": None,
    }
    for doc in (export_doc, report_doc, gate_doc):
        if not isinstance(doc, dict):
            continue
        subj = doc.get("subject") if isinstance(doc.get("subject"), dict) else {}
        cand = doc.get("candidate") if isinstance(doc.get("candidate"), dict) else {}
        art = subj.get("artifact") if isinstance(subj.get("artifact"), dict) else {}
        observed_subject["repository"] = observed_subject["repository"] or subj.get("repository") or cand.get("repository")
        observed_subject["base_commit"] = observed_subject["base_commit"] or subj.get("base_commit") or cand.get("base_commit")
        observed_subject["candidate_commit"] = (
            observed_subject["candidate_commit"]
            or doc.get("candidate_commit")
            or subj.get("commit")
            or cand.get("commit")
        )
        observed_subject["tree"] = observed_subject["tree"] or subj.get("tree") or cand.get("tree")
        art_doc = doc.get("artifact") if isinstance(doc.get("artifact"), dict) else {}
        observed_subject["artifact_sha256"] = (
            observed_subject["artifact_sha256"]
            or doc.get("observed_artifact_sha256")
            or art_doc.get("observed_artifact_sha256")
            or art.get("expected_sha256")
            or doc.get("subject_digest")
        )
    # Only bind source identity from a build receipt when QA's export verified lineage.
    if (
        isinstance(build_receipt_doc, dict)
        and isinstance(export_doc, dict)
        and export_doc.get("lineage_verified") is True
    ):
        br_art = build_receipt_doc.get("output_sha256")
        obs_art = observed_subject["artifact_sha256"]
        if build_receipt_doc.get("schema") != "sensei.code.build-receipt/1.0":
            reasons.append("qa_build_receipt_artifact_mismatch")
        elif not _is_hex64(br_art) or not _is_hex64(obs_art) or br_art != obs_art:
            reasons.append("qa_build_receipt_artifact_mismatch")
        else:
            observed_subject["repository"] = observed_subject["repository"] or build_receipt_doc.get("repository")
            observed_subject["base_commit"] = observed_subject["base_commit"] or build_receipt_doc.get("base_commit")
            observed_subject["candidate_commit"] = observed_subject["candidate_commit"] or build_receipt_doc.get("commit")
            observed_subject["tree"] = observed_subject["tree"] or build_receipt_doc.get("tree")
    if isinstance(expected_subject, dict):
        _check_expected_subject(
            observed_subject,
            expected_subject,
            reasons,
            require_fields=("repository", "base_commit", "candidate_commit", "tree", "artifact_sha256"),
        )

    # Criterion-level check observations.
    crit_obs, checks_out = _extract_qa_criteria(export_doc, report_doc, reasons)
    for cid in expected_criterion_ids:
        st = crit_obs.get(cid)
        if st is None:
            reasons.append(f"missing_criterion_observation:{cid}")
        elif st not in ("passed", "pass", "verified"):
            reasons.append(f"criterion_not_passed:{cid}:{st}")

    # Optional required integration / formal lanes.
    integration_verified = False
    formal_verified = False
    if isinstance(export_doc, dict):
        int_info = export_doc.get("integration")
        if isinstance(int_info, dict):
            integration_verified = str(int_info.get("status") or int_info.get("verdict") or "").lower() in ("passed", "pass", "verified")
        elif any(
            isinstance(c, dict) and c.get("kind") == "integration" and str(c.get("status") or c.get("outcome") or "").lower() in ("passed", "pass", "verified")
            for c in checks_out
        ):
            integration_verified = True
        formal_info = export_doc.get("formal")
        if isinstance(formal_info, dict):
            formal_verified = (
                formal_info.get("checked_by_tool") is True
                and str(formal_info.get("status") or formal_info.get("verdict") or "").lower() in ("proved", "passed", "verified")
            )
    if require_integration and not integration_verified:
        reasons.append("missing_integration_evidence")
    if require_formal and not formal_verified:
        reasons.append("missing_formal_evidence")

    reasons = _dedupe(reasons)
    if raw_verdict == "failed" or any(r.startswith("criterion_not_passed:") and (r.endswith(":failed") or r.endswith(":fail")) for r in reasons):
        outcome = "failed"
    elif raw_verdict == "passed" and verify_ok and not reasons:
        outcome = "passed"
    else:
        outcome = "incomplete"

    receipt_digests = {
        k: v for k, v in (
            ("export_sha256", export_sha if _is_hex64(export_sha) else None),
            ("plan_sha256", plan_sha if _is_hex64(plan_sha) else None),
            ("oracle_sha256", oracle_sha if _is_hex64(oracle_sha) else None),
        )
        if v is not None
    }
    return {
        "schema": NATIVE_QA_IMPORT_SCHEMA,
        "producer": "qa-sensei",
        "producer_version": producer_version,
        "verdict": raw_verdict or "incomplete",
        "outcome": outcome,
        "cleanup_status": cleanup_status,
        "verify_export": {"verified": verify_ok, "export_sha256": export_sha if _is_hex64(export_sha) else None},
        "criteria_results": crit_obs,
        "checks": checks_out,
        "subject": observed_subject,
        "receipt_digests": receipt_digests,
        "integration_verified": integration_verified,
        "formal_verified": formal_verified,
        "reasons": reasons,
        "native_evidence": {
            "producer": "qa-sensei",
            "adapter_schema": NATIVE_QA_IMPORT_SCHEMA,
            "producer_version": producer_version,
            "native_verdict": raw_verdict or "incomplete",
            "cleanup_status": cleanup_status,
            "export_sha256": export_sha if _is_hex64(export_sha) else None,
            "plan_sha256": plan_sha if _is_hex64(plan_sha) else None,
            "oracle_sha256": oracle_sha if _is_hex64(oracle_sha) else None,
            "receipt_digests": receipt_digests,
            "require_integration": require_integration,
            "integration_verified": integration_verified,
            "require_formal": require_formal,
            "formal_verified": formal_verified,
            "reasons": reasons,
        },
    }


def import_native_code_receipt(
    *,
    integrity_receipt_doc: dict[str, Any] | None = None,
    handoff_doc: dict[str, Any] | None = None,
    staged_run_doc: dict[str, Any] | None = None,
    build_receipt_doc: dict[str, Any] | None = None,
    build_verification_doc: dict[str, Any] | None = None,
    expected_subject: dict[str, Any] | None = None,
    allowed_paths: tuple[str, ...] | list[str] = (),
    excluded_paths: tuple[str, ...] | list[str] = (),
    producer_version: str | None = None,
) -> dict[str, Any]:
    """Strictly validate and normalize native CodeSensei integrity/build receipts (fail closed)."""
    reasons: list[str] = []
    rec = integrity_receipt_doc
    if rec is None and isinstance(staged_run_doc, dict):
        embedded = staged_run_doc.get("integrity_receipt")
        if isinstance(embedded, dict):
            rec = embedded

    integrity_status: str | None = None
    if not isinstance(rec, dict):
        reasons.append("missing_native_code_integrity")
    else:
        if rec.get("schema") != "sensei.code.integrity-receipt/1.0":
            reasons.append("invalid_code_integrity_schema")
        raw_st = rec.get("status")
        if isinstance(raw_st, str) and raw_st.strip():
            integrity_status = raw_st.strip().lower()
            if integrity_status != "verified_pass":
                reasons.append(f"code_integrity_not_passed:{integrity_status}")
        else:
            reasons.append("missing_code_integrity_status")
        if (
            rec.get("producer_claim_only") is True
            or rec.get("implemented") is True
            or rec.get("tested") is True
            or rec.get("all_green") is True
            or rec.get("self_reported_done") is True
        ):
            reasons.append("producer_self_claim_rejected")

    if isinstance(staged_run_doc, dict):
        if staged_run_doc.get("verified_pass") is not True:
            reasons.append("staged_run_not_verified_pass")

    # Observed paths check.
    changed_paths: list[str] = []
    untracked_paths: list[str] = []
    if isinstance(rec, dict):
        inv = rec.get("inventory") if isinstance(rec.get("inventory"), dict) else {}
        git_inv = rec.get("git_inventory") if isinstance(rec.get("git_inventory"), dict) else {}
        work_inv = rec.get("working_inventory") if isinstance(rec.get("working_inventory"), dict) else {}
        raw_changed = (
            rec.get("changed_paths")
            if isinstance(rec.get("changed_paths"), list)
            else (
                inv.get("changed_paths")
                if isinstance(inv.get("changed_paths"), list)
                else git_inv.get("touched_paths")
            )
        )
        raw_untracked = (
            rec.get("untracked_paths")
            if isinstance(rec.get("untracked_paths"), list)
            else (
                inv.get("untracked_paths")
                if isinstance(inv.get("untracked_paths"), list)
                else work_inv.get("untracked_product_files")
            )
        )
        if isinstance(raw_changed, list):
            changed_paths = [p for p in raw_changed if isinstance(p, str) and p]
        if isinstance(git_inv.get("entries"), list):
            entry_paths: list[str] = []
            for entry in git_inv["entries"]:
                if isinstance(entry, dict):
                    for key in ("old_path", "new_path"):
                        val = entry.get(key)
                        if isinstance(val, str) and val:
                            entry_paths.append(val)
            changed_paths = _dedupe(changed_paths + entry_paths)
        if isinstance(raw_untracked, list):
            untracked_paths = [p for p in raw_untracked if isinstance(p, str) and p]
        if isinstance(work_inv.get("uncommitted_tracked_changes"), list):
            uncommitted_paths = [p for p in work_inv["uncommitted_tracked_changes"] if isinstance(p, str) and p]
            changed_paths = _dedupe(changed_paths + uncommitted_paths)
        all_paths = _dedupe(changed_paths + untracked_paths)
        if allowed_paths or excluded_paths:
            for p in all_paths:
                if _path_excluded(p, excluded_paths):
                    reasons.append(f"excluded_path_touched:{p}")
                elif allowed_paths and not _path_allowed(p, allowed_paths):
                    reasons.append(f"out_of_scope_path:{p}")

    # Subject validation.
    observed_subject: dict[str, Any] = {
        "repository": None,
        "base_commit": None,
        "candidate_commit": None,
        "tree": None,
        "diff_sha256": None,
    }
    for doc in (rec, handoff_doc):
        if not isinstance(doc, dict):
            continue
        if isinstance(doc.get("candidate"), dict):
            cand = doc["candidate"]
        elif isinstance(doc.get("subject"), dict):
            cand = doc["subject"]
        else:
            cand = doc
        doc_fields = {
            "repository": cand.get("repository_id") or cand.get("repository") or cand.get("repo"),
            "base_commit": cand.get("base_commit") or cand.get("base"),
            "candidate_commit": cand.get("commit") or cand.get("candidate_commit") or cand.get("head"),
            "tree": cand.get("tree"),
            "diff_sha256": cand.get("diff_sha256"),
        }
        for key, val in doc_fields.items():
            if not val:
                continue
            if observed_subject[key] and observed_subject[key] != val:
                reasons.append(f"subject_mismatch_{key}")
            elif not observed_subject[key]:
                observed_subject[key] = val
    if isinstance(expected_subject, dict):
        _check_expected_subject(
            observed_subject,
            expected_subject,
            reasons,
            require_fields=("repository", "base_commit", "candidate_commit", "tree", "diff_sha256"),
        )

    # Optional build receipt lineage validation.
    normalized_build: dict[str, Any] | None = None
    if build_receipt_doc is not None:
        if not isinstance(build_receipt_doc, dict) or build_receipt_doc.get("schema") != "sensei.code.build-receipt/1.0":
            reasons.append("invalid_build_receipt")
        elif not isinstance(build_verification_doc, dict):
            reasons.append("missing_build_verification")
        else:
            if build_verification_doc.get("lineage_status") != "verified":
                reasons.append(f"build_lineage_not_verified:{build_verification_doc.get('lineage_status') or 'missing'}")
            if build_verification_doc.get("artifact_match") is not True:
                reasons.append("build_artifact_mismatch")
            if observed_subject.get("candidate_commit") and build_verification_doc.get("source_qualified") is not True:
                reasons.append("build_source_not_qualified")
            normalized_build = {
                "receipt_id": build_receipt_doc.get("receipt_id"),
                "operation_id": build_receipt_doc.get("operation_id"),
                "stage": build_receipt_doc.get("stage"),
                "scope": build_receipt_doc.get("scope"),
                "output_sha256": build_receipt_doc.get("output_sha256"),
                "lineage_status": build_verification_doc.get("lineage_status"),
                "artifact_match": build_verification_doc.get("artifact_match"),
                "source_qualified": build_verification_doc.get("source_qualified"),
            }

    reasons = _dedupe(reasons)
    if integrity_status == "verified_pass" and not reasons:
        outcome = "passed"
    elif integrity_status in ("failed", "rejected", "violated"):
        outcome = "failed"
    else:
        outcome = "incomplete"

    rec_sha = sha(rec) if isinstance(rec, dict) else None
    br_sha = sha(build_receipt_doc) if isinstance(build_receipt_doc, dict) else None
    handoff_sha = sha(handoff_doc) if isinstance(handoff_doc, dict) else None
    receipt_digests = {
        k: v for k, v in (
            ("integrity_receipt_sha256", rec_sha),
            ("build_receipt_sha256", br_sha),
            ("handoff_sha256", handoff_sha),
        )
        if v is not None
    }
    return {
        "schema": NATIVE_CODE_IMPORT_SCHEMA,
        "producer": "code-sensei",
        "producer_version": producer_version,
        "integrity_status": integrity_status or "missing",
        "outcome": outcome,
        "changed_paths": changed_paths,
        "untracked_paths": untracked_paths,
        "subject": observed_subject,
        "build_receipt": normalized_build,
        "receipt_digests": receipt_digests,
        "reasons": reasons,
        "native_evidence": {
            "producer": "code-sensei",
            "adapter_schema": NATIVE_CODE_IMPORT_SCHEMA,
            "producer_version": producer_version,
            "integrity_status": integrity_status or "missing",
            "outcome": outcome,
            "receipt_digests": receipt_digests,
            "reasons": reasons,
        },
    }


__all__ = [
    "NATIVE_CODE_IMPORT_SCHEMA",
    "NATIVE_QA_IMPORT_SCHEMA",
    "NATIVE_REVIEW_IMPORT_SCHEMA",
    "REVIEW_COMPLETED_STATUSES",
    "REVIEW_INCOMPLETE_STATUSES",
    "import_native_code_receipt",
    "import_native_qa_export",
    "import_native_review_receipt",
]
