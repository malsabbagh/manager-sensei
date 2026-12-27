"""End-to-end deterministic controls for Issue #81 notes persistence rehearsal."""
from __future__ import annotations

import ast
import concurrent.futures
import copy
import importlib.util
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from initiative_fixtures import BASE_COMMIT as COMMIT_O, plan_with_git_source
from manager_sensei.core import Refusal, sha
from manager_sensei.initiative_exec import (
    InjectedCrash, advance_initiative, commit_supersede, record_initiative_receipt, resume_initiative,
)
from manager_sensei.initiative_gate import evaluate_initiative_gate
from manager_sensei.initiative_plan import build_initiative_plan
from manager_sensei.initiative_profiles import verify_build_provenance
from manager_sensei.initiative_schema import (
    KNOWN_INITIATIVE_PROFILES, validate_initiative_plan, with_computed_digests,
)
from manager_sensei.initiative_store import InitiativeJournal

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "examples" / "initiative"
REHEARSAL_DIR = REPO_ROOT / "examples" / "notes-rehearsal"
QA_ORACLE = REHEARSAL_DIR / "qa_oracle.py"
RUN_REHEARSAL = REHEARSAL_DIR / "run_rehearsal.py"
NOTES_APP = REHEARSAL_DIR / "notes_app.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_notes_plan() -> dict:
    return json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))


def _ready_journal(db_path: Path, plan: dict) -> tuple[InitiativeJournal, int, str]:
    plan = plan_with_git_source(plan, db_path.parent / "checkout")
    j = InitiativeJournal(db_path, create=True)
    eff = j.admit(plan, "cmd-admit", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)["effective_plan_digest"]
    adv_b = advance_initiative(j, command_id="cmd-b-adv", expected_seq=1, handoff_id="H-base", step="baseline")
    rec_b = record_initiative_receipt(
        j, command_id="cmd-b-rec", expected_seq=adv_b["seq"], handoff_id="H-base",
        receipt={
            "schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": "H-base", "role": "qa",
            "purpose": "qualify_route", "obligation_id": "OB-baseline", "gate_stage": "baseline",
            "outcome": "passed", "artifacts": [{"kind": "native_receipt", "sha256": sha({"b": 1}), "bytes": 16}],
        },
    )
    seq, bsha = rec_b["seq"], rec_b["receipt_sha256"]
    seq = j.approve("cmd-app-base", seq, "baseline", "auth:base:1", plan["decision_owner"], eff, baseline_digest=bsha)["seq"]
    for kind in ("behavior", "implementation"):
        seq = j.approve(f"cmd-app-{kind}", seq, kind, f"auth:{kind}:1", plan["decision_owner"], eff,
                        baseline_digest=bsha, allow_deterministic_derivation=True)["seq"]
    return j, seq, eff


def _run_story(j: InitiativeJournal, seq: int, story_id: str, *, base: str = COMMIT_O, preds: dict | None = None) -> int:
    hid = f"H-story-{story_id}"
    adv = advance_initiative(j, command_id=f"adv-{hid}", expected_seq=seq, handoff_id=hid,
                             step="story", story_id=story_id, resolved_base_commit=base, predecessor_receipts=preds)
    return record_initiative_receipt(
        j, command_id=f"rec-{hid}", expected_seq=adv["seq"], handoff_id=hid,
        receipt={
            "schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": hid, "role": "code",
            "purpose": "propose_patch", "story_id": story_id,
            "subject": {"base_commit": base, "story_id": story_id}, "outcome": "passed",
            "candidate_commit": base,
            "artifacts": [{"kind": "native_receipt", "sha256": sha({"s": story_id}), "bytes": 16}],
        },
    )["seq"]


def _run_ob(j: InitiativeJournal, seq: int, ob: dict, *, base: str = COMMIT_O, outcome: str = "passed") -> tuple[int, dict]:
    hid = f"H-{ob['obligation_id']}"
    adv = advance_initiative(j, command_id=f"adv-{hid}", expected_seq=seq, handoff_id=hid,
                             step="obligation", obligation_id=ob["obligation_id"], resolved_base_commit=base)
    rcpt = {
        "schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": hid, "role": ob["role"],
        "purpose": ob["purpose"], "obligation_id": ob["obligation_id"], "gate_stage": ob["gate_stage"],
        "subject": {"base_commit": base}, "outcome": outcome,
        "artifacts": [{"kind": "native_receipt", "sha256": sha({"ob": ob["obligation_id"], "o": outcome}), "bytes": 16}],
    }
    rec = record_initiative_receipt(j, command_id=f"rec-{hid}", expected_seq=adv["seq"], handoff_id=hid, receipt=rcpt)
    return rec["seq"], rcpt


