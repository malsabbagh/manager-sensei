"""Criterion-to-evidence ledger and exact-subject reconciliation (#120).

Joins an owner-approved plan revision (requirements, mandatory outcomes,
allowed write paths/effects, excluded scope, and obligations) to actual
independent Code, Review, and QA receipts without introducing a second journal
or granting execution/merge authority.

Every join distinguishes:
- ``verified``: independently evidenced passing observation matching subject/revision
- ``failed``: explicit failing observation or contradicted claim
- ``held``: missing, stale, mismatched, skipped, or out-of-scope evidence
- ``not_observable``: optional/unreported detail that the role did not emit
"""
from __future__ import annotations

import json
from pathlib import PurePosixPath
from typing import Any

from .core import HEX, sha

DELIVERY_LEDGER_SCHEMA = "sensei.manager.delivery-ledger/1.0"

_EXPECTED_PRODUCERS: dict[str, tuple[str, str]] = {
    "code": ("code-sensei", "sensei.manager.native-code-import/1.0"),
    "review": ("review-sensei", "sensei.manager.native-review-import/1.0"),
    "qa": ("qa-sensei", "sensei.manager.native-qa-import/1.0"),
}


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and bool(HEX.fullmatch(value))


def _valid_digests_map(value: object) -> bool:
    if not isinstance(value, dict) or not value:
        return False
    return all(isinstance(k, str) and _is_hex64(v) for k, v in value.items())


