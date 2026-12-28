"""Mock-only tests for the explicit provider/profile settings contract."""
from __future__ import annotations

import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from manager_sensei.core import Refusal
from manager_sensei.planner_contracts import resolve_stage_routes
from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.planner_transport import HttpStageTransport
from manager_sensei.rehearsal_routing import resolve_rehearsal_routes
from manager_sensei.workspace_planner_journal import PlannerAttemptJournal
from test_planner_orchestrator import ScriptedTransport, _arch, _delivery, _pm_brief, _request


_OPENAI_PAIR = {"provider": "openai-compatible", "model": "gpt-5.1"}


class ReasoningRoutingTests(unittest.TestCase):
    def resolve(self, *, config=None, env=None, invocation=None):
        env = {"SENSEI_PROVIDER": "openai-compatible", "SENSEI_MODEL": "gpt-5.1"} if env is None else env
        return resolve_stage_routes(config or {}, env=env, repository_config={}, invocation_route=invocation,
                                    require_credentials=False)

    def test_same_precedence_as_provider_model(self):
        stage_routes = {
            "schema": 1, "llm": {
                "default": {**_OPENAI_PAIR, "reasoning": "low"},
                "tools": {"manager": {
                    "default": {"reasoning": "medium"},
                    "stages": {"pm": {"reasoning": "high"}},
                }},
            },
        }
        for selected_env, expected in (
            ({}, "high"),
            ({"SENSEI_REASONING": "medium"}, "medium"),
            ({"SENSEI_REASONING": "medium", "SENSEI_MANAGER_REASONING": "low"}, "low"),
            ({"SENSEI_MANAGER_REASONING": "low", "SENSEI_MANAGER_PM_REASONING": "off"}, "off"),
        ):
            with self.subTest(source=selected_env):
                routes = resolve_stage_routes({}, env=selected_env, repository_config=stage_routes,
                                              require_credentials=False)
                self.assertEqual(routes["product"].options.reasoning, expected)
        routes = resolve_stage_routes({}, env={"SENSEI_MANAGER_PM_REASONING": "high"},
                                      repository_config=stage_routes, invocation_route={"reasoning": "low"},
                                      require_credentials=False)
        self.assertEqual(routes["product"].options.reasoning, "low")
        self.assertEqual(dict(routes["product"].route_sources)["reasoning"], "invocation")

    def test_unset_omits_and_explicit_off_survives_yaml_and_wire(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            config = path / ".sensei.yml"
            config.write_text(
                "schema: 1\nllm:\n  default: {provider: openai-compatible, model: gpt-5.1, reasoning: off}\n",
                encoding="utf-8",
            )
            route = resolve_stage_routes({}, env={}, repository_root=path, require_credentials=False)["product"]
            self.assertEqual(route.options.public_summary()["reasoning"], "off")
            self.assertEqual(route.options.public_summary()["request_fields"], {"reasoning_effort": "none"})
            self.assertEqual(route.options.capability_profile, "openai.chat.text.v1")
            config.write_text("schema: 1\nllm:\n  default: {provider: openai-compatible, model: gpt-5.1}\n",
                              encoding="utf-8")
            unset_route = resolve_stage_routes({}, env={}, repository_root=path, require_credentials=False)["product"]
            self.assertEqual(unset_route.options.public_summary()["request_fields"], {})
            self.assertIsNone(unset_route.options.reasoning)
            for selected, expected in ((route, "none"), (unset_route, None)):
                body = b'{"choices":[{"message":{"content":"{}"}}]}'
                with patch("urllib.request.OpenerDirector.open", return_value=io.BytesIO(body)) as send:
                    HttpStageTransport(env={}).call(selected, [{"role": "user", "content": "JSON."}],
                                                    max_response_bytes=2000)
                wire = json.loads(send.call_args.args[0].data)
                self.assertEqual(wire.get("reasoning_effort"), expected)
                self.assertNotIn("max_tokens", wire)
                self.assertNotIn("temperature", wire)

    def test_yaml_boolean_and_unsupported_reasoning_are_not_treated_as_off(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for value, code in (("false", "invalid_llm_config"), ("turbo", "unsupported_route_option")):
                with self.subTest(value=value), patch("urllib.request.OpenerDirector.open") as send:
                    (root / ".sensei.yml").write_text(
                        "schema: 1\nllm:\n  default: {provider: openai-compatible, model: gpt-5.1, reasoning: "
                        + value + "}\n", encoding="utf-8",
                    )
                    with self.assertRaises(Refusal) as caught:
                        resolve_stage_routes({}, env={}, repository_root=root, require_credentials=False)
                    self.assertEqual(caught.exception.code, code)
                    send.assert_not_called()

    def test_native_options_scoped_and_emitted_without_guessing(self):
        routes = self.resolve(invocation={"reasoning": "medium", "provider_options": {
            "openai-compatible": {"reasoning_effort": "medium", "max_completion_tokens": 2048},
        }})
        route = routes["product"]
        self.assertEqual(dict(route.route_sources)["provider_options"], "invocation")
        with patch("urllib.request.OpenerDirector.open", return_value=io.BytesIO(
            b'{"choices":[{"message":{"content":"{}"}}]}'
        )) as send:
            HttpStageTransport(env={}).call(route, [{"role": "user", "content": "JSON."}], max_response_bytes=2000)
        wire = json.loads(send.call_args.args[0].data)
        self.assertEqual(wire["reasoning_effort"], "medium")
        self.assertEqual(wire["max_completion_tokens"], 2048)
        self.assertNotIn("max_tokens", wire)
        route_native = self.resolve(invocation={"model": "gpt-6.3-astra", "reasoning": "xhigh"})["product"]
        self.assertEqual(dict(route_native.options.request_fields), {"reasoning_effort": "xhigh"})

    def test_explain_names_the_winning_output_limit_source(self):
        from manager_sensei.planner_personas import explain_planner_workflow
        from test_planner_orchestrator import CFG

        env = {"SENSEI_PROVIDER": "openai", "SENSEI_MODEL": "gpt-5.1",
               "SENSEI_MAX_OUTPUT_TOKENS": "4321", "SENSEI_MANAGER_PM_MAX_OUTPUT_TOKENS": "1234"}
        operations = explain_planner_workflow(CFG, env=env)["operations"]
        for stage, key in (("product", "SENSEI_MANAGER_PM_MAX_OUTPUT_TOKENS"),
                           ("architect", "SENSEI_MAX_OUTPUT_TOKENS")):
            with self.subTest(stage=stage):
                limit = operations[stage]["max_output_tokens"]
                self.assertEqual((limit["effective"], limit["source"]), (int(env[key]), f"env:{key}"))

    def test_portable_output_limit_reaches_wire_and_conflicting_native_limit_refuses(self):
        for native in (None, 1234, 1235):
            invocation = {"max_output_tokens": 1234}
            if native is not None:
                invocation["provider_options"] = {"openai": {"max_completion_tokens": native}}
            with self.subTest(native=native), patch("urllib.request.OpenerDirector.open", return_value=io.BytesIO(
                b'{"choices":[{"message":{"content":"{}"}}]}'
            )) as send:
                if native == 1235:
                    with self.assertRaises(Refusal) as error:
                        self.resolve(invocation=invocation)
                    self.assertEqual(error.exception.code, "conflicting_route_options")
                    send.assert_not_called()
                    continue
                route = self.resolve(invocation=invocation)["product"]
                HttpStageTransport(env={}).call(route, [{"role": "user", "content": "JSON."}], max_response_bytes=2000)
                send.assert_called_once()
                wire = json.loads(send.call_args.args[0].data)
                self.assertEqual(wire["max_completion_tokens"], 1234)
                self.assertNotIn("max_output_tokens", wire)

    def test_portable_limit_cannot_hide_a_different_native_field(self):
        with patch("urllib.request.urlopen") as direct, patch("urllib.request.OpenerDirector.open") as send:
            with self.assertRaises(Refusal) as error:
                self.resolve(invocation={
                    "max_output_tokens": 1234, "provider_options": {"openai": {"max_tokens": 5678}},
                })
            self.assertEqual(error.exception.code, "unsupported_route_option")
            direct.assert_not_called()
            send.assert_not_called()

    def test_unsupported_options_never_dispatch_or_downgrade(self):
        cases = (
            ({"reasoning": "off", "model": "gpt-5"}, "unsupported_route_option"),
            ({"reasoning": "low", "model": "gpt-4.1-mini"}, "unsupported_route_option"),
            ({"reasoning": "low", "provider": "cloud-ollama", "model": "ollama-model"}, "unsupported_route_option"),
            ({"reasoning": "low", "provider_options": {
                "openai-compatible": {"reasoning_effort": "high"},
            }}, "conflicting_route_options"),
            ({"provider_options": {"cloud-ollama": {"reasoning_effort": "low"}}}, "invalid_route_option"),
            ({"provider_options": {"openai-compatible": {"model": "overridden"}}}, "unsupported_route_option"),
            ({"provider_options": {"openai-compatible": {"max_completion_tokens": True}}}, "invalid_route_option"),
        )
        for explicit, code in cases:
            with self.subTest(explicit=explicit), patch("urllib.request.OpenerDirector.open") as send:
                with self.assertRaises(Refusal) as caught:
                    self.resolve(invocation=explicit)
                self.assertEqual(caught.exception.code, code)
                send.assert_not_called()
        with self.assertRaises(Refusal) as caught:
            self.resolve(config={"default": {**_OPENAI_PAIR,
                "endpoint": "https://compatible.example/v1/chat/completions", "reasoning": "low",
            }}, env={})
        self.assertEqual(caught.exception.code, "unsupported_route_option")

    def test_route_change_discards_incompatible_lower_profile_options(self):
        native = {"default": {**_OPENAI_PAIR, "endpoint": "https://api.openai.com/v1/chat/completions",
                              "reasoning": "off",
                              "provider_options": {"openai-compatible": {"max_completion_tokens": 1024}}},
                  "stages": {"architect": {"model": "gpt-5"}}}
        routes = self.resolve(config=native, env={})
        self.assertEqual(routes["product"].options.reasoning, "off")
        self.assertEqual(routes["architect"].options.public_summary(), {})
        self.assertNotIn("provider_options", dict(routes["architect"].route_sources))
        self.assertEqual(dict(routes["architect"].discarded_route_options), {
            "reasoning": "planner.default", "provider_options": "planner.default",
        })
        self.assertEqual(routes["tech_lead"].options.reasoning, "off")

    def test_rehearsal_child_rejects_unforwardable_options_before_coder(self):
        root = Path(__file__).resolve().parents[1]
        with patch("urllib.request.OpenerDirector.open") as send, self.assertRaises(Refusal) as caught:
            resolve_rehearsal_routes("stage2-coder", root, env={"SENSEI_REVIEW_PRIMARY_REASONING": "low"})
        self.assertEqual(caught.exception.code, "unsupported_route_option")
        send.assert_not_called()

    def test_rehearsal_coder_accepts_optional_settings_without_leak_to_child(self):
        routes = resolve_rehearsal_routes("stage2-coder", Path(__file__).resolve().parents[1], env={
            "SENSEI_MANAGER_STAGE2_CODER_PROVIDER": "openai-compatible",
            "SENSEI_MANAGER_STAGE2_CODER_MODEL": "gpt-5.1",
            "SENSEI_MANAGER_STAGE2_CODER_REASONING": "high",
            "OPENAI_API_KEY": "symbolic-openai", "OLLAMA_API_KEY": "symbolic-ollama",
        })
        self.assertEqual(dict(routes.coder.options.request_fields), {"reasoning_effort": "high"})
        self.assertEqual(routes.review.options.public_summary(), {})

    def test_changed_reasoning_cannot_replace_admitted_attempt_route(self):
        req = _request()
        brief = _pm_brief(req)
        arch = _arch(req, brief)
        tx = ScriptedTransport([brief, arch, _delivery(req, arch)])
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "attempts.json"
            j = PlannerAttemptJournal(path, binding={}, context_sha="reasoning-context")
            env = {"SENSEI_PROVIDER": "openai-compatible", "SENSEI_MODEL": "gpt-5.1", "SENSEI_REASONING": "low"}
            res, code = run_model_planner(req, planner_config={}, transport=tx, env=env, attempt_journal=j)
            self.assertEqual(code, 0, res["diagnostics"])
            self.assertEqual(res["receipt"]["executed_routes"]["product"]["reasoning"], "low")
            j = PlannerAttemptJournal(path, binding={}, context_sha="reasoning-context")
            no_send = ScriptedTransport([])
            with self.assertRaises(Refusal) as caught:
                run_model_planner(req, planner_config={}, transport=no_send,
                                  env={**env, "SENSEI_REASONING": "high"}, attempt_journal=j)
            self.assertEqual(caught.exception.code, "planner_attempt_context_mismatch")
            self.assertEqual(no_send.calls, [])


if __name__ == "__main__":
    unittest.main()
