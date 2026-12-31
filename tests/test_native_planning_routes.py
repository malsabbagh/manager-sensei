"""Installed planner entry point and independent counted provider fixtures."""
from __future__ import annotations

from collections import Counter
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from manager_sensei.cli import main
from manager_sensei.core import Refusal
from manager_sensei.llm_routing import resolve_route_fields
from manager_sensei.planner_cli_profile import native_input, resolve_muse_cli_profile
from manager_sensei.planner_contracts import OPENAI_FIRST_PARTY_ENDPOINT, PlannerBudget, resolve_stage_routes
from manager_sensei.planner_transport import _build_request_body, invoke_stage_call
from manager_sensei.planner_cli_transport import PlannerStageTransport, _clean_process, _native_result, _run
from manager_sensei.planner_gemini_cli import prepare_gemini_home
from manager_sensei.planner_muse_cli import decode_muse_fixture
from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.privacy_sanitizer import SanitizerSession
from native_planner_fixture import source_cli_env
from test_planner_orchestrator import _arch, _delivery, _pm_brief, _request
from test_workspace_planner_attempts import _cli, _fixture
from test_workspace_planner_resume import _advice_artifact, _specialist_overlay

ROOT = Path(__file__).resolve().parents[1]
CODEX_FIXTURE_VERSION = "41.2.3"
CODEX_FIXTURE_MODEL = "fixture-codex-primary"
CODEX_FIXTURE_ALTERNATE = "fixture-codex-alternate"
MUSE_FIXTURE_PROFILE = {"protocol": "muse.cli.staged-jsonl.v1", "version": "1.4.10"}


