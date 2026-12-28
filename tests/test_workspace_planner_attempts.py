"""Crash two real planner processes against one independent counting transport."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from native_planner_fixture import NativePlannerFixtureCase

from manager_sensei.core import Refusal
from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.workspace_adapter import (
    bind_manager_run, inspect_manager_run, backup_manager_workspace_run,
    restore_manager_workspace_run,
)
from test_planner_orchestrator import CFG, ScriptedTransport, _arch, _delivery, _pm_brief, _request
from test_workspace_planner_resume import (
    _LoopbackPlannerServer, _advice_artifact, _loopback_config, _specialist_overlay,
)

ROOT = Path(__file__).resolve().parents[1]
_DRIVER = r"""
import os
import sys
from pathlib import Path
mode, source, target, repair_limit = sys.argv[1:5]
stage, _, attempt = target.partition(":")
attempt = attempt or "1"
if source != "-":
    sys.path.insert(0, source)
sys.argv = ["manager-sensei", *sys.argv[5:]]
from manager_sensei.cli import main
from manager_sensei import workspace_adapter, workspace_planner_journal as native
# Exercise the library's configurable repair limit without changing the public CLI's
# default or adding a test-only production flag.
if repair_limit:
    planner = workspace_adapter.run_model_planner
    def with_repair_limit(*args, **kwargs):
        return planner(*args, max_repairs_per_stage=int(repair_limit), **kwargs)
    workspace_adapter.run_model_planner = with_repair_limit
from manager_sensei.planner_transport import HttpStageTransport
write = native._write
def write_and_crash(path, doc):
    latest = doc["attempts"].get(stage + ":" + attempt, {})
    if mode == "response_not_committed" and latest.get("state") == "completed":
        os._exit(73)
    write(path, doc)
    state = latest.get("state")
    if ((mode == "prepared" and state == "prepared")
            or (mode == "possible_before_send" and state == "possibly_sent")
            or (mode == "after_durable_result" and state == "completed")
            or (mode == "after_durable_rejection" and state == "rejected")
            or (mode == "after_projection_seal" and "publication" in doc)):
        os._exit(73)
native._write = write_and_crash
if mode == "before_reservation":
    invoke = native.PlannerAttemptJournal.invoke
    def crash_before_reservation(self, name, *args):
        if name == stage:
            os._exit(73)
        return invoke(self, name, *args)
    native.PlannerAttemptJournal.invoke = crash_before_reservation
if mode == "response_lost":
    original = HttpStageTransport.call
    def call(self, route, *args, **kwargs):
        resp = original(self, route, *args, **kwargs)
        if route.stage == stage:
            os._exit(73)
        return resp
    HttpStageTransport.call = call
if mode in ("after_draft_export", "after_event_export", "after_manifest_commit"):
    export_json = workspace_adapter._atomic_write_json
    export_bytes = workspace_adapter._atomic_write_bytes
    def json_then_exit(path, record):
        export_json(path, record)
        if ((mode == "after_draft_export" and path.name == "planner-draft.json")
           or (mode == "after_manifest_commit" and path.name == workspace_adapter.RUN_MANIFEST_FILENAME
               and record.get("admitted_revision") == 2)):
            os._exit(73)
    def bytes_then_exit(path, data):
        export_bytes(path, data)
        if mode == "after_event_export" and path.name == "events.jsonl":
            os._exit(73)
    workspace_adapter._atomic_write_json = json_then_exit
    workspace_adapter._atomic_write_bytes = bytes_then_exit
