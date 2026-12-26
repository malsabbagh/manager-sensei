"""Public selector controls against a bound, partially complete planner draft."""
from __future__ import annotations

import copy
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.workspace_adapter import bind_manager_run, resume_manager_run
from test_planner_orchestrator import CFG, ScriptedTransport, _arch, _delivery, _pm_brief, _request
from test_workspace_planner_resume import (
    _LoopbackPlannerServer, _advice_artifact, _loopback_config, _run_cli, _specialist_overlay,
)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _bind(root, req, steps, **kwargs):
    result, _ = run_model_planner(req, planner_config=CFG, transport=ScriptedTransport(steps), **kwargs)
    return bind_manager_run(
        root, repository_id=req["repository"], native_run_id="exact-planner-resume",
        planner_draft=result["draft"], planner_receipt=result["receipt"], planner_source_request=req,
    )


class PlannerExactResumeTest(unittest.TestCase):
    def test_bad_public_selectors_are_read_only(self):
        req = _request()
        brief = _pm_brief(req)
        brief["unresolved_questions"] = [{
            "question_id": "Q1", "requirement_ids": ["R1"], "kind": "business",
            "question": "Preserve blank lines?", "decision_owner": "owner",
        }]
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            bound = _bind(root, req, [brief])
            pm = _pm_brief(req)
            arch = _arch(req, pm)
            with _LoopbackPlannerServer({
                "product": pm, "architect": arch, "tech_lead": _delivery(req, arch),
            }) as server:
                cfg = Path(tmp) / "cfg.json"
                cfg.write_text(json.dumps(_loopback_config(server.endpoint)))
                answers = Path(tmp) / "answers.json"
                answers.write_text(json.dumps({"answers": [{
                    "question_id": "Q1", "scope": "product", "owner": "owner", "answer": "Yes",
                }]}))
                before = _snapshot(root)
                for flags, code in (
                    (("--stage-id", "planner:nonexistent"), "stage_mismatch"),
                    (("--stage-id", "product"), "stage_mismatch"),
                    (("--revision", "999"), "stale_revision"),
                    (("--story-id", "unrelated"), "stage_mismatch"),
                    (("--stage-id", "planner:nonexistent", "--revision", "999", "--story-id", "unrelated"), "stage_mismatch"),
                    (("--stage-id", "planner:compile"), "planner_stage_prerequisite"),
                    (("--stage-id", "planner:architect"), "planner_stage_prerequisite"),
                ):
                    with self.subTest(flags=flags):
                        proc = _run_cli(
                            "workspace", "resume", "--sensei-dir", str(root),
                            "--run-namespace", bound["run_namespace"], "--planner-config", str(cfg),
                            "--clarifications", str(answers), *flags, cwd=Path(tmp) if os.environ.get("MANAGER_SENSEI_CLI") else None,
                        )
                        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
                        self.assertEqual(json.loads(proc.stdout)["error"]["code"], code)
                        self.assertEqual(_snapshot(root), before)
                        self.assertEqual(server.calls, [])

    def test_selected_persona_does_not_run_siblings_or_compile(self):
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        tl = _delivery(req, arch)
        first = _specialist_overlay(stage_id="first_advisor", optional=False)
        first["add"].extend(_specialist_overlay(stage_id="second_advisor", optional=False)["add"])
        answers = {"answers": [{"question_id": "Q1", "scope": "architect", "owner": "owner", "answer": "Yes"}]}
        held_arch = copy.deepcopy(arch)
        held_arch["behavior_impact_questions"] = [{
            "question_id": "Q1", "criterion_ids": ["C-R1"], "question": "Pin schema?",
            "trade_off": "Preserve downstream compatibility.",
        }]
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            bound = _bind(root, req, [brief, held_arch], persona_overlay=first)
            def resume(stage, replies=(), clar=answers):
                transport = ScriptedTransport(list(replies))
                result = resume_manager_run(
                    root, bound["run_namespace"], planner_config=CFG, transport=transport,
                    persona_overlay=first, clarifications=clar, stage_id=f"planner:{stage}",
                )
                return result, [c["route"].stage for c in transport.calls]
            arch_result, calls = resume("architect", [arch])
            self.assertEqual(calls, ["architect"])
            self.assertEqual(arch_result["status"], "stage_completed")
            first_art = _advice_artifact(req, "first_advisor")
            second_art = _advice_artifact(req, "second_advisor")
            _, calls = resume("second_advisor", [second_art])
            self.assertEqual(calls, ["second_advisor"])
            _, calls = resume("first_advisor", [first_art])
            self.assertEqual(calls, ["first_advisor"])
            replay, calls = resume("second_advisor")
            self.assertEqual(calls, [])
            self.assertEqual(replay["status"], "replayed")
            result, calls = resume("tech_lead", [tl])
            self.assertEqual(calls, ["tech_lead"])
            self.assertIsNone(result["effective_plan_digest"])
            compiled, calls = resume("compile")
            self.assertEqual(calls, [])
            self.assertIsNotNone(compiled["effective_plan_digest"])
            self.assertFalse(compiled["delivery_authorized"])
            self.assertEqual(compiled["approvals_granted"], 0)
