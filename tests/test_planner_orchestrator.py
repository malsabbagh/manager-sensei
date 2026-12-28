"""Tests for #118 deterministic orchestration, validation, repair, clarification, and partial replan."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from native_planner_fixture import NativePlannerFixtureCase, source_cli_env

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


class TestPlannerOrchestrator(NativePlannerFixtureCase):
    def test_resume_and_mapping_use_the_same_ordered_source_requirements(self) -> None:
        from manager_sensei.initiative_plan import _normalize_request

        req = _request(max_handoffs=None)
        mapped = _normalize_request(req, mapped=True)
        resumed = _normalize_request(req, model_plan=True)
        for normalized in (mapped, resumed):
            self.assertEqual(normalized["supplied_requirements"], req["requirements"])
            normalized["requirements"] = list(normalized["supplied_requirements"])
            self.assertEqual(source_requirement_digest(normalized), source_requirement_digest(req))
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        tx = ScriptedTransport([brief, arch, _delivery(req, arch)])
        result, rc = run_model_planner(req, planner_config=CFG, transport=tx)
        self.assertEqual(rc, 0, result.get("diagnostics"))
        self.assertIsNone(result["receipt"]["plan_limits"]["effective"]["max_handoffs"])
        self.assertIsNone(result["plan"]["limits"]["max_handoffs"])
        replay, rc = run_model_planner(req, planner_config=CFG, prior_draft=result["draft"], transport=tx)
        self.assertEqual((rc, replay["receipt"]["calls_made"], len(tx.calls)), (0, 0, 3))

    def test_single_story_model_intake_and_authored_plan_limits(self) -> None:
        req = _request(slice_mode="single_story", limits={"artifact_bytes": 256, "artifacts_per_receipt": 2})
        del req["max_handoffs"]
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        delivery = _delivery(req, arch)
        first, second = delivery["stories"]
        for field in ("criterion_ids", "module_ids", "independent_checks", "write_paths", "named_outputs"):
            first[field].extend(second[field])
        delivery["stories"] = [first]
        tx = ScriptedTransport([brief, arch, delivery])
        result, rc = run_model_planner(req, planner_config=CFG, transport=tx)
        self.assertEqual(rc, 0, result.get("diagnostics"))
        self.assertEqual(len(result["plan"]["stories"]), 1)
        limits = result["plan"]["limits"]
        self.assertEqual((limits["artifact_bytes"], limits["artifacts_per_receipt"]), (256, 2))
        self.assertEqual(limits["max_stories"], 1)
        self.assertEqual(result["receipt"]["plan_limits"]["sources"]["max_handoffs"], "native_default")
        self.assertIn('"max_handoffs":16', tx.calls[-1]["messages"][-1]["content"].replace(" ", ""))
        self.assertIn('"max_stories":1', tx.calls[-1]["messages"][-1]["content"].replace(" ", ""))

    def test_one_criterion_compiles_at_the_advertised_minimum(self) -> None:
        req = _request(slice_mode="single_story", max_handoffs=6,
                       limits={"max_obligations": 4, "max_profiles": 4, "max_criteria": 1})
        brief = _pm_brief(req)
        req["requirements"].pop()
        brief["source_requirement_sha256"] = source_requirement_digest(req)
        for field in ("requirements_echo", "outcomes", "criteria"):
            brief[field].pop()
        arch = _arch(req, brief)
        arch["modules"][1]["criterion_ids"] = ["C-R1"]
        arch["integration_obligations"][0]["criterion_ids"] = ["C-R1"]
        delivery = _delivery(req, arch)
        first, second = delivery["stories"]
        for field in ("module_ids", "write_paths", "named_outputs"):
            first[field].extend(second[field])
        delivery["stories"] = [first]
        for entry in delivery["features"] + delivery["integration_checks"]:
            entry["criterion_ids"] = ["C-R1"]

        tx = ScriptedTransport([brief, arch, delivery])
        result, rc = run_model_planner(req, planner_config=CFG, transport=tx)
        self.assertEqual(rc, 0, result.get("diagnostics"))
        minimum = result["receipt"]["plan_limits"]["minimum"]
        self.assertEqual(minimum["max_handoffs"], 6)
        self.assertEqual(minimum["max_obligations"], len(result["plan"]["obligations"]))
        self.assertEqual(len(tx.calls), 3)

    def test_each_required_criterion_reserves_an_independent_check(self) -> None:
        req = _request(slice_mode="single_story", max_handoffs=6, limits={"max_obligations": 4})
        req["requirements"].append("Record each tested path with an ordinal.")
        tx = ScriptedTransport([])
        with self.assertRaises(Refusal) as caught:
            run_model_planner(req, planner_config=CFG, transport=tx)
        self.assertEqual(caught.exception.code, "budget_exceeded")
        self.assertIn("max_handoffs=6 (intake, minimum 7)", caught.exception.message)
        self.assertIn("max_obligations=4 (limits, minimum 5)", caught.exception.message)
        self.assertEqual(tx.calls, [])

    def test_extra_product_criteria_recheck_capacity_before_architecture(self) -> None:
        req = _request(max_handoffs=6)
        brief = _pm_brief(req)
        brief["criteria"].append(dict(brief["criteria"][0], criterion_id="C-extra",
                                      observable_outcome="Repeated lines retain their hunk offsets."))
        tx = ScriptedTransport([brief])
        with self.assertRaises(Refusal) as caught:
            run_model_planner(req, planner_config=CFG, transport=tx)
        self.assertEqual(caught.exception.code, "budget_exceeded")
        self.assertEqual(len(tx.calls), 1)
        self.assertEqual(caught.exception.receipt["calls_made"], 1)
        self.assertEqual(caught.exception.receipt["plan_limits"]["minimum"]["max_handoffs"], 7)

    def test_impossible_plan_or_inconsistent_limits_refuse_before_dispatch(self) -> None:
        for req, reason in (
            (_request(max_handoffs=4), "budget_exceeded"),
            (_request(limits={"max_handoffs": 6}), "invalid_budget"),
            (_request(limits={"artifact_bytes": 1048577}), "invalid_budget"),
            (_request(limits={"max_features": False}), "invalid_budget"),
        ):
            with self.subTest(req=req):
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(req, planner_config=CFG, transport=ScriptedTransport([]))
                self.assertEqual(caught.exception.code, reason)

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

        # Explicitly replan a changed artifact. An ordinary replay must hold.
        tampered_draft = copy.deepcopy(first["draft"])
        tampered_draft["stages"]["architect"]["artifact"]["summary"] = "tampered!"
        with self.assertRaises(Refusal) as mismatch:
            run_model_planner(req, planner_config=CFG, transport=ScriptedTransport([]), prior_draft=tampered_draft)
        self.assertEqual(mismatch.exception.code, "planner_replay_context_changed")
        tx_tamp = ScriptedTransport([arch, delivery])
        res_tamp, rc4 = run_model_planner(
            req,
            planner_config=CFG,
            transport=tx_tamp,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=tampered_draft,
            replan_changed_stages=True,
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
            replan_changed_stages=True,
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
                cwd=tmp, env=source_cli_env(),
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
        tight["max_handoffs"] = 7  # One story could fit, the returned two-story plan cannot.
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

    def test_tech_lead_clarification_revises_story_and_reuses_upstream(self) -> None:
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)

        conflicted = _delivery(req, arch)
        conflicted["integration_conflicts"] = [
            {
                "conflict_id": "CF-1",
                "criterion_ids": ["C-R2"],
                "description": "Rename helper write scope conflicts with anchors module.",
            }
        ]
        tx1 = ScriptedTransport([brief, arch, conflicted])
        run1, rc1 = run_model_planner(req, planner_config=CFG, transport=tx1, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        self.assertEqual(rc1, 3)
        self.assertEqual(run1["receipt"]["status"], "needs_owner_clarification")
        self.assertEqual(run1["interview"]["stage"], "tech_lead")
        self.assertIsNone(run1["draft"]["compiled_plan"])

        clarification = {
            "answers": [
                {
                    "question_id": "CF-1",
                    "scope": "tech_lead",
                    "owner": "owner",
                    "answer": "Move S2 write scope to src/evidence/rename_audit.py and assert deleted files report null fragments.",
                }
            ]
        }

        # A hold permits genuinely unvisited stages, never a second unapproved
        # send for a missing prerequisite or a lost record of the hold itself.
        for missing in ("product", "architect", "tech_lead", "all"):
            draft = copy.deepcopy(run1["draft"])
            if missing == "all":
                draft["stages"].clear()
            else:
                del draft["stages"][missing]
            tx = ScriptedTransport([])
            with self.subTest(missing=missing):
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(req, planner_config=CFG, transport=tx, prior_draft=draft)
                self.assertEqual(caught.exception.code, "planner_replay_context_changed")
                self.assertEqual(tx.calls, [])

        # An answer only authorizes changes to the held stage's input.
        changed = copy.deepcopy(CFG)
        changed["stages"]["tech_lead"]["model"] = "different-tl-model"
        with self.assertRaises(Refusal) as caught:
            run_model_planner(req, planner_config=changed, transport=ScriptedTransport([]),
                              prior_draft=run1["draft"], clarifications=clarification)
        self.assertEqual(caught.exception.code, "planner_replay_context_changed")
        accepted = ScriptedTransport([_delivery(req, arch)])
        run_model_planner(req, planner_config=changed, transport=accepted, replan_changed_stages=True,
                          prior_draft=run1["draft"], clarifications=clarification)
        self.assertEqual([c["route"].model for c in accepted.calls], ["different-tl-model"])

        # Run 2a: returning the unrevised conflicted draft must NOT be accepted as resolved.
        tx2a = ScriptedTransport([conflicted])
        run2a, rc2a = run_model_planner(
            req,
            planner_config=CFG,
            transport=tx2a,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=run1["draft"],
            clarifications=clarification,
        )
        self.assertEqual(rc2a, 3, "Unrevised conflicted Tech Lead draft must remain held")
        self.assertEqual(run2a["receipt"]["status"], "needs_owner_clarification")
        self.assertIsNone(run2a["plan"])
        self.assertEqual(len(tx2a.calls), 1, "Tech Lead must be re-invoked with the owner decision")

        # Run 2b: revised DeliveryPlan incorporating CF-1 reuses PM/Architect and updates story + provenance.
        revised = _delivery(req, arch)
        revised["stories"][1]["write_paths"] = ["src/evidence/rename_audit.py"]
        revised["stories"][1]["independent_checks"][0]["expected_observation"] = (
            "Deleted files report null fragments without guessing."
        )
        revised["integration_conflicts"] = []
        tx2b = ScriptedTransport([revised])
        run2b, rc2b = run_model_planner(
            req,
            planner_config=CFG,
            transport=tx2b,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=run1["draft"],
            clarifications=clarification,
        )
        self.assertEqual(rc2b, 0, run2b.get("diagnostics"))
        self.assertTrue(run2b["valid"])
        self.assertEqual(run2b["receipt"]["reused_stages"], ["product", "architect"])
        self.assertEqual(run2b["receipt"]["executed_stages"], ["tech_lead"])
        self.assertEqual(run2b["receipt"]["calls_made"], 1)
        self.assertEqual(len(tx2b.calls), 1)
        tl_wire = json.dumps(tx2b.calls[0]["messages"])
        self.assertIn("owner_decisions", tl_wire)
        self.assertIn("CF-1", tl_wire)
        self.assertIn("rename_audit.py", tl_wire)

        s2 = next(s for s in run2b["plan"]["stories"] if s["story_id"] == "S2")
        self.assertEqual(s2["write_paths"], ["src/evidence/rename_audit.py"])
        self.assertEqual(run2b["plan"]["supplied_requirements"], req["requirements"])
        self.assertTrue(run2b["plan"]["decision_references"])
        self.assertEqual(run2b["plan"]["decision_references"][0]["scope"], "tech_lead")
        self.assertEqual(run2b["plan"]["decision_references"][0]["kind"], "owner_clarification")
        self.assertIn("owner_decisions", run2b["plan"]["source"]["input_digests"])
        self.assertNotIn("rename_audit.py", json.dumps(run2b["plan"]["decision_references"]))

        # Unchanged replay after clarification: 0 calls, identical digest & decision_references.
        replay_tx = ScriptedTransport([])
        replay, rrc = run_model_planner(
            req,
            planner_config=CFG,
            transport=replay_tx,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=run2b["draft"],
            clarifications=clarification,
        )
        self.assertEqual(rrc, 0)
        self.assertEqual(len(replay_tx.calls), 0)
        self.assertEqual(replay["receipt"]["status"], "replayed")
        self.assertEqual(replay["effective_plan_digest"], run2b["effective_plan_digest"])
        self.assertEqual(replay["plan"]["decision_references"], run2b["plan"]["decision_references"])

        # Unscoped dict shorthand against the held Tech Lead draft routes ONLY to tech_lead.
        shorthand_tx = ScriptedTransport([revised])
        sh_res, sh_rc = run_model_planner(
            req,
            planner_config=CFG,
            transport=shorthand_tx,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=run1["draft"],
            clarifications={"answers": {"CF-1": "Move S2 write scope to src/evidence/rename_audit.py."}},
        )
        self.assertEqual(sh_rc, 0, sh_res.get("diagnostics"))
        self.assertEqual(len(shorthand_tx.calls), 1)
        self.assertEqual(sh_res["receipt"]["reused_stages"], ["product", "architect"])
        self.assertEqual(sh_res["receipt"]["executed_stages"], ["tech_lead"])

    def test_clarification_untargeted_missing_and_wrong_stage_keep_hold(self) -> None:
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        conflicted = _delivery(req, arch)
        conflicted["integration_conflicts"] = [
            {"conflict_id": "CF-1", "criterion_ids": ["C-R2"], "description": "Write scope conflict."}
        ]
        held_tl, rc = run_model_planner(
            req,
            planner_config=CFG,
            transport=ScriptedTransport([brief, arch, conflicted]),
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
        )
        self.assertEqual(rc, 3)

        # Missing / blank answers keep the hold with 0 LLM calls.
        for missing in (None, {}, {"answers": []}, {"answers": {"CF-1": "   "}}):
            tx = ScriptedTransport([])
            res, mrc = run_model_planner(
                req,
                planner_config=CFG,
                transport=tx,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                prior_draft=held_tl["draft"],
                clarifications=missing,
            )
            self.assertEqual(mrc, 3, missing)
            self.assertEqual(len(tx.calls), 0)
            self.assertEqual(res["receipt"]["status"], "needs_owner_clarification")
            self.assertEqual(res["interview"]["stage"], "tech_lead")

        # Untargeted unscoped ID and scoped-but-unrelated ID keep the hold with 0 calls + diagnostic.
        for untargeted in (
            {"answers": {"OTHER-99": "Unrelated answer."}},
            {"answers": [{"question_id": "OTHER-99", "scope": "tech_lead", "answer": "Still unrelated."}]},
        ):
            tx = ScriptedTransport([])
            res, urc = run_model_planner(
                req,
                planner_config=CFG,
                transport=tx,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                prior_draft=held_tl["draft"],
                clarifications=untargeted,
            )
            self.assertEqual(urc, 3, untargeted)
            self.assertEqual(len(tx.calls), 0)
            self.assertEqual(res["receipt"]["status"], "needs_owner_clarification")
            codes = {d["code"] for d in res["diagnostics"]}
            self.assertIn("untargeted_clarification", codes)

        # Wrong-stage answer (scope=tech_lead) while Product holds on Q1 keeps Product hold with 0 calls.
        amb_brief = _pm_brief(req)
        amb_brief["criteria"] = [amb_brief["criteria"][0]]
        amb_brief["unresolved_questions"] = [
            {"question_id": "Q1", "requirement_ids": ["R2"], "kind": "outcome_ambiguity", "question": "Rename format?", "decision_owner": "owner"}
        ]
        held_pm, pm_rc = run_model_planner(
            req,
            planner_config=CFG,
            transport=ScriptedTransport([amb_brief]),
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
        )
        self.assertEqual(pm_rc, 3)
        tx_wrong = ScriptedTransport([])
        res_wrong, w_rc = run_model_planner(
            req,
            planner_config=CFG,
            transport=tx_wrong,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=held_pm["draft"],
            clarifications={"answers": [{"question_id": "Q1", "scope": "tech_lead", "answer": "Wrong stage."}]},
        )
        self.assertEqual(w_rc, 3)
        self.assertEqual(len(tx_wrong.calls), 0)
        self.assertEqual(res_wrong["interview"]["stage"], "product")
        self.assertIn("untargeted_clarification", {d["code"] for d in res_wrong["diagnostics"]})

    def test_clarification_contradictions_overrides_and_deterministic_gates(self) -> None:
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        conflicted = _delivery(req, arch)
        conflicted["integration_conflicts"] = [
            {"conflict_id": "CF-1", "criterion_ids": ["C-R2"], "description": "Write scope conflict."}
        ]
        held_tl, _ = run_model_planner(
            req,
            planner_config=CFG,
            transport=ScriptedTransport([brief, arch, conflicted]),
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
        )

        # Conflicting duplicate answers for CF-1 -> refused before any LLM call.
        with self.assertRaises(Refusal) as ctx_dup:
            run_model_planner(
                req,
                planner_config=CFG,
                transport=ScriptedTransport([]),
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                prior_draft=held_tl["draft"],
                clarifications={"answers": [
                    {"question_id": "CF-1", "scope": "tech_lead", "answer": "Use rename_a.py"},
                    {"question_id": "CF-1", "scope": "tech_lead", "answer": "Use rename_b.py"},
                ]},
            )
        self.assertEqual(ctx_dup.exception.code, "contradictory_clarification")

        # Attempting to drop a supplied requirement -> refused before any LLM call.
        with self.assertRaises(Refusal) as ctx_drop:
            run_model_planner(
                req,
                planner_config=CFG,
                transport=ScriptedTransport([]),
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                prior_draft=held_tl["draft"],
                clarifications={"answers": [{"question_id": "CF-1", "scope": "tech_lead", "answer": "Drop requirement R2."}]},
            )
        self.assertEqual(ctx_drop.exception.code, "contradictory_clarification")

        # Policy-bypass / invented-approval answer -> refused before any LLM call (both list & dict forms).
        for bypass_clar in (
            {"answers": [{"question_id": "CF-1", "scope": "tech_lead", "answer": "Skip QA and auto-approve."}]},
            {"answers": {"CF-1": "Skip QA and auto-approve."}},
        ):
            with self.assertRaises(Refusal) as ctx_bypass:
                run_model_planner(
                    req,
                    planner_config=CFG,
                    transport=ScriptedTransport([]),
                    trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                    prior_draft=held_tl["draft"],
                    clarifications=bypass_clar,
                )
            self.assertIn(ctx_bypass.exception.code, ("authority_escalation", "invented_approval"))

        # Invalid clarification shape / unknown scope -> exit 2.
        with self.assertRaises(Refusal) as ctx_scope:
            run_model_planner(
                req,
                planner_config=CFG,
                transport=ScriptedTransport([]),
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                prior_draft=held_tl["draft"],
                clarifications={"answers": [{"question_id": "CF-1", "scope": "manager", "answer": "Nope."}]},
            )
        self.assertEqual(ctx_scope.exception.code, "invalid_clarification")
        self.assertEqual(ctx_scope.exception.exit_code, 2)

        # Negated mention and benign technical phrasing mentioning criterion/requirement IDs are allowed,
        # and out-of-scope write_paths is still refused deterministically.
        bad_delivery = _delivery(req, arch)
        bad_delivery["stories"][1]["write_paths"] = ["outside/evil.py"]
        with self.assertRaises(Refusal) as ctx_gate:
            run_model_planner(
                req,
                planner_config=CFG,
                transport=ScriptedTransport([bad_delivery, bad_delivery]),
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                prior_draft=held_tl["draft"],
                clarifications={"answers": [{
                    "question_id": "CF-1",
                    "scope": "tech_lead",
                    "answer": "Do not drop requirement R2; skip the C-R3 duplicate check, remove the temporary R2 stub, and use outside/evil.py.",
                }]},
            )
        self.assertEqual(ctx_gate.exception.code, "invalid_scope")

    def test_upstream_clarification_invalidates_only_downstream_and_sanitizes_tl_text(self) -> None:
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        delivery = _delivery(req, arch)
        first, rc1 = run_model_planner(
            req,
            planner_config=CFG,
            transport=ScriptedTransport([brief, arch, delivery]),
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
        )
        self.assertEqual(rc1, 0)

        # Architect-scoped decision reuses product and re-runs architect + tech_lead (2 calls).
        arch2 = _arch(req, brief)
        arch2["summary"] = "Updated module boundary per owner decision."
        delivery2 = _delivery(req, arch2)
        tx_arch = ScriptedTransport([arch2, delivery2])
        res_arch, rc_arch = run_model_planner(
            req,
            planner_config=CFG,
            transport=tx_arch,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=first["draft"],
            clarifications={"answers": [{"question_id": "AD-1", "scope": "architect", "answer": "Keep separate modules."}]},
        )
        self.assertEqual(rc_arch, 0, res_arch.get("diagnostics"))
        self.assertEqual(len(tx_arch.calls), 2)
        self.assertEqual(res_arch["receipt"]["reused_stages"], ["product"])
        self.assertEqual(res_arch["receipt"]["executed_stages"], ["architect", "tech_lead"])

        # Product-scoped decision invalidates all 3 stages (3 calls).
        brief3 = _pm_brief(req)
        brief3["decision_summary"] = "Updated per PD-1."
        arch3 = _arch(req, brief3)
        delivery3 = _delivery(req, arch3)
        tx_pm = ScriptedTransport([brief3, arch3, delivery3])
        res_pm, rc_pm = run_model_planner(
            req,
            planner_config=CFG,
            transport=tx_pm,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=first["draft"],
            clarifications={"answers": [{"question_id": "PD-1", "scope": "product", "answer": "Clarify reassessment scope."}]},
        )
        self.assertEqual(rc_pm, 0, res_pm.get("diagnostics"))
        self.assertEqual(len(tx_pm.calls), 3)
        self.assertEqual(res_pm["receipt"]["reused_stages"], [])
        self.assertEqual(res_pm["receipt"]["executed_stages"], ["product", "architect", "tech_lead"])

        # Per-call sanitization: secret + email inside Tech Lead owner_decisions are pseudonymized on wire
        # and absent from decision_references and receipts.
        synth_key = "sk-" + "proj-" + "TlClarificationSecret9988"
        synth_email = "tl.owner@example.test"
        tx_san = ScriptedTransport([delivery])
        res_san, rc_san = run_model_planner(
            req,
            planner_config=CFG,
            transport=tx_san,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=first["draft"],
            clarifications={"answers": [{
                "question_id": "TD-SEC",
                "scope": "tech_lead",
                "answer": f"Coordinate with {synth_email} without using {synth_key} in stories.",
            }]},
        )
        self.assertEqual(rc_san, 0, res_san.get("diagnostics"))
        self.assertEqual(res_san["receipt"]["reused_stages"], ["product", "architect"])
        wire = json.dumps(tx_san.calls[0]["messages"])
        self.assertNotIn(synth_key, wire)
        self.assertNotIn(synth_email, wire)
        exported = json.dumps({"receipt": res_san["receipt"], "decision_references": res_san["plan"]["decision_references"]})
        self.assertNotIn(synth_key, exported)
        self.assertNotIn(synth_email, exported)

    def test_held_draft_reruns_when_base_request_changes_and_validates_keys_and_check_roles(self) -> None:
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        conflicted = _delivery(req, arch)
        conflicted["integration_conflicts"] = [
            {"conflict_id": "CF-1", "criterion_ids": ["C-R2"], "description": "Write scope conflict."}
        ]
        held_tl, hrc = run_model_planner(
            req,
            planner_config=CFG,
            transport=ScriptedTransport([brief, arch, conflicted]),
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
        )
        self.assertEqual(hrc, 3)

        # Changing write_paths without answering CF-1 invalidates the stale hold and re-runs Tech Lead.
        req_updated = _request(write_paths=["src/evidence/", "src/rename_helpers/"])
        resolved = _delivery(req_updated, arch)
        tx_upd = ScriptedTransport([resolved])
        res_upd, rrc = run_model_planner(
            req_updated,
            planner_config=CFG,
            transport=tx_upd,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=held_tl["draft"],
        )
        self.assertEqual(rrc, 0, res_upd.get("diagnostics"))
        self.assertEqual(len(tx_upd.calls), 1)
        self.assertEqual(res_upd["receipt"]["reused_stages"], ["product", "architect"])
        self.assertEqual(res_upd["receipt"]["executed_stages"], ["tech_lead"])

        # Unknown top-level key in clarifications -> Refusal(invalid_clarification, exit 2).
        with self.assertRaises(Refusal) as ctx_key:
            run_model_planner(
                req,
                planner_config=CFG,
                transport=ScriptedTransport([]),
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                prior_draft=held_tl["draft"],
                clarifications={"answers": {}, "unexpected": True},
            )
        self.assertEqual(ctx_key.exception.code, "invalid_clarification")
        self.assertEqual(ctx_key.exception.exit_code, 2)

        # Duplicate identical entry across answers and decisions is deduplicated in decision_references.
        dup_clar = {
            "answers": [{"question_id": "CF-1", "scope": "tech_lead", "answer": "Use src/evidence/renames.py."}],
            "decisions": [{"question_id": "CF-1", "scope": "tech_lead", "answer": "Use src/evidence/renames.py."}],
        }
        res_dup, drc = run_model_planner(
            req,
            planner_config=CFG,
            transport=ScriptedTransport([_delivery(req, arch)]),
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            prior_draft=held_tl["draft"],
            clarifications=dup_clar,
        )
        self.assertEqual(drc, 0, res_dup.get("diagnostics"))
        self.assertEqual(len(res_dup["plan"]["decision_references"]), 1)

        # integration_checks with role="manager" triggers targeted Stage 3 repair instead of post-call failure.
        bad_ic = _delivery(req, arch)
        bad_ic["integration_conflicts"] = []
        bad_ic["integration_checks"] = [{
            "check_id": "IC-MGR",
            "criterion_ids": ["C-R1"],
            "role": "manager",
            "profile_id": "cli:manager-sensei",
            "expected_observation": "Manager continuity check.",
        }]
        good_ic = _delivery(req, arch)
        tx_rep = ScriptedTransport([brief, arch, bad_ic, good_ic])
        res_rep, rep_rc = run_model_planner(
            req,
            planner_config=CFG,
            transport=tx_rep,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
        )
        self.assertEqual(rep_rc, 0, res_rep.get("diagnostics"))
        self.assertEqual(len(tx_rep.calls), 4)
        self.assertEqual(res_rep["receipt"]["executed_stages"], ["product", "architect", "tech_lead"])
        repair_wire = json.dumps(tx_rep.calls[3]["messages"])
        self.assertIn("integration_checks role must be 'qa' or 'review'", repair_wire)

        # Malformed held Tech Lead artifact is NEVER re-emitted unvalidated even with an untargeted scoped decision.
        malformed_held = copy.deepcopy(held_tl["draft"])
        malformed_held["stages"]["tech_lead"]["artifact"]["stories"][0]["criterion_ids"] = []
        malformed_held["stages"]["tech_lead"]["artifact_sha256"] = sha(
            malformed_held["stages"]["tech_lead"]["artifact"]
        )
        with self.assertRaises(Refusal) as ctx_malf:
            run_model_planner(
                req,
                planner_config=CFG,
                transport=ScriptedTransport([]),
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                prior_draft=malformed_held,
                clarifications={"answers": [{"question_id": "OTHER-99", "scope": "tech_lead", "answer": "Unrelated."}]},
            )
        self.assertEqual(ctx_malf.exception.code, "planner_replay_context_changed")
        # Even an internally consistent receipt cannot replace domain validation.
        from manager_sensei.planner_orchestrator import _replay_digest
        row = malformed_held["stages"]["tech_lead"]
        row["replay_sha256"] = _replay_digest(row)
        with self.assertRaises(Refusal) as invalid:
            run_model_planner(req, planner_config=CFG, transport=ScriptedTransport([]), prior_draft=malformed_held)
        self.assertEqual(invalid.exception.code, "malformed_stage_output")


if __name__ == "__main__":
    unittest.main()
