"""Installed planner entry point and independent counted provider fixtures."""
from __future__ import annotations

from collections import Counter
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from manager_sensei.core import Refusal, canonical
from manager_sensei.llm_routing import resolve_route_fields
from manager_sensei.planner_contracts import OPENAI_FIRST_PARTY_ENDPOINT, PlannerBudget, resolve_stage_routes
from manager_sensei.planner_transport import HttpStageTransport, _build_request_body, invoke_stage_call
from manager_sensei.planner_cli_transport import PlannerStageTransport, _clean_process, _native_result, _run
from manager_sensei.privacy_sanitizer import SanitizerSession
from native_planner_fixture import source_cli_env
from test_planner_orchestrator import _arch, _delivery, _pm_brief, _request
from test_workspace_planner_attempts import _cli, _fixture
from test_workspace_planner_resume import _advice_artifact, _specialist_overlay

ROOT = Path(__file__).resolve().parents[1]


class DirectPlanningRoutes(unittest.TestCase):
    def test_first_party_selector_and_legacy_compatible_remain_distinct(self):
        legacy = {"default": {"provider": "openai-compatible", "model": "legacy",
                              "endpoint": "https://example.com/v1/chat/completions", "api_key_env": "CUSTOM_KEY"}}
        selected = resolve_stage_routes(legacy, env={"OPENAI_API_KEY": "local-fixture"},
                                        repository_config={}, invocation_route={
                                            "provider": "openai", "model": "gpt-6.2-sol", "reasoning": "medium",
                                        })
        for route in selected.values():
            self.assertEqual(route.public_summary(), {"provider": "openai", "model": "gpt-6.2-sol"})
            self.assertEqual(route.endpoint, OPENAI_FIRST_PARTY_ENDPOINT)
            self.assertEqual(route.api_key_env, "OPENAI_API_KEY")
            self.assertEqual(_build_request_body(route, []), {
                "model": "gpt-6.2-sol", "messages": [],
                "reasoning_effort": "medium", "response_format": {"type": "json_object"},
            })
        for route in resolve_stage_routes(legacy, env={"CUSTOM_KEY": "local-fixture"}, repository_config={}).values():
            self.assertEqual(route.provider, "openai-compatible")
            self.assertEqual(route.endpoint, "https://example.com/v1/chat/completions")
        for override in ({"endpoint": "https://example.com/v1/chat/completions", "allow_custom_endpoint": True},
                         {"api_key_env": "CUSTOM_KEY"}, {"endpoint": "https://api.openai.com/v1/responses"}):
            with self.subTest(override=override), self.assertRaises(Refusal) as error:
                resolve_stage_routes({"default": {"provider": "openai", "model": "gpt-6.2-sol", **override}},
                                     require_credentials=False, repository_config={}, env={})
            self.assertEqual(error.exception.code, "unavailable_route")

    def test_unrelated_consumer_keeps_legacy_openai_normalization(self):
        for tool in ("code", "qa", "review", "manager"):
            with self.subTest(tool=tool):
                route, _ = resolve_route_fields(tool, "external", native_layers=[("old", {
                    "provider": "openai", "model": "fixture",
                })], repository_config={}, env={})
                self.assertEqual(route["provider"], "openai-compatible")

    def test_gemini_native_generate_content_envelope_and_usage(self):
        model = "gemini-3.8-flash"
        route = resolve_stage_routes({"default": {"provider": "gemini", "model": model}},
                                     env={"GEMINI_API_KEY": "synthetic"}, repository_config={})["product"]
        transport = HttpStageTransport(env={"GEMINI_API_KEY": "synthetic"})
        messages = [{"role": "system", "content": "contract"}, {"role": "user", "content": "input"}]
        result_doc = {"modelVersion": model, "candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"thought": True, "text": "not the result"}, {"text": '{"valid":true}'},
        ]}}], "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 2, "totalTokenCount": 17}}
        with patch("urllib.request.OpenerDirector.open", return_value=io.BytesIO(canonical(result_doc))) as send:
            value = transport.call(route, messages, max_response_bytes=2048)
            req = send.call_args.args[0]
        self.assertEqual(req.full_url, f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent")
        self.assertEqual(req.get_header("X-goog-api-key"), "synthetic")
        self.assertIsNone(req.get_header("Authorization"))
        self.assertEqual(json.loads(req.data), {
            "systemInstruction": {"parts": [{"text": "contract"}]},
            "contents": [{"role": "user", "parts": [{"text": "input"}]}],
            "generationConfig": {"candidateCount": 1, "responseMimeType": "application/json", "temperature": 0},
        })
        self.assertEqual((value.text, value.observed_model, value.total_tokens, value.cost_usd),
                         ('{"valid":true}', model, 17, None))
        for finish in ("MAX_TOKENS", "SAFETY"):
            with self.subTest(finish=finish):
                result_doc["candidates"][0]["finishReason"] = finish
                with patch("urllib.request.OpenerDirector.open", return_value=io.BytesIO(canonical(result_doc))):
                    value = transport.call(route, messages, max_response_bytes=2048)
                with self.assertRaises(Refusal):
                    value.require_complete("product")
        result_doc["candidates"][0]["finishReason"] = "STOP"
        for parts in ([{"thought": True, "text": "only thoughts"}], [{"thoughtSignature": "opaque"}],
                      [{"text": "[]"}], [{"text": '{"valid":true}{"extra":true}'}],
                      [{"text": '{"duplicate":1,"duplicate":2}'}]):
            with self.subTest(parts=parts):
                result_doc["candidates"][0]["content"]["parts"] = parts
                with patch("urllib.request.OpenerDirector.open", return_value=io.BytesIO(canonical(result_doc))):
                    value = transport.call(route, messages, max_response_bytes=2048)
                self.assertEqual(value.finish_reason, "invalid_envelope")
                self.assertFalse(value.text)
        for invalid in ("../requests", "gpt-6.2-sol"):
            with self.subTest(model=invalid), self.assertRaises(Refusal) as error:
                resolve_stage_routes({"default": {"provider": "gemini", "model": invalid}},
                                     require_credentials=False, repository_config={}, env={})
            self.assertEqual(error.exception.code, "incompatible_model")


@unittest.skipUnless(os.name == "posix", "Native subprocess planner profile requires POSIX")
class CodexPlanningRoutes(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(TemporaryDirectory())
        self.root = Path(self.temp).resolve()
        self.account = self.root / "account"
        self.account.mkdir()
        self.request = _request()
        product = _pm_brief(self.request)
        architecture = _arch(self.request, product)
        self.responses = {
            "product": product,
            "architect": architecture,
            "tech_lead": _delivery(self.request, architecture),
            "integration_specialist": _advice_artifact(self.request, "integration_specialist"),
        }
        self.input = self.write("input.json", self.request)
        self.executable = self.root / "codex-fixture"
        self.calls = self.root / "calls.jsonl"
        self.preflight = self.root / "preflight"
        self.driver_state = self.root / "result-mode"
        self.driver_state.write_text("complete")
        responses = self.write("responses.json", self.responses)
        self.executable.write_text(f"#!{sys.executable}\n" + f"""
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
state = Path({str(self.driver_state)!r}).read_text()
assert 'OPENAI_API_KEY' not in os.environ
assert os.environ['CODEX_HOME'] == {str(self.account)!r}
assert os.environ['HOME'] == os.getcwd()
if args in [['--version'], ['login', 'status']]:
    with open({str(self.preflight)!r}, 'a') as log:
        log.write(args[0] + '\\n')
    if args == ['--version']:
        print('codex-cli 0.163.0' if state != 'wrong-version' else 'codex-cli 0.1.0')
    else:
        print('Logged in using ChatGPT' if state != 'api-account' else 'Logged in using an API key', file=sys.stderr)
    raise SystemExit()
assert args[0] == 'exec' and args[-1] == '-' and '--json' in args and '--ephemeral' in args
assert '--ignore-user-config' in args and '--ignore-rules' in args
prompt = sys.stdin.read()
packet = json.loads(prompt.split('without tools.\\n', 1)[1])
stage = packet['envelope']['stage']
model = args[args.index('--model') + 1]
with open({str(self.calls)!r}, 'a') as log:
    log.write(json.dumps({{'stage': stage, 'model': model, 'packet': packet, 'wire': prompt}}) + '\\n')
answer = json.loads(Path({str(responses)!r}).read_text())[stage]
if state == 'oversized':
    print('x' * 262144)
    raise SystemExit()
if state == 'timeout':
    print('x', flush=True)
    time.sleep(60)
events = [
    {{'type': 'thread.started', 'thread_id': 'test-thread'}},
    {{'type': 'turn.started'}},
    {{'type': 'item.completed', 'item': {{'type': 'agent_message', 'text': json.dumps(answer)}}}},
    {{'type': 'turn.completed', 'usage': {{'input_tokens': 11, 'output_tokens': 7}}}},
]
if state == 'missing-start':
    events.pop(1)
if state == 'tool':
    events.insert(2, {{'type': 'item.started', 'item': {{'type': 'command_execution'}}}})
for row in events:
    print(json.dumps(row))
raise SystemExit(4 if state == 'nonzero' else 0)
""")
        self.executable.chmod(0o755)
        self.config = {"default": {"provider": "codex", "model": "gpt-6.2-sol",
                                    "provider_options": {"codex": {"executable": str(self.executable),
                                                                   "account_home": str(self.account)}}}}
        self.config_path = self.write("config.json", self.config)
        self.overlay = self.write("overlay.json", _specialist_overlay(route={
            **self.config["default"], "model": "gpt-6.3-astra",
        }))

    def write(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def cli(self, *args: str):
        installed = os.environ.get("MANAGER_SENSEI_CLI")
        cmd = [installed] if installed else [sys.executable, "-m", "manager_sensei"]
        env = source_cli_env(installed=bool(installed))
        env["OPENAI_API_KEY"] = "should-not-reach-cli"
        run = subprocess.run([*cmd, "initiative", *args, "--json"], cwd=self.root, env=env,
                             capture_output=True, text=True, timeout=25)
        return run, json.loads(run.stdout)

    def plan(self, *extra):
        return self.cli("plan", "--proposal-source", "model", "--input", str(self.input),
                        "--planner-config", str(self.config_path),
                        "--trusted-profiles", str(ROOT / "examples/initiative/trusted-profiles.json"), *extra)

    def counting_log(self):
        return [json.loads(row) for row in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def test_zero_call_explain_and_real_cli_four_stage_selective_receipts(self):
        r, value = self.cli("plan-explain", "--planner-config", str(self.config_path),
                            "--persona-overlay", str(self.overlay), "--check-credentials")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(value["data"]["calls_made"], 0)
        self.assertEqual(value["data"]["native_cli_profiles"]["product"]["expected_version"], "0.163.0")
        self.assertEqual(self.counting_log(), [])
        self.assertFalse(self.preflight.exists())
        r, value = self.plan("--persona-overlay", str(self.overlay))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = value["data"]
        self.assertEqual(data["receipt"]["calls_made"], 4)
        self.assertFalse(data["receipt"]["delivery_authorized"])
        calls = self.counting_log()
        self.assertEqual([(row["stage"], row["model"]) for row in calls], [
            ("product", "gpt-6.2-sol"), ("architect", "gpt-6.2-sol"),
            ("integration_specialist", "gpt-6.3-astra"), ("tech_lead", "gpt-6.2-sol"),
        ])
        self.assertNotIn("upstream_advice", calls[1]["packet"]["envelope"]["payload"])
        self.assertIn("upstream_advice", calls[-1]["packet"]["envelope"]["payload"])
        import hashlib
        for item, observation in zip(calls, data["receipt"]["budget"]["attempts"], strict=True):
            wire = item["wire"].encode("utf-8")
            self.assertEqual(observation["request_bytes"], len(wire))
            self.assertEqual(observation["request_sha256"], hashlib.sha256(wire).hexdigest())
            self.assertEqual(observation["usage"], {"prompt_tokens": 11, "completion_tokens": 7,
                                                     "total_tokens": 18, "cost_usd": None})
        prior = self.write("prior.json", data["draft"])
        r, replay = self.plan("--persona-overlay", str(self.overlay), "--prior-draft", str(prior))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(replay["data"]["receipt"]["calls_made"], 0)
        self.assertEqual(replay["data"]["effective_plan_digest"], data["effective_plan_digest"])
        self.assertEqual(self.counting_log(), calls)
        self.assertEqual(self.preflight.read_text().splitlines(), ["--version", "login"])

    def test_native_holds_for_wrong_version_login_and_non_planning_events(self):
        for mode, reason, sent in (
            ("wrong-version", "unavailable_route", 0), ("api-account", "missing_credentials", 0),
            ("missing-start", "incomplete_stage_output", 1), ("tool", "incomplete_stage_output", 1),
            ("nonzero", "incomplete_stage_output", 1), ("oversized", "budget_exceeded", 1),
            ("timeout", "budget_exceeded", 1),
        ):
            with self.subTest(mode=mode):
                self.driver_state.write_text(mode)
                self.calls.unlink(missing_ok=True)
                if mode == "timeout":
                    self.config["default"]["timeout_seconds"] = 0.5
                    self.write("config.json", self.config)
                r, result = self.plan()
                self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
                self.assertEqual(result["error"]["code"], reason, r.stdout)
                self.assertEqual(len(self.counting_log()), sent)

    def test_failed_cli_preflight_spends_no_budget_and_writes_no_send_marker(self):
        route = resolve_stage_routes(self.config, repository_config={}, env={"PATH": os.defpath})["product"]
        expected = {"calls": 0, "bytes": 0, "attempts": []}

        def unexpected_dispatch(*_):
            self.fail("a preflight error reserved a model dispatch")

        budget = PlannerBudget(before_dispatch=unexpected_dispatch)
        self.driver_state.write_text("wrong-version")
        with self.assertRaises(Refusal) as error:
            invoke_stage_call(
                stage="product", route=route, budget=budget, sanitizer=SanitizerSession(),
                transport=PlannerStageTransport(env={"PATH": os.defpath}), system_prompt="Synthetic planner",
                prompt_version="fixture", envelope={"payload": {}}, projected_fields=[],
                projected_fields_digest="fixture", operation_id="fixture",
            )
        self.assertEqual(error.exception.code, "unavailable_route")
        self.assertEqual({"calls": budget.calls_used, "bytes": budget.bytes_sent,
                          "attempts": budget.attempts}, expected)
        self.assertEqual(self.counting_log(), [])

    def test_size_and_deadline_evidence_survive_unconfirmed_cleanup(self):
        # Reap the real fixture to avoid a process leak, then simulate the
        # absence of cleanup proof independently of the observed wire result.
        def cleanup_without_receipt(process):
            self.assertTrue(_clean_process(process))
            return False

        for script, cap, seconds, reason in (
            ("print('x' * 8192)", 20, 5, "response_byte_limit"),
            ("import time; print('prefix', flush=True); time.sleep(30)", 500, 0.5, "interrupted_cli_output"),
        ):
            with self.subTest(reason=reason), patch(
                "manager_sensei.planner_cli_transport._clean_process", side_effect=cleanup_without_receipt,
            ):
                result = _run([sys.executable, "-c", script], cwd=self.root,
                              env={"PATH": os.defpath, "HOME": str(self.root)}, payload=b"",
                              deadline=time.monotonic() + seconds, cap=cap)
                self.assertEqual(result.failure, reason)
                self.assertFalse(result.cleanup_confirmed)
                self.assertEqual(len(result.raw), cap + 1 if reason == "response_byte_limit" else len(b"prefix\n"))
                self.assertFalse(_native_result(result).evidence()["process_cleanup_confirmed"])

    def test_unexpected_read_interruption_preserves_exception_and_reaps_process(self):
        for failure in (AssertionError("read failure"), KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__), patch(
                "manager_sensei.planner_cli_transport._read_process", side_effect=failure,
            ), patch("manager_sensei.planner_cli_transport._clean_process", wraps=_clean_process) as cleanup:
                with self.assertRaises(type(failure)) as error:
                    _run([sys.executable, "-c", "import time; time.sleep(30)"], cwd=self.root,
                         env={"PATH": os.defpath}, payload=b"", deadline=time.monotonic() + 5, cap=64)
                self.assertIs(error.exception, failure)
                cleanup.assert_called_once()
                self.assertIsNotNone(cleanup.call_args.args[0].returncode)

    def test_workspace_timeout_holds_uncertain_native_call_without_resume_dispatch(self):
        with TemporaryDirectory(dir=self.root) as temp:
            base = Path(temp)
            _, _, args = _fixture(base, "http://127.0.0.1:1/api/chat")
            self.config["default"]["timeout_seconds"] = 1
            (base / "planner.json").write_text(json.dumps(self.config))
            self.driver_state.write_text("timeout")
            for _ in range(2):
                run = _cli(*args, base=base)
                self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
                self.assertEqual(json.loads(run.stdout)["error"]["code"], "planner_attempt_uncertain")
                self.assertEqual([row["stage"] for row in self.counting_log()], ["product"])

    def test_workspace_restart_does_not_repeat_confirmed_or_uncertain_codex_call(self):
        for mode, hold in (("after_durable_result", False), ("response_not_committed", True)):
            with self.subTest(mode=mode), TemporaryDirectory(dir=self.root) as temp:
                base = Path(temp)
                _, _, args = _fixture(base, "http://127.0.0.1:1/api/chat")
                (base / "planner.json").write_text(json.dumps(self.config))
                self.calls.unlink(missing_ok=True)
                first = _cli(*args, base=base, mode=mode)
                self.assertEqual(first.returncode, 73, first.stdout + first.stderr)
                self.assertEqual([row["stage"] for row in self.counting_log()], ["product"])
                for replay in (False, True):
                    run = _cli(*args, base=base)
                    self.assertEqual(run.returncode, 3 if hold else 0, run.stdout + run.stderr)
                    result = json.loads(run.stdout)
                    if hold:
                        self.assertEqual(result["error"]["code"], "planner_attempt_uncertain")
                    else:
                        self.assertFalse(result["data"]["delivery_authorized"])
                        self.assertEqual(result["data"]["calls_made"], 0 if replay else 2)
                        if not replay:
                            self.assertEqual(result["data"]["total_attempt_calls"], 3)
                self.assertEqual(Counter(row["stage"] for row in self.counting_log()),
                                 Counter({"product": 1} if hold else {"product": 1, "architect": 1, "tech_lead": 1}))