def _pass_pre_merge(j: InitiativeJournal, seq: int, plan: dict, *, skip_ob_id: str | None = None) -> int:
    seq = _run_story(j, seq, "S1")
    for ob in plan["obligations"]:
        if ob["owning_scope"] == "S1" and ob["obligation_id"] != skip_ob_id:
            seq, _ = _run_ob(j, seq, ob)
    seq = _run_story(j, seq, "S2", preds={"S1": {"state": "passed", "effects": "confirmed"}})
    for ob in plan["obligations"]:
        if ob["gate_stage"] in ("story", "integration") and ob["owning_scope"] != "S1" and ob["obligation_id"] != skip_ob_id:
            seq, _ = _run_ob(j, seq, ob)
    return seq


def _run_oracle(
    criterion: str, repo_dir: str, commit: str, work_dir: Path,
    *, fault: str | None = None, compare_datastore_id: str | None = None,
) -> tuple[int, dict]:
    cmd = [sys.executable, "-I", str(QA_ORACLE), "--criterion", criterion, "--repo", repo_dir,
           "--commit", commit, "--work-dir", str(work_dir)]
    if fault is not None:
        cmd.extend(["--fault", fault])
    if compare_datastore_id is not None:
        cmd.extend(["--compare-datastore-id", compare_datastore_id])
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(work_dir)}
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)
    return proc.returncode, (json.loads(proc.stdout) if proc.stdout.strip() else {})


def _run_stage_cli(stage: int, work_dir: Path) -> tuple[int, dict]:
    out_path = work_dir / f"stage{stage}-report.json"
    proc = subprocess.run(
        [sys.executable, str(RUN_REHEARSAL), "--stage", str(stage),
         *(["--no-live-llm"] if stage == 2 else []), "--work-dir", str(work_dir), "--output", str(out_path)],
        cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=120,
    )
    if out_path.is_file():
        data = json.loads(out_path.read_text(encoding="utf-8"))
    elif proc.stdout.strip():
        data = json.loads(proc.stdout)
    else:
        raise AssertionError(f"stage {stage} rc={proc.returncode} stderr={proc.stderr!r}")
    return proc.returncode, data


