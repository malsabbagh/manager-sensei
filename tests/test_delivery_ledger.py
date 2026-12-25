"""Tests for the #120 criterion-to-evidence delivery ledger and exact-subject gate."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from initiative_fixtures import (
    BASE_COMMIT as BASE,
    CANDIDATE_COMMIT as CAND,
    INDEPENDENT_COMMIT as OTHER_CAND,
    plan_with_git_source,
)
from manager_sensei.core import sha
from manager_sensei.delivery_ledger import DELIVERY_LEDGER_SCHEMA
from manager_sensei.initiative_exec import advance_initiative, commit_supersede, record_initiative_receipt
from manager_sensei.initiative_gate import evaluate_initiative_gate
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES
from manager_sensei.initiative_store import InitiativeJournal

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "initiative"
TREE = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
OTHER_TREE = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def _setup_journal(tmp: Path, raw_plan: dict) -> tuple[InitiativeJournal, int, str, dict]:
    plan = plan_with_git_source(raw_plan, tmp / "checkout")
    j = InitiativeJournal(tmp / "initiative.sqlite", create=True)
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
    return j, seq, eff, plan


def _run_story_and_obs(
    j: InitiativeJournal,
    seq: int,
    plan: dict,
    eff: str,
    *,
    code_extra: dict | None = None,
    qa_extra: dict | None = None,
    review_extra: dict | None = None,
    skip_qa: bool = False,
    skip_review: bool = False,
    qa_candidate: str = CAND,
    qa_base: str = BASE,
    qa_tree: str = TREE,
    qa_revision: int | None = None,
    qa_eff: str | None = None,
    qa_outcome: str = "passed",
) -> int:
    with j._read_transaction():
        active_plan, active_meta = j._active_plan_locked()
    active_rev = int(active_meta["active_revision"])
    story = active_plan["stories"][0]
    sid = story["story_id"]
    cid = story["criterion_ids"][0]
    adv_s = advance_initiative(
        j, command_id=f"adv-{sid}", expected_seq=seq, handoff_id=f"H-{sid}",
        step="story", story_id=sid, resolved_base_commit=BASE,
    )
    code_rcpt = {
        "schema": "sensei.manager.initiative.receipt/1.0",
        "handoff_id": f"H-{sid}",
        "role": "code",
        "purpose": "propose_patch",
        "story_id": sid,
        "plan_revision": active_rev,
        "effective_plan_digest": eff,
        "subject": {"repository": plan["source"]["repository"], "base_commit": BASE, "story_id": sid, "tree": TREE},
        "candidate_commit": CAND,
        "changed_paths": ["src/notes/title.py"],
        "outcome": "passed",
        "artifacts": [{"kind": "native_receipt", "sha256": sha({"s": sid}), "bytes": 16}],
        **(code_extra or {}),
    }
    seq = record_initiative_receipt(
        j, command_id=f"rec-{sid}", expected_seq=adv_s["seq"], handoff_id=f"H-{sid}", receipt=code_rcpt,
    )["seq"]

    for ob in plan["obligations"]:
        oid = ob["obligation_id"]
        role = ob["role"]
        if role == "qa" and skip_qa:
            continue
        if role == "review" and skip_review:
            continue
        adv = advance_initiative(
            j, command_id=f"adv-{oid}", expected_seq=seq, handoff_id=f"H-{oid}",
            step="obligation", obligation_id=oid, resolved_base_commit=qa_base if role == "qa" else BASE,
        )
        base_rcpt = {
            "schema": "sensei.manager.initiative.receipt/1.0",
            "handoff_id": f"H-{oid}",
            "role": role,
            "purpose": ob["purpose"],
            "obligation_id": oid,
            "gate_stage": ob["gate_stage"],
            "plan_revision": (qa_revision if qa_revision is not None else active_rev) if role == "qa" else active_rev,
            "effective_plan_digest": (qa_eff if qa_eff is not None else eff) if role == "qa" else eff,
            "subject": {
                "repository": plan["source"]["repository"],
                "base_commit": qa_base if role == "qa" else BASE,
                "tree": qa_tree if role == "qa" else TREE,
            },
            "candidate_commit": qa_candidate if role == "qa" else CAND,
            "outcome": qa_outcome if role == "qa" else "passed",
            "artifacts": [{"kind": "native_receipt", "sha256": sha({"ob": oid, "r": role}), "bytes": 16}],
        }
        if role == "qa":
            base_rcpt["verify_export"] = {"verified": True}
            base_rcpt["checks"] = [{"criterion_id": cid, "status": "passed"}]
            base_rcpt["observed_paths"] = ["src/notes/title.py"]
            if qa_extra:
                base_rcpt.update(qa_extra)
        elif role == "review" and review_extra:
            base_rcpt.update(review_extra)
        seq = record_initiative_receipt(
            j, command_id=f"rec-{oid}", expected_seq=adv["seq"], handoff_id=f"H-{oid}", receipt=base_rcpt,
        )["seq"]
    return seq


class TestDeliveryLedger(unittest.TestCase):
    def _load_plan(self) -> dict:
        return json.loads((EXAMPLES / "small-fix-plan.json").read_text(encoding="utf-8"))

    def test_clean_candidate_passes_with_verified_ledger_and_replay(self) -> None:
        raw_plan = self._load_plan()
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "initiative.sqlite"
            j, seq, eff, plan = _setup_journal(Path(tmp), raw_plan)
            try:
                _run_story_and_obs(j, seq, plan, eff)
                before = db.read_bytes()
                dec1, rc1 = evaluate_initiative_gate(j, scope="pre-merge")
                dec2, rc2 = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual(db.read_bytes(), before)
                self.assertEqual((rc1, dec1["decision"], dec1["delivery_authorized"]), (0, "passed", False))
                self.assertEqual((rc2, dec2["decision"]), (0, "passed"))
                l1 = dec1["delivery_ledger"]
                l2 = dec2["delivery_ledger"]
                self.assertEqual(l1["schema"], DELIVERY_LEDGER_SCHEMA)
                self.assertEqual(l1["ledger_sha256"], l2["ledger_sha256"])
                self.assertEqual(l1["ledger_blockers"], [])
                self.assertIs(l1["delivery_authorized"], False)
                self.assertEqual(l1["criteria"][0]["status"], "verified")
            finally:
                j.close()

    def test_omitted_required_behavior_holds_despite_all_green_summary(self) -> None:
        raw_plan = self._load_plan()
        with TemporaryDirectory() as tmp:
            j, seq, eff, plan = _setup_journal(Path(tmp), raw_plan)
            try:
                cid = plan["stories"][0]["criterion_ids"][0]
                _run_story_and_obs(
                    j, seq, plan, eff,
                    qa_extra={
                        "all_green": True,
                        "checks": [{"criterion_id": cid, "status": "failed"}],
                    },
                )
                dec, rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual(rc, 3)
                self.assertEqual(dec["decision"], "blocked")
                self.assertTrue(any("ledger_behavioral_check_failed" in b for b in dec["delivery_ledger"]["ledger_blockers"]))
            finally:
                j.close()

    def test_extra_out_of_scope_untracked_file_holds(self) -> None:
        raw_plan = self._load_plan()
        with TemporaryDirectory() as tmp:
            j, seq, eff, plan = _setup_journal(Path(tmp), raw_plan)
            try:
                _run_story_and_obs(
                    j, seq, plan, eff,
                    review_extra={"untracked_paths": ["src/notes/harmless_extra.py"]},
                )
                dec, rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual(rc, 3)
                self.assertTrue(any("ledger_out_of_scope_path" in b for b in dec["delivery_ledger"]["ledger_blockers"]))
                self.assertTrue(any("harmless_extra.py" in b for b in dec["delivery_ledger"]["ledger_blockers"]))
            finally:
                j.close()

    def test_false_producer_self_claim_cannot_substitute_for_qa_or_review(self) -> None:
        raw_plan = self._load_plan()
        with TemporaryDirectory() as tmp:
            j, seq, eff, plan = _setup_journal(Path(tmp), raw_plan)
            try:
                _run_story_and_obs(
                    j, seq, plan, eff,
                    code_extra={"implemented": True, "tested": True, "all_green": True},
                    skip_qa=True,
                )
                dec, rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual(rc, 3)
                self.assertEqual(dec["delivery_ledger"]["role_summary"]["qa"]["verified"], 0)
            finally:
                j.close()

    def test_stale_or_swapped_revision_and_commit_receipts_hold(self) -> None:
        raw_plan = self._load_plan()
        with TemporaryDirectory() as tmp:
            j, seq, eff, plan = _setup_journal(Path(tmp), raw_plan)
            try:
                _run_story_and_obs(
                    j, seq, plan, eff,
                    qa_candidate=OTHER_CAND,
                    qa_tree=OTHER_TREE,
                    qa_revision=99,
                    qa_eff="f" * 64,
                )
                dec, rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual(rc, 3)
                blockers = dec["delivery_ledger"]["ledger_blockers"]
                self.assertTrue(any("ledger_revision_mismatch" in b for b in blockers))
                self.assertTrue(any("ledger_effective_digest_mismatch" in b for b in blockers))
                self.assertTrue(any("ledger_cross_receipt_commit_mismatch" in b for b in blockers))
                self.assertTrue(any("ledger_cross_receipt_tree_mismatch" in b for b in blockers))
            finally:
                j.close()

    def test_skipped_mandatory_check_holds(self) -> None:
        raw_plan = self._load_plan()
        with TemporaryDirectory() as tmp:
            j, seq, eff, plan = _setup_journal(Path(tmp), raw_plan)
            try:
                cid = plan["stories"][0]["criterion_ids"][0]
                _run_story_and_obs(
                    j, seq, plan, eff,
                    qa_extra={"checks": [{"criterion_id": cid, "status": "skipped"}]},
                )
                dec, rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual(rc, 3)
                self.assertTrue(any("ledger_skipped_mandatory_check" in b for b in dec["delivery_ledger"]["ledger_blockers"]))
            finally:
                j.close()

    def test_runtime_out_of_scope_behavior_change_holds(self) -> None:
        raw_plan = self._load_plan()
        with TemporaryDirectory() as tmp:
            j, seq, eff, plan = _setup_journal(Path(tmp), raw_plan)
            try:
                _run_story_and_obs(
                    j, seq, plan, eff,
                    qa_extra={"runtime_out_of_scope_changes": ["modified note body formatting"]},
                )
                dec, rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual(rc, 3)
                self.assertTrue(any("ledger_out_of_scope_runtime_behavior" in b for b in dec["delivery_ledger"]["ledger_blockers"]))
            finally:
                j.close()

    def test_unverified_qa_export_holds(self) -> None:
        raw_plan = self._load_plan()
        with TemporaryDirectory() as tmp:
            j, seq, eff, plan = _setup_journal(Path(tmp), raw_plan)
            try:
                _run_story_and_obs(
                    j, seq, plan, eff,
                    qa_extra={"verify_export": {"verified": False}},
                )
                dec, rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual(rc, 3)
                self.assertTrue(any("ledger_qa_export_unverified" in b for b in dec["delivery_ledger"]["ledger_blockers"]))
            finally:
                j.close()

    def test_missing_criterion_observation_and_empty_checks_hold(self) -> None:
        raw_plan = self._load_plan()
        with TemporaryDirectory() as tmp:
            j, seq, eff, plan = _setup_journal(Path(tmp), raw_plan)
            try:
                _run_story_and_obs(j, seq, plan, eff, qa_extra={"checks": []})
                dec, rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual(rc, 3)
                self.assertTrue(any("ledger_empty_qa_checks" in b for b in dec["delivery_ledger"]["ledger_blockers"]))
            finally:
                j.close()

    def test_supersede_invalidates_prior_approvals_and_retains_history(self) -> None:
        raw_plan = self._load_plan()
        with TemporaryDirectory() as tmp:
            j, seq, eff, plan = _setup_journal(Path(tmp), raw_plan)
            try:
                seq = _run_story_and_obs(j, seq, plan, eff)
                pre_dec, pre_rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual((pre_rc, pre_dec["decision"]), (0, "passed"))
                prior_rev_count = len(j.list_revisions())

                sup = commit_supersede(
                    j,
                    command_id="cmd-sup-scope",
                    expected_seq=seq,
                    change_request={"story_ids": [plan["stories"][0]["story_id"]]},
                    decision_digest="4" * 64,
                    reason="scope change requires fresh authority and evidence",
                )
                self.assertTrue(sup["committed"])
                self.assertGreater(len(j.list_revisions()), prior_rev_count)

                after_dec, after_rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual(after_rc, 3)
                self.assertNotEqual(after_dec["decision"], "passed")
                self.assertNotEqual(after_dec["effective_plan_digest"], eff)
                # Prior revision receipts are retained as history, not valid approvals on the new revision.
                self.assertGreaterEqual(len(j.events()), 1)
            finally:
                j.close()

    def test_cross_receipt_base_mismatch_reported_and_blocks_when_require_current(self) -> None:
        raw_plan = self._load_plan()
        with TemporaryDirectory() as tmp:
            j, seq, eff, plan = _setup_journal(Path(tmp), raw_plan)
            try:
                _run_story_and_obs(j, seq, plan, eff, qa_base=CAND)
                hist_dec, hist_rc = evaluate_initiative_gate(j, scope="pre-merge", require_current=False)
                self.assertEqual(hist_rc, 0)
                self.assertTrue(any("ledger_cross_receipt_base_mismatch" in b for b in hist_dec["delivery_ledger"]["cross_receipt_blockers"]))
                self.assertFalse(any("ledger_cross_receipt_base_mismatch" in b for b in hist_dec["delivery_ledger"]["ledger_blockers"]))

                curr_dec, curr_rc = evaluate_initiative_gate(j, scope="pre-merge", require_current=True)
                self.assertEqual(curr_rc, 3)
                self.assertTrue(any("ledger_cross_receipt_base_mismatch" in b for b in curr_dec["delivery_ledger"]["ledger_blockers"]))
            finally:
                j.close()

    def test_runtime_out_of_scope_on_review_receipt_and_full_obligations_snapshot(self) -> None:
        raw_plan = self._load_plan()
        with TemporaryDirectory() as tmp:
            j, seq, eff, plan = _setup_journal(Path(tmp), raw_plan)
            try:
                _run_story_and_obs(
                    j, seq, plan, eff,
                    review_extra={"runtime_out_of_scope_changes": ["changed error text outside scope"]},
                )
                dec, rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual(rc, 3)
                self.assertTrue(any("ledger_out_of_scope_runtime_behavior:OB-S1-review" in b for b in dec["delivery_ledger"]["ledger_blockers"]))
                snap = dec["delivery_ledger"]["contract_snapshot"]
                self.assertEqual(len(snap["obligations"]), snap["obligations_count"])
                self.assertGreater(snap["obligations_count"], 0)
                self.assertIn("obligation_id", snap["obligations"][0])
            finally:
                j.close()


if __name__ == "__main__":
    unittest.main()
