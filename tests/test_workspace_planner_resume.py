"""End-to-end tests for CLI planner resume and per-persona checkpoints (#125, #149)."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from initiative_fixtures import BASE_COMMIT as COMMIT_O, plan_with_git_source
from native_planner_fixture import NativePlannerFixtureCase, source_cli_env

from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES
from manager_sensei.planner_contracts import ADVICE_OUTPUT_SCHEMA
from manager_sensei.planner_orchestrator import PLANNER_DRAFT_SCHEMA, run_model_planner
from manager_sensei.planner_personas import (
    DEFAULT_PLANNING_RECIPE_ID,
    PERSONA_OVERLAY_SCHEMA,
)
from manager_sensei.planner_stages import source_requirement_digest
from manager_sensei.workspace_adapter import (
    PLANNER_DRAFT_FILENAME,
    PLANNER_REVISION_FILENAME,
    backup_manager_workspace_run,
    bind_manager_run,
    inspect_manager_run,
    manager_workspace_capabilities,
    restore_manager_workspace_run,
    resume_manager_run,
    sync_manager_exports,
)
from manager_sensei.workspace_contract import (
    RUN_MANIFEST_FILENAME,
    validate_capability_matrix,
    validate_checkpoint,
    validate_event,
)
from test_planner_orchestrator import CFG, ScriptedTransport, _arch, _delivery, _pm_brief, _request
from test_workspace_manager_binding import _ready_journal

REPO_ROOT = Path(__file__).resolve().parents[1]


def _cli_cmd() -> list[str]:
    override = os.environ.get("MANAGER_SENSEI_CLI")
    if override:
        return [override]
    return [sys.executable, "-m", "manager_sensei"]


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    if cwd is None:
        cwd = Path(args[args.index("--sensei-dir") + 1]).resolve().parent if "--sensei-dir" in args else REPO_ROOT
    return subprocess.run(
        [*_cli_cmd(), *args, "--json"],
        cwd=cwd, env=source_cli_env(installed=bool(os.environ.get("MANAGER_SENSEI_CLI"))),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _advice_artifact(req: dict[str, Any], stage_id: str, *, summary: str = "Check boundary invariants.") -> dict[str, Any]:
    return {
        "schema": ADVICE_OUTPUT_SCHEMA,
        "stage_id": stage_id,
        "source_requirement_sha256": source_requirement_digest(req),
        "summary": summary,
        "notes": ["Keep anchors.json schema strictly versioned."],
        "risks": ["Cross-module rename offsets may drift if unpinned."],
        "constraints": ["No writes outside src/evidence/."],
        "integration_considerations": ["Verify combined anchors + rename report check."],
        "questions": [],
        "limitations": ["Advisory only; no execution authority."],
    }


def _specialist_overlay(
    *,
    stage_id: str = "integration_specialist",
    before: str = "tech_lead",
    deliver_to: str = "tech_lead.advice",
    reads: list[str] | None = None,
    optional: bool = True,
    prompt_rel: str | None = None,
    route: dict[str, Any] | None = None,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "id": stage_id,
        "role": "Integration Specialist",
        "before": before,
        "kind": "advice/v1",
        "reads": reads
        or [
            "product.criteria",
            "architect.interfaces",
            "architect.integration_obligations",
            "architect.tradeoffs",
        ],
        "deliver_to": deliver_to,
        "optional": optional,
    }
    if prompt_rel is not None:
        spec["prompt"] = prompt_rel
    if route is not None:
        spec["route"] = route
    return {
        "schema": PERSONA_OVERLAY_SCHEMA,
        "recipe": DEFAULT_PLANNING_RECIPE_ID,
        "add": [spec],
    }


def _loopback_config(endpoint: str) -> dict[str, Any]:
    return {
        "schema": "sensei.manager.planner-config/1.0",
        "planner": {
            "default": {
                "provider": "local-ollama",
                "model": "test-default-model",
                "endpoint": endpoint,
                "allow_custom_endpoint": True,
                "timeout_seconds": 10,
            },
            "stages": {
                "product": {"model": "pm-model"},
                "architect": {"model": "arch-model"},
                "tech_lead": {"model": "tl-model"},
            },
            "limits": {
                "max_calls": 10,
                "max_request_bytes": 131072,
                "max_response_bytes": 131072,
                "max_total_bytes": 524288,
            },
        },
    }


class _LoopbackPlannerServer:
    """Thread-safe local Ollama-protocol stub server counting exact per-stage calls."""

    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self.response_bodies: list[bytes] = []
        self.counts: dict[str, int] = {}
        server = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8"))
                user_msg = next(m["content"] for m in body["messages"] if m["role"] == "user")
                envelope = json.loads(user_msg)["envelope"]
                stage = envelope["stage"]
                with server.lock:
                    server.calls.append({"stage": stage, "model": body.get("model"), "envelope": envelope})
                    server.counts[stage] = server.counts.get(stage, 0) + 1
                    idx = server.counts[stage] - 1
                    spec = server.responses[stage]
                    if callable(spec):
                        payload = spec(idx, envelope)
                    elif isinstance(spec, list):
                        payload = spec[min(idx, len(spec) - 1)]
                    else:
                        payload = spec
                resp_obj = {
                    "model": body.get("model") or "stub-model",
                    "message": {"content": json.dumps(payload)},
                    "prompt_eval_count": 12,
                    "eval_count": 34,
                }
                encoded = json.dumps(resp_obj).encode("utf-8")
                with server.lock:
                    server.response_bodies.append(encoded)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self.endpoint = f"http://127.0.0.1:{self.port}/api/chat"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_LoopbackPlannerServer":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def reset(self) -> None:
        with self.lock:
            self.calls.clear()
            self.counts.clear()


class WorkspacePlannerResumeTests(NativePlannerFixtureCase):
    def test_capabilities_includes_dynamic_persona_stage(self) -> None:
        caps = manager_workspace_capabilities()
        validate_capability_matrix(caps)
        stage_ids = [s["stage_id"] for s in caps["stages"]]
        self.assertIn("planner:<persona_id>", stage_ids)
        for sid in ("planner:product", "planner:architect", "planner:tech_lead", "planner:<persona_id>", "planner:compile"):
            self.assertIn(sid, stage_ids)

    def test_cli_resume_partial_builtin_draft_and_zero_call_replay(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "ws"
            req = _request()
            brief = _pm_brief(req)
            arch = _arch(req, brief)
            deliv = _delivery(req, arch)

            with _LoopbackPlannerServer({"product": brief, "architect": arch, "tech_lead": deliv}) as srv:
                cfg = _loopback_config(srv.endpoint)
                cfg_path = base / "planner.json"
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

                # Build a held/partial draft after product runs (1 call).
                brief_held = copy.deepcopy(brief)
                brief_held["unresolved_questions"] = [
                    {
                        "question_id": "Q-PM-1",
                        "requirement_ids": ["R1"],
                        "kind": "business",
                        "question": "Should anchors preserve blank lines?",
                        "decision_owner": "owner",
                    }
                ]
                res_partial, code_p = run_model_planner(
                    req,
                    planner_config=cfg,
                    trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                    transport=ScriptedTransport([brief_held]),
                )
                self.assertEqual(code_p, 3)
                self.assertEqual(res_partial["receipt"]["held_at_stage"], "product")

                bound = bind_manager_run(
                    ws_root,
                    repository_id=req["repository"],
                    native_run_id="builtin-partial-cli",
                    planner_draft=res_partial["draft"],
                    planner_receipt=res_partial["receipt"],
                    planner_source_request=req,
                )
                ns = bound["run_namespace"]
                rdir = Path(bound["run_dir"])
                ckpt_dir = rdir / "checkpoints"

                # Every builtin stage + compile has its own validated checkpoint file.
                for st_name in ("product", "architect", "tech_lead", "compile"):
                    cpath = ckpt_dir / f"planner_{st_name}.rev1.checkpoint.json"
                    self.assertTrue(cpath.exists(), f"Missing {cpath.name}")
                    validate_checkpoint(json.loads(cpath.read_text(encoding="utf-8")), run_dir=rdir, verify_bytes=True)

                p_insp = _run_cli("workspace", "inspect", "--sensei-dir", str(ws_root), "--run-namespace", ns, "--stage-id", "planner:product")
                self.assertEqual(p_insp.returncode, 0, p_insp.stdout + p_insp.stderr)
                self.assertEqual(json.loads(p_insp.stdout)["data"]["checkpoints"][0]["next_safe_action"], "hold")

                a_insp = _run_cli("workspace", "inspect", "--sensei-dir", str(ws_root), "--run-namespace", ns, "--stage-id", "planner:architect")
                self.assertEqual(a_insp.returncode, 0, a_insp.stdout + a_insp.stderr)
                self.assertEqual(json.loads(a_insp.stdout)["data"]["checkpoints"][0]["execution_state"], "not_started")
                self.assertEqual(json.loads(a_insp.stdout)["data"]["checkpoints"][0]["next_safe_action"], "resume")

                # Resume via public CLI omitting --planner-request (reuses immutable stored source_request_ref!).
                clr_path = base / "clarifications.json"
                clr_path.write_text(
                    json.dumps({
                        "answers": [
                            {
                                "question_id": "Q-PM-1",
                                "scope": "product",
                                "answer": "Preserve blank lines with empty hash markers.",
                                "owner": "owner",
                            }
                        ]
                    }),
                    encoding="utf-8",
                )
                r1 = _run_cli(
                    "workspace", "resume",
                    "--sensei-dir", str(ws_root),
                    "--run-namespace", ns,
                    "--planner-config", str(cfg_path),
                    "--clarifications", str(clr_path),
                )
                self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
                d1 = json.loads(r1.stdout)["data"]
                self.assertEqual(d1["revision"], 2)
                self.assertEqual(d1["calls_made"], 3)
                self.assertEqual(srv.counts, {"product": 1, "architect": 1, "tech_lead": 1})
                self.assertEqual(d1["approvals_granted"], 0)
                self.assertIs(d1["delivery_authorized"], False)

                # Replay completed draft via CLI -> ZERO model calls & identical artifact digests.
                draft_sha_before = _file_sha256(ckpt_dir / PLANNER_DRAFT_FILENAME)
                rev_sha_before = _file_sha256(ckpt_dir / PLANNER_REVISION_FILENAME)
                events_sha_before = _file_sha256(rdir / "events" / "events.jsonl")
                compile_ckpt_before = _file_sha256(ckpt_dir / "planner_compile.rev2.checkpoint.json")
                srv.reset()

                r2 = _run_cli(
                    "workspace", "resume",
                    "--sensei-dir", str(ws_root),
                    "--run-namespace", ns,
                    "--planner-config", str(cfg_path),
                    "--clarifications", str(clr_path),
                )
                self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
                d2 = json.loads(r2.stdout)["data"]
                self.assertEqual(d2["calls_made"], 0)
                self.assertEqual(srv.calls, [])
                self.assertEqual(d2["revision"], 2)
                self.assertEqual(d2["effective_plan_digest"], d1["effective_plan_digest"])
                self.assertEqual(_file_sha256(ckpt_dir / PLANNER_DRAFT_FILENAME), draft_sha_before)
                self.assertEqual(_file_sha256(ckpt_dir / PLANNER_REVISION_FILENAME), rev_sha_before)
                self.assertEqual(_file_sha256(rdir / "events" / "events.jsonl"), events_sha_before)
                self.assertEqual(_file_sha256(ckpt_dir / "planner_compile.rev2.checkpoint.json"), compile_ckpt_before)

    def test_cli_resume_optional_advisory_persona_partial_and_prompt_invalidation(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "ws"
            ov_dir = base / "ov"
            (ov_dir / "prompts").mkdir(parents=True)
            prompt_file = ov_dir / "prompts" / "specialist.md"
            prompt_file.write_text("Review cross-boundary rename serialization v1.", encoding="utf-8")

            ov = _specialist_overlay(
                stage_id="integration_specialist",
                optional=True,
                prompt_rel="prompts/specialist.md",
                route={"model": "spec-model"},
            )
            ov_path = ov_dir / "overlay.json"
            ov_path.write_text(json.dumps(ov), encoding="utf-8")

            req = _request()
            brief = _pm_brief(req)
            arch = _arch(req, brief)
            adv_v1 = _advice_artifact(req, "integration_specialist", summary="Advice v1.")
            adv_v2 = _advice_artifact(req, "integration_specialist", summary="Advice v2 updated.")
            deliv = _delivery(req, arch)

            with _LoopbackPlannerServer({
                "product": brief,
                "architect": arch,
                "integration_specialist": adv_v1,
                "tech_lead": deliv,
            }) as srv:
                cfg = _loopback_config(srv.endpoint)
                cfg_path = base / "planner.json"
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

                # Produce partial run: product + architect completed, specialist + tech_lead interrupted.
                # Use a held architect draft to ensure run_model_planner emits overlay_sha256 & ordered_stages.
                arch_held = copy.deepcopy(arch)
                arch_held["behavior_impact_questions"] = [
                    {
                        "question_id": "Q-ARCH-1",
                        "criterion_ids": ["C-R1"],
                        "question": "Should rename edges use relative POSIX paths?",
                        "trade_off": "Changes anchors.json path format compatibility.",
                    }
                ]
                res_partial, code_p = run_model_planner(
                    req,
                    planner_config=cfg,
                    trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                    persona_overlay=ov_path,
                    transport=ScriptedTransport([brief, arch_held]),
                )
                self.assertEqual(code_p, 3)
                self.assertEqual(res_partial["receipt"]["ordered_stages"], ["product", "architect", "integration_specialist", "tech_lead"])

                # Bind partial draft with stored source_request_ref.
                bound = bind_manager_run(
                    ws_root,
                    repository_id=req["repository"],
                    native_run_id="persona-partial-cli",
                    planner_draft=res_partial["draft"],
                    planner_receipt=res_partial["receipt"],
                    planner_source_request=req,
                )
                ns = bound["run_namespace"]
                rdir = Path(bound["run_dir"])
                ckpt_dir = rdir / "checkpoints"

                # Verify rev1 wrote individual checkpoints for ALL 4 personas + compile.
                for st_name in ("product", "architect", "integration_specialist", "tech_lead", "compile"):
                    cpath = ckpt_dir / f"planner_{st_name}.rev1.checkpoint.json"
                    self.assertTrue(cpath.exists(), f"Missing {cpath.name}")
                    ckpt = validate_checkpoint(json.loads(cpath.read_text(encoding="utf-8")), run_dir=rdir, verify_bytes=True)
                    self.assertEqual(ckpt["stage_id"], f"planner:{st_name}")

                # Check specialist is pending/resume and architect is held.
                spec_rev1 = inspect_manager_run(ws_root, ns, stage_id="planner:integration_specialist", revision=1)
                self.assertEqual(len(spec_rev1["checkpoints"]), 1)
                self.assertEqual(spec_rev1["checkpoints"][0]["execution_state"], "not_started")
                self.assertEqual(spec_rev1["checkpoints"][0]["next_safe_action"], "resume")

                # Missing --persona-overlay fails closed cleanly.
                no_ov = _run_cli(
                    "workspace", "resume",
                    "--sensei-dir", str(ws_root),
                    "--run-namespace", ns,
                    "--planner-config", str(cfg_path),
                )
                self.assertEqual(no_ov.returncode, 2)
                self.assertEqual(json.loads(no_ov.stdout)["error"]["code"], "invalid_cli")
                self.assertEqual(srv.calls, [])

                # Supply owner clarification for Q-ARCH-1 -> product MUST NOT be called again!
                clr_path = base / "arch-clr.json"
                clr_path.write_text(
                    json.dumps({
                        "answers": [
                            {
                                "question_id": "Q-ARCH-1",
                                "scope": "architect",
                                "answer": "Use relative POSIX paths.",
                                "owner": "owner",
                            }
                        ]
                    }),
                    encoding="utf-8",
                )
                res_cli = _run_cli(
                    "workspace", "resume",
                    "--sensei-dir", str(ws_root),
                    "--run-namespace", ns,
                    "--planner-config", str(cfg_path),
                    "--persona-overlay", str(ov_path),
                    "--clarifications", str(clr_path),
                )
                self.assertEqual(res_cli.returncode, 0, res_cli.stdout + res_cli.stderr)
                data = json.loads(res_cli.stdout)["data"]
                self.assertEqual(data["revision"], 2)
                self.assertEqual(data["reused_stages"], ["product"])
                self.assertEqual(data["executed_stages"], ["architect", "integration_specialist", "tech_lead"])
                self.assertEqual(data["calls_made"], 3)
                self.assertEqual(srv.counts, {"architect": 1, "integration_specialist": 1, "tech_lead": 1})
                self.assertNotIn("product", srv.counts)

                # Inspect specialist checkpoint via CLI.
                spec_insp = _run_cli(
                    "workspace", "inspect",
                    "--sensei-dir", str(ws_root),
                    "--run-namespace", ns,
                    "--stage-id", "planner:integration_specialist",
                    "--revision", "2",
                )
                self.assertEqual(spec_insp.returncode, 0, spec_insp.stdout + spec_insp.stderr)
                spec_ckpts = json.loads(spec_insp.stdout)["data"]["checkpoints"]
                self.assertEqual(len(spec_ckpts), 1)
                self.assertEqual(spec_ckpts[0]["execution_state"], "completed")
                self.assertEqual(spec_ckpts[0]["next_safe_action"], "replay")
                self.assertEqual(len(spec_ckpts[0]["output_refs"]), 1)

                # Verify causal chain across all rev2 events.
                evs = [
                    validate_event(json.loads(line))
                    for line in (rdir / "events" / "events.jsonl").read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                rev2_evs = [e for e in evs if e["revision"] == 2]
                self.assertEqual(
                    [e["stage_id"] for e in rev2_evs],
                    [
                        "planner:product",
                        "planner:architect",
                        "planner:integration_specialist",
                        "planner:tech_lead",
                        "planner:compile",
                    ],
                )
                for i in range(1, len(rev2_evs)):
                    self.assertEqual(rev2_evs[i]["causal_parent_event_ids"], [rev2_evs[i - 1]["event_id"]])

                # Change ONLY optional specialist prompt -> ONLY integration_specialist + tech_lead re-run!
                srv.reset()
                srv.responses["integration_specialist"] = adv_v2
                prompt_file.write_text("Review cross-boundary rename serialization v2 (stricter).", encoding="utf-8")

                prompt_args = (
                    "workspace", "resume",
                    "--sensei-dir", str(ws_root),
                    "--run-namespace", ns,
                    "--planner-config", str(cfg_path),
                    "--persona-overlay", str(ov_path),
                    "--clarifications", str(clr_path),
                )
                held = _run_cli(*prompt_args)
                self.assertEqual(held.returncode, 3, held.stdout + held.stderr)
                self.assertEqual(json.loads(held.stdout)["error"]["code"], "planner_replay_context_changed")
                self.assertEqual(srv.calls, [])
                res_prompt = _run_cli(*prompt_args, "--replan-changed-stages")
                self.assertEqual(res_prompt.returncode, 0, res_prompt.stdout + res_prompt.stderr)
                d_prompt = json.loads(res_prompt.stdout)["data"]
                self.assertEqual(d_prompt["revision"], 3)
                self.assertEqual(d_prompt["reused_stages"], ["product", "architect"])
                self.assertEqual(d_prompt["executed_stages"], ["integration_specialist", "tech_lead"])
                self.assertEqual(srv.counts, {"integration_specialist": 1, "tech_lead": 1})

                # Replay rev3 -> ZERO calls!
                srv.reset()
                res_rep = _run_cli(
                    "workspace", "resume",
                    "--sensei-dir", str(ws_root),
                    "--run-namespace", ns,
                    "--planner-config", str(cfg_path),
                    "--persona-overlay", str(ov_path),
                    "--clarifications", str(clr_path),
                )
                self.assertEqual(res_rep.returncode, 0, res_rep.stdout + res_rep.stderr)
                self.assertEqual(json.loads(res_rep.stdout)["data"]["calls_made"], 0)
                self.assertEqual(srv.calls, [])

                # Changing owner answer for Q-ARCH-1 -> product still reused, architect + downstream re-run.
                srv.reset()
                clr_path.write_text(
                    json.dumps({
                        "answers": [
                            {
                                "question_id": "Q-ARCH-1",
                                "scope": "architect",
                                "answer": "Use normalized relative POSIX paths with no leading dot-slash.",
                                "owner": "owner",
                            }
                        ]
                    }),
                    encoding="utf-8",
                )
                res_ans = _run_cli(
                    "workspace", "resume",
                    "--sensei-dir", str(ws_root),
                    "--run-namespace", ns,
                    "--planner-config", str(cfg_path),
                    "--persona-overlay", str(ov_path),
                    "--clarifications", str(clr_path),
                )
                self.assertEqual(res_ans.returncode, 0, res_ans.stdout + res_ans.stderr)
                d_ans = json.loads(res_ans.stdout)["data"]
                self.assertEqual(d_ans["revision"], 4)
                self.assertEqual(d_ans["reused_stages"], ["product"])
                self.assertEqual(d_ans["executed_stages"], ["architect", "integration_specialist", "tech_lead"])
                self.assertEqual(srv.counts, {"architect": 1, "integration_specialist": 1, "tech_lead": 1})

    def test_optional_skipped_and_effective_recipe_absent_persona_checkpoints(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "ws"
            req = _request()
            brief = _pm_brief(req)
            arch = _arch(req, brief)
            deliv = _delivery(req, arch)
            ov = _specialist_overlay(stage_id="opt_reviewer", optional=True)
            cfg = copy.deepcopy(CFG)
            cfg["limits"] = {"max_calls": 10}

            # Optional specialist returns malformed JSON twice -> skipped cleanly, still gets its own checkpoint!
            res_skip, code_skip = run_model_planner(
                req,
                planner_config=cfg,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                persona_overlay=ov,
                transport=ScriptedTransport([brief, arch, {"bad": True}, {"bad": True}, deliv]),
            )
            self.assertEqual(code_skip, 0)
            bound = bind_manager_run(
                ws_root,
                repository_id=req["repository"],
                native_run_id="opt-skip-run",
                planner_draft=res_skip["draft"],
                planner_receipt=res_skip["receipt"],
                planner_source_request=req,
            )
            ns = bound["run_namespace"]
            insp_opt = inspect_manager_run(ws_root, ns, stage_id="planner:opt_reviewer")
            self.assertEqual(len(insp_opt["checkpoints"]), 1)
            ckpt = insp_opt["checkpoints"][0]
            self.assertEqual(ckpt["execution_state"], "not_started")
            self.assertEqual(ckpt["effect_certainty"], "not_sent")
            self.assertEqual(ckpt["acknowledgment_state"], "not_sent")
            self.assertEqual(ckpt["next_safe_action"], "inspect")
            self.assertIn("unsupported_schema", ckpt["redacted_reason"])

            # Verify effective_recipe.stages ordering with optional-absent persona (no receipt entry).
            draft_recipe = copy.deepcopy(res_skip["draft"])
            draft_recipe.pop("ordered_stages", None)
            draft_recipe["effective_recipe"] = {
                "stages": [
                    {"stage_id": "product", "optional": False},
                    {"stage_id": "architect", "optional": False},
                    {"stage_id": "optional_absent_advisor", "optional": True},
                    {"stage_id": "tech_lead", "optional": False},
                ]
            }
            bound2 = bind_manager_run(
                ws_root,
                repository_id=req["repository"],
                native_run_id="recipe-absent-run",
                planner_draft=draft_recipe,
                planner_source_request=req,
            )
            insp_abs = inspect_manager_run(ws_root, bound2["run_namespace"], stage_id="planner:optional_absent_advisor")
            self.assertEqual(len(insp_abs["checkpoints"]), 1)
            self.assertEqual(insp_abs["checkpoints"][0]["execution_state"], "not_started")
            self.assertEqual(insp_abs["checkpoints"][0]["next_safe_action"], "inspect")
            self.assertIn("absent", insp_abs["checkpoints"][0]["redacted_reason"])
            synced = sync_manager_exports(ws_root, bound2["run_namespace"])
            self.assertEqual(
                synced["effect_counts"]["configured_stages"],
                ["product", "architect", "optional_absent_advisor", "tech_lead"],
            )

    def test_interrupted_resume_persists_new_clarification_hold_without_repeat_calls(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "ws"
            req = _request()
            brief = _pm_brief(req)
            arch_held = _arch(req, brief)
            arch_held["behavior_impact_questions"] = [
                {
                    "question_id": "Q-A-HOLD",
                    "criterion_ids": ["C-R1"],
                    "question": "Use strict schema version pinning?",
                    "trade_off": "Affects anchors.json compatibility vs flexibility.",
                }
            ]
            arch_ok = _arch(req, brief)
            deliv = _delivery(req, arch_ok)

            # Bind a synthetic interrupted draft with ONLY product completed.
            partial_draft = {
                "schema": PLANNER_DRAFT_SCHEMA,
                "source_requirement_sha256": source_requirement_digest(req),
                "stage_order": ["product", "architect", "tech_lead"],
                "stages": {
                    "product": {
                        "artifact": brief,
                        "artifact_sha256": sha(brief),
                        "input_digest": sha(req),  # overwritten below via run_model_planner
                        "route": {"provider": "local-ollama", "model": "pm-model"},
                        "method_selection_sha256": sha({"selected": [], "omitted": []}),
                    }
                },
                "compiled_plan": None,
                "effective_plan_digest": None,
            }
            # Get authentic product stage record with real input_digest.
            res_p, _ = run_model_planner(
                req,
                planner_config=CFG,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                transport=ScriptedTransport([brief, arch_held]),
            )
            partial_draft["stages"]["product"] = res_p["draft"]["stages"]["product"]

            bound = bind_manager_run(
                ws_root,
                repository_id=req["repository"],
                native_run_id="interrupted-to-hold",
                planner_draft=partial_draft,
                planner_source_request=req,
            )
            ns = bound["run_namespace"]

            # Resume 1: product reused (0 calls), architect runs (1 call) and holds on Q-A-HOLD!
            t1 = ScriptedTransport([arch_held])
            r1 = resume_manager_run(
                ws_root,
                ns,
                planner_config=CFG,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                transport=t1,
            )
            self.assertEqual(r1["status"], "held")
            self.assertEqual(r1["next_safe_action"], "hold")
            self.assertEqual(r1["revision"], 2)
            self.assertEqual(r1["reused_stages"], ["product"])
            self.assertEqual(r1["executed_stages"], ["architect"])
            self.assertEqual([c["route"].stage for c in t1.calls], ["architect"])

            # Resume 2: answer Q-A-HOLD -> product reused, architect + tech_lead run!
            t2 = ScriptedTransport([arch_ok, deliv])
            r2 = resume_manager_run(
                ws_root,
                ns,
                planner_config=CFG,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                clarifications={"answers": [{"question_id": "Q-A-HOLD", "answer": "Pin schema v1."}]},
                transport=t2,
            )
            self.assertEqual(r2["status"], "ok")
            self.assertEqual(r2["revision"], 3)
            self.assertEqual(r2["reused_stages"], ["product"])
            self.assertEqual(r2["executed_stages"], ["architect", "tech_lead"])
            self.assertEqual([c["route"].stage for c in t2.calls], ["architect", "tech_lead"])

    def test_negative_controls_cli_and_adapter(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "ws"
            req = _request()
            brief = _pm_brief(req)
            arch = _arch(req, brief)
            deliv = _delivery(req, arch)
            res_ok, code_ok = run_model_planner(
                req,
                planner_config=CFG,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                transport=ScriptedTransport([brief, arch, deliv]),
            )
            self.assertEqual(code_ok, 0)
            bound = bind_manager_run(
                ws_root,
                repository_id=req["repository"],
                native_run_id="neg-planner-run",
                planner_draft=res_ok["draft"],
                planner_receipt=res_ok["receipt"],
                planner_source_request=req,
            )
            ns = bound["run_namespace"]
            rdir = Path(bound["run_dir"])
            cfg_path = base / "cfg.json"
            cfg_path.write_text(json.dumps(CFG), encoding="utf-8")
            req_path = base / "req.json"
            req_path.write_text(json.dumps(req), encoding="utf-8")
            clr_path = base / "clr.json"
            clr_path.write_text(json.dumps({"answers": []}), encoding="utf-8")

            # 1. The native file is optional, but no configured route must fail closed.
            miss_cfg = _run_cli("workspace", "resume", "--sensei-dir", str(ws_root), "--run-namespace", ns)
            self.assertEqual(miss_cfg.returncode, 3, miss_cfg.stdout + miss_cfg.stderr)
            self.assertEqual(json.loads(miss_cfg.stdout)["error"]["code"], "unavailable_route")

            # 2. --handoff-id combined with planner flags refused (stage_mismatch).
            ov_neg_path = base / "neg-overlay.json"
            ov_neg_path.write_text(json.dumps(_specialist_overlay(stage_id="neg_advisor", optional=True)), encoding="utf-8")
            for extra in (
                ("--planner-config", str(cfg_path)),
                ("--planner-request", str(req_path)),
                ("--clarifications", str(clr_path)),
                ("--persona-overlay", str(ov_neg_path)),
                ("--replan-changed-stages",),
            ):
                comb = _run_cli(
                    "workspace", "resume",
                    "--sensei-dir", str(ws_root),
                    "--run-namespace", ns,
                    "--handoff-id", "H-fake",
                    *extra,
                )
                self.assertEqual(comb.returncode, 3, comb.stdout + comb.stderr)
                self.assertEqual(json.loads(comb.stdout)["error"]["code"], "stage_mismatch")

            # 3. --planner-config / --planner-request / --clarifications / --persona-overlay on sqlite_v2 initiative journal refused.
            db_path = base / "init.sqlite"
            j, _seq, _eff = _ready_journal(db_path)
            j.close()
            init_bound = bind_manager_run(
                ws_root,
                repository_id="github:malsabbagh/notes-demo",
                native_run_id="init-neg-run",
                journal_path=db_path,
                adopt=True,
            )
            init_ns = init_bound["run_namespace"]
            for extra in (
                ("--planner-config", str(cfg_path)),
                ("--planner-request", str(req_path)),
                ("--clarifications", str(clr_path)),
                ("--persona-overlay", str(ov_neg_path)),
                ("--replan-changed-stages",),
            ):
                bad_init = _run_cli(
                    "workspace", "resume",
                    "--sensei-dir", str(ws_root),
                    "--run-namespace", init_ns,
                    *extra,
                )
                self.assertEqual(bad_init.returncode, 3, bad_init.stdout + bad_init.stderr)
                self.assertEqual(json.loads(bad_init.stdout)["error"]["code"], "stage_mismatch")

            # 4. Missing stored source_request_ref without --planner-request refused cleanly.
            bound_noreq = bind_manager_run(
                ws_root,
                repository_id=req["repository"],
                native_run_id="no-req-run",
                planner_draft=res_ok["draft"],
            )
            no_req = _run_cli(
                "workspace", "resume",
                "--sensei-dir", str(ws_root),
                "--run-namespace", bound_noreq["run_namespace"],
                "--planner-config", str(cfg_path),
            )
            self.assertEqual(no_req.returncode, 2)
            self.assertEqual(json.loads(no_req.stdout)["error"]["code"], "invalid_cli")

            # 5. Read-only replica refused (both inspect_only_replica and readonly_copy_cannot_write).
            arch_dir = base / "planner-arch"
            backup_manager_workspace_run(ws_root, ns, arch_dir, archive_id="planner-bk-1")
            ro_root = base / "ro-ws"
            restore_manager_workspace_run(arch_dir, ro_root, mode="read_only")
            ro_res = _run_cli(
                "workspace", "resume",
                "--sensei-dir", str(ro_root),
                "--run-namespace", ns,
                "--planner-config", str(cfg_path),
            )
            self.assertEqual(ro_res.returncode, 3)
            self.assertEqual(json.loads(ro_res.stdout)["error"]["code"], "inspect_only_replica")

            # Tampered read_only_replica claiming eligible_native_owner fails with readonly_copy_cannot_write.
            ro_man_path = ro_root / "manager-sensei" / "v1" / "runs" / ns / RUN_MANIFEST_FILENAME
            ro_man = json.loads(ro_man_path.read_text(encoding="utf-8"))
            ro_man["writer_eligibility"] = "eligible_native_owner"
            ro_man_path.write_text(json.dumps(ro_man), encoding="utf-8")
            ro_tampered = _run_cli(
                "workspace", "resume",
                "--sensei-dir", str(ro_root),
                "--run-namespace", ns,
                "--planner-config", str(cfg_path),
            )
            self.assertEqual(ro_tampered.returncode, 3)
            self.assertEqual(json.loads(ro_tampered.stdout)["error"]["code"], "readonly_copy_cannot_write")

            # 6. Corrupted checkpoint artifact blob refused.
            prod_ckpt = json.loads((rdir / "checkpoints" / "planner_product.rev1.checkpoint.json").read_text(encoding="utf-8"))
            blob_rel = prod_ckpt["output_refs"][0]["relative_path"]
            blob_path = rdir / blob_rel
            orig_bytes = blob_path.read_bytes()
            blob_path.write_bytes(b"CORRUPTED_CHECKPOINT_BLOB")
            corrupt_res = _run_cli(
                "workspace", "resume",
                "--sensei-dir", str(ws_root),
                "--run-namespace", ns,
                "--planner-config", str(cfg_path),
            )
            self.assertEqual(corrupt_res.returncode, 3)
            self.assertIn(
                json.loads(corrupt_res.stdout)["error"]["code"],
                {"artifact_digest_mismatch", "artifact_size_mismatch", "artifact_media_type_mismatch"},
            )
            blob_path.write_bytes(orig_bytes)

            # 7. Corrupted stored source_request_ref blob refused even if checkpoint blobs are intact.
            rev_meta = json.loads((rdir / "checkpoints" / PLANNER_REVISION_FILENAME).read_text(encoding="utf-8"))
            req_blob = rdir / "artifacts" / "sha256" / rev_meta["source_request_ref"]
            orig_req_bytes = req_blob.read_bytes()
            req_blob.write_bytes(b"TAMPERED_REQ")
            corrupt_req = _run_cli(
                "workspace", "resume",
                "--sensei-dir", str(ws_root),
                "--run-namespace", ns,
                "--planner-config", str(cfg_path),
            )
            self.assertEqual(corrupt_req.returncode, 3)
            self.assertEqual(json.loads(corrupt_req.stdout)["error"]["code"], "artifact_digest_mismatch")
            req_blob.write_bytes(orig_req_bytes)

    def test_reviewsensei_pr155_regression_findings(self) -> None:
        from unittest.mock import patch
        from manager_sensei import workspace_adapter

        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws_root = base / "ws"
            req = _request()
            brief = _pm_brief(req)
            arch = _arch(req, brief)
            deliv = _delivery(req, arch)

            # RS-68FF8F: _resolve_planner_stage_order merges all sources instead of breaking on first non-empty list.
            draft_partial_recipe = {
                "effective_recipe": {
                    "stages": [
                        {"stage_id": "product", "optional": False},
                        {"stage_id": "architect", "optional": False},
                        {"stage_id": "tech_lead", "optional": False},
                    ]
                },
                "stages": {},
            }
            configured = [
                {"stage_id": "product", "optional": False},
                {"stage_id": "architect", "optional": False},
                {"stage_id": "added_optional_advisor", "optional": True},
                {"stage_id": "tech_lead", "optional": False},
            ]
            merged_order, merged_meta, _ = workspace_adapter._resolve_planner_stage_order(
                draft_partial_recipe,
                configured_stages=configured,
            )
            self.assertEqual(
                merged_order,
                ["product", "architect", "added_optional_advisor", "tech_lead"],
            )
            self.assertIs(merged_meta["added_optional_advisor"]["optional"], True)

            # RS-E6798F: removed held_at_stage in an older receipt must not create a phantom checkpoint.
            old_receipt = {
                "status": "needs_owner_clarification",
                "held_at_stage": "removed_advisor",
                "stage_receipts": [],
            }
            gated_order, _, _ = workspace_adapter._resolve_planner_stage_order(
                draft_partial_recipe,
                receipt=old_receipt,
                configured_stages=[
                    {"stage_id": "product", "optional": False},
                    {"stage_id": "architect", "optional": False},
                    {"stage_id": "tech_lead", "optional": False},
                ],
            )
            self.assertNotIn("removed_advisor", gated_order)
            self.assertEqual(gated_order, ["product", "architect", "tech_lead"])

            # RS-5B13B5: executed_stages non-empty with draft=None fails closed without bumping revision or syncing.
            res_ok, code_ok = run_model_planner(
                req,
                planner_config=CFG,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                transport=ScriptedTransport([brief, arch, deliv]),
            )
            self.assertEqual(code_ok, 0)
            bound = bind_manager_run(
                ws_root,
                repository_id=req["repository"],
                native_run_id="rs-5b13b5-run",
                planner_draft=res_ok["draft"],
                planner_receipt=res_ok["receipt"],
                planner_source_request=req,
            )
            ns = bound["run_namespace"]
            rdir = Path(bound["run_dir"])
            rev_before = json.loads((rdir / "checkpoints" / PLANNER_REVISION_FILENAME).read_text(encoding="utf-8"))["revision"]
            with (
                patch.object(
                    workspace_adapter,
                    "run_model_planner",
                    return_value=({"draft": None, "receipt": {"executed_stages": ["architect"], "reused_stages": ["product"], "calls_made": 1}}, 3),
                ),
                patch.object(workspace_adapter, "sync_manager_exports", side_effect=AssertionError("sync must not run")) as sync_mock,
            ):
                with self.assertRaises(Refusal) as ctx_5b:
                    resume_manager_run(ws_root, ns, planner_config=CFG)
            self.assertEqual(ctx_5b.exception.code, "invalid_workspace_contract")
            sync_mock.assert_not_called()
            rev_after = json.loads((rdir / "checkpoints" / PLANNER_REVISION_FILENAME).read_text(encoding="utf-8"))["revision"]
            self.assertEqual(rev_after, rev_before)

            # RS-64F53A: valid-digest source_request_ref blob containing malformed JSON raises invalid_workspace_contract.
            bad_json_bytes = b"{not valid json"
            bad_sha = hashlib.sha256(bad_json_bytes).hexdigest()
            (rdir / "artifacts" / "sha256" / bad_sha).write_bytes(bad_json_bytes)
            with self.assertRaises(Refusal) as ctx_64:
                workspace_adapter._load_stored_planner_request(rdir, {"source_request_ref": bad_sha})
            self.assertEqual(ctx_64.exception.code, "invalid_workspace_contract")
            self.assertEqual(ctx_64.exception.exit_code, 3)

            # RS-8A4506: unchanged pending/skipped events are NOT re-emitted on a changed resume revision.
            arch_held = _arch(req, brief)
            arch_held["behavior_impact_questions"] = [
                {
                    "question_id": "Q-RS8A",
                    "criterion_ids": ["C-R1"],
                    "question": "Pin version?",
                    "trade_off": "Strictness vs flexibility.",
                }
            ]
            res_p, _ = run_model_planner(
                req,
                planner_config=CFG,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                transport=ScriptedTransport([brief, arch_held]),
            )
            partial_only_product = {
                "schema": PLANNER_DRAFT_SCHEMA,
                "source_requirement_sha256": source_requirement_digest(req),
                "stage_order": ["product", "architect", "tech_lead"],
                "stages": {"product": res_p["draft"]["stages"]["product"]},
                "compiled_plan": None,
                "effective_plan_digest": None,
            }
            bound_dedup = bind_manager_run(
                ws_root,
                repository_id=req["repository"],
                native_run_id="rs-8a4506-run",
                planner_draft=partial_only_product,
                planner_source_request=req,
            )
            dedup_ns = bound_dedup["run_namespace"]
            dedup_rdir = Path(bound_dedup["run_dir"])
            res_hold = resume_manager_run(
                ws_root,
                dedup_ns,
                planner_config=CFG,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                transport=ScriptedTransport([arch_held]),
            )
            self.assertEqual(res_hold["status"], "held")
            self.assertEqual(res_hold["revision"], 2)
            # rev2 checkpoint for pending tech_lead MUST still exist, while duplicate pending event MUST NOT be re-emitted.
            self.assertTrue((dedup_rdir / "checkpoints" / "planner_tech_lead.rev2.checkpoint.json").exists())
            all_evs = [
                json.loads(line)
                for line in (dedup_rdir / "events" / "events.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            tl_pending_evs = [e for e in all_evs if e["event_kind"] == "planner.tech_lead.pending.v1"]
            self.assertEqual(len(tl_pending_evs), 1, f"Duplicate pending events emitted: {tl_pending_evs}")

            # RS-1EDAC0 (Security): inline_prompts digest bound on revision; missing/mismatched/unrecorded refused.
            ov = _specialist_overlay(stage_id="sec_advisor", optional=False, prompt_rel="prompts/sec.md")
            inline_v1 = {"prompts/sec.md": "SECRET_INLINE_PROMPT_V1 verify boundary."}
            inline_v2 = {"prompts/sec.md": "SECRET_INLINE_PROMPT_V2 weakened."}
            cfg_inline = copy.deepcopy(CFG)
            cfg_inline["limits"] = {"max_calls": 10}
            adv = _advice_artifact(req, "sec_advisor", summary="Checked boundary.")
            res_inl, code_inl = run_model_planner(
                req,
                planner_config=cfg_inline,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                persona_overlay=ov,
                inline_prompts=inline_v1,
                transport=ScriptedTransport([brief, arch, adv, deliv]),
            )
            self.assertEqual(code_inl, 0)
            bound_inl = bind_manager_run(
                ws_root,
                repository_id=req["repository"],
                native_run_id="rs-1edac0-run",
                planner_draft=res_inl["draft"],
                planner_receipt=res_inl["receipt"],
                planner_source_request=req,
                inline_prompts=inline_v1,
            )
            inl_ns = bound_inl["run_namespace"]
            inl_rev_raw = (Path(bound_inl["run_dir"]) / "checkpoints" / PLANNER_REVISION_FILENAME).read_text(encoding="utf-8")
            self.assertNotIn("SECRET_INLINE_PROMPT_V1", inl_rev_raw)
            self.assertIn("inline_prompts_sha256", json.loads(inl_rev_raw))

            # Missing inline_prompts -> refused (invalid_cli).
            with self.assertRaises(Refusal) as ctx_miss_inl:
                resume_manager_run(
                    ws_root,
                    inl_ns,
                    planner_config=cfg_inline,
                    persona_overlay=ov,
                    transport=ScriptedTransport([]),
                )
            self.assertEqual(ctx_miss_inl.exception.code, "invalid_cli")

            # Swapped inline_prompts -> refused (stale_subject_ref).
            with self.assertRaises(Refusal) as ctx_swap_inl:
                resume_manager_run(
                    ws_root,
                    inl_ns,
                    planner_config=cfg_inline,
                    persona_overlay=ov,
                    inline_prompts=inline_v2,
                    transport=ScriptedTransport([]),
                )
            self.assertEqual(ctx_swap_inl.exception.code, "stale_subject_ref")

            # Matching inline_prompts -> zero-call replay succeeds.
            rep_inl = resume_manager_run(
                ws_root,
                inl_ns,
                planner_config=cfg_inline,
                persona_overlay=ov,
                inline_prompts=inline_v1,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                transport=ScriptedTransport([]),
            )
            self.assertEqual(rep_inl["calls_made"], 0)

            # Introducing inline_prompts onto a draft without inline_prompts_sha256 -> refused.
            with self.assertRaises(Refusal) as ctx_intro_inl:
                resume_manager_run(
                    ws_root,
                    ns,
                    planner_config=CFG,
                    inline_prompts=inline_v1,
                    transport=ScriptedTransport([]),
                )
            self.assertEqual(ctx_intro_inl.exception.code, "stale_subject_ref")

            # RS-6D8BC1 / RS-4032A1: explicit mismatched planner_request refused BEFORE calling run_model_planner.
            bad_req = copy.deepcopy(req)
            bad_req["goal"] = "DIFFERENT_GOAL_MUST_NOT_PASS"
            with patch.object(workspace_adapter, "run_model_planner", side_effect=AssertionError("must not call planner")):
                with self.assertRaises(Refusal) as ctx_bad_req:
                    resume_manager_run(
                        ws_root,
                        ns,
                        planner_request=bad_req,
                        planner_config=CFG,
                        transport=ScriptedTransport([]),
                    )
            self.assertEqual(ctx_bad_req.exception.code, "stale_subject_ref")
            self.assertEqual(ctx_bad_req.exception.exit_code, 3)

            # RS-6D8BC1 fallback when source_request_ref is absent: check source_requirement_sha256 against prior_draft.
            bound_no_ref = bind_manager_run(
                ws_root,
                repository_id=req["repository"],
                native_run_id="rs-6d8bc1-noref",
                planner_draft=res_ok["draft"],
            )
            bad_req_src = copy.deepcopy(req)
            bad_req_src["requirements"] = ["Totally different requirement text."]
            with patch.object(workspace_adapter, "run_model_planner", side_effect=AssertionError("must not call planner")):
                with self.assertRaises(Refusal) as ctx_bad_src:
                    resume_manager_run(
                        ws_root,
                        bound_no_ref["run_namespace"],
                        planner_request=bad_req_src,
                        planner_config=CFG,
                        transport=ScriptedTransport([]),
                    )
            self.assertEqual(ctx_bad_src.exception.code, "stale_subject_ref")

            # RS-3E26EA / RS-57E3D7 / RS-F91DC4: repeated/non-progressing hold with inline_prompts bound
            # must NOT bump revision or rewrite manifest/events/exports (using real sync_manager_exports).
            adv_held = _advice_artifact(req, "sec_advisor", summary="Need clarification.")
            adv_held["questions"] = [
                {
                    "question_id": "Q-SEC-HOLD",
                    "question": "Allow unsigned fallback?",
                    "impact": "Security boundary.",
                }
            ]
            res_inl_hold, code_ih = run_model_planner(
                req,
                planner_config=cfg_inline,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
                persona_overlay=ov,
                inline_prompts=inline_v1,
                transport=ScriptedTransport([brief, arch, adv_held]),
            )
            self.assertEqual(code_ih, 3)
            bound_ih = bind_manager_run(
                ws_root,
                repository_id=req["repository"],
                native_run_id="rs-3e26ea-inl-hold",
                planner_draft=res_inl_hold["draft"],
                planner_receipt=res_inl_hold["receipt"],
                planner_source_request=req,
                inline_prompts=inline_v1,
            )
            ih_ns = bound_ih["run_namespace"]
            ih_rdir = Path(bound_ih["run_dir"])
            ih_rev_before = json.loads((ih_rdir / "checkpoints" / PLANNER_REVISION_FILENAME).read_text(encoding="utf-8"))["revision"]
            ih_events_before = _file_sha256(ih_rdir / "events" / "events.jsonl")
            ih_man_before = _file_sha256(ih_rdir / RUN_MANIFEST_FILENAME)
            ih_draft_before = _file_sha256(ih_rdir / "checkpoints" / PLANNER_DRAFT_FILENAME)
            with patch.object(
                workspace_adapter,
                "run_model_planner",
                return_value=(
                    {
                        "draft": copy.deepcopy(res_inl_hold["draft"]),
                        "receipt": {
                            "status": "needs_owner_clarification",
                            "held_at_stage": "sec_advisor",
                            "executed_stages": ["sec_advisor"],
                            "reused_stages": ["product", "architect"],
                            "calls_made": 1,
                        },
                    },
                    3,
                ),
            ):
                rep_hold = resume_manager_run(
                    ws_root,
                    ih_ns,
                    planner_config=cfg_inline,
                    persona_overlay=ov,
                    inline_prompts=inline_v1,
                )
            self.assertEqual(rep_hold["status"], "held")
            self.assertEqual(rep_hold["revision"], ih_rev_before)
            self.assertEqual(rep_hold["previous_revision"], ih_rev_before)
            self.assertEqual(_file_sha256(ih_rdir / "events" / "events.jsonl"), ih_events_before)
            self.assertEqual(_file_sha256(ih_rdir / RUN_MANIFEST_FILENAME), ih_man_before)
            self.assertEqual(_file_sha256(ih_rdir / "checkpoints" / PLANNER_DRAFT_FILENAME), ih_draft_before)
            # Real sync_manager_exports stays on the exact prior revision.
            synced_ih = sync_manager_exports(ws_root, ih_ns)
            self.assertEqual(synced_ih["manifest"]["admitted_revision"], ih_rev_before)

            # RS-BB976E: artifact-less held stage transitioning pending -> held counts as progress and persists.
            bound_p2h = bind_manager_run(
                ws_root,
                repository_id=req["repository"],
                native_run_id="rs-bb976e-pending-to-held",
                planner_draft=partial_only_product,
                planner_source_request=req,
            )
            p2h_ns = bound_p2h["run_namespace"]
            p2h_rdir = Path(bound_p2h["run_dir"])
            with patch.object(
                workspace_adapter,
                "run_model_planner",
                return_value=(
                    {
                        "draft": copy.deepcopy(partial_only_product),
                        "receipt": {
                            "status": "needs_owner_clarification",
                            "held_at_stage": "architect",
                            "executed_stages": ["architect"],
                            "reused_stages": ["product"],
                            "calls_made": 1,
                            "stage_receipts": [],
                        },
                    },
                    3,
                ),
            ):
                prog_hold = resume_manager_run(
                    ws_root,
                    p2h_ns,
                    planner_config=CFG,
                )
            self.assertEqual(prog_hold["status"], "held")
            self.assertEqual(prog_hold["revision"], 2)
            arch_rev2 = json.loads((p2h_rdir / "checkpoints" / "planner_architect.rev2.checkpoint.json").read_text(encoding="utf-8"))
            self.assertEqual(arch_rev2["execution_state"], "unknown")
            self.assertEqual(arch_rev2["next_safe_action"], "hold")

            # RS-171239: corrupt/stale historical rev1 checkpoint does NOT abort read-only sync at rev2.
            old_rev1_ckpt = p2h_rdir / "checkpoints" / "planner_product.rev1.checkpoint.json"
            old_rev1_ckpt.write_bytes(b"{corrupt-historical-rev1")
            synced_cur = sync_manager_exports(ws_root, p2h_ns)
            self.assertTrue(all(".rev2." in name for name in synced_cur["effect_counts"]["checkpoint_files"]))

            # RS-5A1455: rollback manifest, events, revision, and new checkpoint files when sync fails.
            rb_rev_before = (p2h_rdir / "checkpoints" / PLANNER_REVISION_FILENAME).read_bytes()
            rb_man_before = (p2h_rdir / RUN_MANIFEST_FILENAME).read_bytes()
            rb_ev_before = (p2h_rdir / "events" / "events.jsonl").read_bytes()
            with (
                patch.object(workspace_adapter, "sync_manager_exports", side_effect=RuntimeError("boom")),
                self.assertRaisesRegex(RuntimeError, "boom"),
            ):
                workspace_adapter._persist_planner_resume(
                    ws_root,
                    p2h_rdir,
                    workspace_id=bound_p2h["workspace_id"],
                    run_namespace=p2h_ns,
                    manifest=copy.deepcopy(json.loads(rb_man_before.decode("utf-8"))),
                    new_rev=3,
                    prior_rev=2,
                    draft=res_ok["draft"],
                    receipt=res_ok["receipt"],
                    planner_request=req,
                    clarifications=None,
                    configured_stages=None,
                )
            self.assertEqual((p2h_rdir / "checkpoints" / PLANNER_REVISION_FILENAME).read_bytes(), rb_rev_before)
            self.assertEqual((p2h_rdir / RUN_MANIFEST_FILENAME).read_bytes(), rb_man_before)
            self.assertEqual((p2h_rdir / "events" / "events.jsonl").read_bytes(), rb_ev_before)
            self.assertEqual(list((p2h_rdir / "checkpoints").glob("planner_*.rev3.checkpoint.json")), [])

            # RS-C60F52: bind_manager_run refuses draft carrying inline_prompts_sha256 / inline_prompts_used without inline_prompts.
            flagged_draft = copy.deepcopy(res_inl["draft"])
            flagged_draft["inline_prompts_used"] = True
            with self.assertRaises(Refusal) as ctx_flag:
                bind_manager_run(
                    ws_root,
                    repository_id=req["repository"],
                    native_run_id="rs-c60f52-flag",
                    planner_draft=flagged_draft,
                    planner_source_request=req,
                )
            self.assertEqual(ctx_flag.exception.code, "invalid_cli")

            dig_draft = copy.deepcopy(res_inl["draft"])
            dig_draft["inline_prompts_sha256"] = "a" * 64
            with self.assertRaises(Refusal) as ctx_dig_miss:
                bind_manager_run(
                    ws_root,
                    repository_id=req["repository"],
                    native_run_id="rs-c60f52-dig-miss",
                    planner_draft=dig_draft,
                    planner_source_request=req,
                )
            self.assertEqual(ctx_dig_miss.exception.code, "invalid_cli")
            with self.assertRaises(Refusal) as ctx_dig_bad:
                bind_manager_run(
                    ws_root,
                    repository_id=req["repository"],
                    native_run_id="rs-c60f52-dig-bad",
                    planner_draft=dig_draft,
                    planner_source_request=req,
                    inline_prompts=inline_v1,
                )
            self.assertEqual(ctx_dig_bad.exception.code, "stale_subject_ref")

            # RS-5A59D3: effective_recipe.stages order wins when receipt.ordered_stages disagrees;
            # configured_stages fills missing optional personas in topological position.
            disagree_draft = {
                "effective_recipe": {
                    "stages": [
                        {"stage_id": "product", "optional": False},
                        {"stage_id": "alpha", "optional": False},
                        {"stage_id": "architect", "optional": False},
                        {"stage_id": "tech_lead", "optional": False},
                    ]
                },
                "stages": {},
            }
            disagree_receipt = {"ordered_stages": ["product", "architect", "alpha", "tech_lead"]}
            disagree_cfg = [
                {"stage_id": "product", "optional": False},
                {"stage_id": "architect", "optional": False},
                {"stage_id": "beta_opt", "optional": True},
                {"stage_id": "tech_lead", "optional": False},
            ]
            prec_order, prec_meta, _ = workspace_adapter._resolve_planner_stage_order(
                disagree_draft,
                receipt=disagree_receipt,
                configured_stages=disagree_cfg,
            )
            self.assertEqual(prec_order, ["product", "alpha", "architect", "beta_opt", "tech_lead"])
            self.assertIs(prec_meta["beta_opt"]["optional"], True)

            # RS-0CF520 & RS-08A94A: overlay A bound -> resume with overlay B (or overlay on non-overlay draft)
            # fails closed with stale_subject_ref and 0 model calls.
            ov_b = _specialist_overlay(stage_id="other_advisor", optional=True)
            with patch.object(workspace_adapter, "run_model_planner", side_effect=AssertionError("must not call planner")):
                with self.assertRaises(Refusal) as ctx_ov_swap:
                    resume_manager_run(
                        ws_root,
                        inl_ns,
                        planner_config=cfg_inline,
                        persona_overlay=ov_b,
                        inline_prompts=inline_v1,
                    )
            self.assertEqual(ctx_ov_swap.exception.code, "stale_subject_ref")
            with patch.object(workspace_adapter, "run_model_planner", side_effect=AssertionError("must not call planner")):
                with self.assertRaises(Refusal) as ctx_ov_intro:
                    resume_manager_run(
                        ws_root,
                        ns,
                        planner_config=CFG,
                        persona_overlay=ov_b,
                    )
            self.assertEqual(ctx_ov_intro.exception.code, "stale_subject_ref")

            # RS-7EC89C: empty inline_prompts={} rejected cleanly with invalid_cli.
            with self.assertRaises(Refusal) as ctx_empty_inl:
                resume_manager_run(
                    ws_root,
                    ns,
                    planner_config=CFG,
                    inline_prompts={},
                )
            self.assertEqual(ctx_empty_inl.exception.code, "invalid_cli")

            # RS-0E00E5: _planner_draft_progressed detects stage status/reason change without artifact digest change.
            base_d = {"stages": {"architect": {"status": "pending"}}, "effective_plan_digest": None}
            held_d = {"stages": {"architect": {"status": "held", "reason": "needs_input"}}, "effective_plan_digest": None}
            self.assertTrue(workspace_adapter._planner_draft_progressed(base_d, held_d))
            self.assertFalse(workspace_adapter._planner_draft_progressed(held_d, copy.deepcopy(held_d)))

            # RS-4CCE61 / RS-EF40B7: same-revision overwrite rollback restores existing revN checkpoint AND status/.
            same_rev_ckpt = p2h_rdir / "checkpoints" / "planner_product.rev2.checkpoint.json"
            same_rev_before = same_rev_ckpt.read_bytes()
            status_file = p2h_rdir / "status" / "derived-status.json"
            status_before = status_file.read_bytes()
            with (
                patch.object(workspace_adapter, "sync_manager_exports", side_effect=RuntimeError("sync-fail")),
                self.assertRaisesRegex(RuntimeError, "sync-fail"),
            ):
                workspace_adapter._persist_planner_resume(
                    ws_root,
                    p2h_rdir,
                    workspace_id=bound_p2h["workspace_id"],
                    run_namespace=p2h_ns,
                    manifest=copy.deepcopy(json.loads(rb_man_before.decode("utf-8"))),
                    new_rev=2,
                    prior_rev=2,
                    draft=res_ok["draft"],
                    receipt=res_ok["receipt"],
                    planner_request=req,
                    clarifications=None,
                    configured_stages=None,
                )
            self.assertEqual(same_rev_ckpt.read_bytes(), same_rev_before)
            self.assertEqual(status_file.read_bytes(), status_before)

            # RS-17FC9B / RS-6B386B: real sync_manager_exports fails closed on a corrupt CURRENT-revision checkpoint.
            orig_cur_bytes = same_rev_ckpt.read_bytes()
            same_rev_ckpt.write_bytes(b"{corrupt-current-rev2")
            with self.assertRaises(Refusal):
                sync_manager_exports(ws_root, p2h_ns)
            same_rev_ckpt.write_bytes(orig_cur_bytes)

            # RS-CB942F: _write_planner_draft_artifacts is NEVER called when should_persist is False.
            with patch.object(
                workspace_adapter,
                "run_model_planner",
                return_value=(
                    {
                        "draft": copy.deepcopy(res_inl_hold["draft"]),
                        "receipt": {
                            "status": "needs_owner_clarification",
                            "held_at_stage": "sec_advisor",
                            "executed_stages": ["sec_advisor"],
                            "reused_stages": ["product", "architect"],
                            "calls_made": 1,
                        },
                    },
                    3,
                ),
            ), patch.object(
                workspace_adapter,
                "_write_planner_draft_artifacts",
                side_effect=AssertionError("must not write artifacts on repeated hold"),
            ) as write_mock:
                rep_no_write = resume_manager_run(
                    ws_root,
                    ih_ns,
                    planner_config=cfg_inline,
                    persona_overlay=ov,
                    inline_prompts=inline_v1,
                )
            write_mock.assert_not_called()
            self.assertEqual(rep_no_write["revision"], ih_rev_before)
            self.assertEqual(rep_no_write["previous_revision"], ih_rev_before)


if __name__ == "__main__":
    unittest.main()
