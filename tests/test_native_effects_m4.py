"""Tests for EN-M4 (#181): native planner, scheduler, and workspace effect observation."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from core_snapshot_fixtures import fact, local_repo
from initiative_fixtures import plan_with_git_source
from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.initiative_exec import advance_initiative
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES, effective_plan_digest
from manager_sensei.initiative_store import InitiativeJournal
from manager_sensei.native_effects import (
    ALL_COUNTERS,
    M5_COUNTERS,
    NATIVE_EFFECTS_SCHEMA,
    SCHEDULER_COUNTERS,
    emit_native_event,
    evaluate_effect_verdict,
    event_counter_mapping,
    observe_native_effects,
    read_effect_record,
    redact_attempt_id,
    write_effect_record,
)
from manager_sensei.planner_contracts import PlannerBudget, PlannerDispatchHold, ResolvedStageRoute
from manager_sensei.planner_impact import plan_impact
from manager_sensei.planner_orchestrator import PLANNER_DRAFT_SCHEMA, run_model_planner
from manager_sensei.planner_provider import ProviderRefusal, usage_totals
from manager_sensei.planner_stages import source_requirement_digest
from manager_sensei import planner_transport
from manager_sensei.protected_planner import ProtectedPlannerBinding, protected_planner_scope
from manager_sensei.workspace_adapter import (
    backup_manager_workspace_run,
    bind_manager_run,
    inspect_manager_run,
    restore_manager_workspace_run,
    resume_manager_run,
)
from manager_sensei.workspace_contract import RUN_MANIFEST_FILENAME
from manager_sensei.workspace_planner_journal import JOURNAL, PlannerAttemptJournal, _write
from native_planner_fixture import NativePlannerFixtureCase
from test_planner_orchestrator import _arch, _delivery, _pm_brief, _request
from test_protected_planner_m3 import (
    _LoopbackPlannerServer,
    _approved_routes_for_cfg,
    _loopback_planner_cfg,
)
from test_sensei_core_2 import evidence, story
from test_sensei_core_3 import POLICY, OfflinePrivacy
from test_sensei_core_4 import LocalCapabilities


_REPO_ROOT = Path(__file__).resolve().parents[1]
_NOTES_PLAN_PATH = _REPO_ROOT / "examples" / "initiative" / "notes-initiative-plan.json"


def _admittable_plan(checkout_dir: Path) -> dict:
    plan = json.loads(_NOTES_PLAN_PATH.read_text(encoding="utf-8"))
    return plan_with_git_source(plan, checkout_dir)


class NativeEffectsM4Tests(NativePlannerFixtureCase):
    def test_m4_1_event_counter_mapping_before_after_attempt_attribution_and_private_diagnostics(self):
        mapping = event_counter_mapping()
        mapped_counters = {spec["counter"] for spec in mapping.values() if spec["counter"] is not None}
        self.assertEqual(mapped_counters, set(ALL_COUNTERS))
        self.assertEqual(set(M5_COUNTERS), {"dispatches", "charges", "tests", "approvals", "writes"})
        self.assertEqual(set(SCHEDULER_COUNTERS), {"scheduler_admissions", "scheduler_jobs"})
        self.assertIsNone(mapping["private_diagnostic_write"]["counter"])
        self.assertFalse(mapping["private_diagnostic_write"]["counts_as_business_write"])

        with TemporaryDirectory() as directory:
            root = Path(directory)
            biz_dir = root / "workspace"
            diag_dir = biz_dir / "private_diagnostics"
            biz_dir.mkdir(parents=True)
            diag_dir.mkdir(parents=True)
            raw_attempt = "secret-user-path:/Users/private/attempt-42"

            # RS-11D44D: unrelated non-SQLite .db file in observed dir must NOT disable observer.
            (biz_dir / "unrelated-cache.db").write_bytes(b"not-a-sqlite-file\x00\x01\x02")
            with observe_native_effects(
                [biz_dir],
                diagnostic_exclude=frozenset({diag_dir}),
                attempt_id=raw_attempt,
            ) as obs:
                # Private diagnostic write must NOT count as a business write.
                (diag_dir / "trace.log").write_text("diagnostic line\n", encoding="utf-8")
                emit_native_event("private_diagnostic_write", attempt_id=raw_attempt, detail="private_trace")
                # RS-316760: Unix domain socket connect is ignored; subprocess.Popen + os.posix_spawn deduped.
                obs._on_audit("socket.connect", (object(), "/tmp/local-ipc.sock"))
                obs._on_audit("subprocess.Popen", (sys.executable, [sys.executable, "-m", "unittest"], None, None))
                obs._on_audit("os.posix_spawn", (sys.executable, [sys.executable, "-m", "unittest"], {}))

            self.assertTrue(obs.observer_status["available"])
            self.assertEqual(obs.deltas["dispatches"], 0)
            self.assertEqual(obs.deltas["writes"], 0)
            self.assertEqual(obs.deltas["tests"], 1)
            self.assertEqual(obs.private_diagnostics, 1)
            self.assertEqual(obs.record["attempt_sha256"], redact_attempt_id(raw_attempt))
            self.assertNotIn(raw_attempt, canonical(obs.record).decode())
            verdict = evaluate_effect_verdict(obs.record, expected={"tests": 1})
            self.assertTrue(verdict["clean"], verdict)

            # Clean private-diagnostic-only run passes all-zero verdict.
            with observe_native_effects(
                [biz_dir],
                diagnostic_exclude=frozenset({diag_dir}),
                attempt_id=raw_attempt,
            ) as obs_zero:
                (diag_dir / "trace2.log").write_text("diagnostic line 2\n", encoding="utf-8")
                emit_native_event("private_diagnostic_write", attempt_id=raw_attempt, detail="private_trace")
            self.assertTrue(obs_zero.observer_status["available"])
            self.assertEqual(obs_zero.deltas, dict.fromkeys(ALL_COUNTERS, 0))
            self.assertEqual(obs_zero.private_diagnostics, 1)
            self.assertTrue(evaluate_effect_verdict(obs_zero.record)["clean"])

    def test_m4_2_positive_controls_every_counter_missing_observer_and_control_isolation(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)

            # 1. Dispatches + 2. Charges positive control (real loopback HTTP dispatch)
            with _LoopbackPlannerServer({"pm-fixture": {"ok": True}}) as srv:
                d_dir = root / "ctrl_dispatch"
                d_dir.mkdir()
                route = ResolvedStageRoute(
                    stage="product", provider="local-ollama", protocol="ollama", model="pm-fixture",
                    endpoint=srv.endpoint, api_key_env=None, timeout_seconds=10.0, overridden=False,
                )
                with observe_native_effects([d_dir], server=srv, attempt_id="ctrl-dispatch") as obs_disp:
                    planner_transport.HttpStageTransport(env={}).call(
                        route,
                        [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
                        max_response_bytes=8192,
                    )
                self.assertEqual(obs_disp.deltas["dispatches"], 1)
                self.assertEqual(obs_disp.deltas["charges"], 1)
                self.assertEqual(obs_disp.channel_breakdown["dispatches"]["native"], 1)
                self.assertFalse(evaluate_effect_verdict(obs_disp.record)["clean"])

                # RS-692886: Direct raw socket.create_connection counts exactly 1 dispatch (never double-counted by audit hook).
                import socket as _sock
                from urllib.parse import urlsplit as _urlsplit
                srv_port = _urlsplit(srv.endpoint).port
                with observe_native_effects([d_dir], attempt_id="ctrl-raw-socket") as obs_sock:
                    with _sock.create_connection(("127.0.0.1", srv_port), timeout=5):
                        pass
                self.assertEqual(obs_sock.deltas["dispatches"], 1)

            # RS-E62CF7: provider response with reported cost_usd emits billing.cost_basis == "reported".
            from io import BytesIO
            from unittest.mock import patch as _patch
            c_dir = root / "ctrl_reported_cost"
            c_dir.mkdir()
            cost_route = ResolvedStageRoute(
                stage="product", provider="openai-compatible", protocol="openai", model="cost-model",
                endpoint="http://127.0.0.1:11434/v1/chat/completions", api_key_env=None,
                timeout_seconds=10.0, overridden=False,
            )
            class _CostOpener:
                def open(self, req, timeout=None):
                    return BytesIO(canonical({
                        "model": "cost-model",
                        "choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost_usd": 0.0125},
                    }))
            with _patch.object(planner_transport.urllib.request, "build_opener", return_value=_CostOpener()):
                with observe_native_effects([c_dir], attempt_id="ctrl-cost") as obs_cost:
                    planner_transport.HttpStageTransport(env={}).call(
                        cost_route,
                        [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
                        max_response_bytes=8192,
                    )
            self.assertEqual(obs_cost.billing["cost_basis"], "reported")
            self.assertEqual(obs_cost.billing["reported_cost_usd"], "0.0125")
            self.assertEqual(obs_cost.billing["unknown_cost_events"], 0)

            # 3. Tests positive control (in-process unittest.TestSuite.run AND subprocess test runner)
            #    plus negative control proving git read of a test filename is NOT counted as a test entry.
            t_dir = root / "ctrl_tests"
            t_dir.mkdir()
            class _TinyControlTest(unittest.TestCase):
                def runTest(self):
                    self.assertTrue(True)
            with observe_native_effects([t_dir], attempt_id="ctrl-tests") as obs_tests:
                suite = unittest.TestSuite([_TinyControlTest()])
                suite.run(unittest.TestResult())
            self.assertGreaterEqual(obs_tests.deltas["tests"], 1)
            self.assertFalse(evaluate_effect_verdict(obs_tests.record)["clean"])

            with observe_native_effects([t_dir], attempt_id="ctrl-tests-subproc") as obs_subproc_test:
                subprocess.run([sys.executable, "-B", "-m", "unittest", "--help"], capture_output=True, timeout=15)
            self.assertEqual(obs_subproc_test.deltas["tests"], 1)
            self.assertFalse(evaluate_effect_verdict(obs_subproc_test.record)["clean"])

            with observe_native_effects([t_dir], attempt_id="ctrl-git-read") as obs_git_read:
                subprocess.run(["git", "--version"], capture_output=True, timeout=15)
            self.assertEqual(obs_git_read.deltas["tests"], 0)
            self.assertTrue(evaluate_effect_verdict(obs_git_read.record)["clean"])

            # 4. Writes positive control (business write inside observed dir)
            w_dir = root / "ctrl_writes"
            w_dir.mkdir()
            with observe_native_effects([w_dir], attempt_id="ctrl-writes") as obs_writes:
                (w_dir / "business-output.json").write_text('{"ok":true}\n', encoding="utf-8")
            self.assertEqual(obs_writes.deltas["writes"], 1)
            self.assertFalse(evaluate_effect_verdict(obs_writes.record)["clean"])

            # 5. Scheduler admission + 6. Approvals + 7. Scheduler job creation (each observed separately!)
            s_dir = root / "ctrl_sched"
            s_dir.mkdir()
            db_path = s_dir / "initiative.sqlite"
            plan = _admittable_plan(root / "ctrl_checkout")
            eff_digest = effective_plan_digest(plan)

            # 5a. Scheduler admission ONLY (no approval, no job yet)
            with observe_native_effects([s_dir], attempt_id="ctrl-admit") as obs_admit:
                j = InitiativeJournal(db_path, create=True)
                try:
                    admit_res = j.admit(plan, "cmd-admit-1", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
                finally:
                    j.close()
            self.assertEqual(obs_admit.deltas["scheduler_admissions"], 1)
            self.assertEqual(obs_admit.deltas["scheduler_jobs"], 0)
            self.assertEqual(obs_admit.deltas["approvals"], 0)
            self.assertFalse(evaluate_effect_verdict(obs_admit.record)["clean"])

            # 5b. Scheduler job creation ONLY (advance_initiative creates baseline handoff)
            with observe_native_effects([s_dir], attempt_id="ctrl-job") as obs_job:
                j = InitiativeJournal(db_path, create=False)
                try:
                    adv_res = advance_initiative(
                        j,
                        command_id="cmd-adv-1",
                        expected_seq=admit_res["seq"],
                        handoff_id="H-BASE-1",
                        step="baseline",
                    )
                finally:
                    j.close()
            self.assertEqual(obs_job.deltas["scheduler_jobs"], 1)
            self.assertEqual(obs_job.deltas["scheduler_admissions"], 0)
            self.assertEqual(obs_job.deltas["approvals"], 0)
            self.assertGreaterEqual(obs_job.deltas["charges"], 1)
            self.assertFalse(evaluate_effect_verdict(obs_job.record)["clean"])

            # 5c. Approvals ONLY (no new admission, no new job)
            with observe_native_effects([s_dir], attempt_id="ctrl-approve") as obs_appr:
                j = InitiativeJournal(db_path, create=False)
                try:
                    b_res = j.approve("cmd-appr-beh", adv_res["seq"], "behavior", "AUTH-B", "owner", eff_digest)
                    j.approve("cmd-appr-impl", b_res["seq"], "implementation", "AUTH-I", "owner", eff_digest)
                finally:
                    j.close()
            self.assertEqual(obs_appr.deltas["approvals"], 2)
            self.assertEqual(obs_appr.deltas["scheduler_admissions"], 0)
            self.assertEqual(obs_appr.deltas["scheduler_jobs"], 0)
            self.assertFalse(evaluate_effect_verdict(obs_appr.record)["clean"])

            # 6. Missing-observer controls (unavailable counter + missing directory) MUST prevent clean result!
            for missing_counter in ("charges", "writes", "scheduler_jobs"):
                with self.subTest(missing_counter=missing_counter):
                    clean_dir = root / f"ctrl_missing_{missing_counter}"
                    clean_dir.mkdir()
                    with observe_native_effects([clean_dir], force_unavailable=missing_counter) as obs_miss:
                        pass
                    self.assertFalse(obs_miss.observer_status["available"])
                    self.assertFalse(obs_miss.observer_status["observers"][missing_counter])
                    verdict = evaluate_effect_verdict(obs_miss.record)
                    self.assertFalse(verdict["clean"])
                    self.assertIn(f"counter_unavailable:{missing_counter}", verdict["reasons"])

            with observe_native_effects([root / "does_not_exist"]) as obs_nodir:
                pass
            self.assertFalse(obs_nodir.observer_status["available"])
            self.assertFalse(evaluate_effect_verdict(obs_nodir.record)["clean"])

            # RS-D6CBC4 / RS-11D44D: Unrelated corrupt .db/.sqlite files do NOT disable the observer,
            # while a corrupt known Manager journal (`initiative.sqlite`) DOES fail closed!
            misc_dir = root / "ctrl_misc_sqlite"
            misc_dir.mkdir()
            (misc_dir / "scratch.db").write_bytes(b"not a sqlite file")
            (misc_dir / "unrelated.sqlite").write_bytes(b"random garbage bytes")
            with observe_native_effects([misc_dir], attempt_id="ctrl-unrelated-db") as obs_misc:
                pass
            self.assertTrue(obs_misc.observer_status["available"])
            self.assertTrue(evaluate_effect_verdict(obs_misc.record)["clean"])

            bad_init_dir = root / "ctrl_corrupt_init"
            bad_init_dir.mkdir()
            (bad_init_dir / "initiative.sqlite").write_bytes(b"corrupted initiative ledger")
            with observe_native_effects([bad_init_dir], attempt_id="ctrl-corrupt-init") as obs_bad_init:
                pass
            self.assertFalse(obs_bad_init.observer_status["available"])
            self.assertFalse(evaluate_effect_verdict(obs_bad_init.record)["clean"])

            # 7. Final run isolation: none of the control events bleed into the clean final run!
            final_dir = root / "final_clean_run"
            final_dir.mkdir()
            with observe_native_effects([final_dir], attempt_id="final-run") as obs_final:
                pass
            self.assertTrue(obs_final.observer_status["available"])
            self.assertEqual(obs_final.deltas, dict.fromkeys(ALL_COUNTERS, 0))
            self.assertEqual(obs_final.events, [])
            self.assertTrue(evaluate_effect_verdict(obs_final.record)["clean"])

    def test_m4_3_advisory_impact_refused_plan_terminal_replay_zero_deltas_and_valid_model_plan(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            src_root = local_repo(root, "orchard", {
                "src/evidence/anchors.py": b"def anchors(): pass\n",
                "src/evidence/renames.py": b"def renames(): pass\n",
            })
            facts = [fact(src_root, "orchard", f"src/evidence/{n}.py", n) for n in ("anchors", "renames")]
            scopes = [
                story("S1", "orchard", "src/evidence/anchors.py", obligations=["C-R1"]),
                story("S2", "orchard", "src/evidence/renames.py", obligations=["C-R2"], predecessors=["S1"]),
            ]
            inputs = evidence({"orchard": src_root}, facts, scopes)
            obs_dir = root / "obs"
            obs_dir.mkdir()

            # 1. Advisory impact read -> measured zero deltas across all 7 counters.
            with observe_native_effects([obs_dir], attempt_id="advisory-impact") as obs_imp:
                preview = plan_impact(**inputs)
                obs_imp.record_result(preview)
            self.assertEqual(preview["status"], "ready")
            self.assertFalse(preview["delivery_authorized"])
            self.assertEqual(obs_imp.deltas, dict.fromkeys(ALL_COUNTERS, 0))
            self.assertTrue(evaluate_effect_verdict(obs_imp.record)["clean"])

            # 2. Refused plan -> measured zero deltas across all 7 counters.
            request = _request(initiative_id="INIT-M4-PLAN", repository="example/orchard")
            brief = _pm_brief(request)
            arch = _arch(request, brief)
            delivery = _delivery(request, arch)
            with _LoopbackPlannerServer({"pm-fixture": brief, "arch-fixture": arch, "tl-fixture": delivery}) as srv:
                cfg = _loopback_planner_cfg(srv.endpoint)
                binding = ProtectedPlannerBinding(
                    initiative_id="INIT-M4-PLAN",
                    task_id="TASK-M4-PLAN",
                    workflow="model_planner",
                    planner_roles=("product", "architect", "tech_lead"),
                    approved_routes=_approved_routes_for_cfg(cfg),
                    policy_sha256="a" * 64,
                    grant_sha256="b" * 64,
                    require_unpatched_loopback=True,
                )
                with observe_native_effects([obs_dir], server=srv, attempt_id="refused-plan") as obs_ref:
                    with protected_planner_scope(
                        binding,
                        session_factory=OfflinePrivacy("ref").session,
                        require_clean=OfflinePrivacy("ref").require_clean,
                        capabilities=LocalCapabilities(unsupported={"json_object"}),
                        policy=POLICY,
                    ):
                        with self.assertRaises(ProviderRefusal):
                            run_model_planner(request, planner_config=cfg)
                self.assertEqual(obs_ref.deltas, dict.fromkeys(ALL_COUNTERS, 0))
                self.assertTrue(evaluate_effect_verdict(obs_ref.record)["clean"])

                # 3a. Valid single-stage synthetic model call -> 1 dispatch, 1 settlement, 0 scheduler actions.
                with observe_native_effects([obs_dir], server=srv, attempt_id="single-stage") as obs_one:
                    with protected_planner_scope(
                        binding,
                        session_factory=OfflinePrivacy("one").session,
                        require_clean=OfflinePrivacy("one").require_clean,
                        capabilities=LocalCapabilities(),
                        policy=POLICY,
                    ):
                        res_one, code_one = run_model_planner(
                            request, planner_config=cfg, resume_stage="product",
                        )
                        obs_one.record_result(res_one)
                self.assertEqual(code_one, 0)
                self.assertEqual(obs_one.deltas["dispatches"], 1)
                self.assertEqual(obs_one.deltas["charges"], 1)
                self.assertEqual(obs_one.deltas["scheduler_admissions"], 0)
                self.assertEqual(obs_one.deltas["scheduler_jobs"], 0)
                self.assertEqual(obs_one.deltas["approvals"], 0)
                self.assertEqual(obs_one.deltas["tests"], 0)
                self.assertEqual(obs_one.billing["settled_events"], 1)
                self.assertEqual(obs_one.billing["cost_basis"], "unknown")

                # 3b. Valid full 3-stage synthetic model plan -> 3 dispatches, 3 settlements, 0 scheduler actions.
                with observe_native_effects([obs_dir], server=srv, attempt_id="full-plan") as obs_full:
                    with protected_planner_scope(
                        binding,
                        session_factory=OfflinePrivacy("full").session,
                        require_clean=OfflinePrivacy("full").require_clean,
                        capabilities=LocalCapabilities(),
                        policy=POLICY,
                    ):
                        res_full, code_full = run_model_planner(request, planner_config=cfg)
                        obs_full.record_result(res_full)
                self.assertEqual(code_full, 0)
                self.assertEqual(obs_full.deltas["dispatches"], 3)
                self.assertEqual(obs_full.deltas["charges"], 3)
                self.assertEqual(obs_full.deltas["scheduler_admissions"], 0)
                self.assertEqual(obs_full.deltas["scheduler_jobs"], 0)
                self.assertEqual(obs_full.deltas["approvals"], 0)

                # 4. Terminal replay of completed draft -> measured zero deltas across all 7 counters.
                with observe_native_effects([obs_dir], server=srv, attempt_id="terminal-replay") as obs_rep:
                    with protected_planner_scope(
                        binding,
                        session_factory=OfflinePrivacy("rep").session,
                        require_clean=OfflinePrivacy("rep").require_clean,
                        capabilities=LocalCapabilities(),
                        policy=POLICY,
                    ):
                        replayed, code_rep = run_model_planner(
                            request, planner_config=cfg, prior_draft=res_full["draft"],
                        )
                        obs_rep.record_result(replayed)
                self.assertEqual((code_rep, replayed["receipt"]["calls_made"]), (0, 0))
                self.assertEqual(obs_rep.deltas, dict.fromkeys(ALL_COUNTERS, 0))
                self.assertTrue(evaluate_effect_verdict(obs_rep.record)["clean"])

    def test_m4_4_read_only_export_and_out_of_date_journal_cannot_authorize_schedule_or_resolve_unknown(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            # Part A: Read-only workspace export with an unknown initiative handoff.
            db_path = root / "init.sqlite"
            plan = _admittable_plan(root / "ro_checkout")
            eff = effective_plan_digest(plan)
            j = InitiativeJournal(db_path, create=True)
            try:
                r1 = j.admit(plan, "cmd-a", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
                r2 = j.approve("cmd-b", r1["seq"], "behavior", "AUTH-B", "owner", eff)
                r3 = j.approve("cmd-i", r2["seq"], "implementation", "AUTH-I", "owner", eff)
                # Create an uncertain/unknown delivery handoff by raising from launch_fn.
                try:
                    advance_initiative(
                        j,
                        command_id="cmd-launch-unk",
                        expected_seq=r3["seq"],
                        handoff_id="H-UNK-1",
                        step="baseline",
                        launch_fn=lambda req: (_ for _ in ()).throw(RuntimeError("lost ack")),
                    )
                except RuntimeError:
                    pass
                stale_seq = r2["seq"]  # out-of-date sequence!
            finally:
                j.close()

            ws_live = root / "ws_live"
            bound = bind_manager_run(
                ws_live,
                repository_id="example/m4-repo",
                native_run_id="init-unk-run",
                journal_path=db_path,
            )
            backup_dir = root / "backup"
            backup_manager_workspace_run(ws_live, bound["run_namespace"], backup_dir, archive_id="arch-ro-1")
            ws_ro = root / "ws_ro"
            restored = restore_manager_workspace_run(backup_dir, ws_ro, mode="read_only")
            self.assertEqual(restored["authority_mode"], "read_only_replica")

            with observe_native_effects([ws_ro], attempt_id="ro-consumer") as obs_ro:
                insp = inspect_manager_run(ws_ro, restored["run_namespace"])
                self.assertTrue(insp["read_only"])
                self.assertFalse(insp["dispatched"])
                self.assertEqual(insp["effect_counts"]["unknown_effects"], 1)
                with self.assertRaises(Refusal) as caught:
                    resume_manager_run(ws_ro, restored["run_namespace"])
                self.assertEqual(caught.exception.code, "inspect_only_replica")
            self.assertEqual(obs_ro.deltas, dict.fromkeys(ALL_COUNTERS, 0))
            self.assertTrue(evaluate_effect_verdict(obs_ro.record)["clean"])

            # Part B: Out-of-date journal sequence & out-of-date planner attempt journal with unknown delivery.
            with observe_native_effects([root / "ws_ro"], attempt_id="stale-seq") as obs_stale:
                j = InitiativeJournal(db_path, create=False)
                try:
                    with self.assertRaises(Refusal) as caught_seq:
                        j.approve("cmd-stale-appr", stale_seq, "baseline", "AUTH-BASE", "owner", eff)
                    self.assertEqual(caught_seq.exception.code, "stale_sequence")
                    with self.assertRaises(Refusal) as caught_adv:
                        advance_initiative(
                            j,
                            command_id="cmd-stale-adv",
                            expected_seq=stale_seq,
                            handoff_id="H-STALE",
                            step="baseline",
                        )
                    self.assertEqual(caught_adv.exception.code, "stale_sequence")
                    # Unknown delivery remains unknown in the journal.
                    hrow = j.db.execute("SELECT dispatch_state FROM handoff WHERE handoff_id='H-UNK-1'").fetchone()
                    self.assertEqual(hrow["dispatch_state"], "unknown")
                finally:
                    j.close()
            self.assertEqual(obs_stale.deltas, dict.fromkeys(ALL_COUNTERS, 0))

            # Part C: Out-of-date planner attempt journal containing possibly_sent never converts unknown to success.
            pj_dir = root / "pj"
            pj_dir.mkdir()
            pj_path = pj_dir / JOURNAL
            _write(pj_path, {
                "schema": "sensei.manager.planner-attempts/1.0",
                "binding": {"run": "old"},
                "context_sha": "c" * 64,
                "workflow_sha": "d" * 64,
                "started_at": 1000.0,
                "attempts": {
                    "product:1": {"state": "possibly_sent", "call_index": 1, "request_bytes": 128},
                },
            })
            with observe_native_effects([pj_dir], attempt_id="stale-pj") as obs_pj:
                # Wrong context_sha -> refused as out-of-date context
                with self.assertRaises(Refusal) as caught_ctx:
                    PlannerAttemptJournal(pj_path, binding={"run": "new"}, context_sha="e" * 64)
                self.assertEqual(caught_ctx.exception.code, "planner_attempt_context_mismatch")
                # Matching context_sha with possibly_sent -> holds as uncertain, never converts to success
                pj = PlannerAttemptJournal(pj_path, binding={"run": "old"}, context_sha="c" * 64)
                budget = PlannerBudget()
                pj.bind_workflow("d" * 64, budget)
                with self.assertRaises(Refusal) as caught_unk:
                    pj.invoke("product", 1, budget, lambda: self.fail("must not dispatch"))
                self.assertEqual(caught_unk.exception.code, "planner_attempt_uncertain")
            self.assertEqual(obs_pj.deltas, dict.fromkeys(ALL_COUNTERS, 0))
            self.assertTrue(evaluate_effect_verdict(obs_pj.record)["clean"])

    def test_m4_5_native_vs_m5_evidence_parity_unknown_billing_no_double_count_and_fresh_process_readback(self):
        import qualify_sensei_core_install as m5

        request = _request(initiative_id="INIT-M4-PARITY")
        brief = _pm_brief(request)
        arch = _arch(request, brief)
        delivery = _delivery(request, arch)

        with TemporaryDirectory() as directory, _LoopbackPlannerServer(
            {"pm-fixture": brief, "arch-fixture": arch, "tl-fixture": delivery}
        ) as srv:
            root = Path(directory).resolve()
            workspace = root / "ws"
            cfg = _loopback_planner_cfg(srv.endpoint)
            binding = ProtectedPlannerBinding(
                initiative_id="INIT-M4-PARITY",
                task_id="TASK-M4-PARITY",
                workflow="workspace_planner_resume",
                planner_roles=("product", "architect", "tech_lead"),
                approved_routes=_approved_routes_for_cfg(cfg),
                policy_sha256="9" * 64,
                grant_sha256="8" * 64,
                require_unpatched_loopback=True,
            )
            initial_draft = {
                "schema": PLANNER_DRAFT_SCHEMA,
                "source_requirement_sha256": source_requirement_digest(request),
                "effective_plan_digest": None,
                "stages": {},
                "compiled_plan": None,
            }
            bound = bind_manager_run(
                workspace,
                repository_id=request["repository"],
                native_run_id="m4-parity-run",
                planner_draft=initial_draft,
                planner_source_request=request,
            )
            raw_attempt_id = "attempt-m4-parity-raw-secret-name"

            # Initial synthetic attempt observed natively.
            with observe_native_effects([workspace], server=srv, attempt_id=raw_attempt_id) as obs_init:
                with protected_planner_scope(
                    binding,
                    session_factory=OfflinePrivacy("m4-init").session,
                    require_clean=OfflinePrivacy("m4-init").require_clean,
                    capabilities=LocalCapabilities(),
                    policy=POLICY,
                ):
                    initial = resume_manager_run(
                        workspace,
                        bound["run_namespace"],
                        planner_config=cfg,
                        replan_changed_stages=True,
                    )
                    obs_init.record_result(initial)

            self.assertEqual(initial["status"], "ok")
            self.assertEqual(obs_init.deltas["dispatches"], 3)
            self.assertEqual(obs_init.deltas["charges"], 3)
            self.assertEqual(obs_init.deltas["scheduler_admissions"], 0)
            self.assertEqual(obs_init.deltas["scheduler_jobs"], 0)
            self.assertEqual(obs_init.deltas["approvals"], 0)
            self.assertEqual(obs_init.deltas["tests"], 0)
            # Unknown billing preserved as unknown (server omitted cost_usd).
            self.assertEqual(obs_init.billing["cost_basis"], "unknown")
            self.assertIsNone(obs_init.billing["reported_cost_usd"])
            self.assertEqual(obs_init.billing["unknown_cost_events"], 3)
            self.assertEqual(obs_init.billing["settled_events"], 3)

            # Usage deduplication prevents double counting a cached/replayed receipt.
            saved_rcpt = json.loads((Path(bound["run_dir"]) / "checkpoints" / "planner-receipt.json").read_bytes())
            stage_rcpts = saved_rcpt["stage_receipts"]
            self.assertEqual(usage_totals(stage_rcpts)["receipts"], 3)
            self.assertEqual(usage_totals(stage_rcpts + stage_rcpts)["receipts"], 3)
            self.assertIsNone(usage_totals(stage_rcpts)["reported_cost_usd"])

            # Compare native observer record and M5 _EffectObserver on the exact same replay attempt!
            with (
                observe_native_effects([workspace], server=srv, attempt_id=raw_attempt_id) as obs_native_replay,
                m5._observe_effects([workspace], server=srv) as obs_m5_replay,
            ):
                with protected_planner_scope(
                    binding,
                    session_factory=OfflinePrivacy("m4-rep").session,
                    require_clean=OfflinePrivacy("m4-rep").require_clean,
                    capabilities=LocalCapabilities(),
                    policy=POLICY,
                ):
                    replay = resume_manager_run(
                        workspace,
                        bound["run_namespace"],
                        planner_config=cfg,
                        replan_changed_stages=True,
                    )
                    obs_native_replay.record_result(replay)
                    obs_m5_replay.record_result(replay)

            self.assertEqual(replay["calls_made"], 0)
            self.assertEqual(obs_native_replay.effects, obs_m5_replay.effects)
            self.assertEqual(obs_native_replay.effects, dict.fromkeys(M5_COUNTERS, 0))
            self.assertEqual(obs_native_replay.deltas["scheduler_admissions"], 0)
            self.assertEqual(obs_native_replay.deltas["scheduler_jobs"], 0)
            self.assertTrue(obs_m5_replay.observer_status["available"])
            self.assertTrue(obs_native_replay.observer_status["available"])

            # Persist redacted native observer record and verify in a FRESH OS process!
            record_path = root / "native-effects-replay.json"
            write_effect_record(record_path, obs_native_replay.record)
            raw_text = record_path.read_text(encoding="utf-8")
            self.assertNotIn(raw_attempt_id, raw_text)
            self.assertIn(redact_attempt_id(raw_attempt_id), raw_text)

            repo_root = str(Path(__file__).resolve().parent.parent)
            probe = (
                "import json, sys\n"
                f"sys.path.insert(0, {repo_root!r})\n"
                "from manager_sensei.native_effects import read_effect_record, evaluate_effect_verdict\n"
                f"rec = read_effect_record({str(record_path)!r})\n"
                "verdict = evaluate_effect_verdict(rec)\n"
                "assert verdict['clean'] is True, verdict\n"
                "assert rec['read_only_export'] is True\n"
                "assert rec['grants_authority'] is False\n"
                "assert rec['delivery_authorized'] is False\n"
                "print(json.dumps({'attempt_sha256': rec['attempt_sha256'], 'deltas': rec['deltas'], 'clean': verdict['clean']}))\n"
            )
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", probe],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            fresh = json.loads(proc.stdout)
            self.assertEqual(fresh["attempt_sha256"], redact_attempt_id(raw_attempt_id))
            self.assertEqual(fresh["deltas"], dict.fromkeys(ALL_COUNTERS, 0))
            self.assertTrue(fresh["clean"])

            # Tampering with persisted record fails closed in fresh process readback.
            tampered = json.loads(raw_text)
            tampered["deltas"]["dispatches"] = 1
            record_path.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaises(Refusal) as caught_tamper:
                read_effect_record(record_path)
            self.assertEqual(caught_tamper.exception.code, "effect_record_digest_mismatch")


if __name__ == "__main__":
    unittest.main()