raise SystemExit(main())
"""


def _cli(*args: str, base: Path, mode="normal", stage="product", async_=False, repair_limit=None):
    installed = os.environ.get("MANAGER_SENSEI_CLI")
    if installed and mode == "normal" and repair_limit is None:
        command = [installed, *args, "--json"]
    else:
        python = str(Path(installed).with_name("python")) if installed else sys.executable
        command = [
            python, "-I", "-c", _DRIVER, mode, "-" if installed else str(ROOT), stage,
            "" if repair_limit is None else str(repair_limit), *args, "--json",
        ]
    if async_:
        return subprocess.Popen(command, cwd=base, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return subprocess.run(command, cwd=base, text=True, capture_output=True, timeout=25, check=False)


def _fixture(base: Path, endpoint: str, *, overlay=None, max_calls=None, max_request_bytes=None):
    req = _request()
    held_pm = copy.deepcopy(_pm_brief(req))
    held_pm["unresolved_questions"] = [{
        "question_id": "Q1", "requirement_ids": ["R1"], "kind": "business",
        "question": "Preserve blank lines?", "decision_owner": "owner",
    }]
    draft, code = run_model_planner(req, planner_config=CFG, transport=ScriptedTransport([held_pm]),
                                    persona_overlay=overlay)
    assert code == 3
    root = base / "ws"
    bound = bind_manager_run(
        root, repository_id=req["repository"], native_run_id="crash-planner-resume",
        planner_draft=draft["draft"], planner_receipt=draft["receipt"], planner_source_request=req,
    )
    config = base / "planner.json"
    cfg = _loopback_config(endpoint)
    if max_calls is not None:
        cfg["planner"]["limits"]["max_calls"] = max_calls
    if max_request_bytes is not None:
        cfg["planner"]["limits"]["max_request_bytes"] = max_request_bytes
    config.write_text(json.dumps(cfg))
    answers = base / "answers.json"
    answers.write_text(json.dumps({"answers": [{
        "question_id": "Q1", "scope": "product", "owner": "owner", "answer": "Yes",
    }]}))
    args = [
        "workspace", "resume", "--sensei-dir", str(root), "--run-namespace", bound["run_namespace"],
        "--planner-config", str(config), "--clarifications", str(answers),
        # The held draft used CFG. This recovery fixture deliberately switches
        # to the loopback endpoint, timeout and run budget.
        "--replan-changed-stages",
    ]
    if overlay:
        ov = base / "overlay.json"
        ov.write_text(json.dumps(overlay))
        args += ["--persona-overlay", str(ov)]
    return root, bound, args


def _responses():
    req = _request()
    pm = _pm_brief(req)
    arch = _arch(req, pm)
    return {"product": pm, "architect": arch, "tech_lead": _delivery(req, arch)}


class PlannerAttemptCrashTest(NativePlannerFixtureCase):
    def test_bind_cannot_discard_in_memory_usage(self):
        from manager_sensei.planner_contracts import PlannerBudget
        from manager_sensei.workspace_planner_journal import PlannerAttemptJournal

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "attempts.json"
            journal = PlannerAttemptJournal(path, binding={}, context_sha="context")
            budget = PlannerBudget(calls_used=1, bytes_sent=42, attempts=[{"stage": "product"}])
            with self.assertRaises(Refusal) as error:
                journal.bind_workflow("workflow", budget)
            self.assertEqual(error.exception.code, "planner_attempt_context_mismatch")
            self.assertEqual((budget.calls_used, budget.bytes_sent, budget.attempts),
                             (1, 42, [{"stage": "product"}]))
            self.assertFalse(path.exists())

    def test_complete_wire_evidence_survives_crash_before_outcome(self):
        import hashlib

        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(_responses()) as server:
            base = Path(tmp)
            _, bound, args = _fixture(base, server.endpoint)
            pending = _cli(*args, base=base, mode="response_not_committed")
            self.assertEqual(pending.returncode, 73, pending.stdout + pending.stderr)
            path = Path(bound["run_dir"]) / "checkpoints" / "planner-attempts.json"
            row = json.loads(path.read_text())["attempts"]["product:1"]
            self.assertEqual(row["state"], "possibly_sent")
            self.assertNotIn("artifact", row)
            [raw] = server.response_bodies
            digest = hashlib.sha256(raw).hexdigest()
            self.assertEqual(row["response_bytes"], len(raw))
            self.assertEqual(row["wire"]["response_bytes"], len(raw))
            self.assertEqual(row["wire"]["response_sha256"], digest)
            resumed = _cli(*args, base=base)
            self.assertEqual(resumed.returncode, 3, resumed.stdout + resumed.stderr)
            error = json.loads(resumed.stdout)["error"]
            self.assertEqual(error["code"], "planner_attempt_uncertain")
            budget = error["receipt"]["budget"]
            self.assertEqual(budget["bytes_received"], len(raw))
            self.assertEqual(budget["calls_used"], 1)
            [attempt] = budget["attempts"]
            self.assertEqual(attempt["response_sha256"], digest)
            self.assertEqual(attempt["response_bytes"], len(raw))
            self.assertEqual(server.counts, {"product": 1})

    def test_native_boundaries_after_hard_exit(self):
        for mode, expected_first, hold, expected_new in (
            ("before_reservation", {}, False, 3),
            ("prepared", {}, False, 3),
            ("possible_before_send", {}, True, 0),
            ("response_lost", {"product": 1}, True, 0),
            ("response_not_committed", {"product": 1}, True, 0),
            ("after_durable_result", {"product": 1}, False, 2),
            ("after_projection_seal", {"product": 1, "architect": 1, "tech_lead": 1}, False, 0),
            ("after_draft_export", {"product": 1, "architect": 1, "tech_lead": 1}, False, 0),
            ("after_event_export", {"product": 1, "architect": 1, "tech_lead": 1}, False, 0),
            ("after_manifest_commit", {"product": 1, "architect": 1, "tech_lead": 1}, False, 0),
        ):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp, _LoopbackPlannerServer(_responses()) as server:
                base = Path(tmp)
                root, b, args = _fixture(base, server.endpoint)
                pending = _cli(*args, base=base, mode=mode)
                self.assertEqual(pending.returncode, 73, pending.stdout + pending.stderr)
                self.assertEqual(server.counts, expected_first)
                before = inspect_manager_run(root, b["run_namespace"])
                if hold:
                    self.assertEqual(before["next_safe_action"], "hold")
                    self.assertEqual(before["effect_counts"]["planner_attempts_uncertain"], 1)
                for replay in (False, True):
                    proc = _cli(*args, base=base)
                    self.assertEqual(proc.returncode, 3 if hold else 0, proc.stdout + proc.stderr)
                    output = json.loads(proc.stdout)
                    if hold:
                        self.assertEqual(output["error"]["code"], "planner_attempt_uncertain")
                        self.assertEqual(server.counts, expected_first)
                    else:
                        self.assertEqual(output["data"]["calls_made"], 0 if replay else expected_new)
                        self.assertEqual(server.counts, {"product": 1, "architect": 1, "tech_lead": 1})
                        self.assertEqual(output["data"]["revision"], 2)
                        self.assertFalse(output["data"]["delivery_authorized"])
                        self.assertEqual(output["data"]["approvals_granted"], 0)
                        if not replay:
                            self.assertEqual(output["data"]["total_attempt_calls"], 3)
                events = [json.loads(line) for line in (Path(b["run_dir"]) / "events" / "events.jsonl").read_text().splitlines()]
                self.assertEqual(len(events), len({event["event_id"] for event in events}))
                self.assertEqual(max(e["revision"] for e in events), 1 if hold else 2)

    def test_architect_unknown_preserves_completed_product(self):
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(_responses()) as server:
            base = Path(tmp)
            root, bound, args = _fixture(base, server.endpoint)
            self.assertEqual(_cli(*args, base=base, mode="response_lost", stage="architect").returncode, 73)
            self.assertEqual(server.counts, {"product": 1, "architect": 1})
            for _ in range(2):
                proc = _cli(*args, base=base)
                self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
                self.assertEqual(json.loads(proc.stdout)["error"]["code"], "planner_attempt_uncertain")
                self.assertEqual(server.counts, {"product": 1, "architect": 1})
            inspected = inspect_manager_run(root, bound["run_namespace"])
            self.assertEqual(inspected["effect_counts"]["planner_attempts_completed"], 1)
            archive = base / "backup"
            backup_manager_workspace_run(root, bound["run_namespace"], archive, archive_id="planner-uncertain")
            restore_manager_workspace_run(archive, base / "read-only")
            with self.assertRaisesRegex(Refusal, "read-only restore"):
                restore_manager_workspace_run(archive, base / "writable", mode="writer_qualified", authority_ref="owner")

    def test_exact_repair_and_optional_persona_survive_process_exit(self):
        # A real, returned stage rejection is different from an unknown send.
        req = _request()
        for mode, crash_stage, overlay in (
            ("after_durable_rejection", "product", None),
            ("after_durable_result", "integration_specialist", _specialist_overlay()),
        ):
            with self.subTest(mode=mode):
                responses = _responses()
                if overlay:
                    responses["integration_specialist"] = _advice_artifact(req, "integration_specialist")
                else:
                    responses["product"] = [{}, responses["product"]]
                with TemporaryDirectory() as tmp, _LoopbackPlannerServer(responses) as server:
                    base = Path(tmp)
                    _, bound, args = _fixture(base, server.endpoint, overlay=overlay, max_calls=4)
                    proc = _cli(*args, base=base, mode=mode, stage=crash_stage)
                    self.assertEqual(proc.returncode, 73, proc.stdout + proc.stderr)
                    finish = _cli(*args, base=base)
                    self.assertEqual(finish.returncode, 0, finish.stdout + finish.stderr)
                    data = json.loads(finish.stdout)["data"]
                    self.assertEqual(data["total_attempt_calls"], 4)
                    self.assertEqual(server.counts["product"], 1 if overlay else 2)
                    self.assertEqual(server.counts["architect"], 1)
                    self.assertEqual(server.counts["tech_lead"], 1)
                    receipt_path = Path(bound["run_dir"]) / "checkpoints" / "planner-receipt.json"
                    records = json.loads(receipt_path.read_text())["attempt_records"]
                    self.assertEqual([r["call_index"] for r in records], [1, 2, 3, 4])
                    if overlay:
                        self.assertEqual(server.counts["integration_specialist"], 1)
                    else:
                        self.assertEqual(records[0]["state"], "rejected")
                        self.assertEqual(records[1]["state"], "completed")
                        self.assertEqual(records[1]["attempt"], 2)

    def test_interrupted_work_preserves_budget_and_rejects_changed_context(self):
        # Three required stages fit exactly. A repair at Architect cannot spend
        # the Tech Lead reservation, even after recovering the Product result.
        responses = _responses()
        responses["architect"] = {}
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(responses) as server:
            base = Path(tmp)
            _, _, args = _fixture(base, server.endpoint, max_calls=3)
            self.assertEqual(_cli(*args, base=base, mode="after_durable_result").returncode, 73)
            self.assertEqual(server.counts, {"product": 1})
            changed = _cli(*args, "--stage-id", "planner:product", base=base)
            self.assertEqual(changed.returncode, 3, changed.stdout + changed.stderr)
            self.assertEqual(json.loads(changed.stdout)["error"]["code"], "planner_attempt_context_mismatch")
            self.assertEqual(server.counts, {"product": 1})
            for _ in range(2):
                retry = _cli(*args, base=base)
                self.assertEqual(retry.returncode, 3, retry.stdout + retry.stderr)
                self.assertEqual(json.loads(retry.stdout)["error"]["code"], "budget_exceeded")
                self.assertEqual(server.counts, {"product": 1, "architect": 1})

    def test_repaired_attempt_commits_once_across_three_processes(self):
        responses = _responses()
        responses["product"] = [{}, responses["product"]]
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(responses) as server:
            base = Path(tmp)
            _, _, args = _fixture(base, server.endpoint, max_calls=4)
            first = _cli(*args, base=base, mode="after_durable_rejection")
            self.assertEqual(first.returncode, 73, first.stdout + first.stderr)
            self.assertEqual(server.counts, {"product": 1})
            second = _cli(*args, base=base, mode="after_durable_result", stage="product:2")
            self.assertEqual(second.returncode, 73, second.stdout + second.stderr)
            self.assertEqual(server.counts, {"product": 2})
            third = _cli(*args, base=base)
            self.assertEqual(third.returncode, 0, third.stdout + third.stderr)
            result = json.loads(third.stdout)["data"]
            self.assertEqual(result["calls_made"], 2)
            self.assertEqual(result["total_attempt_calls"], 4)
            self.assertEqual(
                result["recovered_attempts"],
                [{"stage": "product", "attempt": 1, "state": "rejected"},
                 {"stage": "product", "attempt": 2, "state": "completed"}],
            )
            self.assertEqual(server.counts, {"product": 2, "architect": 1, "tech_lead": 1})

    def test_two_repair_prefix_survives_successive_process_exits(self):
        responses = _responses()
        responses["product"] = [{}, {}, responses["product"]]
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(responses) as server:
            base = Path(tmp)
            _, _, args = _fixture(base, server.endpoint, max_calls=5)
            for attempt, mode in ((1, "after_durable_rejection"), (2, "after_durable_rejection"),
                                  (3, "after_durable_result")):
                exited = _cli(*args, base=base, mode=mode, stage=f"product:{attempt}", repair_limit=2)
                self.assertEqual(exited.returncode, 73, exited.stdout + exited.stderr)
                self.assertEqual(server.counts, {"product": attempt})
            result = _cli(*args, base=base, repair_limit=2)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            data = json.loads(result.stdout)["data"]
            self.assertEqual(data["recovered_attempts"], [
                {"stage": "product", "attempt": 1, "state": "rejected"},
                {"stage": "product", "attempt": 2, "state": "rejected"},
                {"stage": "product", "attempt": 3, "state": "completed"},
            ])
            self.assertEqual(data["calls_made"], 2)
            self.assertEqual(data["total_attempt_calls"], 5)
            self.assertEqual(server.counts, {"product": 3, "architect": 1, "tech_lead": 1})

    def test_answer_cannot_silently_switch_to_the_loopback_route(self):
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(_responses()) as server:
            base = Path(tmp)
            _, _, args = _fixture(base, server.endpoint)
            args.remove("--replan-changed-stages")
            held = _cli(*args, base=base)
            self.assertEqual(held.returncode, 3, held.stdout + held.stderr)
            self.assertEqual(json.loads(held.stdout)["error"]["code"], "planner_replay_context_changed")
            self.assertEqual(server.counts, {})
            resumed = _cli(*args, "--replan-changed-stages", base=base)
            self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
            self.assertEqual(server.counts, {"product": 1, "architect": 1, "tech_lead": 1})

    def test_accepted_repair_losing_response_holds_without_new_send(self):
        responses = _responses()
        responses["product"] = [{}, responses["product"]]
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(responses) as server:
            base = Path(tmp)
            _, _, args = _fixture(base, server.endpoint)
            first = _cli(*args, base=base, mode="after_durable_rejection")
            self.assertEqual(first.returncode, 73, first.stdout + first.stderr)
            self.assertEqual(server.counts, {"product": 1})
            second = _cli(*args, base=base, mode="response_lost")
            self.assertEqual(second.returncode, 73, second.stdout + second.stderr)
            self.assertEqual(server.counts, {"product": 2})
            for _ in range(2):
                held = _cli(*args, base=base)
                self.assertEqual(held.returncode, 3, held.stdout + held.stderr)
                self.assertEqual(json.loads(held.stdout)["error"]["code"], "planner_attempt_uncertain")
                self.assertEqual(server.counts, {"product": 2})

    def test_definitively_unsent_budget_refusal_does_not_advance_revision(self):
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(_responses()) as server:
            base = Path(tmp)
            _, bound, args = _fixture(base, server.endpoint, max_request_bytes=1)
            first = _cli(*args, base=base, mode="prepared")
            self.assertEqual(first.returncode, 73, first.stdout + first.stderr)
            run = Path(bound["run_dir"])
            journal = run / "checkpoints" / "planner-attempts.json"
            self.assertTrue(journal.is_file())
            for _ in range(2):
                refused = _cli(*args, base=base)
                self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
                self.assertEqual(json.loads(refused.stdout)["error"]["code"], "budget_exceeded")
                self.assertEqual(server.counts, {})
                self.assertFalse(journal.exists())
                self.assertEqual(json.loads((run / "manifest.json").read_text())["admitted_revision"], 1)

    def test_recovered_held_projection_is_not_a_compiled_plan(self):
        responses = _responses()
        responses["product"]["unresolved_questions"] = [{
            "question_id": "Q2", "requirement_ids": ["R1"], "kind": "business",
            "question": "Which records remain visible?", "decision_owner": "owner",
        }]
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(responses) as server:
            base = Path(tmp)
            _, _, args = _fixture(base, server.endpoint)
            first = _cli(*args, base=base, mode="after_manifest_commit")
            self.assertEqual(first.returncode, 73, first.stdout + first.stderr)
            second = _cli(*args, base=base)
            self.assertEqual(second.returncode, 3, second.stdout + second.stderr)
            held = json.loads(second.stdout)["data"]
            self.assertEqual(held["status"], "held")
            self.assertEqual(held["next_safe_action"], "hold")
            self.assertEqual(held["calls_made"], 0)
            self.assertEqual(held["revision"], 2)
            self.assertFalse(held["result"]["valid"])
            self.assertIsNone(held["result"]["plan"])
            self.assertEqual(held["result"]["interview"]["questions"][0]["question_id"], "Q2")
            self.assertEqual(server.counts, {"product": 1})

    def test_terminal_acknowledged_rejection_does_not_retry(self):
        responses = _responses()
        responses["product"]["source_requirement_sha256"] = "0" * 64
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(responses) as server:
            base = Path(tmp)
            _, _, args = _fixture(base, server.endpoint)
            first = _cli(*args, base=base, mode="after_durable_rejection")
            self.assertEqual(first.returncode, 73, first.stdout + first.stderr)
            for _ in range(2):
                proc = _cli(*args, base=base)
                self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
                self.assertEqual(json.loads(proc.stdout)["error"]["code"], "cross_prd_artifact")
                self.assertEqual(server.counts, {"product": 1})

    def test_budget_is_exhausted_before_first_new_stage(self):
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(_responses()) as server:
            base = Path(tmp)
            _, _, args = _fixture(base, server.endpoint, max_calls=1)
            # The mandatory floor is now checked before even the first send.
            for _ in range(2):
                proc = _cli(*args, base=base)
                self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
                self.assertEqual(json.loads(proc.stdout)["error"]["code"], "budget_exceeded")
                self.assertEqual(server.counts, {})

    def test_invalid_event_suffix_is_not_erased_by_reprojection(self):
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(_responses()) as server:
            base = Path(tmp)
            _, bound, args = _fixture(base, server.endpoint)
            self.assertEqual(_cli(*args, base=base, mode="after_event_export").returncode, 73)
            events = Path(bound["run_dir"]) / "events" / "events.jsonl"
            bad = {
                "revision": 2, "run_namespace": bound["run_namespace"],
                "event_kind": "planner.product.completed.v1",
            }
            with events.open("a") as stream:
                stream.write(json.dumps(bad) + "\n")
            original = events.read_bytes()
            proc = _cli(*args, base=base)
            self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["error"]["code"], "planner_revision_unsettled")
            self.assertEqual(events.read_bytes(), original)
            self.assertEqual(server.counts, {"product": 1, "architect": 1, "tech_lead": 1})

    def test_competing_resume_and_sync_refuse_while_the_writer_is_active(self):
        accepted, release = Event(), Event()
        responses = _responses()
        pm = responses["product"]
        def pause_first(_count, _envelope):
            accepted.set()
            if not release.wait(timeout=12):
                raise RuntimeError("test did not release mock provider")
            return pm
        responses["product"] = pause_first
        with TemporaryDirectory() as tmp, _LoopbackPlannerServer(responses) as server:
            base = Path(tmp)
            root, bound, args = _fixture(base, server.endpoint)
            writer = _cli(*args, base=base, async_=True)
            try:
                self.assertTrue(accepted.wait(timeout=8))
                competing = _cli(*args, base=base)
                self.assertEqual(competing.returncode, 3, competing.stdout + competing.stderr)
                self.assertEqual(json.loads(competing.stdout)["error"]["code"], "planner_writer_busy")
                sync_args = ("workspace", "sync", "--sensei-dir", str(root), "--run-namespace", bound["run_namespace"])
                sync = _cli(*sync_args, base=base)
                self.assertEqual(sync.returncode, 3, sync.stdout + sync.stderr)
                self.assertEqual(json.loads(sync.stdout)["error"]["code"], "planner_writer_busy")
                self.assertEqual(server.counts, {"product": 1})
            finally:
                release.set()
                out, err = writer.communicate(timeout=20)
            self.assertEqual(writer.returncode, 0, out + err)
            sync = _cli(*sync_args, base=base)
            self.assertEqual(sync.returncode, 0, sync.stdout + sync.stderr)
            self.assertEqual(server.counts, {"product": 1, "architect": 1, "tech_lead": 1})