class DirectPlanningRoutes(unittest.TestCase):
    def test_native_input_requires_one_system_and_one_user_message(self):
        for case in ([], [{"role": "user", "content": "only user"}],
                     [{"role": "system", "content": "system"}, {"role": "assistant", "content": "wrong"}],
                     [{"role": "system", "content": []}, {"role": "user", "content": "user"}]):
            with self.subTest(case=case), self.assertRaises(Refusal) as failed:
                native_input(case)
            self.assertEqual(failed.exception.code, "invalid_contract")

    def test_unadmitted_gemini_api_cannot_fall_back(self):
        with self.assertRaises(Refusal) as exc:
            resolve_stage_routes({"default": {"provider": "gemini", "model": "gemini-3.8-flash"}},
                                 require_credentials=False, repository_config={}, env={})
        self.assertEqual(exc.exception.code, "unavailable_route")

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
        print('codex-cli {CODEX_FIXTURE_VERSION}' if state != 'wrong-version' else 'codex-cli 0.1.0')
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
        self.route = {
            "provider": "codex", "model": CODEX_FIXTURE_MODEL, "reasoning": "high",
            "provider_options": {"codex": {"executable": str(self.executable), "account_home": str(self.account),
                                           "protocol": "codex-exec-jsonl/1", "version": CODEX_FIXTURE_VERSION,
                                           "reasoning_efforts": ["medium", "high"]}},
        }
        self.config = {"default": self.route, "stages": {"tech_lead": dict(self.route)}}
        self.config_path = self.write("config.json", self.config)
        self.overlay = self.write("overlay.json", _specialist_overlay(route={
            **self.route, "model": CODEX_FIXTURE_ALTERNATE,
        }))

    def write(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def cli(self, *args: str, gemini_fixture=False):
        installed = os.environ.get("MANAGER_SENSEI_CLI")
        cmd = [installed] if installed else [sys.executable, "-m", "manager_sensei"]
        env = source_cli_env(installed=bool(installed))
        env["OPENAI_API_KEY"] = "should-not-reach-cli"
        env["GEMINI_API_KEY"] = "direct-api-should-not-reach-cli"
        env["GEMINI_CLI_API_KEY"] = "native-cli-fixture"
        if gemini_fixture:
            python = str(Path(installed).with_name("python")) if installed else sys.executable
            cmd = [python, "-c", f"""
from pathlib import Path
from unittest.mock import patch
from manager_sensei import planner_cli_profile, planner_cli_transport
from manager_sensei.cli import main
original = planner_cli_transport._run
allowed = {{Path(path).resolve() for path in ({str(self.executable)!r}, {str(self.root / 'gemini-fixture')!r})}}
def synthetic_only(argv, **kwargs):
    if Path(argv[0]).resolve() not in allowed:
        raise AssertionError('offline fixture cannot launch a real executable')
    return original(argv, **kwargs)
with patch.object(planner_cli_profile, 'require_gemini_cli_admission'), \\
     patch.object(planner_cli_transport, '_run', side_effect=synthetic_only):
    raise SystemExit(main())
"""]
        run = subprocess.run([*cmd, "initiative", *args, "--json"], cwd=self.root, env=env,
                             capture_output=True, text=True, timeout=25)
        return run, json.loads(run.stdout)

    def plan(self, *extra, gemini_fixture=False):
        return self.cli("plan", "--proposal-source", "model", "--input", str(self.input),
                        "--planner-config", str(self.config_path),
                        "--trusted-profiles", str(ROOT / "examples/initiative/trusted-profiles.json"), *extra,
                        gemini_fixture=gemini_fixture)

    def counting_log(self):
        return [json.loads(row) for row in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def test_zero_call_explain_and_real_cli_four_stage_selective_receipts(self):
        r, value = self.cli("plan-explain", "--planner-config", str(self.config_path),
                            "--persona-overlay", str(self.overlay), "--check-credentials")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(value["data"]["calls_made"], 0)
        workflow = value["data"]
        self.assertEqual(workflow["schema"], "sensei.manager.effective-planning-workflow/1.0")
        profile = workflow["native_cli_profiles"]["product"]
        self.assertEqual(profile["expected_version"], CODEX_FIXTURE_VERSION)
        self.assertEqual(profile["reasoning_effort"], "high")
        self.assertEqual(self.counting_log(), [])
        self.assertFalse(self.preflight.exists())
        r, value = self.plan("--persona-overlay", str(self.overlay))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = value["data"]
        self.assertEqual(data["receipt"]["schema"], "sensei.manager.planner-run-receipt/1.0")
        self.assertEqual(data["receipt"]["calls_made"], 4)
        self.assertFalse(data["receipt"]["delivery_authorized"])
        calls = self.counting_log()
        self.assertEqual([(row["stage"], row["model"]) for row in calls], [
            ("product", CODEX_FIXTURE_MODEL), ("architect", CODEX_FIXTURE_MODEL),
            ("integration_specialist", CODEX_FIXTURE_ALTERNATE), ("tech_lead", CODEX_FIXTURE_MODEL),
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
            self.assertEqual(observation["native_cli_profile"], profile)
        for receipt in data["receipt"]["stage_receipts"]:
            self.assertEqual(receipt["requested_route"], workflow["routes"][receipt["stage"]])
            self.assertIsNone(receipt["observed_route"])
        prior = self.write("prior.json", data["draft"])
        r, replay = self.plan("--persona-overlay", str(self.overlay), "--prior-draft", str(prior))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(replay["data"]["receipt"]["calls_made"], 0)
        self.assertEqual(replay["data"]["effective_plan_digest"], data["effective_plan_digest"])
        self.assertEqual(self.counting_log(), calls)
        self.assertEqual(self.preflight.read_text().splitlines(),
                         ["--version", "login", "--version", "login"])

        self.config["stages"]["tech_lead"]["model"] = CODEX_FIXTURE_ALTERNATE
        self.write("config.json", self.config)
        args = ("--persona-overlay", str(self.overlay), "--prior-draft", str(prior))
        r, held = self.plan(*args)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(held["error"]["code"], "planner_replay_context_changed")
        self.assertEqual(self.counting_log(), calls)
        r, changed = self.plan(*args, "--replan-changed-stages")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        updated = changed["data"]
        self.assertEqual(updated["receipt"]["calls_made"], 1)
        self.assertEqual(updated["receipt"]["reused_stages"], ["product", "architect", "integration_specialist"])
        self.assertEqual(updated["draft"]["source_requirement_sha256"], data["draft"]["source_requirement_sha256"])
        for stage in updated["receipt"]["reused_stages"]:
            self.assertEqual(updated["draft"]["stages"][stage], data["draft"]["stages"][stage])
        self.assertEqual([(row["stage"], row["model"]) for row in self.counting_log()[len(calls):]],
                         [("tech_lead", CODEX_FIXTURE_ALTERNATE)])

    def test_explain_refuses_missing_or_incompatible_profile_without_launch(self):
        for field, value, code in (
            ("protocol", None, "unavailable_route"),
            ("protocol", "other/1", "unavailable_route"),
            ("version", None, "unavailable_route"),
            ("version", "latest", "unavailable_route"),
            ("reasoning_efforts", ["medium"], "unsupported_route_option"),
            ("reasoning_efforts", ["arbitrary"], "unsupported_route_option"),
        ):
            with self.subTest(field=field, value=value):
                route = deepcopy(self.route)
                options = route["provider_options"]["codex"]
                if value is None:
                    options.pop(field)
                else:
                    options[field] = value
                path = self.write("invalid.json", {"default": route})
                r, refused = self.cli("plan-explain", "--planner-config", str(path))
                self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
                self.assertEqual(refused["error"]["code"], code)
        for override, code in (({"model": "use whitespace"}, "incompatible_model"),
                               ({"model": "-leading-dash"}, "incompatible_model"),
                               ({"model": "--output-format=text"}, "incompatible_model"),
                               ({"model": None}, "unavailable_route")):
            route = {**self.route, **override}
            if route["model"] is None:
                del route["model"]
            path = self.write("invalid.json", {"default": route})
            r, refused = self.cli("plan-explain", "--planner-config", str(path))
            self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
            self.assertEqual(refused["error"]["code"], code)
        self.assertFalse(self.preflight.exists())
        self.assertEqual(self.counting_log(), [])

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

    def configure_gemini_fixture(self, stage, model, version="0.74.1", version_line_ending="\n"):
        gemini = self.root / "gemini-fixture"
        gemini_calls = self.root / "gemini-calls"
        gemini.write_text(f"#!{sys.executable}\n" + f"""
import json, os, pathlib, sys
args = sys.argv[1:]
if args == ['--version']:
    assert 'GEMINI_API_KEY' not in os.environ
    print({version!r}, end={version_line_ending!r})
    raise SystemExit()
assert len(args) == 3 and args[0].startswith('--model=') and args[1:] == ['--output-format', 'json']
model = args[0].split('=', 1)[1]
assert 'GEMINI_API_KEY' not in os.environ
assert os.environ['GEMINI_CLI_API_KEY'] == 'native-cli-fixture'
assert os.environ['TERM'] == 'dumb'
assert not any(k in os.environ for k in ('GOOGLE_GEMINI_BASE_URL', 'OPENAI_API_KEY'))
settings_dir = pathlib.Path(os.environ['GEMINI_CLI_HOME']) / '.gemini'
settings = json.loads((settings_dir / 'settings.json').read_text())
assert settings['model']['maxSessionTurns'] == 1 and settings['tools']['core'] == []
assert {{x['model'] for chain in settings['modelConfigs']['modelChains'].values() for x in chain}} == {{model}}
assert all(len(chain) == 1 for chain in settings['modelConfigs']['modelChains'].values())
assert json.loads((settings_dir / 'trustedFolders.json').read_text()) == {{os.getcwd(): 'TRUST_FOLDER'}}
packet = json.loads(sys.stdin.read().split('without tools.\\n', 1)[1])
stage = packet['envelope']['stage']
assert stage == {stage!r}
with open({str(gemini_calls)!r}, 'a') as log:
    log.write(json.dumps({{'stage': stage, 'model': model}}) + '\\n')
response = json.loads(pathlib.Path({str(self.root / 'responses.json')!r}).read_text())[stage]
mode = pathlib.Path({str(self.driver_state)!r}).read_text()
total = 2 if mode in ('multi-call', 'extra-model', 'matching-primary-with-retry') else 1
value = {{'session_id': 'synthetic-session', 'response': json.dumps(response), 'stats': {{
    'models': {{model: {{
      'api': {{'totalRequests': total, 'totalErrors': 0}},
      'tokens': {{'prompt': 11, 'candidates': 4, 'total': 18}},
    }}}},
    'tools': {{'totalCalls': 1 if mode == 'tool' else 0}},
}}}}
if mode == 'error':
    value['error'] = {{'code': 429}}
if mode == 'warning':
    value['warnings'] = ['unverified execution']
attributed = mode in ('matching-primary', 'matching-primary-with-retry', 'matching-primary-with-utility-retry', 'matching-primary-without-row')
if mode == 'extra-model' or attributed:
    value['stats']['models']['utility-model'] = {{
        'api': {{'totalRequests': 2 if mode == 'matching-primary-with-utility-retry' else 1, 'totalErrors': 0}},
        'tokens': {{'prompt': 2, 'candidates': 1, 'total': 3}},
    }}
if attributed:
    value['fixture_primary_model'] = model
if mode == 'matching-primary-without-row':
    del value['stats']['models'][model]
if mode == 'wrong-primary':
    value['fixture_primary_model'] = 'unexpected-primary'
print(json.dumps(value))
""")
        gemini.chmod(0o755)
        self.config["stages"] = {stage: {
            "provider": "gemini-cli", "model": model,
            "provider_options": {"gemini-cli": {
                "executable": str(gemini), "protocol": "gemini-headless-json/1", "version": version,
            }},
        }}
        self.write("config.json", self.config)
        return gemini_calls

    def test_gemini_cli_primary_identity_and_aggregate_usage(self):
        model = "fixture-gemini-alpha"
        gemini_calls = self.configure_gemini_fixture("product", model)
        run, explain = self.cli("plan-explain", "--planner-config", str(self.config_path))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        profile = explain["data"]["native_cli_profiles"]["product"]
        self.assertEqual(profile["adapter"], "gemini-headless-json/1")
        self.assertEqual(profile["expected_version"], "0.74.1")
        self.assertEqual(profile["live_admission"], "held")
        self.assertTrue(profile["fixture_credential_binding_required"])
        self.assertFalse(gemini_calls.exists())
        run, held = self.cli("plan-explain", "--planner-config", str(self.config_path), "--check-credentials")
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertEqual(held["error"]["code"], "provider_route_qualification_required")
        run, held = self.plan()
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertEqual(held["error"]["code"], "provider_route_qualification_required")
        self.assertFalse(gemini_calls.exists())
        self.assertFalse(self.calls.exists())
        route = resolve_stage_routes(self.config, require_credentials=False, repository_config={},
                                     env={"PATH": os.defpath})["product"]
        with patch("manager_sensei.planner_cli_transport._run") as launch:
            with self.assertRaises(Refusal) as error:
                PlannerStageTransport(env={"GEMINI_CLI_API_KEY": "native-cli-fixture"}).preflight(
                    route, deadline=time.monotonic() + 5,
                )
            self.assertEqual(error.exception.code, "provider_route_qualification_required")
            launch.assert_not_called()

        selected = {"provider": "gemini-cli", "model": model}
        for mode, observed, tokens in (
            ("complete", None, (11, 4, 18)),
            ("extra-model", None, (13, 5, 21)),
            ("matching-primary", selected, (13, 5, 21)),
            ("matching-primary-with-utility-retry", selected, (13, 5, 21)),
        ):
            with self.subTest(mode=mode):
                self.driver_state.write_text(mode)
                gemini_calls.unlink(missing_ok=True)
                run, result = self.plan(gemini_fixture=True)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(result["data"]["receipt"]["calls_made"], 3)
                receipt = result["data"]["receipt"]["stage_receipts"][0]
                self.assertEqual(receipt["requested_route"], selected)
                self.assertEqual(receipt["observed_route"], observed)
                prompt, completion, total = tokens
                self.assertEqual(receipt["usage"], {"prompt_tokens": prompt, "completion_tokens": completion,
                                                    "total_tokens": total, "cost_usd": None})
                self.assertEqual([json.loads(row) for row in gemini_calls.read_text().splitlines()],
                                 [{"stage": "product", "model": model}])
        for mode, finish, total_tokens in (
            ("wrong-primary", "model_identity_mismatch", 18),
            ("matching-primary-with-retry", "invalid_cli_envelope", 21),
            ("matching-primary-without-row", "invalid_cli_envelope", 3),
            ("multi-call", "invalid_cli_envelope", None),
            ("tool", "invalid_cli_envelope", None),
            ("error", "invalid_cli_envelope", None),
            ("warning", "invalid_cli_envelope", None),
        ):
            with self.subTest(mode=mode):
                self.driver_state.write_text(mode)
                gemini_calls.unlink()
                self.calls.unlink(missing_ok=True)
                receipt_path = self.root / f"{mode}.json"
                run, result = self.plan("--plan-receipt-out", str(receipt_path), gemini_fixture=True)
                self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
                self.assertEqual(result["error"]["code"], "incomplete_stage_output")
                attempt = json.loads(receipt_path.read_text())["budget"]["attempts"][0]
                self.assertEqual(attempt["finish_reason"], finish)
                self.assertEqual(attempt["usage"]["total_tokens"], total_tokens)
                self.assertEqual([json.loads(row) for row in gemini_calls.read_text().splitlines()],
                                 [{"stage": "product", "model": model}])
                self.assertFalse(self.calls.exists())

    def test_gemini_cli_model_config_changes_only_selected_stage_on_replan(self):
        model, replacement = "fixture-gemini-alpha", "fixture-gemini-beta"
        gemini_calls = self.configure_gemini_fixture("tech_lead", model, version="1.2.3", version_line_ending="\r\n")
        self.driver_state.write_text("matching-primary")
        receipt_path = self.root / "initial-receipt.json"
        run, initial = self.plan("--plan-receipt-out", str(receipt_path), gemini_fixture=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        data = initial["data"]
        previous_receipt = receipt_path.read_bytes()
        self.assertEqual(json.loads(previous_receipt), data["receipt"])
        self.assertEqual(data["receipt"]["stage_receipts"][-1]["observed_route"]["model"], model)
        plan_path = self.write("initial-plan.json", data["plan"])
        run, validated = self.cli("validate", "--plan", str(plan_path), "--trusted-profiles",
                                  str(ROOT / "examples/initiative/trusted-profiles.json"))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(validated["data"]["effective_plan_digest"], data["effective_plan_digest"])
        prior = self.write("prior.json", data["draft"])
        calls = self.counting_log()

        self.config["stages"]["tech_lead"]["model"] = replacement
        self.write("config.json", self.config)
        run, held = self.plan("--prior-draft", str(prior), gemini_fixture=True)
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertEqual(held["error"]["code"], "planner_replay_context_changed")
        run, replanned = self.plan("--prior-draft", str(prior), "--replan-changed-stages", gemini_fixture=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        current = replanned["data"]
        self.assertEqual(current["receipt"]["calls_made"], 1)
        self.assertFalse(current["receipt"]["delivery_authorized"])
        self.assertEqual(current["receipt"]["stage_receipts"][-1]["observed_route"]["model"], replacement)
        self.assertEqual(current["draft"]["source_requirement_sha256"], data["draft"]["source_requirement_sha256"])
        for stage in ("product", "architect"):
            self.assertEqual(current["draft"]["stages"][stage], data["draft"]["stages"][stage])
        self.assertEqual(receipt_path.read_bytes(), previous_receipt)
        self.assertEqual(self.counting_log(), calls)
        self.assertEqual([json.loads(row) for row in gemini_calls.read_text().splitlines()], [
            {"stage": "tech_lead", "model": model}, {"stage": "tech_lead", "model": replacement},
        ])

    def test_gemini_cli_refuses_missing_profile_and_incompatible_version_before_inference(self):
        gemini_calls = self.configure_gemini_fixture("product", "fixture-gemini-alpha")
        stage = self.config["stages"]["product"]
        model = stage.pop("model")
        self.write("config.json", self.config)
        run, held = self.cli("plan-explain", "--planner-config", str(self.config_path))
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertEqual(held["error"]["code"], "unavailable_route")
        stage["model"] = model
        native = stage["provider_options"]["gemini-cli"]
        for field, invalid in (("protocol", "other-dialect/1"), ("version", None)):
            with self.subTest(field=field):
                valid = native[field]
                if invalid is None:
                    del native[field]
                else:
                    native[field] = invalid
                self.write("config.json", self.config)
                run, held = self.cli("plan-explain", "--planner-config", str(self.config_path))
                self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
                self.assertEqual(held["error"]["code"], "unavailable_route")
                native[field] = valid
        native["version"] = "0.90.5"
        self.write("config.json", self.config)
        run, explain = self.cli("plan-explain", "--planner-config", str(self.config_path))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(explain["data"]["native_cli_profiles"]["product"]["expected_version"], "0.90.5")
        run, held = self.plan(gemini_fixture=True)
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertEqual(held["error"]["code"], "unavailable_route")
        self.assertFalse(gemini_calls.exists())
        self.assertFalse(self.calls.exists())

    def test_gemini_cli_fixture_requires_binding_before_preflight_launch(self):
        self.configure_gemini_fixture("product", "fixture-gemini-alpha")
        env = {"PATH": os.defpath}
        route = resolve_stage_routes(self.config, require_credentials=False, repository_config={}, env=env)["product"]
        with patch("manager_sensei.planner_cli_profile.require_gemini_cli_admission") as admission, \
             patch("manager_sensei.planner_cli_transport._run") as launch:
            with self.assertRaises(Refusal) as error:
                PlannerStageTransport(env=env).preflight(route, deadline=time.monotonic() + 5)
            self.assertEqual(error.exception.code, "missing_credentials")
            admission.assert_called_once_with()
            launch.assert_not_called()

    def test_unsupported_native_profile_refused_before_launch(self):
        env = {"PATH": os.defpath}
        route = resolve_stage_routes(self.config, repository_config={}, env=env)["product"]
        profile = replace(route.cli_profile, provider="fixture-unsupported-cli")
        route = replace(route, provider=profile.provider, cli_profile=profile)
        transport = PlannerStageTransport(env=env)
        with patch("manager_sensei.planner_cli_transport._run") as launch:
            with self.assertRaises(Refusal) as preflight:
                transport.preflight(route, deadline=time.monotonic() + 5)
            with self.assertRaises(Refusal) as dispatch:
                transport.call(route, [], max_response_bytes=8192)
            launch.assert_not_called()
        for refusal in (preflight.exception, dispatch.exception):
            self.assertEqual(refusal.code, "unavailable_route")
            self.assertEqual(refusal.message, "Unsupported native planner CLI provider.")

    def test_gemini_fixture_workspace_conflict_is_typed_and_preserved(self):
        existing = self.root / ".gemini"
        existing.mkdir()
        marker = existing / "settings.json"
        marker.write_text("fixture marker")
        with self.assertRaises(Refusal) as failed:
            prepare_gemini_home(self.root, "gemini-3.8-flash")
        self.assertEqual(failed.exception.code, "provider_transport_error")
        self.assertEqual(marker.read_text(), "fixture marker")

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

    def test_muse_profile_requires_fixture_options_without_executable_or_account(self):
        model = "muse-fixture-alpha"
        options = {"reasoning": "high", "provider_options": {"muse": MUSE_FIXTURE_PROFILE}}
        alternate = {"provider_options": {"muse": {**MUSE_FIXTURE_PROFILE, "version": "2.7.3"}}}
        config = {"provider": "muse", "model": model, **options}
        routes = [resolve_stage_routes({"default": {**config, **overrides}},
                                       env={}, repository_config={}, require_credentials=False)["product"]
                  for overrides in ({}, {"model": "muse-fixture-beta"}, alternate)]
        self.assertEqual(routes[0].cli_profile.route_binding(), {
            "adapter": "muse.cli.staged-jsonl.v1", "expected_version": "1.4.10", "reasoning_effort": "high",
            "live_admission": "held", "account_profile": "not_admitted", "local_profile_sha256": None,
        })
        self.assertEqual(routes[2].cli_profile.public_summary()["expected_version"], "2.7.3")
        self.assertEqual(len({route.execution_sha256(PlannerBudget()) for route in routes}), 3)

        for settings, code in (
            ({"reasoning": "high"}, "unavailable_route"),
            ({"provider_options": {"muse": MUSE_FIXTURE_PROFILE}}, "unavailable_route"),
            ({**options, "provider_options": {"codex": {}}}, "invalid_route_option"),
            ({**options, "provider_options": []}, "invalid_route_option"),
            ({**options, "provider_options": {"muse": {"protocol": MUSE_FIXTURE_PROFILE["protocol"]}}},
             "unavailable_route"),
            ({**options, "endpoint": "https://example.com/"}, "unsupported_route_option"),
            ({**options, "reasoning": "max"}, "unsupported_route_option"),
        ):
            with self.subTest(settings=settings), self.assertRaises(Refusal) as refused:
                resolve_muse_cli_profile(model, settings, {}, require_credentials=False)
            self.assertEqual(refused.exception.code, code)
        for setting, value, code in (
            ("executable", "/fixture/muse", "unsupported_route_option"),
            ("reasoning_effort", "low", "unsupported_route_option"),
            ("version", "unknown", "unavailable_route"),
            ("protocol", "different-dialect", "unavailable_route"),
        ):
            with self.subTest(setting=setting), self.assertRaises(Refusal) as refused:
                resolve_muse_cli_profile(model, {**options, "provider_options": {
                    "muse": {**MUSE_FIXTURE_PROFILE, setting: value},
                }}, {}, require_credentials=False)
            self.assertEqual(refused.exception.code, code)
        self.write("config.json", {"default": {"provider": "muse", **options}})
        run, missing_model = self.cli("plan-explain", "--planner-config", str(self.config_path))
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertEqual(missing_model["error"]["code"], "unavailable_route")

    def test_muse_held_entrypoint_and_four_role_fixture_replay(self):
        model = "muse-fixture-alpha"
        replacement = "muse-fixture-beta"
        muse = self.root / "muse-fixture"
        calls_file = self.root / "muse-calls"
        muse.write_text(f"#!{sys.executable}\n" + f"""
import json, pathlib, sys
session_id, model, effort = sys.argv[1:]
assert effort == 'high'
packet = json.loads(sys.stdin.read().split('without tools.\\n', 1)[1])
stage = packet['envelope']['stage']
with open({str(calls_file)!r}, 'a') as log:
    log.write(stage + ' ' + model + '\\n')
response = json.loads(pathlib.Path({str(self.root / 'responses.json')!r}).read_text())[stage]
mode = pathlib.Path({str(self.driver_state)!r}).read_text()
stream = {{'kind': 'session', 'id': session_id}}
run = {{'kind': 'run', 'id': 'fixture-run'}}
terminal = {{'kind': 'run_terminal', 'terminal': 'completed',
             'run_stream': run if mode != 'other-run' else {{'kind': 'run', 'id': 'other'}},
             'text': json.dumps(response) if mode != 'invalid-body' else '{{"a":1,"a":2}}'}}
if mode == 'other-model':
    terminal['model'] = 'unselected-model'
if mode == 'matching-model':
    terminal['model'] = model
linked = (1, 'session.run.linked', {{'run_stream': run}})
completed = (3 if mode == 'wrong-sequence' else 2, 'run.terminal.completed', terminal)
frames = [(1, completed[1], terminal), (2, linked[1], linked[2])] if mode == 'terminal-first' else [linked, completed]
for seq, kind, payload in frames:
    if seq == 2 and mode == 'incomplete':
        break
    print(json.dumps({{'schema_version': 1, 'stream': stream, 'sequence': seq,
                       'payload_type': kind, 'payload': payload}}))
if mode == 'extra-frame':
    print(json.dumps({{'schema_version': 1, 'stream': stream, 'sequence': 3,
                       'payload_type': 'run.output.delta', 'payload': {{'run_stream': run}}}}))
""")
        muse.chmod(0o755)
        route = {"provider": "muse", "model": model, "reasoning": "high",
                 "provider_options": {"muse": MUSE_FIXTURE_PROFILE}}
        config = {"default": route, "stages": {"tech_lead": route.copy()}}
        overlay = _specialist_overlay(route=route)
        self.write("config.json", config)
        overlay_path = self.write("muse-overlay.json", overlay)
        run, explain = self.cli("plan-explain", "--planner-config", str(self.config_path),
                                "--persona-overlay", str(overlay_path))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        profiles = explain["data"]["native_cli_profiles"]
        self.assertEqual(set(profiles), {"product", "architect", "integration_specialist", "tech_lead"})
        for profile in profiles.values():
            self.assertEqual(profile["adapter"], "muse.cli.staged-jsonl.v1")
            self.assertEqual(profile["live_admission"], "held")
            self.assertEqual(profile["expected_version"], MUSE_FIXTURE_PROFILE["version"])
            self.assertNotIn("executable_sha256", profile)
        run, held = self.cli("plan-explain", "--planner-config", str(self.config_path),
                             "--persona-overlay", str(overlay_path), "--check-credentials")
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertEqual(held["error"]["code"], "provider_context_exclusion_unsupported")
        run, held = self.plan("--persona-overlay", str(overlay_path))
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertEqual(held["error"]["code"], "provider_context_exclusion_unsupported")
        self.assertFalse(calls_file.exists())

        env = {"PATH": os.defpath, "HOME": str(self.root)}
        endings = []

        class CountedFixtureTransport:
            def call(_, route, messages, *, max_response_bytes):
                # This test seam has exactly one synthetic executable, no
                # API transport and no access to native account credentials.
                self.assertEqual(route.provider, "muse")
                capture = _run([str(muse), "fixture-session", route.model, route.cli_profile.effort],
                               cwd=self.root, env=env, payload=native_input(messages),
                               deadline=route.dispatch_deadline, cap=max_response_bytes)
                result = _native_result(capture)
                decoded = result if capture.failure or capture.status else decode_muse_fixture(
                    capture.raw, session_id="fixture-session", expected_model=route.model, result=result,
                )
                endings.append(decoded.finish_reason)
                return decoded

        def model_plan(request, **kwargs):
            return run_model_planner(request, **kwargs, env=env, transport=CountedFixtureTransport())

        def fixture_plan(*options):
            with redirect_stdout(StringIO()) as stdout, patch(
                "manager_sensei.planner_orchestrator.run_model_planner", side_effect=model_plan,
            ):
                rc = main(["initiative", "plan", "--proposal-source", "model", "--json",
                           "--input", str(self.input), "--planner-config", str(self.config_path),
                           "--persona-overlay", str(overlay_path), "--trusted-profiles",
                           str(ROOT / "examples/initiative/trusted-profiles.json"), *options])
            return rc, json.loads(stdout.getvalue())

        self.enterContext(patch("manager_sensei.planner_contracts.load_repository_config", return_value={}))
        receipt_path = self.root / "muse-receipt.json"
        rc, result = fixture_plan("--plan-receipt-out", str(receipt_path))
        self.assertEqual(rc, 0, result)
        planned = result["data"]
        self.assertEqual(json.loads(receipt_path.read_text()), planned["receipt"])
        self.assertEqual(planned["receipt"]["calls_made"], 4)
        calls = [f"{stage} {model}" for stage in ("product", "architect", "integration_specialist", "tech_lead")]
        self.assertEqual(calls_file.read_text().splitlines(), calls)
        for receipt in planned["receipt"]["stage_receipts"]:
            self.assertEqual(receipt["requested_route"], {"provider": "muse", "model": model})
            self.assertIsNone(receipt["observed_route"])
            self.assertTrue(all(value is None for value in receipt["usage"].values()))
        prior_path = self.write("muse-prior.json", planned["draft"])
        rc, result = fixture_plan("--prior-draft", str(prior_path))
        self.assertEqual(rc, 0, result)
        replay = result["data"]
        self.assertEqual(replay["receipt"]["calls_made"], 0)
        self.assertEqual(replay["effective_plan_digest"], planned["effective_plan_digest"])
        self.assertEqual(calls_file.read_text().splitlines(), calls)

        config["stages"]["tech_lead"]["model"] = replacement
        self.write("config.json", config)
        rc, result = fixture_plan("--prior-draft", str(prior_path))
        self.assertEqual(rc, 3, result)
        self.assertEqual(result["error"]["code"], "planner_replay_context_changed")
        self.assertEqual(calls_file.read_text().splitlines(), calls)
        self.driver_state.write_text("matching-model")
        rc, result = fixture_plan("--prior-draft", str(prior_path), "--replan-changed-stages")
        self.assertEqual(rc, 0, result)
        changed = result["data"]
        self.assertEqual(changed["receipt"]["calls_made"], 1)
        self.assertEqual(calls_file.read_text().splitlines(), [*calls, f"tech_lead {replacement}"])
        self.assertEqual(changed["receipt"]["stage_receipts"][0]["requested_route"],
                         {"provider": "muse", "model": replacement})
        self.assertIsNone(changed["receipt"]["stage_receipts"][0]["observed_route"])
        for stage in ("product", "architect", "integration_specialist"):
            self.assertEqual(changed["draft"]["stages"][stage], planned["draft"]["stages"][stage])
        self.assertEqual(json.loads(receipt_path.read_text()), planned["receipt"])

        expected_failures = {"incomplete": "incomplete_cli_turn", "wrong-sequence": "invalid_cli_sequence",
                             "other-run": "invalid_cli_envelope", "other-model": "invalid_cli_envelope",
                             "extra-frame": "invalid_cli_envelope", "invalid-body": "invalid_cli_envelope",
                             "terminal-first": "invalid_cli_envelope"}
        for mode, reason in expected_failures.items():
            with self.subTest(mode=mode):
                self.driver_state.write_text(mode)
                calls_file.unlink()
                rc, result = fixture_plan()
                self.assertEqual(rc, 3, result)
                self.assertEqual(result["error"]["code"], "incomplete_stage_output")
                self.assertEqual(calls_file.read_text().splitlines(), [f"product {model}"])
                self.assertEqual(endings[-1], reason)

    def test_size_and_deadline_evidence_survive_unconfirmed_cleanup(self):
        # Reap the real fixture to avoid a process leak, then simulate the
        # absence of cleanup proof independently of the observed wire result.
        def cleanup_without_receipt(process):
            _clean_process(process)
            # The fixture has one process. Establish its actual exit even if
            # the bounded group cleanup did not produce a confirmed result.
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                raise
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

    def test_incomplete_stdin_remains_uncertain_even_with_native_stdout(self):
        script = "import os; os.close(0); print('{\"type\":\"turn.completed\"}', flush=True)"
        capture = _run([sys.executable, "-c", script], cwd=self.root, env={"PATH": os.defpath},
                       payload=b"x" * 262144, deadline=time.monotonic() + 5, cap=1024)
        result = _native_result(capture)
        self.assertEqual(result.finish_reason, "cli_input_not_delivered")
        self.assertTrue(result.evidence()["response_is_prefix"])
        self.assertTrue(result.process_cleanup_confirmed)
        self.assertFalse(result.text)
        with self.assertRaises(Refusal) as refused:
            result.require_complete("product")
        self.assertEqual(refused.exception.code, "incomplete_stage_output")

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

    def test_codex_account_home_replacement_or_symlink_retarget_is_refused(self):
        # 1. Symlink retargeted after route resolution
        target_a = self.root / "account-a"
        target_b = self.root / "account-b"
        target_a.mkdir()
        target_b.mkdir()
        link = self.root / "account-link"
        link.symlink_to(target_a)
        cfg = deepcopy(self.config)
        cfg["default"]["provider_options"]["codex"]["account_home"] = str(link)
        cfg["stages"]["tech_lead"]["provider_options"]["codex"]["account_home"] = str(link)
        route = resolve_stage_routes(cfg, require_credentials=False, repository_config={}, env={})["product"]
        assert route.cli_profile is not None
        self.assertEqual(route.cli_profile.require_account(), target_a.resolve())
        link.unlink()
        link.symlink_to(target_b)
        with self.assertRaises(Refusal) as retargeted:
            route.cli_profile.require_account()
        self.assertEqual(retargeted.exception.code, "unavailable_route")

        # 2. Directory replaced with a different inode at the same pathname
        real_dir = self.root / "account-real"
        real_dir.mkdir()
        cfg["default"]["provider_options"]["codex"]["account_home"] = str(real_dir)
        cfg["stages"]["tech_lead"]["provider_options"]["codex"]["account_home"] = str(real_dir)
        route2 = resolve_stage_routes(cfg, require_credentials=False, repository_config={}, env={})["product"]
        assert route2.cli_profile is not None
        self.assertEqual(route2.cli_profile.require_account(), real_dir.resolve())
        old_dir = self.root / "account-old"
        real_dir.rename(old_dir)
        real_dir.mkdir()
        with self.assertRaises(Refusal) as replaced:
            route2.cli_profile.require_account()
        self.assertEqual(replaced.exception.code, "unavailable_route")

        # 3. Directory missing at resolution time cannot be silently created and accepted later
        later_dir = self.root / "account-later"
        cfg["default"]["provider_options"]["codex"]["account_home"] = str(later_dir)
        cfg["stages"]["tech_lead"]["provider_options"]["codex"]["account_home"] = str(later_dir)
        route3 = resolve_stage_routes(cfg, require_credentials=False, repository_config={}, env={})["product"]
        assert route3.cli_profile is not None
        later_dir.mkdir()
        with self.assertRaises(Refusal) as later_created:
            route3.cli_profile.require_account()
        self.assertEqual(later_created.exception.code, "unavailable_route")

    def test_workspace_restart_does_not_repeat_confirmed_or_uncertain_codex_call(self):
        for mode, hold in (("after_durable_result", False), ("response_not_committed", True)):
            with self.subTest(mode=mode), TemporaryDirectory(dir=self.root) as temp:
                base = Path(temp)
                _, _, args = _fixture(base, "http://127.0.0.1:1/api/chat")
                (base / "planner.json").write_text(json.dumps(self.config))
                self.calls.unlink(missing_ok=True)
                self.preflight.unlink(missing_ok=True)
                first = _cli(*args, base=base, mode=mode)
                self.assertEqual(first.returncode, 73, first.stdout + first.stderr)
                self.assertEqual([row["stage"] for row in self.counting_log()], ["product"])
                initial_preflight = self.preflight.read_text().splitlines()
                self.assertEqual(initial_preflight, ["--version", "login"])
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
                expected_preflight = (
                    ["--version", "login"] if hold else ["--version", "login", "--version", "login"]
                )
                self.assertEqual(self.preflight.read_text().splitlines(), expected_preflight)
