"""Tests for Issue #80 crash windows, replay, handoff actions, supersede, and offline readback."""
from __future__ import annotations

import concurrent.futures
import json
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from initiative_fixtures import BASE_COMMIT as COMMIT_O, plan_with_git_source
from manager_sensei.core import Refusal, sha
from manager_sensei.initiative_exec import (
    InjectedCrash, advance_initiative, commit_supersede, handoff_action,
    record_initiative_receipt, resume_initiative,
)
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES
from manager_sensei.initiative_store import InitiativeJournal

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "initiative"


def _ready_journal(db_path: Path) -> tuple[InitiativeJournal, int, str]:
    plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
    plan = plan_with_git_source(plan, db_path.parent / "checkout")
    j = InitiativeJournal(db_path, create=True)
    adm = j.admit(plan, "cmd-admit", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
    eff = adm["effective_plan_digest"]
    adv_b = advance_initiative(j, command_id="cmd-b-adv", expected_seq=1, handoff_id="H-base", step="baseline")
    rec_b = record_initiative_receipt(
        j, command_id="cmd-b-rec", expected_seq=adv_b["seq"], handoff_id="H-base",
        receipt={"schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": "H-base", "role": "qa",
                 "purpose": "qualify_route", "obligation_id": "OB-baseline", "gate_stage": "baseline",
                 "outcome": "passed", "artifacts": [{"kind": "native_receipt", "sha256": sha({"b": 1}), "bytes": 16}]},
    )
    seq = rec_b["seq"]
    bsha = rec_b["receipt_sha256"]
    seq = j.approve("cmd-app-base", seq, "baseline", "auth:base:1", "product-owner", eff, baseline_digest=bsha)["seq"]
    for kind in ("behavior", "implementation"):
        seq = j.approve(f"cmd-app-{kind}", seq, kind, f"auth:{kind}:1", "product-owner", eff,
                        baseline_digest=bsha, allow_deterministic_derivation=True)["seq"]
    return j, seq, eff


def _story_rcpt(hid: str, *, outcome: str = "passed", extra: dict | None = None) -> dict:
    doc = {
        "schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": hid, "role": "code",
        "purpose": "propose_patch", "story_id": "S1", "outcome": outcome,
        "subject": {"base_commit": COMMIT_O, "story_id": "S1"},
        "artifacts": [{"kind": "native_receipt", "sha256": sha({"h": hid, "o": outcome}), "bytes": 24}],
    }
    if extra:
        doc.update(extra)
    return doc


class InitiativeRecoveryTests(unittest.TestCase):
    def test_all_five_crash_windows_converge_without_double_charge(self):
        for window in ("1a", "1b", "2", "3", "4", "5"):
            with self.subTest(window=window), TemporaryDirectory() as tmp:
                j, seq, _eff = _ready_journal(Path(tmp) / "initiative.sqlite")
                try:
                    hook = lambda w, target=window: (_ for _ in ()).throw(InjectedCrash(w)) if w == target else None
                    if window in ("1a", "1b", "2", "5"):
                        with self.assertRaises(InjectedCrash):
                            advance_initiative(j, command_id=f"cmd-adv-{window}", expected_seq=seq,
                                               handoff_id=f"H-{window}", step="story", story_id="S1",
                                               resolved_base_commit=COMMIT_O, fault_hook=hook)
                    else:
                        adv = advance_initiative(j, command_id=f"cmd-adv-{window}", expected_seq=seq,
                                                 handoff_id=f"H-{window}", step="story", story_id="S1",
                                                 resolved_base_commit=COMMIT_O)
                        with self.assertRaises(InjectedCrash):
                            record_initiative_receipt(j, command_id=f"cmd-rec-{window}", expected_seq=adv["seq"],
                                                      handoff_id=f"H-{window}", receipt=_story_rcpt(f"H-{window}"),
                                                      fault_hook=hook)
                    res = resume_initiative(j)
                    self.assertIn("promoted", res)
                    # Total charged/reserved rows for S1 must never double-debit.
                    rows = j.db.execute("SELECT COUNT(*) FROM budget_ledger WHERE logical_task_id='story:S1:implement'").fetchone()[0]
                    self.assertLessEqual(rows, 1)
                finally:
                    j.close()

    def test_window_4_concurrent_dual_resume_race(self):
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "initiative.sqlite"
            j, seq, _eff = _ready_journal(db)
            adv = advance_initiative(j, command_id="cmd-adv-w4", expected_seq=seq, handoff_id="H-w4",
                                     step="story", story_id="S1", resolved_base_commit=COMMIT_O)
            hook = lambda w: (_ for _ in ()).throw(InjectedCrash("4")) if w == "4" else None
            with self.assertRaises(InjectedCrash):
                record_initiative_receipt(j, command_id="cmd-rec-w4", expected_seq=adv["seq"],
                                          handoff_id="H-w4", receipt=_story_rcpt("H-w4"), fault_hook=hook)
            j.close()

            def racer():
                conn = InitiativeJournal(db)
                try:
                    return resume_initiative(conn)
                finally:
                    conn.close()

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                r1, r2 = [f.result() for f in (pool.submit(racer), pool.submit(racer))]
            self.assertEqual(len(r1["promoted"]) + len(r2["promoted"]), 1)

    def test_window_5_exact_replay_and_mutated_payload_refusal(self):
        with TemporaryDirectory() as tmp:
            j, seq, _eff = _ready_journal(Path(tmp) / "initiative.sqlite")
            try:
                hook = lambda w: (_ for _ in ()).throw(InjectedCrash("5")) if w == "5" else None
                with self.assertRaises(InjectedCrash):
                    advance_initiative(j, command_id="cmd-w5", expected_seq=seq, handoff_id="H-w5",
                                       step="story", story_id="S1", resolved_base_commit=COMMIT_O, fault_hook=hook)
                replayed = advance_initiative(j, command_id="cmd-w5", expected_seq=seq, handoff_id="H-w5",
                                              step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                self.assertTrue(replayed["replayed"])
                with self.assertRaises(Refusal) as ctx:
                    advance_initiative(j, command_id="cmd-w5", expected_seq=seq, handoff_id="H-w5-MUTATED",
                                       step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                self.assertEqual(ctx.exception.code, "idempotency_conflict")
            finally:
                j.close()

    def test_handoff_observe_cancel_reconcile(self):
        with TemporaryDirectory() as tmp:
            j, seq, _eff = _ready_journal(Path(tmp) / "initiative.sqlite")
            try:
                adv = advance_initiative(j, command_id="cmd-adv-h", expected_seq=seq, handoff_id="H-act",
                                         step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                seq = adv["seq"]
                obs, rc_o = handoff_action(j, command_id="cmd-obs", expected_seq=seq, handoff_id="H-act", action="observe")
                self.assertEqual(rc_o, 0)
                seq = obs["seq"]
                canc, rc_c = handoff_action(j, command_id="cmd-can", expected_seq=seq, handoff_id="H-act", action="cancel")
                self.assertEqual((rc_c, canc["outcome"]), (3, "cancellation_unsupported"))
                seq = canc["seq"]
                rec, rc_r = handoff_action(j, command_id="cmd-rec", expected_seq=seq, handoff_id="H-act", action="reconcile")
                self.assertEqual(rc_r, 0)
                self.assertIsNotNone(rec)
            finally:
                j.close()

    def test_supersede_cleanup_hold_and_offline_readback(self):
        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            j, seq, _eff = _ready_journal(t / "initiative.sqlite")
            try:
                adv = advance_initiative(j, command_id="cmd-adv-s1", expected_seq=seq, handoff_id="H-s1",
                                         step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                child_dir = Path(adv["child_binding"]["path"]).parent
                # Held while writer lock is active.
                with self.assertRaises(Refusal) as ctx:
                    commit_supersede(j, command_id="cmd-sup-held", expected_seq=adv["seq"],
                                     change_request={"story_ids": ["S1"]}, decision_digest="1" * 64, reason="lock test")
                self.assertEqual(ctx.exception.code, "supersede_held")

                # Failure with unresolved cleanup keeps lock held & failure visible.
                rec = record_initiative_receipt(
                    j, command_id="cmd-rec-fail", expected_seq=adv["seq"], handoff_id="H-s1",
                    receipt=_story_rcpt("H-s1", outcome="failed", extra={"cleanup_status": "unresolved"}),
                )
                self.assertEqual(rec["outcome"], "failed")
                self.assertIsNotNone(j.db.execute("SELECT 1 FROM writer_lock WHERE id=1").fetchone())

                # Clear writer lock to exercise supersede + deduplication.
                j.db.execute("DELETE FROM writer_lock")
                sup = commit_supersede(j, command_id="cmd-sup-1", expected_seq=rec["seq"],
                                       change_request={"story_ids": ["S2"]}, decision_digest="2" * 64, reason="wiring fix")
                self.assertTrue(sup["committed"])
                active_plan, _ = j.active_plan()
                s2 = next(s for s in active_plan["stories"] if s["story_id"] == "S2")
                self.assertEqual(s2["story_revision"], 2)
                dup = commit_supersede(j, command_id="cmd-sup-dup", expected_seq=sup["seq"],
                                       change_request={"story_ids": ["S2"]}, decision_digest="2" * 64, reason="wiring fix")
                self.assertTrue(dup["deduplicated"])

                # Offline readback survives deleting disposable child directory.
                shutil.rmtree(child_dir)
                self.assertGreater(len(j.events()), 0)
                self.assertEqual(j.status_summary()["journal_sequence"], sup["seq"])
            finally:
                j.close()

    def test_invalid_step_not_sent_release_needs_decision_and_poison_resume(self):
        with TemporaryDirectory() as tmp:
            j, seq, _eff = _ready_journal(Path(tmp) / "initiative.sqlite")
            try:
                # RS-9113AF: invalid step never silently coerces to "story".
                with self.assertRaises(Refusal) as ctx:
                    advance_initiative(j, command_id="cmd-bad-step", expected_seq=seq, handoff_id="H-bad",
                                       step="bogus", story_id="S1", resolved_base_commit=COMMIT_O)
                self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("invalid_step", 2))

                # RS-37B4B2: not_sent releases reserved budget_ledger and writer lock.
                ns = advance_initiative(j, command_id="cmd-ns", expected_seq=seq, handoff_id="H-ns",
                                        step="story", story_id="S1", resolved_base_commit=COMMIT_O,
                                        launch_fn=lambda _req: {"not_sent": True, "status": "not_sent"})
                self.assertEqual(ns["dispatch_state"], "not_sent")
                st = j.db.execute("SELECT status FROM budget_ledger WHERE handoff_id='H-ns'").fetchone()[0]
                self.assertEqual(st, "released")
                self.assertIsNone(j.db.execute("SELECT 1 FROM writer_lock WHERE id=1").fetchone())

                # RS-608D96: needs_decision outcome preserved (not coerced to failed).
                adv = advance_initiative(j, command_id="cmd-nd-adv", expected_seq=ns["seq"], handoff_id="H-nd",
                                         step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                rec = record_initiative_receipt(j, command_id="cmd-nd-rec", expected_seq=adv["seq"],
                                                handoff_id="H-nd", receipt=_story_rcpt("H-nd", outcome="needs_decision"))
                self.assertEqual(rec["outcome"], "needs_decision")

                # RS-9468AB: poison staged receipt in resume is held instead of aborting.
                j.db.execute("UPDATE handoff SET dispatch_state='child_receipt_recorded', receipt_sha256=? WHERE handoff_id='H-nd'",
                             (sha({"poison": True}),))
                j.db.execute("INSERT INTO artifact VALUES (?, ?)", (sha({"poison": True}), b"{not-json"))
                res = resume_initiative(j)
                self.assertIn("H-nd", res["held_unknown"])
            finally:
                j.close()
