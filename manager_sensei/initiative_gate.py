"""Multi-scope gate evaluation for initiative v2 journals."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Callable

from .core import HEX, ID, Refusal, now, require, sha
from .delivery_ledger import build_delivery_ledger
from .initiative_current import verify_current
from .initiative_profiles import verify_build_provenance
from .initiative_schema import DECISION_SCHEMA, effective_plan_digest, revision_digest

_FIXED_SCOPES = frozenset({"initiative", "pre-merge", "release"})
_PREFIX_SCOPES = ("story:", "feature:", "phase:")
_TERMINAL_HANDOFF_STATES = frozenset({"passed", "failed", "cancelled"})


def _parse_scope(scope: str) -> None:
    require(type(scope) is str and bool(scope), "invalid_scope", "Gate scope must be nonempty text.", 2)
    if scope in _FIXED_SCOPES:
        return
    for prefix in _PREFIX_SCOPES:
        if scope.startswith(prefix) and ID.fullmatch(scope[len(prefix):]):
            return
    raise Refusal("invalid_scope", f"Unsupported gate scope: {scope!r}.", 2)


def _policy_sha(policy: dict[str, Any]) -> str:
    return sha({k: v for k, v in policy.items() if k != "policy_sha256"})


def _check_policy(plan: dict[str, Any]) -> str | None:
    policy = plan.get("policy_snapshot")
    if type(policy) is not dict:
        return "policy_snapshot_missing"
    return None if policy.get("policy_sha256") == _policy_sha(policy) else "policy_drift"


def _missing_authority(plan: dict[str, Any], eff_digest: str, approvals: list[dict[str, Any]]) -> list[str]:
    active = {r["kind"] for r in approvals if r.get("status") == "active" and r.get("target_digest") == eff_digest}
    policy = plan.get("policy_snapshot") if type(plan.get("policy_snapshot")) is dict else {}
    needed = (["baseline"] if policy.get("baseline_required") is True else []) + ["behavior", "implementation"]
    return [k for k in needed if k not in active]


def _missing_child_authority(story: dict[str, Any], approvals: list[dict[str, Any]]) -> list[str]:
    rule = story.get("derivation_rule")
    if type(rule) is not dict or not rule.get("require_explicit_child_approval"):
        return []
    sid = story["story_id"]
    active = {r["kind"] for r in approvals if r.get("status") == "active" and r.get("scope") == f"story:{sid}"}
    return [f"{k}:{sid}" for k in ("child_behavior", "child_implementation") if k not in active]


def _evaluate_evidence(
    ob: dict[str, Any],
    ev: dict[str, Any] | None,
    artifacts: dict[str, bytes],
    handoffs_by_id: dict[str, dict[str, Any]],
    eff_digest: str,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Return (missing_evidence, failed_reasons, decision_reasons, blockers) for one obligation."""
    ob_id = ob["obligation_id"]
    if ev is None:
        return [f"missing_evidence:{ob_id}"], [], [], []
    missing, failed, decisions, blockers = [], [], [], []
    rsha = ev.get("receipt_sha256")
    if type(rsha) is not str or not HEX.fullmatch(rsha):
        blockers.append(f"invalid_receipt_digest:{ob_id}")
    elif rsha in artifacts and hashlib.sha256(artifacts[rsha]).hexdigest() != rsha:
        blockers.append(f"tampered_evidence:{ob_id}")
    try:
        rcpt = json.loads(ev["receipt_json"]) if type(ev.get("receipt_json")) is str else None
        if type(rcpt) is not dict:
            raise ValueError("receipt_json must be an object")
    except (ValueError, TypeError):
        return [], [], [], [f"corrupt_evidence:{ob_id}"]

    for flag, tag in (("tampered", "tampered_evidence"), ("stale", "stale_evidence"),
                      ("partial", "partial_evidence"), ("skipped", "skipped_evidence"), ("flaky", "flaky_evidence")):
        if rcpt.get(flag) is True:
            blockers.append(f"{tag}:{ob_id}")
    if rcpt.get("effective_plan_digest") is not None and rcpt.get("effective_plan_digest") != eff_digest:
        blockers.append(f"stale_evidence:{ob_id}")
    handoff = handoffs_by_id.get(ev.get("handoff_id") or "")
    if handoff is not None and handoff.get("dispatch_state") == "unknown":
        blockers.append(f"unresolved_operation:{handoff['handoff_id']}")

    outcome = ev.get("outcome")
    if outcome == "failed":
        failed.append(f"failed_obligation:{ob_id}")
    elif outcome == "needs_decision":
        decisions.append(f"needs_decision:{ob_id}")
    elif outcome in ("not_run", "unrun", "missing"):
        missing.append(f"unrun_obligation:{ob_id}")
    elif outcome != "passed":
        blockers.append(f"{outcome or 'invalid'}_evidence:{ob_id}")

    br, qa_obs = rcpt.get("build_receipt"), rcpt.get("qa_observation")
    if type(br) is dict and type(qa_obs) is dict:
        try:
            prov = verify_build_provenance(br, qa_obs)
            if prov["behavioral_outcome"] == "failed":
                failed.append(f"failed_behavioral_outcome:{ob_id}")
            if not prov["source_qualified"]:
                blockers.append(f"provenance_{prov['lineage_status']}:{ob_id}")
        except Refusal:
            blockers.append(f"provenance_invalid:{ob_id}")
    elif rcpt.get("lineage_status") in ("unverified", "mismatch"):
        blockers.append(f"provenance_{rcpt['lineage_status']}:{ob_id}")
    elif ob.get("purpose") == "build_provenance" and outcome == "passed":
        blockers.append(f"missing_build_provenance:{ob_id}")
    if rcpt.get("artifact_verified") is False:
        blockers.append(f"unverified_artifact:{ob_id}")
    return missing, failed, decisions, blockers


