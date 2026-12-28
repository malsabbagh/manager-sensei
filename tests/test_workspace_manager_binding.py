"""Acceptance tests for ManagerSensei Durable Workspace Binding (#125, epic #123)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from initiative_fixtures import BASE_COMMIT as COMMIT_O, plan_with_git_source
from native_planner_fixture import NativePlannerFixtureCase

from manager_sensei.core import Journal, Refusal, build_plan, canonical, load, sha
from manager_sensei.initiative_exec import (
    InjectedCrash,
    advance_initiative,
    record_initiative_receipt,
    resume_initiative,
)
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES
from manager_sensei.initiative_store import InitiativeJournal
from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.workspace_adapter import (
    backup_manager_workspace_run,
    bind_manager_run,
    init_workspace_root,
    inspect_manager_run,
    manager_workspace_capabilities,
    restore_manager_workspace_run,
    resume_manager_run,
    rollback_manager_adoption,
    sync_manager_exports,
)
from manager_sensei.workspace_contract import (
    DERIVED_STATUS_FILENAME,
    RUN_MANIFEST_FILENAME,
    rebuild_derived_status,
    run_directory,
    validate_capability_matrix,
    validate_derived_status,
)
from test_planner_orchestrator import CFG, ScriptedTransport, _arch, _delivery, _pm_brief, _request

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "examples" / "initiative"


def _file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ready_journal(db_path: Path) -> tuple[InitiativeJournal, int, str]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
    plan = plan_with_git_source(plan, db_path.parent / f"checkout-{db_path.stem}")
    j = InitiativeJournal(db_path, create=True)
    adm = j.admit(plan, "cmd-admit", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
    eff = adm["effective_plan_digest"]
    adv_b = advance_initiative(j, command_id="cmd-b-adv", expected_seq=1, handoff_id="H-base", step="baseline")
    rec_b = record_initiative_receipt(
        j,
        command_id="cmd-b-rec",
        expected_seq=adv_b["seq"],
        handoff_id="H-base",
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
    seq = j.approve("cmd-app-base", seq, "baseline", "auth:base:1", "product-owner", eff, baseline_digest=bsha)["seq"]
    for kind in ("behavior", "implementation"):
        seq = j.approve(
            f"cmd-app-{kind}",
            seq,
            kind,
            f"auth:{kind}:1",
            "product-owner",
            eff,
            baseline_digest=bsha,
            allow_deterministic_derivation=True,
        )["seq"]
    return j, seq, eff


def _story_rcpt(hid: str, *, outcome: str = "passed") -> dict:
    return {
        "schema": "sensei.manager.initiative.receipt/1.0",
        "handoff_id": hid,
        "role": "code",
        "purpose": "propose_patch",
        "story_id": "S1",
        "outcome": outcome,
        "subject": {"base_commit": COMMIT_O, "story_id": "S1"},
        "artifacts": [{"kind": "native_receipt", "sha256": sha({"h": hid, "o": outcome}), "bytes": 24}],
    }


def _db_counts(db_path: Path) -> dict:
    j = InitiativeJournal(db_path, create=False)
    try:
        return {
            "handoffs": j.db.execute("SELECT COUNT(*) FROM handoff").fetchone()[0],
            "reservations": j.db.execute("SELECT COUNT(*) FROM budget_ledger").fetchone()[0],
            "approvals": j.db.execute("SELECT COUNT(*) FROM approval_history").fetchone()[0],
            "operations": j.db.execute("SELECT COUNT(*) FROM operation").fetchone()[0],
            "evidence": j.db.execute("SELECT COUNT(*) FROM evidence").fetchone()[0],
        }
    finally:
        j.close()


class WorkspaceManagerBindingTests(NativePlannerFixtureCase):
    def test_capabilities_matrix_conforms_and_denies_readonly_writer(self):
        caps = manager_workspace_capabilities()
        validate_capability_matrix(caps)
        self.assertEqual(caps["product"], "manager-sensei")
        self.assertTrue(caps["supports_standalone_without_peers"])
        for st in caps["stages"]:
            self.assertEqual(st["hold"], "supported")
            self.assertIs(st["read_only_copy_resumable"], False)
        tampered = json.loads(json.dumps(caps))
        tampered["stages"][0]["read_only_copy_resumable"] = True
        with self.assertRaises(Refusal) as ctx:
            validate_capability_matrix(tampered)
        self.assertEqual(ctx.exception.code, "readonly_copy_cannot_write")

    def test_non_destructive_adoption_and_rollback_preserves_original_db(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "ws"
            db_path = base / "legacy" / "initiative.sqlite"
            j, _seq, _eff = _ready_journal(db_path)
            j.close()
            orig_st = os.lstat(db_path)
            orig_sha = _file_sha(db_path)

            bound = bind_manager_run(
                ws_root,
                repository_id="github:malsabbagh/notes-demo",
                native_run_id="legacy-run-1",
                journal_path=db_path,
                adopt=True,
                design_snapshot={"record_id": "DES-1", "revision": 1, "title": "Notes Design", "payload": {"summary": "v1"}},
                story_snapshots=[{"record_id": "S1", "revision": 1, "title": "Story 1", "payload": {"id": "S1"}}],
                ticket_snapshots=[{"record_id": "T-1", "revision": 1, "title": "Ticket 1", "external_ref": "github:malsabbagh/notes-demo#1", "payload": {"num": 1}}],
            )
            self.assertEqual(bound["manifest"]["authority_mode"], "adopted_native")
            # Original DB inode and bytes strictly unchanged.
            after_st = os.lstat(db_path)
            self.assertEqual((after_st.st_ino, after_st.st_dev), (orig_st.st_ino, orig_st.st_dev))
            self.assertEqual(_file_sha(db_path), orig_sha)

            # Inspect is read-only and never touches DB bytes.
            insp = inspect_manager_run(ws_root, bound["run_namespace"], stage_id="initiative:baseline")
            self.assertTrue(insp["read_only"])
            self.assertFalse(insp["dispatched"])
            self.assertEqual(_file_sha(db_path), orig_sha)

            # Rollback removes only projection directory, original DB untouched.
            rb = rollback_manager_adoption(ws_root, bound["run_namespace"])
            self.assertTrue(rb["rolled_back"])
            self.assertTrue(rb["original_journal_preserved"])
            self.assertFalse(Path(bound["run_dir"]).exists())
            self.assertEqual(_file_sha(db_path), orig_sha)

            # Interrupted adoption rollback.
            def crash_adopt(win):
                if win == "before_manifest_write":
                    raise InjectedCrash("adopt-crash")

            with self.assertRaises(InjectedCrash):
                bind_manager_run(
                    ws_root,
                    repository_id="github:malsabbagh/notes-demo",
                    native_run_id="legacy-run-partial",
                    journal_path=db_path,
                    adopt=True,
                    fault_hook=crash_adopt,
                )
            from manager_sensei.workspace_contract import derive_run_namespace
            partial_ns = derive_run_namespace("legacy-run-partial", "github:malsabbagh/notes-demo")
            rb2 = rollback_manager_adoption(ws_root, partial_ns)
            self.assertTrue(rb2["rolled_back"])
            self.assertEqual(_file_sha(db_path), orig_sha)

    def test_adopt_legacy_v1_workflow_journal_inspect_only(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "ws"
            init_db = base / "init" / "initiative.sqlite"
            ij, seq, _eff = _ready_journal(init_db)
            adv = advance_initiative(
                ij,
                command_id="cmd-adv-v1",
                expected_seq=seq,
                handoff_id="H-v1",
                step="story",
                story_id="S1",
                resolved_base_commit=COMMIT_O,
            )
            child_db = Path(adv["child_binding"]["path"])
            ij.close()
            orig_sha = _file_sha(child_db)

            bound = bind_manager_run(
                ws_root,
                repository_id="github:malsabbagh/legacy-wf",
                native_run_id="wf-run-1",
                journal_path=child_db,
                adopt=True,
            )
            self.assertEqual(bound["manifest"]["native_store"]["kind"], "sqlite_v1")
            self.assertEqual(_file_sha(child_db), orig_sha)
            # RS-FA7E5D: confirm v1 sync writes on-disk *.checkpoint.json files.
            v1_ckpts = list((Path(bound["run_dir"]) / "checkpoints").glob("*.checkpoint.json"))
            self.assertTrue(v1_ckpts, "Expected v1 sync to write on-disk checkpoint files.")
            with self.assertRaises(Refusal) as ctx:
                resume_manager_run(ws_root, bound["run_namespace"])
            self.assertEqual(ctx.exception.code, "unsupported_journal")

    def test_planner_stage_zero_call_replay_and_tech_lead_partial_replan_140(self):
        with TemporaryDirectory() as tmp:
            ws_root = Path(tmp) / "ws"
            req = _request()
            brief = _pm_brief(req)
            arch = _arch(req, brief)
            deliv = _delivery(req, arch)
            t_initial = ScriptedTransport([brief, arch, deliv])
            res1, code1 = run_model_planner(
                req,
                planner_config=CFG,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                transport=t_initial,
            )
            self.assertEqual(code1, 0)
            self.assertEqual(res1["receipt"]["calls_made"], 3)

            bound = bind_manager_run(
                ws_root,
                repository_id=req["repository"],
                native_run_id="planner-run-1",
                planner_draft=res1["draft"],
                planner_receipt=res1["receipt"],
                planner_source_request=req,
            )
            run_ns = bound["run_namespace"]
            # RS-C947E7: confirm sync preserves planner_*.checkpoint.json files.
            sync_manager_exports(ws_root, run_ns)
            planner_ckpts = list((Path(bound["run_dir"]) / "checkpoints").glob("planner_*.checkpoint.json"))
            self.assertGreaterEqual(len(planner_ckpts), 3)

            # Replay twice with zero model calls.
            for _ in range(2):
                rep = resume_manager_run(
                    ws_root,
                    run_ns,
                    stage_id="planner:compile",
                    planner_request=req,
                    planner_config=CFG,
                    trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                    transport=ScriptedTransport([]),
                )
                self.assertEqual(rep["calls_made"], 0)
                self.assertEqual(rep["reused_stages"], ["product", "architect", "tech_lead"])
                self.assertEqual(rep["approvals_granted"], 0)
                self.assertIs(rep["delivery_authorized"], False)

            # Owner Tech Lead clarification invalidates ONLY tech_lead stage (#140).
            deliv_v2 = _delivery(req, arch)
            deliv_v2["risks"] = ["Clarified integration boundary."]
            t_tl_only = ScriptedTransport([deliv_v2])
            clar = {
                "answers": [
                    {
                        "question_id": "Q-TL-1",
                        "scope": "tech_lead",
                        "answer": "Keep S1 and S2 decoupled via anchors.json.",
                        "owner": "owner",
                    }
                ]
            }
            replan = resume_manager_run(
                ws_root,
                run_ns,
                stage_id="planner:tech_lead",
                planner_request=req,
                planner_config=CFG,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                clarifications=clar,
                transport=t_tl_only,
            )
            self.assertEqual(replan["calls_made"], 1)
            self.assertEqual(replan["reused_stages"], ["product", "architect"])
            self.assertEqual(replan["executed_stages"], ["tech_lead"])
            self.assertEqual(replan["revision"], 2)
            self.assertEqual(replan["approvals_granted"], 0)
            self.assertIs(replan["delivery_authorized"], False)

    def test_exact_recovery_scope_for_two_pending_story_obligations(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            db = Path(tmp) / "initiative.sqlite"
            journal, seq, _ = _ready_journal(db)
            try:
                advanced = advance_initiative(
                    journal, command_id="advance", expected_seq=seq, handoff_id="H-story",
                    step="story", story_id="S1", resolved_base_commit=COMMIT_O,
                )
                ack = record_initiative_receipt(
                    journal, command_id="settle", expected_seq=advanced["seq"],
                    handoff_id="H-story", receipt=_story_rcpt("H-story"),
                )
                for role in ("review", "qa"):
                    ack = advance_initiative(
                        journal, command_id=f"start-{role}", expected_seq=ack["seq"],
                        handoff_id=f"H-{role}", step="obligation", obligation_id=f"OB-S1-{role}",
                        resolved_base_commit=COMMIT_O,
                    )
            finally:
                journal.close()
            bound = bind_manager_run(
                root, repository_id="github:malsabbagh/notes-demo", native_run_id="two-pending",
                journal_path=db, adopt=True,
            )
            ns = bound["run_namespace"]
            observed = []
            counts = _db_counts(db)

            def resume(**selector):
                return resume_manager_run(root, ns, probe_fn=lambda row: observed.append(row["handoff_id"]), **selector)

            def native_states():
                owner = InitiativeJournal(db, create=False)
                try:
                    return {r["handoff_id"]: (r["dispatch_state"], r["updated_seq"])
                            for r in owner.db.execute("SELECT handoff_id, dispatch_state, updated_seq FROM handoff")}
                finally:
                    owner.close()

            prior = native_states()
            # Approvals after baseline raised the active plan revision. They
            # cannot give that settled handoff a new checkpoint identity.
            baseline = {"stage_id": "initiative:baseline", "revision": 1}
            exported = inspect_manager_run(root, ns, **baseline)
            self.assertEqual([r["native_operation_id"] for r in exported["checkpoints"]], ["H-base"])
            for match in (baseline, {"stage_id": "initiative:baseline", "handoff_id": "H-base"}):
                result = resume(**match)["native_resume"]
                self.assertEqual(result["already_settled"], ["H-base"])
                self.assertEqual(result["held_unknown"], [])
            with self.assertRaises(Refusal) as mismatch:
                resume(stage_id="initiative:baseline", revision=4, handoff_id="H-base")
            self.assertEqual((mismatch.exception.code, mismatch.exception.exit_code), ("stale_subject_ref", 3))
            self.assertEqual((observed, native_states()), ([], prior))
            for stage, settled in (("initiative:baseline", "H-base"), ("initiative:story", "H-story")):
                selected = resume(stage_id=stage)
                self.assertEqual(selected["native_resume"]["already_settled"], [settled])
                self.assertEqual(selected["native_resume"]["held_unknown"], [])
                self.assertEqual((observed, native_states()), ([], prior))
            self.assertEqual(native_states(), prior)
            selector = {"stage_id": "initiative:obligation", "story_id": "S1", "revision": 1}
            projection = inspect_manager_run(root, ns, **selector)
            self.assertEqual({c["native_operation_id"] for c in projection["checkpoints"]}, {"H-review", "H-qa"})

            for fields, code in (
                (selector, "ambiguous_handoff"),
                ({"stage_id": "initiative:missing"}, "stage_mismatch"),
                ({"stage_id": "initiative:gate"}, "stage_mismatch"),
                ({"stage_id": "planner:compile"}, "stage_mismatch"),
                ({"story_id": "unknown"}, "stale_subject_ref"),
                ({"revision": 999}, "stale_subject_ref"),
                ({**selector, "revision": 2}, "stale_subject_ref"),
                ({**selector, "handoff_id": "H-story"}, "stale_subject_ref"),
            ):
                with self.subTest(selector=fields):
                    with self.assertRaises(Refusal) as error:
                        resume(**fields)
                    self.assertEqual(error.exception.code, code)
                    self.assertEqual((observed, native_states()), ([], prior))

            selected = resume(**selector, handoff_id="H-review")
            self.assertEqual(selected["native_resume"]["held_unknown"], ["H-review"])
            self.assertEqual(observed, ["H-review"])
            after = native_states()
            self.assertEqual(after["H-review"][0], "unknown")
            self.assertEqual(after["H-qa"], prior["H-qa"])
            for _ in range(2):
                again = resume_manager_run(root, ns, **selector, handoff_id="H-review")
                self.assertEqual(again["native_resume"]["held_unknown"], ["H-review"])
                self.assertEqual((native_states(), _db_counts(db)), (after, counts))
            proc = subprocess.run(
                [sys.executable, "-m", "manager_sensei", "workspace", "resume", "--json",
                 "--sensei-dir", str(root), "--run-namespace", ns, "--stage-id", "initiative:obligation",
                 "--story-id", "S1", "--revision", "1", "--handoff-id", "H-review",
                 "--expected-subject-ref", bound["manifest"]["subject_ref"]],
                cwd=REPO_ROOT, capture_output=True, text=True, timeout=15, check=False,
            )
            self.assertEqual(proc.returncode, 3, proc.stderr + proc.stdout)
            self.assertEqual(json.loads(proc.stdout)["data"]["native_resume"]["held_unknown"], ["H-review"])
            self.assertEqual((native_states(), _db_counts(db)), (after, counts))
            # Preserve the journal-wide, explicit reconciliation when no selector is supplied.
            all_pending = resume_manager_run(root, ns)
            self.assertEqual(all_pending["native_resume"]["held_unknown"], ["H-review", "H-qa"])
            self.assertEqual(_db_counts(db), counts)

    def test_crash_windows_replay_twice_zero_duplicates(self):
        for window in ("1a", "1b", "2", "3", "4", "5"):
            with self.subTest(window=window), TemporaryDirectory() as tmp:
                base = Path(tmp)
                ws_root = base / "ws"
                db_path = base / "initiative.sqlite"
                j, seq, _eff = _ready_journal(db_path)
                hook = lambda w, target=window: (_ for _ in ()).throw(InjectedCrash(w)) if w == target else None
                try:
                    if window in ("1a", "1b", "2", "5"):
                        with self.assertRaises(InjectedCrash):
                            advance_initiative(
                                j,
                                command_id=f"cmd-adv-{window}",
                                expected_seq=seq,
                                handoff_id=f"H-{window}",
                                step="story",
                                story_id="S1",
                                resolved_base_commit=COMMIT_O,
                                fault_hook=hook,
                            )
                    else:
                        adv = advance_initiative(
                            j,
                            command_id=f"cmd-adv-{window}",
                            expected_seq=seq,
                            handoff_id=f"H-{window}",
                            step="story",
                            story_id="S1",
                            resolved_base_commit=COMMIT_O,
                        )
                        with self.assertRaises(InjectedCrash):
                            record_initiative_receipt(
                                j,
                                command_id=f"cmd-rec-{window}",
                                expected_seq=adv["seq"],
                                handoff_id=f"H-{window}",
                                receipt=_story_rcpt(f"H-{window}"),
                                fault_hook=hook,
                            )
                finally:
                    j.close()

                bound = bind_manager_run(
                    ws_root,
                    repository_id="github:malsabbagh/notes-demo",
                    native_run_id=f"crash-{window}",
                    journal_path=db_path,
                    adopt=True,
                )
                run_ns = bound["run_namespace"]

                # First resume reconciles/promotes or holds unknown.
                r1 = resume_manager_run(ws_root, run_ns)
                counts_after_1 = _db_counts(db_path)
                # Replay twice: ZERO duplicate reservations, dispatches, approvals, evidence, or operations.
                r2 = resume_manager_run(ws_root, run_ns)
                r3 = resume_manager_run(ws_root, run_ns)
                counts_after_3 = _db_counts(db_path)
                self.assertEqual(counts_after_1, counts_after_3)
                self.assertEqual(r2["effect_counts"]["native_ids"]["handoff_ids"], r1["effect_counts"]["native_ids"]["handoff_ids"])
                self.assertEqual(r3["effect_counts"]["native_ids"]["handoff_ids"], r1["effect_counts"]["native_ids"]["handoff_ids"])
                if window == "4":
                    # Child receipt already staged -> promoted locally without relaunch!
                    self.assertIn(f"H-{window}", r1["native_resume"]["promoted"])
                elif window in ("1a", "1b", "2", "5"):
                    # Uncertain launch without probe -> explicitly held (never blind retry).
                    self.assertEqual(r1["next_safe_action"], "hold")
                    self.assertIn(f"H-{window}", r1["native_resume"]["held_unknown"])

    def test_crash_after_durable_receipt_before_derived_export_rebuilds(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "ws"
            db_path = base / "initiative.sqlite"
            j, seq, _eff = _ready_journal(db_path)
            adv = advance_initiative(j, command_id="cmd-adv-s1", expected_seq=seq, handoff_id="H-S1", step="story", story_id="S1", resolved_base_commit=COMMIT_O)
            record_initiative_receipt(j, command_id="cmd-rec-s1", expected_seq=adv["seq"], handoff_id="H-S1", receipt=_story_rcpt("H-S1"))
            j.close()

            bound = bind_manager_run(ws_root, repository_id="github:malsabbagh/notes-demo", native_run_id="post-rcpt", journal_path=db_path, adopt=True)
            run_ns = bound["run_namespace"]
            rdir = Path(bound["run_dir"])

            # Simulate crash right before derived status export.
            with self.assertRaises(InjectedCrash):
                sync_manager_exports(ws_root, run_ns, fault_hook=lambda w: (_ for _ in ()).throw(InjectedCrash(w)) if w == "before_derived_status" else None)

            # Destroy status/ completely and rebuild read-only from verified immutable exports.
            shutil.rmtree(rdir / "status")
            derived = rebuild_derived_status(ws_root, verify_artifacts=True)
            validate_derived_status(derived)
            self.assertEqual(derived["products"]["manager-sensei"]["presence"], "present")
            self.assertEqual(derived["products"]["code-sensei"]["presence"], "absent")
            self.assertIs(derived["products"]["code-sensei"]["failed_gate"], False)
            self.assertTrue(any(ev["event_kind"] == "initiative.receipt_recorded.v1" for ev in derived["timeline"]))

    def test_negative_controls_stale_subject_corrupt_artifact_child_swap_writer_lock(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "ws"
            db_path = base / "initiative.sqlite"
            j, seq, _eff = _ready_journal(db_path)
            adv = advance_initiative(j, command_id="cmd-adv-neg", expected_seq=seq, handoff_id="H-neg", step="story", story_id="S1", resolved_base_commit=COMMIT_O)
            child_path = Path(adv["child_binding"]["path"])
            j.close()

            bound = bind_manager_run(ws_root, repository_id="github:malsabbagh/notes-demo", native_run_id="neg-run", journal_path=db_path, adopt=True)
            run_ns = bound["run_namespace"]
            rdir = Path(bound["run_dir"])

            # 1. Stale subject_ref refused.
            with self.assertRaises(Refusal) as ctx:
                resume_manager_run(ws_root, run_ns, expected_subject_ref="0" * 64)
            self.assertEqual(ctx.exception.code, "stale_subject_ref")

            # 2. Relocated/copied child DB (different inode) refused.
            child_backup = base / "child-copy.sqlite"
            shutil.copy2(child_path, child_backup)
            os.replace(child_backup, child_path)
            with self.assertRaises(Refusal) as ctx:
                resume_manager_run(ws_root, run_ns)
            self.assertEqual(ctx.exception.code, "child_identity_mismatch")

            # 3. Corrupted artifact blob refused.
            blob = next((rdir / "artifacts" / "sha256").iterdir())
            orig_blob = blob.read_bytes()
            blob.write_bytes(b"CORRUPTED")
            insp = inspect_manager_run(ws_root, run_ns)
            self.assertEqual(insp["next_safe_action"], "hold")
            self.assertTrue(insp["artifact_errors"])
            with self.assertRaises(Refusal) as ctx:
                resume_manager_run(ws_root, run_ns)
            self.assertIn(ctx.exception.code, {"artifact_digest_mismatch", "artifact_size_mismatch", "artifact_media_type_mismatch"})

            # 4. RS-BAF4B7: sync propagates child hold to exported story events.
            blob.write_bytes(orig_blob)
            synced_bad = sync_manager_exports(ws_root, run_ns)
            story_evs = [
                json.loads(line)
                for line in (rdir / "events" / "events.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip() and "H-neg" in line
            ]
            self.assertTrue(story_evs)
            for ev in story_evs:
                self.assertEqual(ev["acknowledgment_state"], "unknown")
                self.assertEqual(ev["next_safe_action"], "hold")
            self.assertEqual(synced_bad["manifest"]["writer_eligibility"], "held_requires_reconcile")

    def test_backup_wal_refusal_and_readonly_vs_writer_qualified_restore(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "ws"
            db_path = base / "initiative.sqlite"
            j, seq, _eff = _ready_journal(db_path)
            adv = advance_initiative(j, command_id="cmd-adv-bk", expected_seq=seq, handoff_id="H-bk", step="story", story_id="S1", resolved_base_commit=COMMIT_O)
            record_initiative_receipt(j, command_id="cmd-rec-bk", expected_seq=adv["seq"], handoff_id="H-bk", receipt=_story_rcpt("H-bk"))
            j.close()

            bound = bind_manager_run(ws_root, repository_id="github:malsabbagh/notes-demo", native_run_id="bk-run", journal_path=db_path, adopt=True)
            run_ns = bound["run_namespace"]

            # Live -wal sidecar MUST refuse backup.
            wal = Path(f"{db_path}-wal")
            wal.write_bytes(b"fake-wal")
            with self.assertRaises(Refusal) as ctx:
                backup_manager_workspace_run(ws_root, run_ns, base / "bad-arch", archive_id="arch-wal")
            self.assertEqual(ctx.exception.code, "journal_active_wal")
            wal.unlink()

            # Quiescent backup succeeds.
            arch_dir = base / "good-arch"
            bman = backup_manager_workspace_run(ws_root, run_ns, arch_dir, archive_id="arch-ok")
            self.assertEqual(len(bman["journal_archives"]), 2)  # main + child

            # Restore read-only: inspect & timeline work; resume REFUSED.
            ro_root = base / "ro-ws"
            ro_res = restore_manager_workspace_run(arch_dir, ro_root, mode="read_only")
            self.assertEqual(ro_res["authority_mode"], "read_only_replica")
            self.assertEqual(ro_res["writer_eligibility"], "inspect_only")
            ro_insp = inspect_manager_run(ro_root, run_ns)
            self.assertTrue(ro_insp["read_only"])
            with self.assertRaises(Refusal) as ctx:
                resume_manager_run(ro_root, run_ns)
            self.assertEqual(ctx.exception.code, "inspect_only_replica")

            # Restore writer_qualified with explicit authority_ref succeeds (clean fence).
            wq_root = base / "wq-ws"
            with self.assertRaises(Refusal):
                restore_manager_workspace_run(arch_dir, base / "no-auth-ws", mode="writer_qualified")
            wq_res = restore_manager_workspace_run(arch_dir, wq_root, mode="writer_qualified", authority_ref="owner:restore:1")
            self.assertEqual(wq_res["writer_eligibility"], "eligible_native_owner")
            # RS-6C299B: adopted_from cleared on writer_qualified restore.
            self.assertIsNone(wq_res["manifest"]["native_store"]["adopted_from"])
            wq_resume = resume_manager_run(wq_root, run_ns)
            self.assertEqual(wq_resume["effect_counts"]["handoff_count"], 2)

            # RS-BCBFBC & RS-FD652D: rollback_manager_adoption refuses native_authoritative even with marker,
            # and refuses adopted_native when journal_path is inside rdir.
            with self.assertRaises(Refusal) as ctx:
                (Path(wq_res["run_dir"]) / ".adoption-incomplete").write_text("leftover\n", encoding="utf-8")
                rollback_manager_adoption(wq_root, run_ns)
            self.assertEqual(ctx.exception.code, "rollback_refused")
            (Path(wq_res["run_dir"]) / ".adoption-incomplete").unlink()
            with self.assertRaises(Refusal) as ctx:
                man_p = Path(wq_res["run_dir"]) / "manifest.json"
                man = json.loads(man_p.read_text(encoding="utf-8"))
                man["authority_mode"] = "adopted_native"
                man_p.write_text(json.dumps(man), encoding="utf-8")
                loc_p = Path(wq_res["run_dir"]) / "checkpoints" / "locator.json"
                loc = json.loads(loc_p.read_text(encoding="utf-8"))
                loc["mode"] = "adopted_native"
                loc_p.write_text(json.dumps(loc), encoding="utf-8")
                rollback_manager_adoption(wq_root, run_ns)
            self.assertEqual(ctx.exception.code, "rollback_refused")
            self.assertTrue((Path(wq_res["run_dir"]) / "checkpoints" / "initiative.sqlite").exists())

            # RS-F15F5F: failed restore leaves no half-populated destination directory.
            tampered_arch = base / "tampered-arch"
            shutil.copytree(arch_dir, tampered_arch)
            bman_p = tampered_arch / "backup-manifest.json"
            bm_obj = json.loads(bman_p.read_text(encoding="utf-8"))
            bm_obj["export_files"][0]["sha256"] = "0" * 64
            bm_obj["backup_sha256"] = sha({k: v for k, v in bm_obj.items() if k != "backup_sha256"})
            bman_p.write_text(json.dumps(bm_obj), encoding="utf-8")
            (tampered_arch / "COMPLETE").write_text(json.dumps({"state": "complete", "backup_sha256": bm_obj["backup_sha256"]}), encoding="utf-8")
            fail_root = base / "fail-restore-ws"
            with self.assertRaises(Refusal) as ctx:
                restore_manager_workspace_run(tampered_arch, fail_root, mode="read_only")
            self.assertEqual(ctx.exception.code, "artifact_digest_mismatch")
            self.assertFalse(run_directory(fail_root, "manager-sensei", run_ns).exists())

            # Backup while writer_lock is held -> writer_qualified restore MUST be held_requires_reconcile.
            lock_db = base / "locked" / "initiative.sqlite"
            lj, lseq, _leff = _ready_journal(lock_db)
            advance_initiative(lj, command_id="cmd-adv-lock", expected_seq=lseq, handoff_id="H-lock", step="story", story_id="S1", resolved_base_commit=COMMIT_O)
            lj.close()
            l_ws = base / "locked-ws"
            l_bound = bind_manager_run(l_ws, repository_id="github:malsabbagh/notes-demo", native_run_id="locked-run", journal_path=lock_db, adopt=True)
            l_arch = base / "locked-arch"
            backup_manager_workspace_run(l_ws, l_bound["run_namespace"], l_arch, archive_id="arch-locked")
            lw_res = restore_manager_workspace_run(l_arch, base / "locked-restore", mode="writer_qualified", authority_ref="owner:restore:2")
            self.assertEqual(lw_res["writer_eligibility"], "held_requires_reconcile")
            with self.assertRaises(Refusal) as ctx:
                resume_manager_run(base / "locked-restore", l_bound["run_namespace"])
            self.assertEqual(ctx.exception.code, "writer_not_eligible")

    def test_cli_workspace_subcommands_round_trip(self):
        with TemporaryDirectory() as tmp:
            ws_root = Path(tmp) / "cli-ws"
            proc = subprocess.run(
                [sys.executable, "-m", "manager_sensei", "workspace", "capabilities", "--json"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            cap_doc = json.loads(proc.stdout)
            self.assertTrue(cap_doc["ok"])
            self.assertEqual(cap_doc["data"]["schema"], "sensei.workspace.capabilities/1.0")

            vproc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "manager_sensei",
                    "workspace",
                    "verify-fixtures",
                    "--manifest",
                    str(REPO_ROOT / "fixtures" / "workspace-v1" / "MANIFEST.json"),
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(vproc.returncode, 0, vproc.stderr + vproc.stdout)
            self.assertTrue(json.loads(vproc.stdout)["data"]["verified"])

            iproc = subprocess.run(
                [sys.executable, "-m", "manager_sensei", "workspace", "init", "--sensei-dir", str(ws_root)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(iproc.returncode, 0, iproc.stderr + iproc.stdout)
            self.assertTrue((ws_root / "workspace.v1.json").exists())
            from manager_sensei.workspace_contract import validate_workspace_root_manifest
            validate_workspace_root_manifest(json.loads((ws_root / "workspace.v1.json").read_text(encoding="utf-8")))
            empty_derived = rebuild_derived_status(ws_root, verify_artifacts=True)
            validate_derived_status(empty_derived)
            self.assertEqual(empty_derived["causal_order_status"], "empty")

            # RS-D1CBC2: restore --mode read_only --authority-ref fails closed with exit 2.
            rproc = subprocess.run(
                [
                    sys.executable, "-m", "manager_sensei", "workspace", "restore",
                    "--archive-dir", str(ws_root), "--dest-sensei-dir", str(ws_root / "dst"),
                    "--mode", "read_only", "--authority-ref", "auth:unused",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(rproc.returncode, 2)
            self.assertEqual(json.loads(rproc.stdout)["error"]["code"], "invalid_cli")


if __name__ == "__main__":
    unittest.main()
