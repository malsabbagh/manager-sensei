"""Public selector controls against a bound, partially complete planner draft."""
from __future__ import annotations

import copy
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from native_planner_fixture import NativePlannerFixtureCase

from manager_sensei.core import Refusal
from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.workspace_adapter import bind_manager_run, resume_manager_run
from test_planner_orchestrator import CFG, ScriptedTransport, _arch, _delivery, _pm_brief, _request
from test_workspace_planner_resume import (
    _LoopbackPlannerServer, _advice_artifact, _loopback_config, _run_cli, _specialist_overlay,
)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _bind(root, req, steps, *, planner_config=CFG, **kwargs):
    result, _ = run_model_planner(req, planner_config=planner_config, transport=ScriptedTransport(steps), **kwargs)
    return bind_manager_run(
        root, repository_id=req["repository"], native_run_id="exact-planner-resume",
        planner_draft=result["draft"], planner_receipt=result["receipt"], planner_source_request=req,
    )


class PlannerExactResumeTest(NativePlannerFixtureCase):
    def test_bad_public_selectors_are_read_only(self):
        req = _request()
        brief = _pm_brief(req)
        brief["unresolved_questions"] = [{
            "question_id": "Q1", "requirement_ids": ["R1"], "kind": "business",
            "question": "Preserve blank lines?", "decision_owner": "owner",
        }]
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            pm = _pm_brief(req)
            arch = _arch(req, pm)
            with _LoopbackPlannerServer({
                "product": pm, "architect": arch, "tech_lead": _delivery(req, arch),
            }) as server:
                # Exercise selector errors with an unchanged execution profile.
                settings = _loopback_config(server.endpoint)
                bound = _bind(root, req, [brief], planner_config=settings)
                cfg = Path(tmp) / "cfg.json"
                cfg.write_text(json.dumps(settings))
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

    def test_exact_bind_repeat_cannot_replace_the_existing_draft(self):
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        draft, code = run_model_planner(
            req, planner_config=CFG,
            transport=ScriptedTransport([brief, arch, _delivery(req, arch)]),
        )
        self.assertEqual(code, 0)
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            args = dict(repository_id=req["repository"], native_run_id="bind-replay",
                        planner_draft=draft["draft"], planner_receipt=draft["receipt"],
                        planner_source_request=req)
            bound = bind_manager_run(root, **args)
            repeated = bind_manager_run(root, **args)
            self.assertEqual(repeated["run_namespace"], bound["run_namespace"])
            self.assertEqual(repeated["manifest"]["admitted_revision"], 1)
            changed = copy.deepcopy(draft["draft"])
            changed["compiled_plan"] = None
            before = _snapshot(root)
            with self.assertRaises(Refusal) as caught:
                bind_manager_run(root, **{**args, "planner_draft": changed})
            self.assertEqual(caught.exception.code, "planner_already_bound")
            self.assertEqual(_snapshot(root), before)

    def test_selected_revision_drops_unvisited_advisory_on_stale_route(self):
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        overlay = _specialist_overlay(stage_id="first_advisor", optional=False)
        overlay["add"].extend(_specialist_overlay(stage_id="second_advisor", optional=False)["add"])
        a1 = _advice_artifact(req, "first_advisor")
        a2 = _advice_artifact(req, "second_advisor")
        cfg = copy.deepcopy(CFG)
        cfg["stages"]["product"] = {"model": "pm-model"}
        draft, code = run_model_planner(
            req, planner_config=cfg, persona_overlay=overlay,
            transport=ScriptedTransport([brief, arch, a1, a2, _delivery(req, arch)]),
        )
        self.assertEqual(code, 0)
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            bound = bind_manager_run(
                root, repository_id=req["repository"], native_run_id="stale-sibling",
                planner_draft=draft["draft"], planner_receipt=draft["receipt"], planner_source_request=req,
            )
            changed = copy.deepcopy(cfg)
            changed["default"]["model"] = "changed-advisory-model"
            runner = ScriptedTransport([a1])
            out = resume_manager_run(
                root, bound["run_namespace"], planner_config=changed, persona_overlay=overlay,
                stage_id="planner:first_advisor", transport=runner,
            )
            self.assertEqual(out["revision"], 2)
            self.assertEqual([c["route"].stage for c in runner.calls], ["first_advisor"])
            saved = json.loads((Path(bound["run_dir"]) / "checkpoints" / "planner-draft.json").read_text())
            self.assertEqual(set(saved["stages"]), {"product", "architect", "first_advisor"})
            self.assertIsNone(saved["compiled_plan"])

    def test_selected_architect_discards_prior_tech_lead_until_full_resume(self):
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        tech_lead = _delivery(req, arch)
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer({
            "architect": arch, "tech_lead": tech_lead,
        }) as server:
            base = Path(tmp)
            root = base / "ws"
            cfg = _loopback_config(server.endpoint)
            prior, code = run_model_planner(req, planner_config=cfg, transport=ScriptedTransport([brief, arch, tech_lead]))
            self.assertEqual(code, 0)
            bound = bind_manager_run(
                root, repository_id=req["repository"], native_run_id="selected-arch-exact",
                planner_draft=prior["draft"], planner_receipt=prior["receipt"], planner_source_request=req,
            )
            cfg["planner"]["stages"]["architect"]["model"] = "new-architect-model"
            cfg_path = base / "planner.json"
            cfg_path.write_text(json.dumps(cfg))
            args = ("workspace", "resume", "--sensei-dir", str(root), "--run-namespace", bound["run_namespace"],
                    "--planner-config", str(cfg_path))
            cwd = base if os.environ.get("MANAGER_SENSEI_CLI") else None
            selected = _run_cli(*args, "--stage-id", "planner:architect", cwd=cwd)
            self.assertEqual(selected.returncode, 0, selected.stdout + selected.stderr)
            self.assertEqual(json.loads(selected.stdout)["data"]["status"], "stage_completed")
            self.assertEqual(server.counts, {"architect": 1})
            path = Path(bound["run_dir"]) / "checkpoints" / "planner-draft.json"
            saved = json.loads(path.read_text())
            self.assertEqual(set(saved["stages"]), {"product", "architect"})
            self.assertIsNone(saved["compiled_plan"])
            full = _run_cli(*args, cwd=cwd)
            self.assertEqual(full.returncode, 0, full.stdout + full.stderr)
            self.assertEqual(json.loads(full.stdout)["data"]["calls_made"], 1)
            self.assertEqual(server.counts, {"architect": 1, "tech_lead": 1})

    def test_unchanged_optional_skip_and_receipt_survive_sibling_selection(self):
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        overlay = _specialist_overlay(stage_id="first_advisor", optional=False)
        overlay["add"].extend(_specialist_overlay(
            stage_id="second_advisor", optional=True, route={"model": "fixed-optional-model"},
        )["add"])
        first_advice = _advice_artifact(req, "first_advisor")
        held_brief = copy.deepcopy(brief)
        held_brief["unresolved_questions"] = [{
            "question_id": "Q1", "requirement_ids": ["R1"], "kind": "business",
            "question": "Preserve blank lines?", "decision_owner": "owner",
        }]
        cfg = copy.deepcopy(CFG)
        cfg["stages"]["product"] = {"model": "pm-model"}
        cfg["limits"]["max_calls"] = 8
        answers = {"answers": [{"question_id": "Q1", "scope": "product", "owner": "owner", "answer": "Yes"}]}
        prior, code = run_model_planner(
            req, planner_config=cfg, persona_overlay=overlay, transport=ScriptedTransport([held_brief]),
        )
        self.assertEqual(code, 3)
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            bound = bind_manager_run(
                root, repository_id=req["repository"], native_run_id="selected-sibling-skip",
                planner_draft=prior["draft"], planner_receipt=prior["receipt"], planner_source_request=req,
            )
            common = dict(persona_overlay=overlay, clarifications=answers)
            original = ScriptedTransport([brief, arch, first_advice, {}, {}, _delivery(req, arch)])
            resume_manager_run(root, bound["run_namespace"], planner_config=cfg, transport=original, **common)
            changed = copy.deepcopy(cfg)
            changed["default"]["model"] = "changed-first-only"
            selected = ScriptedTransport([first_advice])
            resume_manager_run(root, bound["run_namespace"], planner_config=changed, transport=selected,
                               stage_id="planner:first_advisor", **common)
            self.assertEqual([c["route"].stage for c in selected.calls], ["first_advisor"])
            ckpt = Path(bound["run_dir"]) / "checkpoints"
            draft = json.loads((ckpt / "planner-draft.json").read_text())
            receipt = json.loads((ckpt / "planner-receipt.json").read_text())
            saved = draft["stages"]["second_advisor"]
            self.assertEqual((saved["status"], saved["received_rejections"]), ("optional_skipped", 2))
            carried, = [r for r in receipt["stage_receipts"] if r["stage"] == "second_advisor"]
            self.assertTrue(carried["carried_forward"])
            self.assertEqual(carried["received_rejections"], 2)
            final = ScriptedTransport([_delivery(req, arch)])
            result = resume_manager_run(root, bound["run_namespace"], planner_config=changed,
                                        transport=final, **common)
            self.assertEqual([c["route"].stage for c in final.calls], ["tech_lead"])
            self.assertEqual(result["status"], "ok")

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
