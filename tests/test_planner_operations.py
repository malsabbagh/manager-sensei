"""Offline boundaries for the portable planner controls and dispatch journal."""
from __future__ import annotations

import copy
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from manager_sensei.core import Refusal
from manager_sensei.planner_contracts import build_planner_budget, resolve_stage_routes
from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.planner_personas import explain_planner_workflow
from manager_sensei.planner_transport import HttpStageTransport
from manager_sensei.workspace_planner_journal import PlannerAttemptJournal
from native_planner_fixture import NativePlannerFixtureCase, source_cli_env
from test_planner_orchestrator import CFG, ScriptedTransport, _arch, _delivery, _pm_brief, _request
from test_planner_personas import _specialist_overlay


class PlannerOperations(NativePlannerFixtureCase):
    def test_route_changes_preserve_portable_operations_and_stage_scope(self):
        config = {"schema": 1, "llm": {
            "default": {"max_output_tokens": 8000, "max_retries": 2},
            "tools": {"manager": {"default": {"max_output_tokens": 8100},
                                  "stages": {"pm": {"max_output_tokens": 8200, "max_calls": 2}}}},
        }}
        native = {"default": {"provider": "local-ollama", "model": "example", "timeout_seconds": 13}}
        env = {"SENSEI_PROVIDER": "openai-compatible", "SENSEI_MODEL": "gpt-5.1",
               "SENSEI_MANAGER_TIMEOUT_SECONDS": "4.75", "SENSEI_MANAGER_PM_MAX_RETRIES": "0",
               "SENSEI_STAGE_ROUTES": '{"manager":{"advice-audit":{"max_calls":1}}}'}
        with patch("urllib.request.OpenerDirector.open") as dispatch:
            for overrides, tokens in [
                ({}, 8200),
                ({"SENSEI_MAX_OUTPUT_TOKENS": "8300"}, 8300),
                ({"SENSEI_MAX_OUTPUT_TOKENS": "8300", "SENSEI_MANAGER_MAX_OUTPUT_TOKENS": "8400"}, 8400),
                ({"SENSEI_MANAGER_MAX_OUTPUT_TOKENS": "8400", "SENSEI_MANAGER_PM_MAX_OUTPUT_TOKENS": "8500"}, 8500),
            ]:
                stages = resolve_stage_routes(native, repository_config=config, extra_stages=("audit",),
                                              require_credentials=False, env={**env, **overrides})
                product = stages["product"]
                self.assertEqual(dict(product.options.request_fields), {"max_completion_tokens": tokens})
                self.assertEqual((product.timeout_seconds, product.max_retries, product.max_calls), (4.75, 0, 2))
                self.assertEqual(stages["architect"].max_retries, 2)
                self.assertEqual(stages["audit"].max_calls, 1)
            dispatch.assert_not_called()

    def test_invalid_or_unsupported_options_refuse_before_send(self):
        base = {"SENSEI_PROVIDER": "openai", "SENSEI_MODEL": "gpt-5.1"}
        for env, invocation, reason in (
            ({"SENSEI_MANAGER_PM_MAX_RETRIES": "-1"}, {}, "invalid_llm_config"),
            ({"SENSEI_MAX_CALLS": "0"}, {}, "invalid_llm_config"),
            ({"SENSEI_TIMEOUT_SECONDS": "nan"}, {}, "invalid_llm_config"),
            ({"SENSEI_MANAGER_OLD_MAX_OUTPUT_TOKENS": "5"}, {}, "invalid_route_stage"),
            ({}, {"max_calls": True}, "invalid_llm_config"),
            ({}, {"max_output_tokens": 12, "provider": "local-ollama", "model": "custom"}, "unsupported_route_option"),
            ({}, {"max_output_tokens": 12, "provider_options": {"openai": {"max_completion_tokens": 13}}},
             "conflicting_route_options"),
        ):
            with self.subTest(env=env, invocation=invocation), patch("urllib.request.OpenerDirector.open") as send:
                with self.assertRaises(Refusal) as caught:
                    resolve_stage_routes({}, env={**base, **env}, require_credentials=False, invocation_route=invocation)
                self.assertEqual(caught.exception.code, reason)
                send.assert_not_called()

    def test_cli_explain_overrides_and_explicit_run_ceiling(self):
        with TemporaryDirectory() as td:
            base = Path(td)
            (base / "planner.json").write_text(json.dumps(CFG))
            (base / "intake.json").write_text(json.dumps(_request(max_handoffs=3)))
            result = subprocess.run(
                [sys.executable, "-m", "manager_sensei", "initiative", "plan-explain", "--json",
                 "--input", "intake.json", "--planner-config", "planner.json",
                 "--llm-provider", "openai", "--llm-model", "gpt-5.1", "--llm-max-output-tokens", "9999",
                 "--llm-timeout-seconds", "500", "--llm-max-calls", "9", "--llm-max-retries", "0"],
                cwd=base, env={**source_cli_env(), "SENSEI_MANAGER_PM_MAX_OUTPUT_TOKENS": "25"},
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            info = json.loads(result.stdout)["data"]
            self.assertEqual(info["calls_made"], 0)
            self.assertIn("max_handoffs", info["plan_limits"]["insufficient"])
            self.assertEqual(info["budget"]["max_calls"], 6)
            self.assertEqual(info["budget"]["requested_max_calls"], 9)
            self.assertEqual(info["budget"]["mandatory_calls"], 3)
            ops = info["operations"]["product"]
            self.assertEqual(ops["timeout_seconds"]["effective"], 300)
            self.assertEqual(ops["max_retries"]["effective"], 0)
            self.assertEqual(ops["max_output_tokens"]["source"], "invocation")
            self.assertEqual(ops["max_output_tokens"]["effective"], 9999)

    def test_stage_limit_cannot_expand_or_collapse_run_pool(self):
        env = {"SENSEI_MANAGER_MAX_CALLS": "9", "SENSEI_MANAGER_PM_MAX_CALLS": "1"}
        info = explain_planner_workflow({"default": CFG["default"]}, env=env)
        self.assertEqual(info["budget"]["max_calls"], 9)
        self.assertEqual(info["operations"]["product"]["max_calls"]["effective"], 1)
        self.assertIsNone(info["operations"]["product"]["max_output_tokens"]["effective"])
        self.assertEqual(info["operations"]["product"]["max_output_tokens"]["source"], "provider_default")

    def test_pre_dispatch_reserves_whole_response_and_named_request_headroom(self):
        budget = build_planner_budget({"limits": {"max_request_bytes": 100, "context_headroom_bytes": 20,
                                                "max_total_bytes": 120, "max_response_bytes": 40}})
        budget.record_attempt(request_bytes=80)
        budget.record_response(response_bytes=1)
        with self.assertRaisesRegex(Refusal, "reserve"):
            budget.record_attempt(request_bytes=1)
        self.assertEqual(budget.calls_used, 1)
        with self.assertRaisesRegex(Refusal, "headroom"):
            budget.record_attempt(request_bytes=81)

    def test_mandatory_call_floor_before_first_send_and_optional_capacity(self):
        overlay = _specialist_overlay()
        overlay["add"] = [dict(overlay["add"][0], id=f"specialist-{i}") for i in range(4)]
        info = explain_planner_workflow(CFG, persona_overlay=overlay)
        self.assertEqual(info["budget"]["missing_mandatory_calls"], 1)
        req = _request()
        with self.assertRaisesRegex(Refusal, "required"):
            run_model_planner(req, planner_config=CFG, persona_overlay=overlay, transport=ScriptedTransport([]))
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        tx = ScriptedTransport([brief, arch, _delivery(req, arch)])
        result, rc = run_model_planner(req, planner_config={**CFG, "limits": {"max_calls": 3}},
                                       persona_overlay=_specialist_overlay(optional=True), transport=tx)
        self.assertEqual(rc, 0, result.get("diagnostics"))
        self.assertEqual(len(tx.calls), 3)
        self.assertEqual(result["draft"]["stages"]["integration_specialist"]["reason"], "required_calls_reserved")

    def test_optional_advice_cannot_skip_post_send_budget_failures(self):
        from test_planner_personas import _advice

        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        specialist = "integration_specialist"
        for failure in ("late", "oversized"):
            now = [0.0]

            class FailingAdvice(ScriptedTransport):
                def call(self, route, messages, **kwargs):
                    response = super().call(route, messages, **kwargs)
                    if route.stage == specialist:
                        if failure == "late":
                            now[0] += 121
                        else:
                            from dataclasses import replace
                            response = replace(response, response_bytes=kwargs["max_response_bytes"] + 1,
                                               finish_reason="response_byte_limit")
                    return response

            tx = FailingAdvice([brief, arch, _advice(req, specialist), _delivery(req, arch)])
            with self.subTest(failure=failure), patch("time.monotonic", side_effect=lambda: now[0]):
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(req, planner_config=CFG, transport=tx,
                                      persona_overlay=_specialist_overlay(optional=True))
                self.assertEqual(caught.exception.code, "budget_exceeded")
                self.assertEqual([c["route"].stage for c in tx.calls], ["product", "architect", specialist])
                receipt = caught.exception.receipt
                self.assertEqual(receipt["held_at_stage"], specialist)
                self.assertEqual(receipt["calls_made"], 3)
                attempt = receipt["budget"]["attempts"][-1]
                self.assertEqual(attempt["stage"], specialist)
                self.assertGreater(attempt["response_bytes"], 0)
                if failure == "late":
                    self.assertGreater(attempt["elapsed_seconds"], attempt["dispatch_timeout_seconds"])
                else:
                    self.assertEqual(attempt["finish_reason"], "response_byte_limit")

    def test_repair_reserves_independent_advice_when_its_projection_has_changed(self):
        from test_planner_personas import _advice

        overlay = _specialist_overlay()
        overlay["add"][0]["reads"] = ["request.goal"]
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        config = {**CFG, "limits": {"max_calls": 4}}
        tx = ScriptedTransport([brief, arch, _advice(req, "integration_specialist"), _delivery(req, arch)])
        first, code = run_model_planner(req, planner_config=config, persona_overlay=overlay, transport=tx)
        self.assertEqual(code, 0)
        # A Product repair cannot use the slot needed by the independent specialist.
        tx = ScriptedTransport([{}])
        with self.assertRaises(Refusal) as held:
            run_model_planner(_request(goal="A revised goal"), planner_config=config, persona_overlay=overlay,
                              prior_draft=first["draft"], transport=tx)
        self.assertEqual(held.exception.code, "budget_exceeded")
        self.assertEqual(len(tx.calls), 1)

    def test_repair_never_spends_mandatory_reservation_or_disabled_retry(self):
        for config, env in (({**CFG, "limits": {"max_calls": 3}}, {}),
                            (CFG, {"SENSEI_MANAGER_PM_MAX_RETRIES": "0"}),
                            (CFG, {"SENSEI_MANAGER_PM_MAX_CALLS": "1"})):
            tx = ScriptedTransport([{}])
            with self.subTest(env=env), self.assertRaises(Refusal):
                run_model_planner(_request(), planner_config=config, env=env, transport=tx)
            self.assertEqual(len(tx.calls), 1)

    def test_wire_finish_and_coverage_are_bound_to_replay_even_without_overlay(self):
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        cfg = {"default": {"provider": "openai-compatible", "model": "gpt-5.1",
                           "endpoint": "https://api.openai.com/v1/chat/completions",
                           "reasoning": "low", "max_output_tokens": 3300}}
        with patch("urllib.request.OpenerDirector.open", side_effect=[
            io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(output)},
                                               "finish_reason": "stop"}]}).encode())
            for output in (brief, arch, _delivery(req, arch))
        ]):
            first, code = run_model_planner(req, planner_config=cfg, transport=HttpStageTransport(env={}))
        self.assertEqual(code, 0, first.get("diagnostics"))
        product = first["draft"]["stages"]["product"]
        self.assertEqual(product["finish_reason"], "stop")
        self.assertIn("profile_sha256", product)
        self.assertIn("replay_sha256", product)
        for change in ({"reasoning": "high"}, {"max_output_tokens": 4400}, {"timeout_seconds": 1}):
            with self.subTest(change=change), self.assertRaises(Refusal) as caught:
                run_model_planner(req, planner_config=cfg, invocation_route=change,
                                  prior_draft=first["draft"], transport=ScriptedTransport([]))
            self.assertEqual(caught.exception.code, "planner_replay_context_changed")
        for key, value in (("finish_reason", "length"), ("request_sha256", "c" * 64)):
            changed = copy.deepcopy(first["draft"])
            changed["stages"]["product"][key] = value
            with self.assertRaises(Refusal) as caught:
                run_model_planner(req, planner_config=cfg, prior_draft=changed, transport=ScriptedTransport([]))
            self.assertEqual(caught.exception.code, "planner_replay_context_changed")

    def test_explicit_stops_and_empty_or_oversized_wire_are_terminal_and_accounted(self):
        good = json.dumps(_pm_brief(_request()))
        for body, finish in (
            ({"message": {"content": good}, "done_reason": "length"}, "length"),
            ({"message": {"content": good}, "done": False}, "incomplete"),
            ({"message": {"content": ""}, "done": True}, "empty"),
            ({"message": {"content": "x" * 131073}}, "response_byte_limit"),
        ):
            with self.subTest(finish=finish), TemporaryDirectory() as td, patch(
                "urllib.request.OpenerDirector.open", return_value=io.BytesIO(json.dumps(body).encode())
            ) as send:
                journal = PlannerAttemptJournal(Path(td) / "attempts.json", binding={}, context_sha="a" * 64)
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(_request(), planner_config=CFG, transport=HttpStageTransport(env={}),
                                      attempt_journal=journal)
                self.assertEqual(send.call_count, 1)
                self.assertIn(finish, caught.exception.message)
                self.assertEqual(caught.exception.receipt["calls_made"], 1)
                self.assertEqual(caught.exception.receipt["budget"]["attempts"][0]["finish_reason"], finish)
                row, = journal.receipts()
                self.assertEqual(row["state"], "rejected")
                self.assertEqual(row["finish_reason"], finish)
                self.assertGreater(row["response_bytes"], 0)
                self.assertNotIn("Repeated lines", json.dumps(row))

    def test_effective_intake_limit_change_requires_explicit_replan(self):
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        responses = [brief, arch, _delivery(req, arch)]
        first, rc = run_model_planner(req, planner_config=CFG, transport=ScriptedTransport(list(responses)))
        self.assertEqual(rc, 0)
        draft = first["draft"]
        relocated = dict(req)
        relocated["limits"] = {"max_handoffs": relocated.pop("max_handoffs")}
        tx = ScriptedTransport([])
        _, rc = run_model_planner(relocated, planner_config=CFG, prior_draft=draft, transport=tx)
        self.assertEqual(rc, 0)
        self.assertEqual(tx.calls, [])
        changed = dict(req, max_handoffs=req["max_handoffs"] + 1)
        with self.assertRaises(Refusal) as caught:
            run_model_planner(changed, planner_config=CFG, prior_draft=draft, transport=tx)
        self.assertEqual(caught.exception.code, "planner_replay_context_changed")
        self.assertEqual(tx.calls, [])
        tx = ScriptedTransport(responses)
        _, rc = run_model_planner(changed, planner_config=CFG, prior_draft=draft, transport=tx,
                                  replan_changed_stages=True)
        self.assertEqual(rc, 0)
        self.assertEqual(len(tx.calls), 3)

    def test_completed_replay_missing_stage_evidence_needs_explicit_replan(self):
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        delivery = _delivery(req, arch)
        first, rc = run_model_planner(req, planner_config=CFG,
                                     transport=ScriptedTransport([brief, arch, delivery]))
        self.assertEqual(rc, 0)
        for missing in ("product", "architect", "tech_lead", "all"):
            draft = copy.deepcopy(first["draft"])
            if missing == "all":
                draft["stages"].clear()
            else:
                del draft["stages"][missing]
            tx = ScriptedTransport([])
            with self.subTest(missing=missing):
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(req, planner_config=CFG, prior_draft=draft, transport=tx)
                self.assertEqual(caught.exception.code, "planner_replay_context_changed")
                self.assertEqual(tx.calls, [])
        tx = ScriptedTransport([brief, arch, delivery])
        _, rc = run_model_planner(req, planner_config=CFG, prior_draft=draft, transport=tx,
                                  replan_changed_stages=True)
        self.assertEqual(rc, 0)
        self.assertEqual(len(tx.calls), 3)

    def test_replay_requires_complete_typed_dispatch_evidence_after_rehash(self):
        from manager_sensei.planner_orchestrator import _replay_digest

        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        outputs = [brief, arch, _delivery(req, arch)]
        first, rc = run_model_planner(req, planner_config=CFG, transport=ScriptedTransport(outputs))
        self.assertEqual(rc, 0)
        for field in ("request_sha256", "response_sha256", "projected_fields_digest", "attempt",
                      "route", "input_digest", "prompt_source", "prompt_version", "prompt_sha256"):
            for invalid in (None, True, 0, "x" * 64):
                with self.subTest(field=field, invalid=invalid):
                    draft = copy.deepcopy(first["draft"])
                    record = draft["stages"]["architect"]
                    if invalid is None:
                        del record[field]
                    else:
                        record[field] = invalid
                    record["replay_sha256"] = _replay_digest(record)
                    tx = ScriptedTransport([])
                    with self.assertRaises(Refusal) as caught:
                        run_model_planner(req, planner_config=CFG, prior_draft=draft, transport=tx)
                    self.assertEqual(caught.exception.code, "planner_replay_context_changed")
                    self.assertEqual(tx.calls, [])
        draft = copy.deepcopy(first["draft"])
        record = draft["stages"]["architect"]
        del record["response_sha256"]
        record["replay_sha256"] = _replay_digest(record)
        tx = ScriptedTransport(outputs[1:])
        _, rc = run_model_planner(req, planner_config=CFG, prior_draft=draft, transport=tx,
                                  replan_changed_stages=True)
        self.assertEqual(rc, 0)
        self.assertEqual([c["route"].stage for c in tx.calls], ["architect", "tech_lead"])

    def test_per_call_acceptance_deadline_includes_wire_persistence(self):
        now = [0.0]
        config = dict(CFG, default=dict(CFG["default"], timeout_seconds=1))
        req = _request()
        tx = ScriptedTransport([_pm_brief(req)])
        with TemporaryDirectory() as td, patch("time.monotonic", side_effect=lambda: now[0]):
            journal = PlannerAttemptJournal(Path(td) / "attempts.json", binding={}, context_sha="a" * 64)
            persist = journal._persist

            def slow_persistence():
                persist()
                row = journal.doc["attempts"].get("product:1", {})
                if row.get("state") == "possibly_sent" and "wire" in row:
                    now[0] += 2

            with patch.object(journal, "_persist", side_effect=slow_persistence), self.assertRaises(Refusal) as caught:
                run_model_planner(req, planner_config=config, transport=tx, attempt_journal=journal)
            self.assertEqual(caught.exception.code, "budget_exceeded")
            self.assertEqual(len(tx.calls), 1)
            row = json.loads(journal.path.read_text())["attempts"]["product:1"]
            self.assertEqual(row["state"], "rejected")
            self.assertEqual(row["wire"]["elapsed_seconds"], 0)
            self.assertEqual(row["response_bytes"], row["wire"]["response_bytes"])
            self.assertGreater(row["response_bytes"], 0)
            self.assertNotIn("artifact", row)

    def test_loopback_header_and_chunk_framing_cannot_renew_deadline(self):
        import hashlib
        import time
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from threading import Event, Thread

        for framing in ("header", "chunk"):
            stop, started, exhausted = Event(), Event(), Event()

            class SlowResponse(BaseHTTPRequestHandler):
                def do_POST(self):
                    self.connection.settimeout(3)
                    self.rfile.read(int(self.headers["Content-Length"]))
                    try:
                        self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                        if framing == "header":
                            self.wfile.write(b"X-Progress: ")
                        else:
                            self.wfile.write(b"Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n1;progress=")
                        started.set()
                        # Keep a single readline() busy for far longer than the
                        # budget, while every individual socket read is fast.
                        for _ in range(45):
                            if stop.wait(0.04):
                                return
                            self.wfile.write(b"x")
                        exhausted.set()
                    except OSError:
                        pass  # Client closed at its deadline.

            with (self.subTest(framing=framing), TemporaryDirectory() as td,
                  HTTPServer(("127.0.0.1", 0), SlowResponse) as server):
                server.timeout = 3
                worker = Thread(target=server.handle_request)
                endpoint = f"http://127.0.0.1:{server.server_port}/api/chat"
                limits = {"max_total_seconds": 5, "stage_timeout_seconds": 0.5}
                if framing == "chunk":
                    limits = {"max_total_seconds": 0.5, "stage_timeout_seconds": 5}
                config = {"default": dict(CFG["default"], endpoint=endpoint, allow_custom_endpoint=True), "limits": limits}
                journal = PlannerAttemptJournal(Path(td) / "attempts.json", binding={}, context_sha="a" * 64)
                worker.start()
                try:
                    before = time.monotonic()
                    with patch.dict("os.environ", {"no_proxy": "127.0.0.1"}), self.assertRaises(Refusal) as caught:
                        run_model_planner(_request(), planner_config=config,
                                          transport=HttpStageTransport(env={}), attempt_journal=journal)
                    elapsed = time.monotonic() - before
                    self.assertTrue(started.is_set(), caught.exception)
                    self.assertGreaterEqual(elapsed, 0.45)
                    self.assertLess(elapsed, 1.25)
                    self.assertFalse(exhausted.is_set())
                    self.assertEqual(caught.exception.code, "planner_attempt_uncertain")
                    self.assertEqual(journal.new_sends, 1)
                    row = json.loads(journal.path.read_text())["attempts"]["product:1"]
                    self.assertEqual(row["state"], "possibly_sent")
                    if framing == "chunk":
                        self.assertEqual(row["wire"]["response_sha256"], hashlib.sha256(b"abc").hexdigest())
                        self.assertTrue(row["wire"]["response_is_prefix"])
                finally:
                    stop.set()
                    worker.join(timeout=4)
                    self.assertFalse(worker.is_alive())

    def test_malformed_resolver_result_is_a_lookup_error_before_connect(self):
        import socket
        import time
        from manager_sensei.planner_connection import connect_before_deadline

        with patch("manager_sensei.planner_connection.subprocess.Popen") as launch, patch("socket.socket") as connect:
            resolver = launch.return_value.__enter__.return_value
            resolver.poll.return_value = resolver.returncode = 0
            for raw in (b"", b"[[", b"null", b"[[2, 1]]", b"\xff"):
                resolver.communicate.return_value = (raw, None)
                with self.subTest(raw=raw), self.assertRaises(socket.gaierror):
                    connect_before_deadline(("fixture.invalid", 80), 2, deadline=time.monotonic() + 2)
            connect.assert_not_called()

    def test_stalled_resolver_is_reaped_before_any_provider_send(self):
        import time
        from manager_sensei import planner_connection

        config = {"default": dict(CFG["default"], endpoint="http://localhost:1/api/chat",
                                  allow_custom_endpoint=True), "limits": {"max_total_seconds": 0.5}}
        children = []
        spawn = subprocess.Popen

        def capture(*args, **kwargs):
            child = spawn(*args, **kwargs)
            children.append(child)
            return child

        with TemporaryDirectory() as td, patch.dict("os.environ", {"no_proxy": "localhost"}):
            journal = PlannerAttemptJournal(Path(td) / "attempts.json", binding={}, context_sha="a" * 64)
            delayed = "import time\ntime.sleep(5)\n" + planner_connection._LOOKUP
            with (patch.object(planner_connection, "_LOOKUP", delayed),
                  patch.object(subprocess, "Popen", side_effect=capture),
                  self.assertRaises(Refusal) as caught):
                start = time.monotonic()
                run_model_planner(_request(), planner_config=config,
                                  transport=HttpStageTransport(env={}), attempt_journal=journal)
            elapsed = time.monotonic() - start
            self.assertEqual(caught.exception.code, "budget_exceeded")
            self.assertGreaterEqual(elapsed, 0.45)
            self.assertLess(elapsed, 1.5)
            self.assertEqual(len(children), 1)
            self.assertIsNotNone(children[0].returncode)
            self.assertEqual(journal.new_sends, 0)
            self.assertFalse(journal.path.exists())

    def test_resolver_and_candidate_sockets_share_the_dispatch_window(self):
        import socket
        from manager_sensei import planner_connection

        now, waits = [0.0], []
        real_lookup = planner_connection._addresses
        real_connect = socket.socket.connect

        def candidates(host, port, deadline):
            self.assertEqual(host, "localhost")
            choices = real_lookup(host, port, deadline)
            local = next(item for item in choices if item[4][0] == "127.0.0.1")
            now[0] += 0.125
            return [local, local, local]

        def timed_connect(sock, address):
            waits.append(sock.gettimeout())
            now[0] += 0.25
            return real_connect(sock, address)

        # Bind without listening so both real loopback connects are refused.
        # The third address must never be attempted after expiry.
        with socket.socket() as bound, patch.dict("os.environ", {"no_proxy": "localhost"}):
            bound.bind(("127.0.0.1", 0))
            endpoint = f"http://localhost:{bound.getsockname()[1]}/api/chat"
            config = {"default": dict(CFG["default"], endpoint=endpoint, allow_custom_endpoint=True),
                      "limits": {"stage_timeout_seconds": 0.625}}
            with (patch("time.monotonic", side_effect=lambda: now[0]),
                  patch.object(planner_connection, "_addresses", side_effect=candidates),
                  patch.object(socket.socket, "connect", timed_connect), self.assertRaises(Refusal) as caught):
                run_model_planner(_request(), planner_config=config, transport=HttpStageTransport(env={}))
            self.assertEqual(caught.exception.code, "budget_exceeded")
            self.assertEqual(waits, [0.5, 0.25])

    def test_http_transport_rejects_redirects_without_a_second_request(self):
        from dataclasses import replace
        from email.message import Message
        from http.client import HTTPSConnection
        from urllib.request import build_opener, HTTPSHandler
        from urllib.response import addinfourl

        def checked_opener(*handlers):
            opener = build_opener(*handlers)
            self.assertEqual(sum(isinstance(h, HTTPSHandler) for h in opener.handlers), 1)
            return opener

        route = replace(resolve_stage_routes(CFG, env={}, require_credentials=False)["product"],
                        endpoint="https://planner.invalid/api/chat", api_key_env="FIXTURE_KEY")
        transport = HttpStageTransport(env={"FIXTURE_KEY": "fixture-only"})
        # Leave the opener's handler chain intact. Replace only the wire.
        for status in (301, 302, 303, 307, 308):
            for location in ("/moved", "https://other.invalid/moved"):
                headers = Message()
                headers["Location"] = location
                reply = addinfourl(io.BytesIO(), headers, route.endpoint, code=status)
                reply.msg = "Redirect"
                with (self.subTest(status=status, location=location), reply,
                      patch("urllib.request.build_opener", side_effect=checked_opener),
                      patch("urllib.request.AbstractHTTPHandler.do_open",
                            side_effect=[reply, AssertionError("unexpected second request")]) as send):
                    with self.assertRaises(Refusal) as caught:
                        transport.call(route, [], max_response_bytes=4096)
                    self.assertEqual(caught.exception.code, "provider_http_error")
                    send.assert_called_once()
                    make_connection, request = send.call_args.args
                    connection = make_connection(request.host, **send.call_args.kwargs)
                    try:
                        self.assertIsInstance(connection, HTTPSConnection)
                        self.assertIsNone(connection.sock)
                    finally:
                        connection.close()
                    self.assertEqual(request.full_url, route.endpoint)
                    self.assertEqual(request.get_method(), "POST")
                    self.assertEqual(request.get_header("Authorization"), "Bearer fixture-only")
                    self.assertTrue(reply.closed)

    def test_http_request_setup_consumes_dispatch_time_before_any_send(self):
        from urllib.request import Request

        for delay in (4, 6):
            now = [0.0]

            def build(*args, **kwargs):
                now[0] += delay
                return Request(*args, **kwargs)

            with self.subTest(delay=delay), TemporaryDirectory() as td, patch(
                "time.monotonic", side_effect=lambda: now[0],
            ), patch("urllib.request.Request", side_effect=build), patch(
                "urllib.request.OpenerDirector.open", return_value=io.BytesIO(b'{"done":false}'),
            ) as send:
                journal = PlannerAttemptJournal(Path(td) / "attempts.json", binding={}, context_sha="a" * 64)
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(_request(), planner_config={**CFG, "limits": {"max_total_seconds": 5}},
                                      transport=HttpStageTransport(env={}), attempt_journal=journal)
                if delay < 5:
                    self.assertEqual(send.call_args.kwargs["timeout"], 1)
                    self.assertEqual(caught.exception.code, "incomplete_stage_output")
                    self.assertEqual(journal.new_sends, 1)
                else:
                    self.assertEqual(caught.exception.code, "budget_exceeded")
                    send.assert_not_called()
                    self.assertEqual(journal.new_sends, 0)
                    self.assertFalse(journal.path.exists())

    def test_intake_and_method_errors_stop_both_cli_paths_before_dispatch(self):
        from contextlib import redirect_stdout
        from manager_sensei.cli import main
        from manager_sensei.core import canonical

        with TemporaryDirectory() as td:
            cfg, req, methods = (Path(td) / name for name in ("planner.json", "request.json", "methods.json"))
            cfg.write_text(json.dumps(CFG))
            request = _request(limits={"input_bytes": 4096}, non_goals=["é"])
            request["non_goals"][0] += "x" * (4096 - len(canonical(request)))
            self.assertEqual(len(canonical(request)), 4096)
            req.write_bytes(canonical(request))
            common = ["--input", str(req), "--planner-config", str(cfg), "--json"]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["initiative", "plan-explain", *common]), 0)

            def refused(expected, *flags):
                for action in (["plan-explain"], ["plan", "--proposal-source", "model"]):
                    with self.subTest(action=action, expected=expected), patch(
                        "urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected dispatch"),
                    ) as send:
                        output = io.StringIO()
                        with redirect_stdout(output):
                            self.assertEqual(main(["initiative", *action, *common, *flags]), 2)
                        error = json.loads(output.getvalue())["error"]
                        self.assertEqual(error["code"], expected)
                        self.assertIn("persona" if flags else "input_bytes", error["message"])
                        send.assert_not_called()

            request["non_goals"][0] += "x"
            req.write_bytes(canonical(request))
            refused("input_too_large")
            req.write_bytes(canonical(_request()))
            for malformed in ({"product": [{"skill_id": []}]}, {"architect": 1}, [{"skill_id": "bad"}]):
                methods.write_text(json.dumps(malformed))
                refused("invalid_contract", "--persona-methods", str(methods))
                tx = ScriptedTransport([])
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(_request(), planner_config=CFG, persona_methods=malformed, transport=tx)
                self.assertEqual(caught.exception.code, "invalid_contract")
                self.assertEqual(tx.calls, [])

    def test_dangling_plan_receipt_entry_refuses_before_dispatch(self):
        from contextlib import redirect_stdout
        from manager_sensei.cli import main

        with TemporaryDirectory() as td:
            cfg, req, out = (Path(td) / name for name in ("planner.json", "request.json", "receipt.json"))
            cfg.write_text(json.dumps(CFG))
            req.write_text(json.dumps(_request()))
            missing = Path(td) / "missing.json"
            out.symlink_to(missing)
            args = ["initiative", "plan", "--proposal-source", "model", "--input", str(req),
                    "--planner-config", str(cfg), "--plan-receipt-out", str(out), "--json"]
            output = io.StringIO()
            with redirect_stdout(output), patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("dispatch")) as send:
                self.assertEqual(main(args), 3)
            self.assertEqual(json.loads(output.getvalue())["error"]["code"], "output_exists")
            send.assert_not_called()
            self.assertTrue(out.is_symlink())
            self.assertFalse(missing.exists())

    def test_receipt_write_race_preserves_hold_and_does_not_overwrite(self):
        from contextlib import redirect_stdout
        from manager_sensei.cli import main

        with TemporaryDirectory() as td:
            cfg, req, out = (Path(td) / name for name in ("planner.json", "request.json", "hold.json"))
            cfg.write_text(json.dumps(CFG))
            req.write_text(json.dumps(_request()))
            args = ["initiative", "plan", "--proposal-source", "model", "--input", str(req),
                    "--planner-config", str(cfg), "--plan-receipt-out", str(out), "--json"]

            def provider(*args, **kwargs):
                out.write_text("pre-existing evidence")
                return io.BytesIO(b'{"message":{"content":"PRIVATE_OUTPUT"},"done_reason":"length"}')

            stream = io.StringIO()
            with redirect_stdout(stream), patch("urllib.request.OpenerDirector.open", side_effect=provider) as send:
                self.assertEqual(main(args), 3)
            send.assert_called_once()
            self.assertEqual(out.read_text(), "pre-existing evidence")
            error = json.loads(stream.getvalue())["error"]
            self.assertEqual(error["code"], "incomplete_stage_output")
            self.assertEqual(error["receipt_write_error"]["code"], "output_exists")
            self.assertEqual(error["receipt"]["calls_made"], 1)
            self.assertEqual(error["receipt"]["budget"]["attempts"][0]["finish_reason"], "length")
            self.assertNotIn("PRIVATE_OUTPUT", stream.getvalue())
            with redirect_stdout(io.StringIO()), patch("urllib.request.OpenerDirector.open") as send:
                self.assertEqual(main(args), 3)
            send.assert_not_called()

    def test_dispatch_hold_preserves_evidence_when_duration_is_not_finite(self):
        from manager_sensei.core import canonical
        from manager_sensei.planner_contracts import PlannerDispatchHold

        for value in (float("inf"), float("nan")):
            with self.subTest(duration=value):
                budget = build_planner_budget()
                budget.record_attempt(request_bytes=45)
                budget.attempts.append({"stage": "product", "elapsed_seconds": value,
                                        "finish_reason": "interrupted_http_body", "response_bytes": 19})
                budget.record_response(response_bytes=19)
                hold = PlannerDispatchHold(Refusal("planner_attempt_uncertain", "hold", 3),
                                           stage="product", budget=budget)
                receipt = json.loads(canonical(hold.receipt))
                self.assertEqual((receipt["reason"], receipt["calls_made"]), ("planner_attempt_uncertain", 1))
                evidence = receipt["budget"]
                self.assertIsNone(evidence["observed_call_seconds"])
                self.assertIsNone(evidence["other_wall_seconds"])
                self.assertIsNone(evidence["attempts"][0]["elapsed_seconds"])
                self.assertEqual(evidence["attempts"][0]["finish_reason"], "interrupted_http_body")
                self.assertEqual((evidence["bytes_sent"], evidence["bytes_received"]), (45, 19))

    def test_completed_plan_remains_available_if_receipt_storage_fails(self):
        from contextlib import redirect_stdout
        from manager_sensei.cli import main

        with TemporaryDirectory() as td:
            cfg, req, out = (Path(td) / name for name in ("planner.json", "request.json", "receipt.json"))
            request = _request()
            brief = _pm_brief(request)
            arch = _arch(request, brief)
            cfg.write_text(json.dumps(CFG))
            req.write_text(json.dumps(request))
            args = ["initiative", "plan", "--proposal-source", "model", "--input", str(req),
                    "--planner-config", str(cfg), "--plan-receipt-out", str(out), "--json"]
            replies = [io.BytesIO(json.dumps({"message": {"content": json.dumps(doc)},
                                              "done_reason": "stop"}).encode())
                       for doc in (brief, arch, _delivery(request, arch))]
            stream = io.StringIO()
            with redirect_stdout(stream), patch("urllib.request.OpenerDirector.open", side_effect=replies) as send, patch(
                "manager_sensei.initiative_cli.write_render_exclusive", side_effect=OSError("storage unavailable"),
            ):
                self.assertEqual(main(args), 4)
            response = json.loads(stream.getvalue())
            self.assertFalse(response["ok"])
            self.assertEqual(response["error"]["code"], "local_operation_failed")
            self.assertTrue(response["data"]["valid"])
            self.assertIsNotNone(response["data"]["draft"]["compiled_plan"])
            self.assertEqual(response["data"]["receipt"]["calls_made"], 3)
            self.assertEqual(send.call_count, 3)
            self.assertFalse(out.exists())

    def test_cli_writes_redacted_hold_receipt_without_repair(self):
        from contextlib import redirect_stdout
        from manager_sensei.cli import main

        with TemporaryDirectory() as td:
            req = Path(td) / "request.json"
            req.write_text(json.dumps(_request()))
            cfg = Path(td) / "planner.json"
            cfg.write_text(json.dumps(CFG))
            out = Path(td) / "hold.json"
            partial = b'{"message":{"content":"PRIVATE_OUTPUT"},"done":true,"done_reason":"length"}'
            stream = io.StringIO()
            args = ["manager-sensei", "initiative", "plan", "--proposal-source", "model", "--input", str(req),
                    "--planner-config", str(cfg), "--plan-receipt-out", str(out), "--json"]
            with patch.object(sys, "argv", args), redirect_stdout(stream), patch(
                "urllib.request.OpenerDirector.open", return_value=io.BytesIO(partial)
            ) as send:
                self.assertEqual(main(), 3)
            send.assert_called_once()
            error = json.loads(stream.getvalue())["error"]
            self.assertEqual(error["code"], "incomplete_stage_output")
            self.assertEqual(json.loads(out.read_text()), error["receipt"])
            self.assertEqual(error["receipt"]["budget"]["attempts"][0]["finish_reason"], "length")
            self.assertNotIn("PRIVATE_OUTPUT", stream.getvalue() + out.read_text())

    def test_required_late_method_and_invalid_pinned_context_hold_before_any_send(self):
        from manager_sensei.planner_projections import MAX_PINNED_EVIDENCE_BYTES

        for extra, code, detail in (
            ({"persona_methods": {"tech_lead": [{"skill_id": "pstack.principle-prove-it-works", "required": True}]}},
             "missing_required_method", "No method pack supplied"),
            ({"pinned_evidence": [{"path": "a.py", "excerpt": "x" * MAX_PINNED_EVIDENCE_BYTES}]},
             "budget_exceeded", "Pinned evidence needs"),
            ({"pinned_evidence": [{"path": "a.py"}]}, "invalid_contract", "requires a path and a complete excerpt"),
            ({"pinned_evidence": [None]}, "invalid_contract", "requires a path and a complete excerpt"),
        ):
            with self.subTest(code=code, detail=detail):
                tx = ScriptedTransport([])
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(_request(), planner_config=CFG, transport=tx, **extra)
                self.assertEqual(caught.exception.code, code)
                self.assertIn(detail, caught.exception.message)
                self.assertEqual(tx.calls, [])

    def test_socket_wait_decreases_and_short_http_envelopes_cannot_pass(self):
        from types import SimpleNamespace
        from manager_sensei.planner_transport import _DeadlineResponse

        now = [0.0]

        class Stream(io.BytesIO):
            def readinto(self, target):
                now[0] += 1
                return super().readinto(memoryview(target)[:30])

        route = resolve_stage_routes(CFG, env={}, require_credentials=False)["product"]
        raw = b'{"message": {"content": "{}"}, "done": true}'
        for remaining in (0, 12):
            waits = []
            headers = f"HTTP/1.1 200 OK\r\nContent-Length: {len(raw) + remaining}\r\n\r\n"
            stream = io.BufferedReader(Stream(headers.encode() + raw))
            sock = SimpleNamespace(makefile=lambda mode: stream, settimeout=waits.append)
            with patch("time.monotonic", side_effect=lambda: now[0]):
                response = _DeadlineResponse(sock, deadline=now[0] + 120)
                response.begin()
                with patch("urllib.request.OpenerDirector.open", return_value=response):
                    result = HttpStageTransport(env={}).call(route, [], max_response_bytes=4096)
            self.assertGreaterEqual(len(waits), 3)
            self.assertEqual(waits, [120 - i for i in range(len(waits))])
            self.assertEqual(result.response_bytes, len(raw))
            if remaining:
                with self.assertRaises(Refusal):
                    result.require_complete("product")
                self.assertTrue(result.evidence()["response_is_prefix"])
            else:
                result.require_complete("product")

    def test_repair_diagnostics_are_complete_and_appear_once(self):
        from manager_sensei.planner_projections import _clean_repair_diagnostics
        from manager_sensei.planner_transport import _build_user_message

        diagnostic = [{"code": "x" * 92, "field_or_id": "y" * 145, "reason": "z" * 555 + " TAIL"}]
        projected = _clean_repair_diagnostics(diagnostic)
        self.assertEqual(projected, diagnostic)
        message = _build_user_message({
            "envelope": {"payload": {"repair_diagnostics": projected}}, "repair_diagnostics": diagnostic,
        })
        self.assertEqual(message.count("TAIL"), 1)
        self.assertEqual(json.loads(message)["envelope"]["payload"]["repair_diagnostics"], diagnostic)

    def test_per_call_timeout_includes_pre_send_marker(self):
        now = [0.0]
        cfg = dict(CFG, default=dict(CFG["default"], timeout_seconds=1))
        with TemporaryDirectory() as td, patch("time.monotonic", side_effect=lambda: now[0]):
            journal = PlannerAttemptJournal(Path(td) / "attempts.json", binding={}, context_sha="a" * 64)
            persist = journal._persist

            def slow_marker():
                persist()
                if journal.doc["attempts"].get("product:1", {}).get("state") == "possibly_sent":
                    now[0] += 2

            tx = ScriptedTransport([])
            with patch.object(journal, "_persist", side_effect=slow_marker), self.assertRaises(Refusal) as caught:
                run_model_planner(_request(), planner_config=cfg, transport=tx, attempt_journal=journal)
            self.assertEqual(caught.exception.code, "budget_exceeded")
            self.assertEqual(tx.calls, [])
            self.assertEqual(journal.new_sends, 0)
            self.assertFalse(journal.path.exists())

    def test_deadline_expiring_while_marking_send_clears_only_unsent_attempt(self):
        now = [0.0]
        with TemporaryDirectory() as td, patch("time.monotonic", side_effect=lambda: now[0]):
            journal = PlannerAttemptJournal(Path(td) / "attempts.json", binding={}, context_sha="a" * 64)
            persist = journal._persist

            def slow_marker():
                persist()
                if journal.doc["attempts"].get("architect:1", {}).get("state") == "possibly_sent":
                    now[0] += 301

            tx = ScriptedTransport([_pm_brief(_request())])
            with patch.object(journal, "_persist", side_effect=slow_marker), self.assertRaises(Refusal) as caught:
                run_model_planner(_request(), planner_config=CFG, transport=tx, attempt_journal=journal)
            self.assertEqual(caught.exception.code, "budget_exceeded")
            self.assertEqual([x["route"].stage for x in tx.calls], ["product"])
            self.assertEqual(journal.new_sends, 1)
            saved = json.loads(journal.path.read_text())["attempts"]
            self.assertEqual(list(saved), ["product:1"])
            self.assertEqual(saved["product:1"]["state"], "completed")
            budget = caught.exception.receipt["budget"]
            self.assertEqual(budget["calls_used"], 1)
            self.assertEqual(budget["bytes_sent"], saved["product:1"]["request_bytes"])

    def test_write_timeout_keeps_charge_and_does_not_reuse_prior_wire(self):
        with TemporaryDirectory() as td:
            path = Path(td) / "attempts.json"
            journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
            journal.doc["attempts"]["product:1"] = {
                "state": "prepared", "wire": {"response_sha256": "a" * 64}, "response_bytes": 42,
            }
            with patch("urllib.request.OpenerDirector.open", side_effect=TimeoutError("write")) as send:
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(_request(), planner_config=CFG, transport=HttpStageTransport(env={}),
                                      attempt_journal=journal)
            send.assert_called_once()
            self.assertEqual(caught.exception.code, "planner_attempt_uncertain")
            held = caught.exception.receipt["budget"]
            self.assertEqual((held["calls_used"], held["bytes_received"]), (1, 0))
            saved = json.loads(path.read_text())["attempts"]["product:1"]
            self.assertEqual(saved["state"], "possibly_sent")
            self.assertGreater(saved["request_bytes"], 0)
            self.assertEqual(held["bytes_sent"], saved["request_bytes"])
            self.assertNotIn("wire", saved)
            self.assertNotIn("response_bytes", saved)
            self.assertEqual(journal.receipts(), [])

    def test_interrupted_read_charges_prefix_and_keeps_uncertain_attempt(self):
        import hashlib
        import http.client

        prefix = b'{"message": {"content": "unpublished partial output'

        class Interrupted(io.BytesIO):
            def read1(self, n):
                if self.tell():
                    raise failure
                return super().read1(n)

        for failure, tail in ((TimeoutError(), b""), (http.client.IncompleteRead(b"abc"), b"abc")):
            with self.subTest(error=type(failure)), TemporaryDirectory() as td, patch(
                "urllib.request.OpenerDirector.open", return_value=Interrupted(prefix),
            ) as send:
                path = Path(td) / "attempts.json"
                journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(_request(), planner_config=CFG, transport=HttpStageTransport(env={}),
                                      attempt_journal=journal)
                self.assertEqual(caught.exception.code, "planner_attempt_uncertain")
                row = json.loads(path.read_text())["attempts"]["product:1"]
                self.assertEqual(row["state"], "possibly_sent")
                self.assertNotIn("unpublished", path.read_text())
                self.assertEqual(row["response_bytes"], len(prefix + tail))
                self.assertEqual(row["wire"]["response_sha256"], hashlib.sha256(prefix + tail).hexdigest())
                self.assertTrue(row["wire"]["response_is_prefix"])
                self.assertEqual(caught.exception.receipt["budget"]["bytes_received"], len(prefix + tail))
                with self.assertRaises(Refusal) as retry:
                    run_model_planner(_request(), planner_config=CFG, transport=HttpStageTransport(env={}),
                                      attempt_journal=PlannerAttemptJournal(path, binding={}, context_sha="a" * 64))
                self.assertEqual(retry.exception.code, "planner_attempt_uncertain")
                restored = retry.exception.receipt["budget"]
                self.assertEqual(restored["bytes_received"], len(prefix + tail))
                attempt, = restored["attempts"]
                self.assertEqual(attempt["response_sha256"], row["wire"]["response_sha256"])
                self.assertTrue(attempt["response_is_prefix"])
                self.assertEqual(send.call_count, 1)

    def test_remaining_deadline_bounds_send_and_late_results_do_not_repair(self):
        now = [0.0]
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)

        class Delayed(ScriptedTransport):
            def call(self, route, messages, **kwargs):
                now[0] += 119 if route.stage == "product" else 2
                return super().call(route, messages, **kwargs)

        tx = Delayed([brief, arch])
        with TemporaryDirectory() as td, patch("time.monotonic", side_effect=lambda: now[0]):
            journal = PlannerAttemptJournal(Path(td) / "attempts.json", binding={}, context_sha="a" * 64)
            with self.assertRaises(Refusal) as caught:
                run_model_planner(req, planner_config={**CFG, "limits": {"max_total_seconds": 120}},
                                  transport=tx, attempt_journal=journal)
            late = json.loads(journal.path.read_text())["attempts"]["architect:1"]
            self.assertEqual(late["state"], "rejected")
            self.assertEqual(late["refusal"]["code"], "budget_exceeded")
            self.assertNotIn("artifact", late)
            self.assertEqual(caught.exception.receipt["held_at_stage"], "architect")
        self.assertEqual(caught.exception.code, "budget_exceeded")
        self.assertEqual([c["route"].timeout_seconds for c in tx.calls], [120, 1])
