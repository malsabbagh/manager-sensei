"""Tests for #118 deterministic orchestration, validation, repair, clarification, and partial replan."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from manager_sensei.core import Refusal, sha
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES, validate_initiative_plan
from manager_sensei.planner_contracts import (
    ARCHITECTURE_PROPOSAL_SCHEMA,
    DELIVERY_PLAN_SCHEMA,
    PRODUCT_BRIEF_SCHEMA,
)
from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.planner_stages import source_requirement_digest
from manager_sensei.planner_transport import TransportResponse

BASE = "1111111111111111111111111111111111111111"
CFG = {
    "default": {"provider": "local-ollama", "model": "pm-model"},
    "stages": {
        "architect": {"model": "arch-model"},
        "tech_lead": {"model": "tl-model"},
    },
    "limits": {"max_calls": 6},
}


def _request(**overrides) -> dict:
    req = {
        "initiative_id": "review-244-orch",
        "input_kind": "prd",
        "slice_mode": "multi_story",
        "title": "Exact changed-line evidence",
        "goal": "Materialize changed-line, rename, and deletion evidence accurately.",
        "requirement_ref": "docs/review-244.md",
        "repository": "malsabbagh/review-sensei",
        "base_commit": BASE,
        "decision_owner": "owner",
        "requirements": [
            "Preserve exact changed-line anchors on repeated lines across reassessment views.",
            "Report rename and deletion evidence without guessing missing fragments.",
        ],
        "examples": ["Repeated lines keep distinct hunk offsets."],
        "constraints": ["Read-only analysis."],
        "non_goals": ["No automatic approval."],
        "write_paths": ["src/evidence/"],
        "baseline_required": True,
        "release_check_required": False,
        "hosted_review_required": False,
        "max_handoffs": 16,
        "per_task_attempts": 1,
        "code_profile": "cli:code-sensei",
        "review_profile": "cli:review-sensei:fixture",
        "qa_profile": "cli:qa-sensei",
        "manager_profile": "cli:manager-sensei",
        "oracle_ref": "tests/oracles/review-244.json",
    }
    req.update(overrides)
    return req


def _pm_brief(req: dict) -> dict:
    return {
        "schema": PRODUCT_BRIEF_SCHEMA,
        "source_requirement_sha256": source_requirement_digest(req),
        "problem_statement": "Repeated lines lose exact changed-line anchors.",
        "desired_outcome": "Exact changed-line, rename, and deletion evidence matches the head.",
        "requirements_echo": [
            {"requirement_id": "R1", "text": req["requirements"][0]},
            {"requirement_id": "R2", "text": req["requirements"][1]},
        ],
        "outcomes": [
            {"outcome_id": "O1", "requirement_ids": ["R1"], "statement": "Exact changed-line anchors."},
            {"outcome_id": "O2", "requirement_ids": ["R2"], "statement": "Exact rename and deletion evidence."},
        ],
        "criteria": [
            {
                "criterion_id": "C-R1",
                "requirement_id": "R1",
                "observable_outcome": "Repeated lines preserve exact changed-line anchors across reassessment views.",
                "priority": "must",
                "origin": "supplied",
            },
            {
                "criterion_id": "C-R2",
                "requirement_id": "R2",
                "observable_outcome": "Rename and deletion evidence is reported without guessing fragments.",
                "priority": "must",
                "origin": "supplied",
            },
        ],
        "assumptions": ["Synthetic test fixture."],
        "non_goals": ["No automatic approval."],
        "unresolved_questions": [],
        "decision_summary": "Preserve verbatim requirements.",
    }


def _arch(req: dict, brief: dict) -> dict:
    return {
        "schema": ARCHITECTURE_PROPOSAL_SCHEMA,
        "source_requirement_sha256": source_requirement_digest(req),
        "product_brief_digest": sha(brief),
        "summary": "Separate anchor builder and rename reporter modules.",
        "rationale": "Isolates repeated-line anchoring from rename/delete reporting.",
        "modules": [
            {
                "module_id": "M-anchors",
                "name": "anchor-builder",
                "responsibility": "Compute exact changed-line anchors.",
                "allowed_paths": ["src/evidence/anchors.py"],
                "criterion_ids": ["C-R1"],
            },
            {
                "module_id": "M-renames",
                "name": "rename-reporter",
                "responsibility": "Report renames and deletions.",
                "allowed_paths": ["src/evidence/renames.py"],
                "criterion_ids": ["C-R2"],
            },
        ],
        "interfaces": [
            {
                "interface_id": "I-anchors",
                "producer_module_id": "M-anchors",
                "consumer_module_ids": ["M-renames"],
                "artifact_name": "anchors.json",
            }
        ],
        "dependencies": [
            {"from_module_id": "M-renames", "to_module_id": "M-anchors", "reason": "Uses anchors."}
        ],
        "integration_obligations": [
            {"obligation_id": "IO-1", "criterion_ids": ["C-R1", "C-R2"], "description": "Combined check."}
        ],
        "trade_offs": ["Upfront contract boundary."],
        "behavior_impact_questions": [],
        "risks": [],
    }


def _delivery(req: dict, arch: dict) -> dict:
    return {
        "schema": DELIVERY_PLAN_SCHEMA,
        "source_requirement_sha256": source_requirement_digest(req),
        "architecture_proposal_digest": sha(arch),
        "summary": "Two ordered stories with independent checks.",
        "rationale": "Anchor builder precedes rename reporter.",
        "phases": [{"phase_id": "P1", "title": "Evidence pipeline", "goal": "Deliver exact evidence."}],
        "features": [{"feature_id": "F1", "name": "Exact evidence", "outcome": "Accurate evidence.", "criterion_ids": ["C-R1", "C-R2"]}],
        "stories": [
            {
                "story_id": "S1",
                "title": "Exact anchors",
                "outcome": "Repeated lines keep exact anchors.",
                "phase_id": "P1",
                "feature_ids": ["F1"],
                "module_ids": ["M-anchors"],
                "criterion_ids": ["C-R1"],
                "write_paths": ["src/evidence/anchors.py"],
                "route_profile_id": "cli:code-sensei",
                "predecessor_story_ids": [],
                "predecessor_outputs": [],
                "named_outputs": ["anchors.json"],
                "independent_checks": [
                    {
                        "check_id": "CHK-R1",
                        "criterion_id": "C-R1",
                        "role": "qa",
                        "profile_id": "cli:qa-sensei",
                        "expected_observation": "Distinct offsets on repeated lines.",
                    }
                ],
            },
            {
                "story_id": "S2",
                "title": "Rename/delete reporter",
                "outcome": "Report renames and deletions verbatim.",
                "phase_id": "P1",
                "feature_ids": ["F1"],
                "module_ids": ["M-renames"],
                "criterion_ids": ["C-R2"],
                "write_paths": ["src/evidence/renames.py"],
                "route_profile_id": "cli:code-sensei",
                "predecessor_story_ids": ["S1"],
                "predecessor_outputs": ["anchors.json"],
                "named_outputs": ["rename-report.json"],
                "independent_checks": [
                    {
                        "check_id": "CHK-R2",
                        "criterion_id": "C-R2",
                        "role": "qa",
                        "profile_id": "cli:qa-sensei",
                        "expected_observation": "No guessed fragments on rename/delete.",
                    }
                ],
            },
        ],
        "integration_checks": [
            {
                "check_id": "CHK-INT",
                "criterion_ids": ["C-R1", "C-R2"],
                "role": "qa",
                "profile_id": "cli:qa-sensei",
                "expected_observation": "Combined evidence matches head.",
            }
        ],
        "release_checks": [],
        "integration_conflicts": [],
        "trade_offs": [],
        "risks": [],
    }


class ScriptedTransport:
    def __init__(self, responses: list[dict]) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    def call(self, route, messages, *, max_response_bytes):
        self.calls.append({"route": route, "messages": messages})
        if not self._responses:
            raise AssertionError(f"Unexpected extra transport call for stage {route.stage}")
        payload = self._responses.pop(0)
        text = json.dumps(payload)
        return TransportResponse(
            text=text,
            response_bytes=len(text.encode("utf-8")),
            observed_model=route.model,
            observed_provider=route.provider,
            prompt_tokens=10,
            completion_tokens=20,
            total_tokens=30,
            cost_usd=None,
        )


class TestPlannerOrchestrator(unittest.TestCase):
    def test_clean_three_call_run_and_zero_call_frozen_replay(self) -> None:
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        delivery = _delivery(req, arch)
        tx = ScriptedTransport([brief, arch, delivery])

        res, rc = run_model_planner(req, planner_config=CFG, transport=tx, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        self.assertEqual(rc, 0, res.get("diagnostics"))
        self.assertTrue(res["valid"])
        self.assertEqual(len(tx.calls), 3)
        self.assertEqual(res["receipt"]["calls_made"], 3)
        self.assertEqual(res["receipt"]["executed_stages"], ["product", "architect", "tech_lead"])
        self.assertEqual(res["plan"]["approvals"], {"behavior": None, "implementation": None, "baseline": None, "child_approvals": {}})
        self.assertIs(res["receipt"]["delivery_authorized"], False)

        # Verify compiled plan passes native initiative validator!
        diag = validate_initiative_plan(res["plan"], trusted_profiles=KNOWN_INITIATIVE_PROFILES, for_admission=False, return_diagnostics=True)
        self.assertTrue(diag["valid"], diag["diagnostics"])

        # Zero-call frozen replay produces exact same effective_plan_digest!
        replay_tx = ScriptedTransport([])
        replay, rrc = run_model_planner(
            req,
            planner_config=CFG,
            transport=replay_tx,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=res["draft"],
        )
        self.assertEqual(rrc, 0)
        self.assertEqual(len(replay_tx.calls), 0)
        self.assertEqual(replay["receipt"]["status"], "replayed")
        self.assertEqual(replay["receipt"]["calls_made"], 0)
        self.assertEqual(replay["receipt"]["reused_stages"], ["product", "architect", "tech_lead"])
        self.assertEqual(replay["effective_plan_digest"], res["effective_plan_digest"])

        # Tampered compiled_plan inside prior_draft (even with valid stage digests) is refused (RS-A5A7E3).
        tampered_compiled = copy.deepcopy(res["draft"])
        tampered_compiled["compiled_plan"]["title"] = "Tampered title"
        tamp_tx = ScriptedTransport([])
        with self.assertRaises(Refusal) as ctx_tamp:
            run_model_planner(
                req,
                planner_config=CFG,
                transport=tamp_tx,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                prior_draft=tampered_compiled,
            )
        self.assertEqual(ctx_tamp.exception.code, "stale_compiled_plan")
        self.assertEqual(len(tamp_tx.calls), 0)

        # Smuggled approval metadata inside compiled_plan is also refused (sha parity).
        smuggled_approval = copy.deepcopy(res["draft"])
        smuggled_approval["compiled_plan"]["approvals"]["behavior"] = {"owner": "spoof"}
        smug_tx = ScriptedTransport([])
        with self.assertRaises(Refusal) as ctx_smug:
            run_model_planner(
                req,
                planner_config=CFG,
                transport=smug_tx,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                prior_draft=smuggled_approval,
            )
        self.assertEqual(ctx_smug.exception.code, "stale_compiled_plan")
        self.assertEqual(len(smug_tx.calls), 0)

    def test_targeted_repair_sends_diagnostics_only_and_succeeds(self) -> None:
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        bad_delivery = copy.deepcopy(_delivery(req, arch))
        bad_delivery["stories"] = [bad_delivery["stories"][0]]  # Drops C-R2 (repairable!)
        good_delivery = _delivery(req, arch)
        tx = ScriptedTransport([brief, arch, bad_delivery, good_delivery])

        res, rc = run_model_planner(req, planner_config=CFG, transport=tx, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        self.assertEqual(rc, 0)
        self.assertEqual(len(tx.calls), 4)
        retry_wire = json.dumps(tx.calls[3]["messages"])
        self.assertIn("repair_diagnostics", retry_wire)
        self.assertIn("missing_criterion_coverage", retry_wire)
        self.assertNotIn("prior_draft", retry_wire)
        self.assertNotIn("persona_methods", retry_wire)

    def test_exhausted_repair_budget_holds_without_extra_calls(self) -> None:
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        bad_delivery = copy.deepcopy(_delivery(req, arch))
        bad_delivery["stories"] = [bad_delivery["stories"][0]]
        tight_cfg = copy.deepcopy(CFG)
        tight_cfg["limits"]["max_calls"] = 3
        tx = ScriptedTransport([brief, arch, bad_delivery])

        with self.assertRaises(Refusal) as ctx:
            run_model_planner(req, planner_config=tight_cfg, transport=tx, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        self.assertEqual(ctx.exception.code, "budget_exceeded")
        self.assertEqual(len(tx.calls), 3)

    def test_ambiguous_pm_and_arch_behavior_question_halt_downstream_calls(self) -> None:
        req = _request()
        amb_brief = _pm_brief(req)
        amb_brief["criteria"] = [amb_brief["criteria"][0]]
        amb_brief["unresolved_questions"] = [
            {"question_id": "Q1", "requirement_ids": ["R2"], "kind": "outcome_ambiguity", "question": "Binary rename format?", "decision_owner": "owner"}
        ]
        tx1 = ScriptedTransport([amb_brief])
        res1, rc1 = run_model_planner(req, planner_config=CFG, transport=tx1, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        self.assertEqual(rc1, 3)
        self.assertEqual(len(tx1.calls), 1)
        self.assertEqual(res1["receipt"]["status"], "needs_owner_clarification")
        self.assertEqual(res1["interview"]["stage"], "product")

        # Architect behavior-impact question stops before Tech Lead!
        brief = _pm_brief(req)
        q_arch = _arch(req, brief)
        q_arch["behavior_impact_questions"] = [
            {"question_id": "BQ1", "criterion_ids": ["C-R2"], "question": "Change rename output format?", "trade_off": "Simpler parser."}
        ]
        tx2 = ScriptedTransport([brief, q_arch])
        res2, rc2 = run_model_planner(req, planner_config=CFG, transport=tx2, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        self.assertEqual(rc2, 3)
        self.assertEqual(len(tx2.calls), 2)
        self.assertEqual(res2["interview"]["stage"], "architect")

    def test_partial_replan_reuses_unaffected_stages(self) -> None:
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        delivery = _delivery(req, arch)
        tx = ScriptedTransport([brief, arch, delivery])
        first, rc1 = run_model_planner(req, planner_config=CFG, transport=tx, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        self.assertEqual(rc1, 0)

        # Changing only Tech Lead input (write_paths) reuses PM + Architect (1 call total!).
        req_tl = _request(write_paths=["src/evidence/", "src/helpers/"])
        tx_tl = ScriptedTransport([delivery])
        replan_tl, rc2 = run_model_planner(
            req_tl,
            planner_config=CFG,
            transport=tx_tl,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=first["draft"],
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(len(tx_tl.calls), 1)
        self.assertEqual(replan_tl["receipt"]["reused_stages"], ["product", "architect"])
        self.assertEqual(replan_tl["receipt"]["executed_stages"], ["tech_lead"])

        # Changing Product requirement invalidates all 3 stages (3 calls!).
        req_pm = _request(constraints=["Read-only analysis.", "Deterministic JSON ordering."])
        brief2 = _pm_brief(req_pm)
        arch2 = _arch(req_pm, brief2)
        delivery2 = _delivery(req_pm, arch2)
        tx_pm = ScriptedTransport([brief2, arch2, delivery2])
        replan_pm, rc3 = run_model_planner(
            req_pm,
            planner_config=CFG,
            transport=tx_pm,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=first["draft"],
        )
        self.assertEqual(rc3, 0)
        self.assertEqual(len(tx_pm.calls), 3)
        self.assertEqual(replan_pm["receipt"]["reused_stages"], [])

        # Tampered prior draft artifact is invalidated cleanly.
        tampered_draft = copy.deepcopy(first["draft"])
        tampered_draft["stages"]["architect"]["artifact"]["summary"] = "tampered!"
        tx_tamp = ScriptedTransport([arch, delivery])
        res_tamp, rc4 = run_model_planner(
            req,
            planner_config=CFG,
            transport=tx_tamp,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=tampered_draft,
        )
        self.assertEqual(rc4, 0)
        self.assertEqual(len(tx_tamp.calls), 2)
        self.assertEqual(res_tamp["receipt"]["reused_stages"], ["product"])

        # Changing only tech_lead route invalidates tech_lead while reusing PM + Architect.
        cfg_route = copy.deepcopy(CFG)
        cfg_route["stages"]["tech_lead"]["model"] = "tl-model-v2"
        tx_route = ScriptedTransport([delivery])
        res_route, rc5 = run_model_planner(
            req,
            planner_config=cfg_route,
            transport=tx_route,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=first["draft"],
        )
        self.assertEqual(rc5, 0)
        self.assertEqual(len(tx_route.calls), 1)
        self.assertEqual(res_route["receipt"]["reused_stages"], ["product", "architect"])
        self.assertEqual(res_route["receipt"]["executed_stages"], ["tech_lead"])

    def test_notes_substitution_and_missing_credentials_stop_downstream(self) -> None:
        req = _request()
        bad_pm = _pm_brief(req)
        bad_pm["criteria"][0]["observable_outcome"] = "Saved note persists across datastore restart."
        tx = ScriptedTransport([bad_pm])
        with self.assertRaises(Refusal) as ctx1:
            run_model_planner(req, planner_config=CFG, transport=tx, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        self.assertEqual(ctx1.exception.code, "off_domain_output")
        self.assertEqual(len(tx.calls), 1)

        # Missing credentials refuses before any call (transport=None).
        cloud_cfg = {"default": {"provider": "cloud-ollama", "model": "deepseek-v4.1-flash:1214-cloud"}}
        with self.assertRaises(Refusal) as ctx2:
            run_model_planner(req, planner_config=cloud_cfg, transport=None, env={}, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        self.assertEqual(ctx2.exception.code, "missing_credentials")

    def test_cli_rejects_model_only_flags_outside_model_mode(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        req_path = repo_root / "examples/initiative/small-fix-request.json"
        with TemporaryDirectory() as tmp:
            dummy = Path(tmp) / "dummy.json"
            dummy.write_text("{}")
            proc = subprocess.run(
                [sys.executable, "-m", "manager_sensei", "initiative", "plan",
                 "--input", str(req_path), "--proposal-source", "deterministic",
                 "--prior-draft", str(dummy), "--json"],
                cwd=str(repo_root),
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(json.loads(proc.stdout)["error"]["code"], "invalid_cli")

    def test_cli_refuses_render_out_overwriting_prior_draft(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        delivery = _delivery(req, arch)
        res, rc = run_model_planner(
            req,
            planner_config=CFG,
            transport=ScriptedTransport([brief, arch, delivery]),
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
        )
        self.assertEqual(rc, 0)
        with TemporaryDirectory() as tmp:
            req_path = Path(tmp) / "req.json"
            cfg_path = Path(tmp) / "cfg.json"
            draft_path = Path(tmp) / "prior_draft.json"
            req_path.write_text(json.dumps(req))
            cfg_path.write_text(json.dumps(CFG))
            original_draft = json.dumps(res["draft"])
            draft_path.write_text(original_draft)
            proc = subprocess.run(
                [sys.executable, "-m", "manager_sensei", "initiative", "plan",
                 "--input", str(req_path), "--proposal-source", "model",
                 "--planner-config", str(cfg_path),
                 "--prior-draft", str(draft_path),
                 "--render-out", str(draft_path), "--json"],
                cwd=str(repo_root),
                capture_output=True, text=True, timeout=20,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(draft_path.read_text(), original_draft)

    def test_inferred_origin_multi_feature_integration_and_invalid_replay_status(self) -> None:
        req = _request()
        brief = _pm_brief(req)
        brief["criteria"][1]["origin"] = "inferred"
        arch = _arch(req, brief)
        delivery = _delivery(req, arch)
        # Multi-feature story: F2 is secondary on S2 and must still get an integration obligation.
        delivery["features"].append({
            "feature_id": "F2",
            "name": "Rename report",
            "outcome": "Exact rename and deletion reporting.",
            "criterion_ids": ["C-R2"],
        })
        delivery["stories"][1]["feature_ids"] = ["F1", "F2"]
        delivery["integration_checks"] = []
        tx = ScriptedTransport([brief, arch, delivery])
        res, rc = run_model_planner(req, planner_config=CFG, transport=tx, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        self.assertEqual(rc, 0, res.get("diagnostics"))
        origins = {c["criterion_id"]: c["origin"] for c in res["plan"]["original_criteria"]}
        self.assertEqual(origins["C-R2"], "suggested")
        int_scopes = {ob["owning_scope"] for ob in res["plan"]["obligations"] if ob["gate_stage"] == "integration"}
        self.assertTrue({"F1", "F2"} <= int_scopes)

        # Invalid compiled plan (e.g. tight max_handoffs) must NOT report status="replayed".
        tight = copy.deepcopy(req)
        tight["max_handoffs"] = 1
        res_bad, rc_bad = run_model_planner(
            tight,
            planner_config=CFG,
            transport=ScriptedTransport([_pm_brief(tight), _arch(tight, _pm_brief(tight)), _delivery(tight, _arch(tight, _pm_brief(tight)))]),
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
        )
        self.assertEqual(rc_bad, 3)
        self.assertEqual(res_bad["receipt"]["status"], "invalid")
        replay_bad, rrc_bad = run_model_planner(
            tight,
            planner_config=CFG,
            transport=ScriptedTransport([]),
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=res_bad["draft"],
        )
        self.assertEqual(rrc_bad, 3)
        self.assertEqual(replay_bad["receipt"]["status"], "invalid")


if __name__ == "__main__":
    unittest.main()