class NotesSchemaAndProvenanceTests(unittest.TestCase):
    def test_settlement_target_null_allowed_only_on_non_story_obligations(self) -> None:
        base_plan = _load_notes_plan()
        # integration obligation accepts settlement_target: null
        int_plan = copy.deepcopy(base_plan)
        next(o for o in int_plan["obligations"] if o["gate_stage"] == "integration")["settlement_target"] = None
        res_ok = validate_initiative_plan(
            with_computed_digests(int_plan), trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            for_admission=True, return_diagnostics=True,
        )
        self.assertTrue(res_ok["valid"], res_ok["diagnostics"])

        # story obligation refuses settlement_target: null
        story_plan = copy.deepcopy(base_plan)
        next(o for o in story_plan["obligations"] if o["gate_stage"] == "story")["settlement_target"] = None
        res_story = validate_initiative_plan(
            with_computed_digests(story_plan), trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            for_admission=True, return_diagnostics=True,
        )
        self.assertFalse(res_story["valid"])
        self.assertTrue(any("settlement_target" in d["field_or_id"] for d in res_story["diagnostics"]))

        # empty string "" is refused on both story and integration obligations
        for stage in ("story", "integration"):
            empty_plan = copy.deepcopy(base_plan)
            next(o for o in empty_plan["obligations"] if o["gate_stage"] == stage)["settlement_target"] = ""
            res_empty = validate_initiative_plan(
                with_computed_digests(empty_plan), trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                for_admission=True, return_diagnostics=True,
            )
            self.assertFalse(res_empty["valid"], stage)
            self.assertTrue(any("settlement_target" in d["field_or_id"] for d in res_empty["diagnostics"]), stage)

    def test_build_provenance_unverified_and_mismatch_preserve_behavior(self) -> None:
        art = "a" * 64
        build = {
            "source_commit": "c" * 40, "tree": "3" * 40, "recipe": "Dockerfile",
            "material_inputs": ["app/notes.py"], "builder": "fixture-builder", "platform": "linux/amd64",
            "operation_id": "bld-81-1", "stage": "release", "output_sha256": art,
            "representation": "oci-image", "digest_scope": "manifest", "provenance_verified": False,
        }
        qa_obs = {
            "observed_artifact_sha256": art, "representation": "oci-image", "digest_scope": "manifest",
            "behavioral_outcome": "passed", "instance_id": "inst-1", "datastore_id": "ds-rel-1",
        }
        unv = verify_build_provenance(build, qa_obs, expected_commit="c" * 40, expected_stage="release")
        self.assertEqual((unv["lineage_status"], unv["artifact_match"], unv["source_qualified"], unv["behavioral_outcome"]),
                         ("unverified", True, False, "passed"))
        mis = verify_build_provenance(
            dict(build, provenance_verified=True, source_commit="b" * 40),
            dict(qa_obs, behavioral_outcome="failed"), expected_commit="c" * 40, expected_stage="release",
        )
        self.assertEqual((mis["lineage_status"], mis["artifact_match"], mis["source_qualified"], mis["behavioral_outcome"]),
                         ("mismatch", True, False, "failed"))

    def test_authorized_deferral_and_unapproved_removal_refusal(self) -> None:
        biz_req = json.loads((EXAMPLES / "notes-bizreq-request.json").read_text(encoding="utf-8"))
        plan = build_initiative_plan(biz_req, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        with TemporaryDirectory() as tmp:
            j, seq, _ = _ready_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                _pass_pre_merge(j, seq, plan)
                feat_dec, feat_rc = evaluate_initiative_gate(j, scope="feature:F-save")
                self.assertEqual((feat_rc, feat_dec["decision"], feat_dec["delivery_authorized"]), (0, "passed", False))
                init_dec, init_rc = evaluate_initiative_gate(j, scope="initiative")
                self.assertEqual((init_rc, init_dec["delivery_authorized"]), (3, False))
                self.assertIn("C-search", json.dumps(init_dec))
                self.assertIn("product-director", json.dumps(init_dec))
                for scope in ("story:S1", "pre-merge", "release"):
                    self.assertIs(evaluate_initiative_gate(j, scope=scope)[0]["delivery_authorized"], False)
            finally:
                j.close()

        dropped = _load_notes_plan()
        dropped["selected_criterion_ids"] = [c for c in dropped["selected_criterion_ids"] if c != "C-restart"]
        res = validate_initiative_plan(
            with_computed_digests(dropped), trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            for_admission=True, return_diagnostics=True,
        )
        self.assertFalse(res["valid"])


class NotesStandaloneOracleTests(unittest.TestCase):
    def test_qa_oracle_has_no_manager_sensei_imports(self) -> None:
        tree = ast.parse(QA_ORACLE.read_text(encoding="utf-8"), filename=str(QA_ORACLE))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("manager_sensei"), alias.name)
            elif isinstance(node, ast.ImportFrom):
                self.assertFalse((node.module or "").startswith("manager_sensei"), node.module)

    def test_oracle_commits_and_unverified_fault_matrix(self) -> None:
        notes_app = _load_module("notes_app_test", NOTES_APP)
        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            repo_info = notes_app.build_rehearsal_repo(t / "repo")
            repo_dir, commits = repo_info["repo_dir"], repo_info["commits"]

            # O baseline witness fails C-restart with healthy 404.
            rc_o, out_o = _run_oracle("C-restart", repo_dir, commits["O"], t / "o-restart")
            self.assertEqual((rc_o, out_o["outcome"]), (1, "failed"), out_o)
            self.assertEqual(out_o["witness"]["api_status"], 404)
            self.assertEqual(out_o["witness"]["html_status"], 404)

            # B passes C-store, C-save, C-restart.
            ds_b = None
            for crit in ("C-store", "C-save", "C-restart"):
                rc_b, out_b = _run_oracle(crit, repo_dir, commits["B"], t / f"b-{crit}")
                self.assertEqual((rc_b, out_b["outcome"]), (0, "passed"), crit)
                if crit == "C-restart":
                    ds_b = out_b["datastore_id"]
            self.assertIsNotNone(ds_b)

            # B_bad passes C-store and C-save, fails C-restart.
            for crit in ("C-store", "C-save"):
                self.assertEqual(_run_oracle(crit, repo_dir, commits["B_bad"], t / f"bad-{crit}")[0], 0, crit)
            rc_bad, out_bad = _run_oracle("C-restart", repo_dir, commits["B_bad"], t / "bad-restart")
            self.assertEqual((rc_bad, out_bad["outcome"]), (1, "failed"))

            # B_landed passes C-landed with distinct datastore_id and blocks if datastore matches.
            rc_land, out_land = _run_oracle("C-landed", repo_dir, commits["B_landed"], t / "land-ok",
                                            compare_datastore_id=ds_b)
            self.assertEqual((rc_land, out_land["outcome"]), (0, "passed"))
            self.assertNotEqual(out_land["datastore_id"], ds_b)
            rc_dup, out_dup = _run_oracle("C-landed", repo_dir, commits["O"], t / "land-dup",
                                          compare_datastore_id="memory")
            self.assertEqual((rc_dup, out_dup["outcome"]), (3, "blocked"))

            # Unverified checkpoints always return blocked (exit 3), never passed or failed.
            for fault in ("missing-replacement", "changed-datastore", "unavailable-browser", "readiness-timeout"):
                with self.subTest(fault=fault):
                    rc_f, out_f = _run_oracle("C-restart", repo_dir, commits["B"], t / f"f-{fault}", fault=fault)
                    self.assertEqual((rc_f, out_f["outcome"]), (3, "blocked"))

            # Failure + uncertain cleanup preserved together.
            rc_uc, out_uc = _run_oracle("C-restart", repo_dir, commits["B_bad"], t / "uc", fault="uncertain-cleanup")
            self.assertEqual((rc_uc, out_uc["outcome"], out_uc["cleanup"]["status"]), (1, "failed", "uncertain"))