def _parse_receipt(ev: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(ev, dict):
        return None
    raw = ev.get("receipt_json")
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _norm_path(raw: str) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip().replace("\\", "/")
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned.startswith("/") or cleaned.endswith("/") and cleaned == "/":
        return None
    p = PurePosixPath(cleaned)
    if p.is_absolute() or ".." in p.parts:
        return None
    return p.as_posix()


def _path_allowed(path: str, allowed_prefixes: list[str]) -> bool:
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


def _path_excluded(path: str, excluded_paths: list[str]) -> bool:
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


def _extract_observed_paths(rcpt: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in ("changed_paths", "observed_paths", "untracked_paths", "touched_paths"):
        val = rcpt.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    found.append(item.strip())
    inv = rcpt.get("file_inventory")
    if isinstance(inv, dict):
        for key in ("changed", "untracked", "modified", "added", "deleted", "paths"):
            val = inv.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str) and item.strip():
                        found.append(item.strip())
    return list(dict.fromkeys(found))


def _extract_subject_fields(rcpt: dict[str, Any]) -> dict[str, Any]:
    subj = rcpt.get("subject") if isinstance(rcpt.get("subject"), dict) else {}
    return {
        "repository": subj.get("repository"),
        "base_commit": subj.get("base_commit"),
        "candidate_commit": rcpt.get("candidate_commit") or subj.get("commit"),
        "tree": subj.get("tree") or (
            rcpt.get("build_receipt", {}).get("tree")
            if isinstance(rcpt.get("build_receipt"), dict)
            else None
        ),
        "plan_revision": rcpt.get("plan_revision"),
        "effective_plan_digest": rcpt.get("effective_plan_digest"),
    }


def _extract_criterion_observations(rcpt: dict[str, Any]) -> dict[str, str]:
    """Extract explicit per-criterion outcome map from ``criteria_results`` or ``checks``."""
    obs: dict[str, str] = {}
    cr = rcpt.get("criteria_results")
    if isinstance(cr, dict):
        for cid, val in cr.items():
            if not isinstance(cid, str):
                continue
            if isinstance(val, str):
                obs[cid] = val.lower()
            elif isinstance(val, dict):
                status = val.get("status") or val.get("outcome")
                if isinstance(status, str):
                    obs[cid] = status.lower()
    checks = rcpt.get("checks")
    if isinstance(checks, list):
        for chk in checks:
            if not isinstance(chk, dict):
                continue
            cid = chk.get("criterion_id")
            status = chk.get("status") or chk.get("outcome")
            if isinstance(cid, str) and isinstance(status, str):
                obs[cid] = status.lower()
            elif isinstance(chk.get("criterion_ids"), list) and isinstance(status, str):
                for item in chk["criterion_ids"]:
                    if isinstance(item, str):
                        obs[item] = status.lower()
    return obs


def _is_producer_self_claim_only(rcpt: dict[str, Any] | None) -> bool:
    if not isinstance(rcpt, dict):
        return False
    return bool(
        rcpt.get("implemented") is True
        or rcpt.get("tested") is True
        or rcpt.get("all_green") is True
        or rcpt.get("self_reported_done") is True
    )


def _build_contract_snapshot(plan: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    source = plan.get("source") if isinstance(plan.get("source"), dict) else {}
    return {
        "initiative_id": meta["initiative_id"],
        "plan_revision": plan.get("plan_revision", meta["active_revision"]),
        "journal_revision": meta["active_revision"],
        "effective_plan_digest": meta["active_effective_digest"],
        "revision_digest": meta["active_revision_digest"],
        "repository": source.get("repository"),
        "base_commit": source.get("base_commit"),
        "supplied_requirements": list(plan.get("supplied_requirements") or ()),
        "mandatory_criteria": [
            {
                "criterion_id": c.get("criterion_id"),
                "observable_outcome": c.get("observable_outcome"),
                "origin": c.get("origin"),
                "level": c.get("level"),
            }
            for c in (plan.get("original_criteria") or ())
            if isinstance(c, dict)
        ],
        "story_scopes": {
            s["story_id"]: {
                "write_paths": list(s.get("write_paths") or ()),
                "excluded_scope": list(s.get("excluded_scope") or ()),
                "permitted_effects": list(s.get("permitted_effects") or ()),
                "criterion_ids": list(s.get("criterion_ids") or ()),
            }
            for s in (plan.get("stories") or ())
            if isinstance(s, dict) and isinstance(s.get("story_id"), str)
        },
        "obligations_count": len(plan.get("obligations") or ()),
        "obligations": [
            {
                "obligation_id": o.get("obligation_id"),
                "role": o.get("role"),
                "owning_scope": o.get("owning_scope"),
                "gate_stage": o.get("gate_stage"),
                "criterion_id": o.get("criterion_id"),
                "purpose": o.get("purpose"),
            }
            for o in (plan.get("obligations") or ())
            if isinstance(o, dict)
        ],
    }


def _story_allowed_paths(story: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    if not isinstance(story, dict):
        return [], []
    allowed = [p for p in (story.get("write_paths") or ()) if isinstance(p, str)]
    excluded = [p for p in (story.get("excluded_scope") or ()) if isinstance(p, str)]
    return allowed, excluded


def _evaluate_obligation_join(
    ob: dict[str, Any],
    ev: dict[str, Any] | None,
    rcpt: dict[str, Any] | None,
    *,
    expected_revision: int,
    expected_eff_digest: str,
    expected_repo: str | None,
    story: dict[str, Any] | None,
    ob_eval_tuple: tuple[list[str], list[str], list[str], list[str]],
    require_native_evidence: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    oid = ob["obligation_id"]
    role = ob.get("role", "unknown")
    cid = ob.get("criterion_id")
    missing, failed, decisions, blockers = ob_eval_tuple
    failed_joins: list[str] = []
    if missing:
        failed_joins.extend(missing)
    if failed:
        failed_joins.extend(failed)
    if decisions:
        failed_joins.extend(decisions)
    if blockers:
        failed_joins.extend(blockers)

    subj = _extract_subject_fields(rcpt) if rcpt is not None else {}
    observed_paths = _extract_observed_paths(rcpt) if rcpt is not None else []
    crit_obs = _extract_criterion_observations(rcpt) if rcpt is not None else {}
    verify_export = rcpt.get("verify_export") if isinstance(rcpt, dict) else None
    runtime_oos = rcpt.get("runtime_out_of_scope_changes") if isinstance(rcpt, dict) else None

    if rcpt is not None:
        # 1. Exact plan revision & effective digest join.
        if subj.get("plan_revision") is not None and subj["plan_revision"] != expected_revision:
            failed_joins.append(f"ledger_revision_mismatch:{oid}")
        if subj.get("effective_plan_digest") is not None and subj["effective_plan_digest"] != expected_eff_digest:
            failed_joins.append(f"ledger_effective_digest_mismatch:{oid}")
        if subj.get("repository") is not None and expected_repo is not None and subj["repository"] != expected_repo:
            failed_joins.append(f"ledger_repository_mismatch:{oid}")

        # 2. Scope / write-path boundary join (including noncommitted/untracked inventory).
        allowed_paths, excluded_paths = _story_allowed_paths(story)
        if observed_paths and (allowed_paths or excluded_paths):
            for opath in observed_paths:
                if _path_excluded(opath, excluded_paths):
                    failed_joins.append(f"ledger_excluded_path_touched:{oid}:{opath}")
                elif allowed_paths and not _path_allowed(opath, allowed_paths):
                    failed_joins.append(f"ledger_out_of_scope_path:{oid}:{opath}")

        # 3. Pure runtime behavior change outside approved scope.
        if isinstance(runtime_oos, list) and len(runtime_oos) > 0:
            failed_joins.append(f"ledger_out_of_scope_runtime_behavior:{oid}")
        elif runtime_oos is True:
            failed_joins.append(f"ledger_out_of_scope_runtime_behavior:{oid}")

        # 4. Independent QA verify-export check when present.
        if role == "qa" and verify_export is not None:
            if not isinstance(verify_export, dict) or verify_export.get("verified") is not True:
                failed_joins.append(f"ledger_qa_export_unverified:{oid}")

        # 5. Per-criterion behavioral check observation (never trust all-green metadata alone).
        if isinstance(cid, str) and crit_obs:
            c_status = crit_obs.get(cid)
            if c_status is None:
                failed_joins.append(f"ledger_missing_criterion_observation:{oid}:{cid}")
            elif c_status in ("failed", "fail", "contradicted"):
                failed_joins.append(f"ledger_behavioral_check_failed:{oid}:{cid}")
            elif c_status in ("skipped", "not_run", "unrun", "missing"):
                failed_joins.append(f"ledger_skipped_mandatory_check:{oid}:{cid}")
            elif c_status not in ("passed", "pass", "verified"):
                failed_joins.append(f"ledger_criterion_unverified:{oid}:{cid}:{c_status}")
        if (
            role == "qa"
            and isinstance(rcpt.get("checks"), list)
            and len(rcpt["checks"]) == 0
            and isinstance(cid, str)
            and cid not in crit_obs
            and ev is not None
            and ev.get("outcome") == "passed"
        ):
            failed_joins.append(f"ledger_empty_qa_checks:{oid}:{cid}")

        # 6. Strict native producer reconciliation (always active when require_native_evidence=True
        #    or when the receipt declares native_evidence / fabricated / harness_constructed).
        ne = rcpt.get("native_evidence") if isinstance(rcpt.get("native_evidence"), dict) else None
        if rcpt.get("fabricated") is True or rcpt.get("harness_constructed") is True:
            failed_joins.append(f"ledger_unverifiable_producer:{oid}")
        check_native = require_native_evidence or ne is not None
        if require_native_evidence and role in _EXPECTED_PRODUCERS:
            exp_prod, exp_schema = _EXPECTED_PRODUCERS[role]
            if ne is None or ne.get("producer") != exp_prod or ne.get("adapter_schema") != exp_schema:
                failed_joins.append(f"ledger_unverifiable_producer:{oid}")
            for req_field in ("repository", "base_commit", "candidate_commit", "tree"):
                if not isinstance(subj.get(req_field), str) or not subj[req_field].strip():
                    failed_joins.append(f"ledger_missing_subject:{oid}")
                    break
        if role == "review" and check_native:
            n_verdict = ne.get("native_verdict") if ne is not None else None
            if not isinstance(n_verdict, str) or not n_verdict.strip():
                failed_joins.append(f"ledger_missing_native_review_verdict:{oid}")
            elif n_verdict.strip().lower() != "approved":
                failed_joins.append(f"ledger_unapproved_native_review:{oid}")
            if ne is None or ne.get("coverage_complete") is not True or ne.get("coverage_inferred_from_inventory") is True:
                failed_joins.append(f"ledger_missing_native_review_coverage:{oid}")
            if ne is None or ne.get("unresolved_blocking") != 0:
                failed_joins.append(f"ledger_unapproved_native_review:{oid}")
            if ne is None or not _valid_digests_map(ne.get("receipt_digests")):
                failed_joins.append(f"ledger_missing_receipt_digest:{oid}")
        if role == "qa" and check_native:
            if not isinstance(verify_export, dict) or verify_export.get("verified") is not True:
                failed_joins.append(f"ledger_missing_native_qa_export:{oid}")
            n_verdict = ne.get("native_verdict") if ne is not None else None
            if not isinstance(n_verdict, str) or n_verdict.strip().lower() != "passed":
                failed_joins.append(f"ledger_qa_verdict_not_passed:{oid}")
            if ne is None or ne.get("cleanup_status") != "clean":
                failed_joins.append(f"ledger_unclean_qa_cleanup:{oid}")
            if ne is None or not (_is_hex64(ne.get("export_sha256")) and _is_hex64(ne.get("plan_sha256")) and _is_hex64(ne.get("oracle_sha256"))):
                failed_joins.append(f"ledger_missing_native_qa_export:{oid}")
            if isinstance(verify_export, dict) and verify_export.get("export_sha256") is not None and ne is not None and verify_export.get("export_sha256") != ne.get("export_sha256"):
                failed_joins.append(f"ledger_qa_export_digest_mismatch:{oid}")
            if require_native_evidence and isinstance(cid, str) and not crit_obs:
                failed_joins.append(f"ledger_missing_criterion_observation:{oid}:{cid}")
            if (ob.get("require_integration") is True or (ne is not None and ne.get("require_integration") is True)) and (
                ne is None or ne.get("integration_verified") is not True
            ):
                failed_joins.append(f"ledger_missing_integration_evidence:{oid}")
            if (ob.get("require_formal") is True or (ne is not None and ne.get("require_formal") is True)) and (
                ne is None or ne.get("formal_verified") is not True
            ):
                failed_joins.append(f"ledger_missing_formal_evidence:{oid}")
        if role == "code" and check_native:
            if ne is None or ne.get("integrity_status") != "verified_pass":
                failed_joins.append(f"ledger_missing_native_code_integrity:{oid}")
            if ne is not None and ne.get("outcome") is not None and ne.get("outcome") != "passed":
                failed_joins.append(f"ledger_missing_native_code_integrity:{oid}")
            if ne is None or not _valid_digests_map(ne.get("receipt_digests")):
                failed_joins.append(f"ledger_missing_receipt_digest:{oid}")
            if rcpt.get("producer_claim_only") is True:
                failed_joins.append(f"ledger_producer_self_claim_rejected:{oid}")

    failed_joins = list(dict.fromkeys(failed_joins))
    new_blockers = [
        fj for fj in failed_joins
        if fj.startswith("ledger_")
    ]

    if ev is None:
        status = "held"
    elif any(j.startswith(("failed_", "ledger_behavioral_check_failed:")) for j in failed_joins):
        status = "failed"
    elif failed_joins:
        status = "held"
    else:
        status = "verified"

    row = {
        "obligation_id": oid,
        "criterion_id": cid,
        "owning_scope": ob.get("owning_scope"),
        "gate_stage": ob.get("gate_stage"),
        "role": role,
        "purpose": ob.get("purpose"),
        "status": status,
        "receipt_sha256": ev.get("receipt_sha256") if isinstance(ev, dict) else None,
        "observed_subject": subj,
        "observed_paths_count": len(observed_paths),
        "qa_export_status": (
            "verified"
            if (role == "qa" and isinstance(verify_export, dict) and verify_export.get("verified") is True)
            else ("unverified" if (role == "qa" and verify_export is not None) else "not_observable")
        ),
        "producer_self_claim_only": _is_producer_self_claim_only(rcpt) and role == "code",
        "failed_joins": failed_joins,
    }
    return row, new_blockers


def build_delivery_ledger(
    plan: dict[str, Any],
    meta: dict[str, Any],
    approvals: list[dict[str, Any]],
    evidence_rows: list[dict[str, Any]],
    handoffs_by_id: dict[str, dict[str, Any]],
    artifacts: dict[str, bytes],
    *,
    scope: str,
    selected_obligations: list[str],
    ob_eval: dict[str, tuple[list[str], list[str], list[str], list[str]]],
    require_current: bool = False,
    require_native_evidence: bool = False,
) -> dict[str, Any]:
    """Build the exact criterion -> obligation -> subject -> receipt ledger for a gate run."""
    del approvals, handoffs_by_id, artifacts  # Retained in signature for callers; already evaluated in ob_eval.
    contract_snapshot = _build_contract_snapshot(plan, meta)
    stories = {
        s["story_id"]: s
        for s in (plan.get("stories") or ())
        if isinstance(s, dict) and isinstance(s.get("story_id"), str)
    }
    obligations = [o for o in (plan.get("obligations") or ()) if isinstance(o, dict)]
    latest_ev = {r["obligation_id"]: r for r in evidence_rows if isinstance(r, dict) and r.get("obligation_id")}
    selected_set = set(selected_obligations)

    expected_revision = int(plan.get("plan_revision", meta["active_revision"]))
    expected_eff_digest = str(meta["active_effective_digest"])
    expected_repo = contract_snapshot.get("repository")

    obligation_rows: list[dict[str, Any]] = []
    ledger_blockers: list[str] = []
    by_scope_candidates: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}

    for ob in obligations:
        oid = ob["obligation_id"]
        in_scope = oid in selected_set
        ev = latest_ev.get(oid)
        rcpt = _parse_receipt(ev)
        story = stories.get(ob.get("owning_scope") or "")
        row, ob_new_blockers = _evaluate_obligation_join(
            ob,
            ev,
            rcpt,
            expected_revision=expected_revision,
            expected_eff_digest=expected_eff_digest,
            expected_repo=expected_repo,
            story=story,
            ob_eval_tuple=ob_eval.get(oid, ([], [], [], [])),
            require_native_evidence=require_native_evidence,
        )
        obligation_rows.append(row)
        if in_scope:
            ledger_blockers.extend(ob_new_blockers)
            scope_key = str(ob.get("owning_scope") or "initiative")
            stage_key = str(ob.get("gate_stage") or "unknown")
            join_bucket = (
                f"{scope_key}|pre-release"
                if (scope_key in stories and stage_key not in ("baseline", "release"))
                else f"{scope_key}|{stage_key}"
            )
            by_scope_candidates.setdefault(join_bucket, []).append(
                (oid, str(ob.get("role") or "unknown"), row["observed_subject"])
            )

    # Cross-receipt subject consistency join within each story/stage bucket:
    # candidate_commit and tree mismatches always block. base_commit mismatches
    # are always recorded in cross_receipt_blockers and promote to blocking
    # ledger_blockers when require_current=True (preserving historical readback
    # compatibility for pre-existing current=False checks).
    cross_receipt_blockers: list[str] = []
    for bucket, entries in sorted(by_scope_candidates.items()):
        commits = {
            e[2]["candidate_commit"]
            for e in entries
            if isinstance(e[2].get("candidate_commit"), str) and e[2]["candidate_commit"]
        }
        trees = {
            e[2]["tree"]
            for e in entries
            if isinstance(e[2].get("tree"), str) and e[2]["tree"]
        }
        bases = {
            e[2]["base_commit"]
            for e in entries
            if isinstance(e[2].get("base_commit"), str) and e[2]["base_commit"]
        }
        if len(commits) > 1:
            cross_receipt_blockers.append(f"ledger_cross_receipt_commit_mismatch:{bucket}")
        if len(trees) > 1:
            cross_receipt_blockers.append(f"ledger_cross_receipt_tree_mismatch:{bucket}")
        if len(bases) > 1:
            msg = f"ledger_cross_receipt_base_mismatch:{bucket}"
            cross_receipt_blockers.append(msg)
            if require_current:
                ledger_blockers.append(msg)
    ledger_blockers.extend(
        b for b in cross_receipt_blockers
        if not b.startswith("ledger_cross_receipt_base_mismatch:")
    )

    # Reject reused build receipt identity across pre-merge and release/landed stages.
    pre_build_ops: set[str] = set()
    pre_build_ids: set[str] = set()
    rel_build_ops: set[str] = set()
    rel_build_ids: set[str] = set()
    for ob in obligations:
        oid = ob["obligation_id"]
        if oid not in selected_set:
            continue
        rcpt = _parse_receipt(latest_ev.get(oid))
        br = rcpt.get("build_receipt") if isinstance(rcpt, dict) and isinstance(rcpt.get("build_receipt"), dict) else None
        if br is None:
            continue
        is_rel = ob.get("gate_stage") == "release" or br.get("stage") in ("release", "landed")
        target_ops = rel_build_ops if is_rel else pre_build_ops
        target_ids = rel_build_ids if is_rel else pre_build_ids
        if isinstance(br.get("operation_id"), str) and br["operation_id"]:
            target_ops.add(br["operation_id"])
        if isinstance(br.get("receipt_id"), str) and br["receipt_id"]:
            target_ids.add(br["receipt_id"])
    if (pre_build_ops & rel_build_ops) or (pre_build_ids & rel_build_ids):
        ledger_blockers.append("ledger_duplicate_build_receipt_identity")

    ob_by_criterion: dict[str, list[dict[str, Any]]] = {}
    for row in obligation_rows:
        cid = row.get("criterion_id")
        if isinstance(cid, str):
            ob_by_criterion.setdefault(cid, []).append(row)

    criteria_rows: list[dict[str, Any]] = []
    deferred_ids = {
        d.get("criterion_id")
        for d in (plan.get("deferred_criteria") or ())
        if isinstance(d, dict) and isinstance(d.get("criterion_id"), str)
    }
    for crit in plan.get("original_criteria") or ():
        if not isinstance(crit, dict):
            continue
        cid = crit.get("criterion_id")
        if not isinstance(cid, str):
            continue
        linked = ob_by_criterion.get(cid, [])
        role_evidence: dict[str, list[dict[str, Any]]] = {}
        c_failed_joins: list[str] = []
        for lr in linked:
            role_evidence.setdefault(lr["role"], []).append({
                "obligation_id": lr["obligation_id"],
                "status": lr["status"],
                "receipt_sha256": lr["receipt_sha256"],
                "qa_export_status": lr["qa_export_status"],
            })
            c_failed_joins.extend(lr["failed_joins"])
        # Check if a producer self-claim exists with missing independent QA/Review.
        if cid not in deferred_ids:
            has_qa = any(lr["role"] == "qa" and lr["status"] == "verified" for lr in linked)
            has_review = any(lr["role"] == "review" and lr["status"] == "verified" for lr in linked)
            if any(lr["producer_self_claim_only"] for lr in linked):
                if not has_qa:
                    c_failed_joins.append(f"ledger_missing_independent_role:{cid}:qa")
                if not has_review:
                    c_failed_joins.append(f"ledger_missing_independent_role:{cid}:review")

        c_failed_joins = list(dict.fromkeys(c_failed_joins))
        if cid in deferred_ids:
            c_status = "held"
        elif not linked:
            c_status = "not_observable"
        elif any(lr["status"] == "failed" for lr in linked):
            c_status = "failed"
        elif c_failed_joins:
            c_status = "held"
        else:
            c_status = "verified"

        criteria_rows.append({
            "criterion_id": cid,
            "observable_outcome": crit.get("observable_outcome"),
            "deferred": cid in deferred_ids,
            "status": c_status,
            "expected_subject": {
                "repository": expected_repo,
                "base_commit": contract_snapshot.get("base_commit"),
                "plan_revision": expected_revision,
                "effective_plan_digest": expected_eff_digest,
            },
            "role_evidence": role_evidence,
            "failed_joins": c_failed_joins,
        })

    # Per-role summary separating qualified verified inputs from held/unverified ones.
    role_summary: dict[str, dict[str, Any]] = {}
    for role in ("code", "review", "qa", "manager"):
        rows = [r for r in obligation_rows if r["role"] == role]
        role_summary[role] = {
            "total": len(rows),
            "verified": sum(1 for r in rows if r["status"] == "verified"),
            "failed": sum(1 for r in rows if r["status"] == "failed"),
            "held": sum(1 for r in rows if r["status"] == "held"),
            "unverified_obligations": [r["obligation_id"] for r in rows if r["status"] != "verified"],
        }

    ledger_blockers = list(dict.fromkeys(ledger_blockers))
    ledger_body = {
        "schema": DELIVERY_LEDGER_SCHEMA,
        "requested_scope": scope,
        "contract_snapshot": contract_snapshot,
        "criteria": criteria_rows,
        "obligations": obligation_rows,
        "role_summary": role_summary,
        "cross_receipt_blockers": list(dict.fromkeys(cross_receipt_blockers)),
        "ledger_blockers": ledger_blockers,
        "delivery_authorized": False,
        "limitations": (
            "Cross-receipt ledger verifies structural, revision, subject, scope, and "
            "reported behavioral-check joins; it does not detect unobservable out-of-band "
            "changes not captured in independent peer receipts."
        ),
    }
    if require_native_evidence:
        ledger_body["require_native_evidence"] = True
    ledger_body["ledger_sha256"] = sha(ledger_body)
    return ledger_body


__all__ = [
    "DELIVERY_LEDGER_SCHEMA",
    "build_delivery_ledger",
]