def _scope_decision(
    scope_id: str, kind: str, ob_ids: list[str],
    missing: list[str], failed: list[str], decisions: list[str], blockers: list[str],
) -> dict[str, Any]:
    """Apply strict precedence: failed > needs_decision > blocked > passed."""
    all_blk = list(dict.fromkeys([*failed, *decisions, *blockers]))
    uniq_miss = list(dict.fromkeys(missing))
    status = "failed" if failed else "needs_decision" if decisions else "blocked" if (uniq_miss or all_blk) else "passed"
    return {"scope_id": scope_id, "kind": kind, "status": status,
            "obligations": list(dict.fromkeys(ob_ids)), "missing_evidence": uniq_miss, "blockers": all_blk}


def _stat_id(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _run_current_probe(
    journal: Any, plan: dict[str, Any], meta: dict[str, Any],
    evidence_rows: list[dict[str, Any]], stat_before: tuple[int, int] | None,
    probe_fn: Callable[..., Any] | None,
    *, scope: str, selected: set[str], latest: dict, handoffs: dict, checks: dict,
) -> dict[str, Any]:
    reason = _check_policy(plan)
    if not reason and (effective_plan_digest(plan) != meta["active_effective_digest"]
                       or revision_digest(plan) != meta["active_revision_digest"]):
        reason = "journal_revision_changed"
    if probe_fn is not None and reason is None:
        try:
            out = probe_fn(plan, meta, evidence_rows)
        except (OSError, Refusal, ValueError, TypeError, KeyError) as exc:
            reason = f"current_probe_error:{type(exc).__name__}"
        else:
            if type(out) is dict:
                if out.get("status") == "not_verified":
                    reason = str(out.get("reason") or "current_probe_not_verified")
                elif out.get("missing_checkout"):
                    reason = "missing_checkout"
                elif out.get("dirty") or out.get("untracked"):
                    reason = "dirty_worktree"
                elif out.get("policy_drift"):
                    reason = "policy_drift"
            elif out is False:
                reason = "current_probe_failed"
            elif type(out) is str:
                reason = out
    if reason is None:
        reason = verify_current(plan, scope, selected, latest, handoffs, checks)
    if stat_before is None or _stat_id(journal.path) != stat_before:
        reason = reason or "journal_identity_changed"
    else:
        try:
            with journal._read_transaction():
                latest_plan, latest_meta = journal._active_plan_locked()
        except (OSError, Refusal, ValueError, TypeError, sqlite3.Error):
            reason = reason or "journal_unavailable"
        else:
            if _check_policy(latest_plan):
                reason = reason or "policy_drift"
            elif latest_plan != plan or any(latest_meta[k] != meta[k] for k in (
                    "active_revision", "active_effective_digest", "active_revision_digest", "seq")):
                reason = reason or "journal_revision_changed"
            if _stat_id(journal.path) != stat_before:
                reason = reason or "journal_identity_changed"
    return {"status": "verified" if reason is None else "not_verified", "reason": reason}


def evaluate_initiative_gate(
    journal: Any, *, scope: str = "initiative", require_current: bool = False,
    require_native_evidence: bool = False,
    probe_fn: Callable[..., Any] | None = None,
) -> tuple[dict[str, Any], int]:
    """Evaluate initiative obligations across all scopes without mutating the journal."""
    _parse_scope(scope)
    stat_before = _stat_id(journal.path) if require_current else None
    with journal._read_transaction():
        plan, meta = journal._active_plan_locked()
        approvals = [dict(r) for r in journal.db.execute("SELECT * FROM approval_history WHERE status='active' ORDER BY id ASC").fetchall()]
        evidence_rows = [dict(r) for r in journal.db.execute("SELECT * FROM evidence ORDER BY recorded_seq ASC").fetchall()]
        handoffs = [dict(r) for r in journal.db.execute("SELECT * FROM handoff ORDER BY created_seq ASC").fetchall()]
        bindings = [dict(r) for r in journal.db.execute("SELECT * FROM child_binding").fetchall()]
        used_h, reserved_h, unknown_usage = journal._budget_usage()
        artifacts: dict[str, bytes] = {}
        for ref in {r["receipt_sha256"] for r in evidence_rows if r.get("receipt_sha256")}:
            row = journal.db.execute("SELECT content FROM artifact WHERE sha256=?", (ref,)).fetchone()
            if row is not None and type(row["content"]) is bytes:
                artifacts[ref] = row["content"]

    eff_digest = meta["active_effective_digest"]
    stories = {s["story_id"]: s for s in (plan.get("stories") or []) if type(s) is dict}
    features = {f["feature_id"]: f for f in (plan.get("features") or []) if type(f) is dict}
    phases = {p["phase_id"]: p for p in (plan.get("phases") or []) if type(p) is dict}
    obligations = [o for o in (plan.get("obligations") or []) if type(o) is dict]
    latest_ev = {r["obligation_id"]: r for r in evidence_rows}
    handoffs_by_id = {h["handoff_id"]: h for h in handoffs}
    valid_scopes = set(_FIXED_SCOPES) | {f"story:{s}" for s in stories} | {f"feature:{f}" for f in features} | {f"phase:{p}" for p in phases}
    require(scope in valid_scopes, "invalid_scope", f"Scope not found in active plan: {scope!r}.", 2)

    missing_parent = _missing_authority(plan, eff_digest, approvals)
    child_mismatch = {
        b["story_id"]: f"child_digest_mismatch:{b['story_id']}"
        for b in bindings
        if b.get("story_id") and b.get("actual_child_digest") is not None and b["actual_child_digest"] != b.get("expected_child_digest")
    }
    unresolved_qs = [
        f"unresolved_question:{q.get('question_id') or q.get('field') or 'question'}"
        for q in (plan.get("unresolved_questions") or [])
        if type(q) is dict and q.get("status") != "resolved" and not q.get("resolution")
    ]
    unresolved_ops = [
        {"operation_id": h["handoff_id"], "scope": f"story:{h['story_id']}" if h.get("story_id") else "initiative",
         "role": h["role"], "reason": str(h.get("dispatch_state") or h.get("state") or "unresolved"),
         "effects": "unknown" if h.get("dispatch_state") == "unknown" else "pending"}
        for h in handoffs if h.get("dispatch_state") == "unknown" or h.get("state") not in _TERMINAL_HANDOFF_STATES
    ]
    ob_eval = {o["obligation_id"]: _evaluate_evidence(o, latest_ev.get(o["obligation_id"]), artifacts, handoffs_by_id, eff_digest) for o in obligations}

    def eval_group(scope_id: str, kind: str, obs: list[dict[str, Any]], *,
                   dec: list[str] = (), blk: list[str] = (), global_ops: bool = False, sids: set[str] = frozenset()) -> dict[str, Any]:
        miss, fail, d_list, b_list = [], [], [f"missing_authority:{k}" for k in missing_parent] + list(dec), list(blk)
        for op in unresolved_ops:
            if op["effects"] == "unknown" and (global_ops or op["scope"] in {f"story:{s}" for s in sids}):
                b_list.append(f"unresolved_operation:{op['operation_id']}")
        if global_ops and unknown_usage:
            b_list.append("unknown_budget_usage")
        for sid in (child_mismatch if global_ops else sids):
            if sid in child_mismatch:
                b_list.append(child_mismatch[sid])
        for o in obs:
            m, f, d, b = ob_eval[o["obligation_id"]]
            miss.extend(m); fail.extend(f); d_list.extend(d); b_list.extend(b)
        return _scope_decision(scope_id, kind, [o["obligation_id"] for o in obs], miss, fail, d_list, b_list)

    scopes_out: list[dict[str, Any]] = []
    for sid, st in stories.items():
        obs = [o for o in obligations if o.get("owning_scope") == sid and o.get("gate_stage") not in ("pre-merge", "release")]
        scopes_out.append(eval_group(f"story:{sid}", "story", obs, dec=_missing_child_authority(st, approvals), sids={sid}))
    for fid in features:
        f_sids = {s for s, st in stories.items() if fid in (st.get("feature_ids") or [])}
        obs = [o for o in obligations if o.get("gate_stage") not in ("pre-merge", "release") and o.get("owning_scope") in (f_sids | {fid})]
        scopes_out.append(eval_group(f"feature:{fid}", "feature", obs, dec=[d for s in f_sids for d in _missing_child_authority(stories[s], approvals)], sids=f_sids))
    for pid, ph in phases.items():
        p_sids = {s for s, st in stories.items() if st.get("phase_id") == pid}
        p_scope = p_sids | set(ph.get("feature_ids") or [])
        obs = [o for o in obligations if o.get("gate_stage") not in ("pre-merge", "release") and o.get("owning_scope") in p_scope]
        scopes_out.append(eval_group(f"phase:{pid}", "integration", obs, dec=[d for s in p_sids for d in _missing_child_authority(stories[s], approvals)], sids=p_sids))

    pre_obs = [o for o in obligations if o.get("gate_stage") != "release"]
    all_dec = [d for st in stories.values() for d in _missing_child_authority(st, approvals)] + unresolved_qs
    pre_res = eval_group("pre-merge", "pre-merge", pre_obs, dec=all_dec, global_ops=True)
    scopes_out.append(pre_res)

    policy = plan.get("policy_snapshot") if type(plan.get("policy_snapshot")) is dict else {}
    rel_obs = [o for o in obligations if o.get("gate_stage") == "release" or o.get("purpose") == "verify_release"]
    rel_blk: list[str] = (["pre_merge_not_passed"] if pre_res["status"] != "passed" else []) + (["missing_release_obligation"] if policy.get("release_check_required") and not rel_obs else [])
    pre_shas = {latest_ev[o["obligation_id"]]["receipt_sha256"] for o in pre_obs if o["obligation_id"] in latest_ev}
    pre_ops = set()
    for o in pre_obs:
        ev = latest_ev.get(o["obligation_id"])
        if ev and type(ev.get("receipt_json")) is str:
            try:
                br = json.loads(ev["receipt_json"]).get("build_receipt")
                if type(br) is dict and br.get("operation_id"):
                    pre_ops.add(br["operation_id"])
            except ValueError:
                pass
    for o in rel_obs:
        ev = latest_ev.get(o["obligation_id"])
        if ev is None:
            continue
        oid = o["obligation_id"]
        if ev.get("receipt_sha256") in pre_shas:
            rel_blk.append(f"reused_pre_merge_receipt:{oid}")
        try:
            rcpt = json.loads(ev["receipt_json"])
        except (ValueError, TypeError):
            continue
        landing = rcpt.get("landing_receipt")
        if type(landing) is not dict or not (landing.get("b_landed") or landing.get("landed_commit")) or not (landing.get("source_commit") or landing.get("origin_commit")):
            rel_blk.append(f"missing_landing_correspondence:{oid}")
        br, qa_obs = rcpt.get("build_receipt"), rcpt.get("qa_observation")
        if type(br) is not dict or type(qa_obs) is not dict:
            rel_blk.append(f"missing_landed_build_provenance:{oid}")
        else:
            if br.get("operation_id") in pre_ops:
                rel_blk.append(f"reused_pre_merge_build_operation:{oid}")
            try:
                prov = verify_build_provenance(br, qa_obs)
                if prov["lineage_status"] != "verified" or not prov["source_qualified"]:
                    rel_blk.append(f"landed_build_provenance_{prov['lineage_status']}:{oid}")
            except Refusal:
                rel_blk.append(f"landed_build_provenance_invalid:{oid}")
    rel_res = eval_group("release", "release", rel_obs, blk=rel_blk, global_ops=True)
    scopes_out.append(rel_res)

    deferred = list(plan.get("deferred_criteria") or [])
    init_blk = [f"deferred_criterion:{d.get('criterion_id')}:{d.get('owner')}" for d in deferred if type(d) is dict]
    init_blk += [b for b in rel_blk if b != "pre_merge_not_passed"]
    scopes_out.append(eval_group("initiative", "initiative", obligations, dec=all_dec, blk=init_blk, global_ops=True))

    selected = next(s for s in scopes_out if s["scope_id"] == scope)
    delivery_ledger = build_delivery_ledger(
        plan,
        meta,
        approvals,
        evidence_rows,
        handoffs_by_id,
        artifacts,
        scope=scope,
        selected_obligations=selected["obligations"],
        ob_eval=ob_eval,
        require_current=require_current,
        require_native_evidence=require_native_evidence,
    )
    if delivery_ledger["ledger_blockers"]:
        selected["blockers"] = list(dict.fromkeys([*selected["blockers"], *delivery_ledger["ledger_blockers"]]))
        if selected["status"] == "passed":
            selected["status"] = "blocked"
    # A current check is scoped. A landed checkout cannot also be required to
    # be every prior story head, and unrequested scopes retain historical results.
    current_candidate = None
    if require_current:
        current_candidate = _run_current_probe(
            journal, plan, meta, evidence_rows, stat_before, probe_fn, scope=scope,
            selected=set(selected["obligations"]), latest=latest_ev, handoffs=handoffs_by_id, checks=ob_eval,
        )
        if current_candidate["status"] != "verified":
            selected["blockers"].append(f"current_candidate_not_verified:{current_candidate['reason']}")
            if selected["status"] == "passed":
                selected["status"] = "blocked"
    decision, exit_code = selected["status"], 0 if selected["status"] == "passed" else 3
    limits = plan.get("limits") if type(plan.get("limits")) is dict else {}
    max_h = limits.get("max_handoffs") if type(limits.get("max_handoffs")) is int else None
    remaining = None if (max_h is None or unknown_usage) else max(0, max_h - used_h - reserved_h)
    summary = (
        f"# Initiative Gate Decision: {decision}\n- Scope: `{scope}` (exit {exit_code})\n"
        f"- Obligations: {len(selected['obligations'])}, Missing: {len(selected['missing_evidence'])}, Blockers: {len(selected['blockers'])}\n"
        + "".join(f"- Blocker: `{b}`\n" for b in selected["blockers"])
    )
    return {
        "schema": DECISION_SCHEMA, "initiative_id": meta["initiative_id"],
        "plan_revision": meta["active_revision"], "effective_plan_digest": eff_digest,
        "revision_digest": meta["active_revision_digest"],
        "policy_sha256": policy.get("policy_sha256") or _policy_sha(policy),
        "requested_scope": scope, "decision": decision, "exit_code": exit_code,
        "scopes": scopes_out, "deferred_criteria": deferred,
        "unrequested_gates": [s["scope_id"] for s in scopes_out if s["scope_id"] != scope],
        "unresolved_operations": unresolved_ops,
        "usage": {"max_handoffs": max_h, "handoffs_used": used_h, "handoffs_reserved": reserved_h,
                  "handoffs_remaining": remaining, "unknown_usage": unknown_usage,
                  "tokens": None, "provider_cost": None, "provider_time": None},
        "current_candidate": current_candidate, "delivery_ledger": delivery_ledger,
        "delivery_authorized": False,
        "evaluated_at": now(), "summary_markdown": summary,
    }, exit_code