class NotesRehearsalControlsAndRecoveryTests(unittest.TestCase):
    def test_mismatched_claims_release_separation_and_missing_evidence(self) -> None:
        plan = _load_notes_plan()
        with TemporaryDirectory() as tmp:
            j, seq, _ = _ready_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                _pass_pre_merge(j, seq, plan, skip_ob_id="OB-F-save-restart-int")
                miss_dec, miss_rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual((miss_rc, miss_dec["decision"]), (3, "blocked"))

                restart_ob = next(o for o in plan["obligations"] if o["obligation_id"] == "OB-F-save-restart-int")
                cur_seq, pre_rcpt = _run_ob(j, j.status_summary()["journal_sequence"], restart_ob)
                pre_dec, pre_rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual((pre_rc, pre_dec["decision"], pre_dec["delivery_authorized"]), (0, "passed", False))
                orig_ev = j.db.execute(
                    "SELECT receipt_sha256, outcome FROM evidence WHERE obligation_id='OB-F-save-restart-int'"
                ).fetchone()

                rel_ob = next(o for o in plan["obligations"] if o["obligation_id"] == "OB-release-landed")
                adv_rel = advance_initiative(j, command_id="adv-rel-1", expected_seq=cur_seq, handoff_id="H-rel-1",
                                             step="obligation", obligation_id=rel_ob["obligation_id"],
                                             resolved_base_commit=COMMIT_O)
                for label, bad in (
                    ("copied-pre-merge", dict(pre_rcpt, handoff_id="H-rel-1", obligation_id="OB-release-landed", gate_stage="pre-merge")),
                    ("swapped-role", dict(pre_rcpt, handoff_id="H-rel-1", obligation_id="OB-release-landed", role="review", gate_stage="release")),
                    ("stale-base", dict(pre_rcpt, handoff_id="H-rel-1", obligation_id="OB-release-landed", gate_stage="release", subject={"base_commit": "f" * 40})),
                    ("mixed-story-head", dict(pre_rcpt, handoff_id="H-rel-1", obligation_id="OB-release-landed", story_id="S1", gate_stage="release")),
                ):
                    with self.subTest(case=label):
                        with self.assertRaises(Refusal) as ctx:
                            record_initiative_receipt(j, command_id=f"rec-bad-{label}", expected_seq=adv_rel["seq"],
                                                      handoff_id="H-rel-1", receipt=bad)
                        self.assertEqual(ctx.exception.exit_code, 3)

                record_initiative_receipt(
                    j, command_id="rec-rel-fail", expected_seq=adv_rel["seq"], handoff_id="H-rel-1",
                    receipt={
                        "schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": "H-rel-1", "role": "qa",
                        "purpose": "verify_release", "obligation_id": "OB-release-landed", "gate_stage": "release",
                        "subject": {"base_commit": COMMIT_O}, "outcome": "failed",
                        "artifacts": [{"kind": "native_receipt", "sha256": sha({"rel": "fail"}), "bytes": 16}],
                    },
                )
                self.assertEqual((evaluate_initiative_gate(j, scope="release")[1],
                                  evaluate_initiative_gate(j, scope="release")[0]["decision"]), (3, "failed"))
                self.assertEqual((evaluate_initiative_gate(j, scope="pre-merge")[1],
                                  evaluate_initiative_gate(j, scope="pre-merge")[0]["decision"]), (0, "passed"))
                after_ev = j.db.execute(
                    "SELECT receipt_sha256, outcome FROM evidence WHERE obligation_id='OB-F-save-restart-int'"
                ).fetchone()
                self.assertEqual(tuple(orig_ev), tuple(after_ev))

                # Partial Review evidence blocks pre-merge while retaining original receipt.
                j.db.execute("UPDATE evidence SET receipt_json=json_set(receipt_json, '$.partial', json('true')) "
                             "WHERE obligation_id='OB-S1-review'")
                part_dec, part_rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual((part_rc, part_dec["decision"]), (3, "blocked"))
            finally:
                j.close()

    def test_supersede_to_s2_rev2_and_insufficient_budget_hold(self) -> None:
        plan = _load_notes_plan()
        with TemporaryDirectory() as tmp:
            j, seq, _ = _ready_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                seq = _run_story(j, seq, "S1")
                # Seed active sibling/prefix child approvals to verify supersede only touches exact affected scopes.
                for sid, scope_val, dkey in (
                    ("S1", "story:S1", "child_behavior:S1:aaa:sib"),
                    ("S2", "story:S2", "child_behavior:S2:bbb:aff"),
                    ("S20", "story:S20", "child_behavior:S20:ccc:pfx"),
                ):
                    j.db.execute(
                        "INSERT INTO approval_history (plan_revision, kind, scope, target_digest, authority_ref, "
                        "owner, baseline_digest, allow_deterministic_derivation, status, decision_key, recorded_at) "
                        "VALUES (1, 'child_behavior', ?, ?, ?, 'product-owner', NULL, 0, 'active', ?, '2026-12-20T00:00:00+00:00')",
                        (scope_val, "1" * 64, f"auth:test:{sid}", dkey),
                    )
                j.db.commit()
                sup = commit_supersede(j, command_id="cmd-sup-s2", expected_seq=seq,
                                       change_request={"story_ids": ["S2"]}, decision_digest="4" * 64,
                                       reason="Replace memory-wired S2 with durable storage wiring")
                self.assertTrue(sup["committed"])
                active, _ = j.active_plan()
                self.assertEqual(next(s for s in active["stories"] if s["story_id"] == "S2")["story_revision"], 2)
                sup_rows = [
                    dict(r) for r in j.db.execute(
                        "SELECT kind, scope, status, baseline_digest FROM approval_history ORDER BY id ASC"
                    ).fetchall()
                ]
                parent_rows = [r for r in sup_rows if r["kind"] in ("baseline", "behavior", "implementation")]
                self.assertTrue(all(r["status"] == "superseded" for r in parent_rows))
                child_status = {r["scope"]: r["status"] for r in sup_rows if r["kind"] == "child_behavior"}
                self.assertEqual(child_status, {"story:S1": "active", "story:S2": "superseded", "story:S20": "active"})
                bsha = next(r["baseline_digest"] for r in parent_rows if r["baseline_digest"])
                re_seq = int(sup["seq"])
                for kind in ("baseline", "behavior", "implementation"):
                    re_seq = j.approve(
                        f"cmd-reapp-{kind}", re_seq, kind, f"auth:sup:{kind}", "product-owner",
                        sup["effective_plan_digest"], baseline_digest=bsha,
                        allow_deterministic_derivation=(kind != "baseline"),
                    )["seq"]
                with self.assertRaises(Refusal) as ctx:
                    commit_supersede(j, command_id="cmd-sup-low-budget", expected_seq=re_seq,
                                     change_request={"story_ids": ["S2"], "max_handoffs": 0},
                                     decision_digest="5" * 64, reason="Insufficient budget control")
                self.assertEqual(ctx.exception.code, "supersede_held")
            finally:
                j.close()

    def test_all_crash_windows_and_replay_match_uninterrupted_control(self) -> None:
        plan = _load_notes_plan()
        with TemporaryDirectory() as ctrl_tmp:
            cj, cseq, _ = _ready_journal(Path(ctrl_tmp) / "initiative.sqlite", plan)
            try:
                _run_story(cj, cseq, "S1")
                ctrl_charges = cj.db.execute("SELECT COUNT(*) FROM budget_ledger WHERE logical_task_id='story:S1:implement'").fetchone()[0]
                ctrl_replans = cj.db.execute("SELECT COUNT(*) FROM plan_revision").fetchone()[0]
                self.assertEqual(ctrl_charges, 1)
            finally:
                cj.close()

        for window in ("1a", "1b", "2", "3", "4", "5"):
            with self.subTest(window=window), TemporaryDirectory() as tmp:
                db = Path(tmp) / "initiative.sqlite"
                j, seq, _ = _ready_journal(db, plan)
                hook = lambda w, target=window: (_ for _ in ()).throw(InjectedCrash(w)) if w == target else None
                rcpt = {
                    "schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": f"H-{window}", "role": "code",
                    "purpose": "propose_patch", "story_id": "S1", "subject": {"base_commit": COMMIT_O, "story_id": "S1"},
                    "outcome": "passed", "artifacts": [{"kind": "native_receipt", "sha256": sha({"w": window}), "bytes": 16}],
                }
                if window in ("1a", "1b", "2", "5"):
                    with self.assertRaises(InjectedCrash):
                        advance_initiative(j, command_id=f"adv-{window}", expected_seq=seq, handoff_id=f"H-{window}",
                                           step="story", story_id="S1", resolved_base_commit=COMMIT_O, fault_hook=hook)
                    if window == "5":
                        replayed = advance_initiative(j, command_id="adv-5", expected_seq=seq, handoff_id="H-5",
                                                      step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                        self.assertTrue(replayed["replayed"])
                        with self.assertRaises(Refusal) as ctx:
                            advance_initiative(j, command_id="adv-5", expected_seq=seq, handoff_id="H-5-MUTATED",
                                               step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                        self.assertEqual(ctx.exception.code, "idempotency_conflict")
                else:
                    adv = advance_initiative(j, command_id=f"adv-{window}", expected_seq=seq, handoff_id=f"H-{window}",
                                             step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                    with self.assertRaises(InjectedCrash):
                        record_initiative_receipt(j, command_id=f"rec-{window}", expected_seq=adv["seq"],
                                                  handoff_id=f"H-{window}", receipt=rcpt, fault_hook=hook)
                j.close()

                if window == "4":
                    def _race() -> dict:
                        conn = InitiativeJournal(db)
                        try:
                            return resume_initiative(conn)
                        finally:
                            conn.close()

                    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                        r1, r2 = [f.result() for f in (pool.submit(_race), pool.submit(_race))]
                    self.assertEqual(len(r1["promoted"]) + len(r2["promoted"]), 1)
                else:
                    conn = InitiativeJournal(db)
                    try:
                        resume_initiative(conn)
                    finally:
                        conn.close()

                check = InitiativeJournal(db)
                try:
                    charges = check.db.execute("SELECT COUNT(*) FROM budget_ledger WHERE logical_task_id='story:S1:implement'").fetchone()[0]
                    replans = check.db.execute("SELECT COUNT(*) FROM plan_revision").fetchone()[0]
                    self.assertLessEqual(charges, ctrl_charges)
                    self.assertEqual(replans, ctrl_replans)
                finally:
                    check.close()


class NotesRehearsalRunnerTests(unittest.TestCase):
    def test_stage_1_runner_report_metrics_and_offline_readback(self) -> None:
        with TemporaryDirectory() as tmp:
            rc, report = _run_stage_cli(1, Path(tmp))
            self.assertEqual((rc, report["stage"], report["status"]), (0, 1, "passed"))
            self.assertIs(report["delivery_authorized"], False)
            for key in ("producer_profiles", "known_bad_control", "crash_windows", "offline_readback"):
                self.assertIn(key, report)
            self.assertTrue(report["producer_profiles"])
            self.assertTrue(report["offline_readback"])
            metrics = report["metrics"]
            self.assertEqual(metrics["provider_calls"], 0)
            self.assertIn("cli_invocations", metrics)
            self.assertIn("qa_executions", metrics)
            self.assertIn("settlement_target", json.dumps(report))

    def test_stage_2_runner_holds_on_external_prerequisites(self) -> None:
        with TemporaryDirectory() as tmp:
            rc, report = _run_stage_cli(2, Path(tmp))
            self.assertEqual((rc, report["stage"], report["stage2_status"], report["fabricated_passes"]),
                             (3, 2, "held_missing_external_prerequisites", 0))
            self.assertIs(report["delivery_authorized"], False)
            rendered = json.dumps(report)
            for ref in ("malsabbagh/code-sensei#100", "malsabbagh/code-sensei#101",
                        "malsabbagh/qa-sensei#19", "malsabbagh/qa-sensei#20",
                        "malsabbagh/qa-sensei#21", "malsabbagh/qa-sensei#23"):
                self.assertIn(ref, rendered)

    def test_stage_2_qa_v2_capabilities_detection_and_v1_fallback(self) -> None:
        script_path = str(REPO_ROOT / "examples" / "notes-rehearsal" / "run_rehearsal.py")
        probe_code = """
import importlib.util, json, subprocess, sys
from unittest import mock

spec = importlib.util.spec_from_file_location("run_rehearsal_probe_test", sys.argv[1])
assert spec and spec.loader
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

with mock.patch("shutil.which", side_effect=lambda name: "/usr/bin/qa-sensei" if name == "qa-sensei" else None):
    with mock.patch.object(mod.subprocess, "run", return_value=subprocess.CompletedProcess([], 2, stdout="", stderr="unrecognized")):
        report_v1, code_v1 = mod.run_stage_2()
assert code_v1 == 3
assert report_v1["qa_v2_capabilities"] is None
by_id_v1 = {p["id"]: p for p in report_v1["prerequisites"]}
assert not by_id_v1["qa-frozen-checks"]["available"]

v2_payload = {
    "schema": "sensei.qa.capabilities/2.0",
    "schema_digests": {"oracle": "a" * 64},
    "profiles": [
        {"id": "container-service/1", "qualified": True, "available": True,
         "installed": True, "missing_prerequisites": []},
        {"id": "browser-journey/1", "qualified": True, "available": True,
         "installed": True, "missing_prerequisites": []},
    ],
}
with mock.patch("shutil.which", side_effect=lambda name: "/usr/bin/qa-sensei" if name == "qa-sensei" else None):
    with mock.patch.object(mod.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(v2_payload), stderr="")):
        report_v2, code_v2 = mod.run_stage_2()
assert code_v2 == 3
assert report_v2["qa_v2_capabilities"] == "sensei.qa.capabilities/2.0"
assert report_v2["delivery_authorized"] is False
by_id_v2 = {p["id"]: p for p in report_v2["prerequisites"]}
assert by_id_v2["qa-sensei-cli"]["available"]
assert by_id_v2["qa-frozen-checks"]["available"]
assert by_id_v2["qa-container-runtime"]["available"]
assert by_id_v2["qa-browser-runtime"]["available"]
assert not by_id_v2["code-requirement-route"]["available"]
assert not by_id_v2["review-app-approval-separation"]["available"]
# Keep the peer commands absent to stop before execution. Test the actual
# preflight with negative or incomplete profile descriptors.
rejected_profiles = [
    [dict(p, **changes) for p in v2_payload["profiles"]]
    for changes in ({"qualified": False}, {"available": False}, {"installed": False},
                    {"qualified": "false"}, {"missing_prerequisites": ["unsupported_platform"]})
]
for key in ("installed", "missing_prerequisites"):
    rejected_profiles.append([{k: v for k, v in p.items() if k != key} for p in v2_payload["profiles"]])
for profiles in rejected_profiles:
    rejected = dict(v2_payload, profiles=profiles)
    with mock.patch("shutil.which", side_effect=lambda name: f"/bin/{name}" if name in ("qa-sensei", "docker", "chromium") else None):
        with mock.patch.object(mod.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(rejected), stderr="")):
            report, code = mod.run_stage_2(live_llm=False)
    assert code == 3
    assert {"qa-container-runtime", "qa-browser-runtime"} <= set(report["missing_external_routes"]), profiles
print("STAGE2_PROBE_OK")
"""
        proc = subprocess.run(
            [sys.executable, "-I", "-c", probe_code, script_path],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertIn("STAGE2_PROBE_OK", proc.stdout)

    def test_stage_2_dynamic_peer_probes_and_provider_budget_validation(self) -> None:
        script_path = str(REPO_ROOT / "examples" / "notes-rehearsal" / "run_rehearsal.py")
        driver_path = str(REPO_ROOT / "examples" / "notes-rehearsal" / "stage2_driver.py")
        probe_code = """
import importlib.util, json, subprocess, sys
from unittest import mock

spec = importlib.util.spec_from_file_location("run_rehearsal_peer_probe", sys.argv[1])
assert spec and spec.loader
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

# Invalid max_provider_calls rejected cleanly.
try:
    mod.run_stage_2(max_provider_calls=0)
    raise AssertionError("expected ValueError for max_provider_calls=0")
except ValueError:
    pass

def fake_run(cmd, *args, **kwargs):
    if cmd[0].endswith("code-sensei") and cmd[1:3] == ["build-receipt", "--help"]:
        return subprocess.CompletedProcess(cmd, 0, stdout="usage: build-receipt", stderr="")
    if cmd[0].endswith("code-sensei") and cmd[1:3] == ["requirement-handoff-policy", "--json"]:
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({
            "data": {
                "schema": "code-sensei.requirement-handoff-policy/1",
                "profile": "code-sensei.requirement-handoff/1",
                "preselected_hashes": False,
            }
        }), stderr="")
    if cmd[0].endswith("review-sensei") and cmd[1:3] == ["envelope", "--help"]:
        return subprocess.CompletedProcess(cmd, 0, stdout="usage: envelope", stderr="")
    return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="unavailable")

with mock.patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}" if name in ("code-sensei", "review-sensei") else None):
    with mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
        report, code = mod.run_stage_2()
assert code == 3
assert report["stage2_status"] == "held_missing_external_prerequisites"
assert report["delivery_authorized"] is False
assert report["fabricated_passes"] == 0
by_id = {p["id"]: p for p in report["prerequisites"]}
assert by_id["code-sensei-cli"]["available"]
assert by_id["code-requirement-route"]["available"]
assert by_id["review-sensei-cli"]["available"]
assert not by_id["review-app-approval-separation"]["available"]
assert by_id["review-app-approval-separation"]["required"] is False
assert by_id["review-app-approval-separation"]["status"] == "tracked_separately_on_product_pr"
assert not by_id["qa-sensei-cli"]["available"]

dspec = importlib.util.spec_from_file_location("stage2_driver_unit", sys.argv[2])
assert dspec and dspec.loader
dmod = importlib.util.module_from_spec(dspec)
dspec.loader.exec_module(dmod)
b = dmod.ProviderBudget(max_calls=2)
b.consume("call-1")
b.consume("call-2")
try:
    b.consume("call-3")
    raise AssertionError("expected cap enforcement")
except dmod.Refusal as exc:
    assert (exc.code, exc.exit_code) == ("budget_exceeded", 3)
print("STAGE2_PEER_PROBE_OK")
"""
        proc = subprocess.run(
            [sys.executable, "-I", "-c", probe_code, script_path, driver_path],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertIn("STAGE2_PEER_PROBE_OK", proc.stdout)

    def test_stage_2_story_prompt_contracts_and_bounded_remediation(self) -> None:
        driver_path = str(REPO_ROOT / "examples" / "notes-rehearsal" / "stage2_driver.py")
        probe_code = """
import importlib.util, re, sys

dspec = importlib.util.spec_from_file_location("stage2_driver_prompts", sys.argv[1])
assert dspec and dspec.loader
dmod = importlib.util.module_from_spec(dspec)
dspec.loader.exec_module(dmod)

_, s1_user = dmod._build_story_prompts(
    story_id="S1",
    allowed_paths=["src/storage/sqlite_store.py"],
    context_src="class NoteStore: ...",
)
assert "updated_at TEXT NOT NULL" in s1_user
assert "preserving the original `created_at`" in s1_user
assert "updated_at = excluded.updated_at" in s1_user
assert "raise `ValueError` for empty/whitespace strings or `:memory:`" in s1_user
assert "do NOT include `unittest`" in s1_user

_, s2_user = dmod._build_story_prompts(
    story_id="S2",
    allowed_paths=["src/service/app.py", "src/browser/ui.py"],
    context_src="class SqliteNoteStore: ...",
)
assert "rejecting `':memory:'`" in s2_user
assert "do NOT advertise `create_store(':memory:')`" in s2_user
assert "do NOT include `unittest`" in s2_user

feedback = [f"finding-{i}" for i in range(12)]
_, rem_s2 = dmod._build_story_prompts(
    story_id="S2",
    allowed_paths=["src/service/app.py", "src/browser/ui.py"],
    context_src="class SqliteNoteStore: ...",
    review_feedback=feedback,
    round_idx=2,
    max_review_rounds=3,
)
assert "Bounded remediation revision 2 of 3" in rem_s2
assert re.findall(r"finding-[0-9]+", rem_s2) == feedback
assert "strictly production code" in rem_s2
assert "strictly non-`:memory:`" in rem_s2
print("STAGE2_PROMPTS_OK")
"""
        proc = subprocess.run(
            [sys.executable, "-I", "-c", probe_code, driver_path],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertIn("STAGE2_PROMPTS_OK", proc.stdout)
