"""Tests for Issue #80 scoped gate evaluation, precedence, deferrals, and drift."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory

from initiative_fixtures import BASE_COMMIT as COMMIT_O, plan_with_git_source
from manager_sensei.core import Refusal, sha
from manager_sensei.initiative_exec import advance_initiative, record_initiative_receipt
from manager_sensei.initiative_gate import evaluate_initiative_gate
from manager_sensei.initiative_plan import build_initiative_plan
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES, with_computed_digests
from manager_sensei.initiative_store import InitiativeJournal

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "initiative"


def _ready_journal(db_path: Path, plan: dict, *, checkout: Path | None = None) -> tuple[InitiativeJournal, int]:
    plan = plan_with_git_source(plan, checkout if checkout is not None else db_path.parent / "checkout")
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
    seq = j.approve("cmd-app-base", seq, "baseline", "auth:base:1", plan["decision_owner"], eff, baseline_digest=bsha)["seq"]
    for kind in ("behavior", "implementation"):
        seq = j.approve(f"cmd-app-{kind}", seq, kind, f"auth:{kind}:1", plan["decision_owner"], eff,
                        baseline_digest=bsha, allow_deterministic_derivation=True)["seq"]
    return j, seq


def _run_story(j: InitiativeJournal, seq: int, story_id: str, *, base: str = COMMIT_O, preds: dict | None = None) -> int:
    hid = f"H-story-{story_id}"
    adv = advance_initiative(j, command_id=f"adv-{hid}", expected_seq=seq, handoff_id=hid,
                             step="story", story_id=story_id, resolved_base_commit=base,
                             predecessor_receipts=preds)
    return record_initiative_receipt(
        j, command_id=f"rec-{hid}", expected_seq=adv["seq"], handoff_id=hid,
        receipt={"schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": hid,
                 "role": "code", "purpose": "propose_patch", "story_id": story_id,
                 "subject": {"base_commit": base, "story_id": story_id}, "outcome": "passed",
                 "candidate_commit": base,
                 "artifacts": [{"kind": "native_receipt", "sha256": sha({"s": story_id}), "bytes": 16}]},
    )["seq"]


def _pass_all_pre_merge(j: InitiativeJournal, seq: int, plan: dict) -> int:
    seq = _run_story(j, seq, "S1")
    for ob in plan["obligations"]:
        if ob["owning_scope"] == "S1":
            seq = _run_ob(j, seq, ob)
    seq = _run_story(j, seq, "S2", preds={"S1": {"state": "passed", "effects": "confirmed"}})
    for ob in plan["obligations"]:
        if ob["gate_stage"] in ("story", "integration") and ob["owning_scope"] != "S1":
            seq = _run_ob(j, seq, ob)
    return seq


def _run_ob(j: InitiativeJournal, seq: int, ob: dict, *, outcome: str = "passed") -> int:
    hid = f"H-{ob['obligation_id']}"
    adv = advance_initiative(j, command_id=f"adv-{hid}", expected_seq=seq, handoff_id=hid,
                             step="obligation", obligation_id=ob["obligation_id"], resolved_base_commit=COMMIT_O)
    return record_initiative_receipt(
        j, command_id=f"rec-{hid}", expected_seq=adv["seq"], handoff_id=hid,
        receipt={"schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": hid,
                 "role": ob["role"], "purpose": ob["purpose"], "obligation_id": ob["obligation_id"],
                 "gate_stage": ob["gate_stage"], "outcome": outcome,
                 "artifacts": [{"kind": "native_receipt", "sha256": sha({"ob": ob["obligation_id"], "o": outcome}), "bytes": 16}]},
    )["seq"]


class InitiativeGateTests(unittest.TestCase):
    def test_all_six_scopes_and_delivery_authorized_always_false(self):
        plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmp:
            j, _seq = _ready_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                for scope in ("story:S1", "feature:F-save", "phase:P1", "pre-merge", "release", "initiative"):
                    dec, code = evaluate_initiative_gate(j, scope=scope)
                    self.assertEqual(code, 3, scope)
                    self.assertIs(dec["delivery_authorized"], False)
            finally:
                j.close()

    def test_pre_merge_passes_while_release_and_initiative_held(self):
        plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmp:
            j, seq = _ready_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                seq = _pass_all_pre_merge(j, seq, plan)
                pre_dec, pre_rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual((pre_rc, pre_dec["decision"], pre_dec["delivery_authorized"]), (0, "passed", False))
                for held in ("release", "initiative"):
                    dec, rc = evaluate_initiative_gate(j, scope=held)
                    self.assertEqual(rc, 3)
                    self.assertNotEqual(dec["decision"], "passed")
            finally:
                j.close()

    def test_gate_precedence_failed_over_needs_decision_over_blocked_over_passed(self):
        plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmp:
            j, seq = _ready_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                seq = _run_story(j, seq, "S1")
                s1_rev = next(o for o in plan["obligations"] if o["obligation_id"] == "OB-S1-review")
                _run_ob(j, seq, s1_rev, outcome="failed")
                for scope in ("story:S1", "initiative"):
                    dec, rc = evaluate_initiative_gate(j, scope=scope)
                    self.assertEqual((rc, dec["decision"]), (3, "failed"))
            finally:
                j.close()

    def test_deferred_criterion_allows_feature_pass_holds_initiative(self):
        biz_req = json.loads((EXAMPLES / "notes-bizreq-request.json").read_text(encoding="utf-8"))
        plan = build_initiative_plan(biz_req, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        with TemporaryDirectory() as tmp:
            j, seq = _ready_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                seq = _pass_all_pre_merge(j, seq, plan)
                feat_dec, feat_rc = evaluate_initiative_gate(j, scope="feature:F-save")
                self.assertEqual((feat_rc, feat_dec["decision"]), (0, "passed"))
                init_dec, init_rc = evaluate_initiative_gate(j, scope="initiative")
                self.assertEqual(init_rc, 3)
                rendered = json.dumps(init_dec)
                self.assertIn("C-search", rendered)
                self.assertIn("product-director", rendered)
            finally:
                j.close()

    def test_require_current_blocks_on_drift_or_inaccessible_checkout(self):
        plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmp:
            j, seq = _ready_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                seq = _pass_all_pre_merge(j, seq, plan)
                for reason in ("checkout_drift", "checkout_inaccessible"):
                    dec, rc = evaluate_initiative_gate(
                        j, scope="pre-merge", require_current=True,
                        probe_fn=lambda _p, _m, _e, r=reason: {"status": "not_verified", "reason": r},
                    )
                    self.assertEqual(rc, 3)
                    self.assertNotEqual(dec["decision"], "passed")
            finally:
                j.close()

    def test_require_current_without_probe_refuses_nonexistent_relative_slug(self):
        plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "initiative.sqlite"
            with chdir(tmp):
                j, seq = _ready_journal(db_path, plan, checkout=Path("notes-cli"))
            try:
                with chdir(tmp):
                    _pass_all_pre_merge(j, seq, plan)
                dec, rc = evaluate_initiative_gate(j, scope="pre-merge", require_current=True)
                self.assertEqual(rc, 3)
                self.assertEqual(dec["current_candidate"], {"status": "not_verified", "reason": "missing_checkout"})
                pre_scope = next(s for s in dec["scopes"] if s["scope_id"] == "pre-merge")
                self.assertIn("current_candidate_not_verified:missing_checkout", pre_scope["blockers"])
            finally:
                j.close()

            proc = subprocess.run(
                [sys.executable, "-m", "manager_sensei", "initiative", "gate",
                 "--db", str(db_path), "--scope", "pre-merge", "--require-current"],
                cwd=str(Path(__file__).resolve().parents[1]),
                capture_output=True, text=True, timeout=30,
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(proc.returncode, 3, payload)
            self.assertEqual(payload["data"]["current_candidate"], {"status": "not_verified", "reason": "missing_checkout"})

    def test_malformed_scope_exits_2(self):
        plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmp:
            j, _seq = _ready_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                for bad in ("", "badscope", "story:", "unknown:S1"):
                    with self.assertRaises(Refusal) as ctx:
                        evaluate_initiative_gate(j, scope=bad)
                    self.assertEqual(ctx.exception.exit_code, 2, bad)
            finally:
                j.close()
