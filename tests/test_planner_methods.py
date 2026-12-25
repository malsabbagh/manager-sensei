"""Tests for #117 optional P-Stack guidance qualification per planning persona."""
from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from manager_sensei.core import Refusal
from manager_sensei.planner_methods import (
    DEFAULT_MAX_CONTEXT_BYTES,
    PLANNER_PERSONAS,
    evaluate_planner_persona_matrix,
    mark_observed_methods,
    select_planner_persona_methods,
)
from manager_sensei.skill_qualification import load_opt_in_method_pack

PACK_DIR = Path(__file__).resolve().parents[1] / "examples" / "skill-methods" / "pack"


class TestPlannerPersonaMethods(unittest.TestCase):
    def test_existing_98_manager_cells_remain_blocked(self) -> None:
        rm = json.loads((PACK_DIR / "role-matrix.json").read_text(encoding="utf-8"))
        manager_rows = [r for r in rm["evaluations"] if r["role"] == "manager"]
        self.assertGreater(len(manager_rows), 0)
        for row in manager_rows:
            self.assertEqual(row["result"], "blocked")
            self.assertEqual(row["review_decision"], "blocked_by_policy")

    def test_matrix_reports_valid_no_match_for_product_and_architect(self) -> None:
        pack = load_opt_in_method_pack(PACK_DIR)
        matrix = evaluate_planner_persona_matrix(pack=pack)
        self.assertFalse(matrix["inherits_98_role_matrix"])
        self.assertFalse(matrix["grants_authority"])
        self.assertEqual(matrix["summary_by_persona"]["planner_product"]["status"], "no_eligible_method")
        self.assertEqual(matrix["summary_by_persona"]["planner_architect"]["status"], "no_eligible_method")
        self.assertEqual(
            matrix["summary_by_persona"]["planner_tech_lead"]["eligible_methods"],
            ["pstack.principle-prove-it-works"],
        )
        self.assertEqual(
            matrix["summary_by_persona"]["planner_tech_lead"]["adopted_methods"],
            ["pstack.principle-prove-it-works"],
        )
        self.assertEqual(len(matrix["evaluations"]), len(PLANNER_PERSONAS) * 10)

    def test_pre_decision_baseline_shows_pending_human_review(self) -> None:
        pack = load_opt_in_method_pack(PACK_DIR)
        matrix = evaluate_planner_persona_matrix(pack=pack, persona_decisions=())
        tl_row = next(
            r for r in matrix["evaluations"]
            if r["persona"] == "planner_tech_lead" and r["skill_id"] == "pstack.principle-prove-it-works"
        )
        self.assertEqual(tl_row["result"], "eligible")
        self.assertEqual(tl_row["review_decision"], "pending_human_review")
        self.assertIsNone(tl_row["human_review"])

    def test_code_review_qa_decisions_cannot_be_inherited(self) -> None:
        pack = load_opt_in_method_pack(PACK_DIR)
        fake_role_decision = [
            {
                "reviewer": "malsabbagh",
                "decision_ref": "wrong-role",
                "decided_at": "2026-12-22T00:00:00Z",
                "role": "qa",
                "persona": "planner_tech_lead",
                "skill_id": "pstack.principle-prove-it-works",
                "content_sha256": "3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25",
                "effective_text_sha256": "3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25",
                "max_context_bytes": DEFAULT_MAX_CONTEXT_BYTES,
                "decision": "adopted_passive_opt_in",
            }
        ]
        with self.assertRaises(Refusal) as ctx:
            select_planner_persona_methods(
                persona="planner_tech_lead",
                requested_methods=[{"skill_id": "pstack.principle-prove-it-works", "required": True}],
                pack_dir=PACK_DIR,
                persona_decisions=fake_role_decision,
            )
        self.assertEqual(ctx.exception.code, "unqualified_method")
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_standalone_without_pack_and_optional_omissions(self) -> None:
        res_no_pack = select_planner_persona_methods(
            persona="planner_tech_lead",
            requested_methods=[{"skill_id": "pstack.principle-prove-it-works", "required": False}],
            pack_dir=None,
        )
        self.assertEqual(res_no_pack["status"], "base_job_usable")
        self.assertEqual(res_no_pack["selected"], [])
        self.assertEqual(res_no_pack["omitted"][0]["reason"], "pack_not_provided")
        self.assertEqual(res_no_pack["observed"], [])

        # Blocked method for product is omitted when optional, refused when required.
        res_opt = select_planner_persona_methods(
            persona="planner_product",
            requested_methods=[{"skill_id": "pstack.principle-prove-it-works", "required": False}],
            pack_dir=PACK_DIR,
        )
        self.assertEqual(res_opt["selected"], [])
        self.assertEqual(res_opt["omitted"][0]["reason"], "blocked_by_policy")

        with self.assertRaises(Refusal) as ctx:
            select_planner_persona_methods(
                persona="planner_product",
                requested_methods=[{"skill_id": "pstack.principle-prove-it-works", "required": True}],
                pack_dir=PACK_DIR,
            )
        self.assertEqual(ctx.exception.code, "blocked_by_policy")

    def test_required_missing_pack_or_context_limit_refuses_pre_call(self) -> None:
        with self.assertRaises(Refusal) as ctx_miss:
            select_planner_persona_methods(
                persona="planner_tech_lead",
                requested_methods=[{"skill_id": "pstack.principle-prove-it-works", "required": True}],
                pack_dir=None,
            )
        self.assertEqual(ctx_miss.exception.code, "missing_required_method")

        with self.assertRaises(Refusal) as ctx_lim:
            select_planner_persona_methods(
                persona="planner_tech_lead",
                requested_methods=[{"skill_id": "pstack.principle-prove-it-works", "required": True}],
                pack_dir=PACK_DIR,
                max_context_bytes=16,
            )
        self.assertEqual(ctx_lim.exception.code, "context_bytes_exceeded")

    def test_selected_vs_observed_and_persona_isolation(self) -> None:
        sel = select_planner_persona_methods(
            persona="planner_tech_lead",
            requested_methods=[{"skill_id": "pstack.principle-prove-it-works", "required": True}],
            pack_dir=PACK_DIR,
        )
        self.assertEqual(sel["status"], "methods_selected")
        self.assertEqual(len(sel["selected"]), 1)
        self.assertEqual(sel["observed"], [])

        # Wire bytes WITHOUT the method text -> observed remains empty.
        unobserved = mark_observed_methods(sel, b'{"stage":"product","payload":{}}')
        self.assertEqual(unobserved["observed"], [])

        # Wire bytes WITH exact method_guidance entry -> observed records the method.
        method_text = sel["selected"][0]["text"]
        observed = mark_observed_methods(sel, json.dumps({"method_guidance": [method_text]}))
        self.assertEqual(len(observed["observed"]), 1)
        self.assertEqual(observed["observed"][0]["skill_id"], "pstack.principle-prove-it-works")

        # Structured method_guidance entry matching exact skill_id and text -> observed.
        observed_obj = mark_observed_methods(
            sel,
            json.dumps({"method_guidance": [{"skill_id": "pstack.principle-prove-it-works", "text": method_text}]}),
        )
        self.assertEqual(len(observed_obj["observed"]), 1)

        # False-positive controls: partial fragment or text inside an unrelated field must NOT be observed.
        fp_fragment = mark_observed_methods(sel, json.dumps({"method_guidance": [method_text[:40]]}))
        self.assertEqual(fp_fragment["observed"], [])
        fp_wrong_field = mark_observed_methods(sel, json.dumps({"envelope": {"quoted": method_text}}))
        self.assertEqual(fp_wrong_field["observed"], [])
        fp_wrong_id = mark_observed_methods(
            sel,
            json.dumps({"method_guidance": [{"skill_id": "other.skill", "text": method_text}]}),
        )
        self.assertEqual(fp_wrong_id["observed"], [])

    def test_policy_sha256_mismatch_invalidates_persona_decision(self) -> None:
        bad_policy_decision = [
            {
                "reviewer": "malsabbagh",
                "decision_ref": "stale-policy",
                "decided_at": "2026-12-25T06:00:00Z",
                "persona": "planner_tech_lead",
                "skill_id": "pstack.principle-prove-it-works",
                "content_sha256": "3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25",
                "effective_text_sha256": "3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25",
                "policy_sha256": "0" * 64,
                "max_context_bytes": DEFAULT_MAX_CONTEXT_BYTES,
                "decision": "adopted_passive_opt_in",
            }
        ]
        with self.assertRaises(Refusal) as ctx:
            select_planner_persona_methods(
                persona="planner_tech_lead",
                requested_methods=[{"skill_id": "pstack.principle-prove-it-works", "required": True}],
                pack_dir=PACK_DIR,
                persona_decisions=bad_policy_decision,
            )
        self.assertEqual(ctx.exception.code, "unqualified_method")

    def test_matrix_distinguishes_deferred_and_rejected_upstream_methods(self) -> None:
        pack = load_opt_in_method_pack(PACK_DIR)
        matrix = evaluate_planner_persona_matrix(pack=pack)
        arch_rows = {r["skill_id"]: r for r in matrix["evaluations"] if r["persona"] == "planner_architect"}
        self.assertEqual(arch_rows["pstack.blast-radius"]["review_decision"], "deferred_by_upstream")
        self.assertEqual(arch_rows["pstack.setup-pstack"]["review_decision"], "rejected_by_upstream")
        self.assertEqual(arch_rows["pstack.principle-prove-it-works"]["review_decision"], "blocked_by_policy")

    def test_cumulative_context_bytes_limit_across_multiple_requests(self) -> None:
        # First optional request consumes the budget; second optional request is omitted cleanly.
        pack = load_opt_in_method_pack(PACK_DIR)
        method_bytes = len(pack["texts"]["pstack.principle-prove-it-works"])
        sel = select_planner_persona_methods(
            persona="planner_tech_lead",
            requested_methods=[
                {"skill_id": "pstack.principle-prove-it-works", "required": False},
                {"skill_id": "pstack.principle-prove-it-works", "required": False},
            ],
            pack_dir=PACK_DIR,
            max_context_bytes=method_bytes,
        )
        self.assertEqual(len(sel["selected"]), 1)
        self.assertEqual(len(sel["omitted"]), 1)
        self.assertEqual(sel["omitted"][0]["reason"], "context_bytes_exceeded")

    def test_tampered_pack_file_refuses_pre_call(self) -> None:
        with TemporaryDirectory() as tmp:
            copy_dir = Path(tmp) / "pack"
            shutil.copytree(PACK_DIR, copy_dir)
            method_file = copy_dir / "methods" / "prove-it-works" / "METHOD.md"
            method_file.write_text(method_file.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
            with self.assertRaises(Refusal) as ctx:
                select_planner_persona_methods(
                    persona="planner_tech_lead",
                    requested_methods=[{"skill_id": "pstack.principle-prove-it-works", "required": True}],
                    pack_dir=copy_dir,
                )
            self.assertEqual(ctx.exception.exit_code, 3)


if __name__ == "__main__":
    unittest.main()
