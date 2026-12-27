"""The installed transports and child boundary are exercised without live calls."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from manager_sensei.core import Refusal
from manager_sensei.planner_contracts import resolve_stage_routes
from manager_sensei.planner_transport import HttpStageTransport
from manager_sensei.rehearsal_routing import RehearsalCoder, resolve_rehearsal_routes, review_cli_route_args

ROOT = Path(__file__).resolve().parents[1]


def _module(relative: str):
    spec = importlib.util.spec_from_file_location(Path(relative).stem, ROOT / relative)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # Rehearsal scripts add their checkout to sys.path. Keep that local to
    # the import so installed qualification still sees only the tested wheel.
    with patch.object(sys, "path", sys.path.copy()):
        spec.loader.exec_module(module)
    return module


class RehearsalRoutingTests(unittest.TestCase):
    def test_example_import_does_not_expose_checkout_to_installed_tests(self):
        isolated = [p for p in sys.path if p != str(ROOT)]
        with patch.object(sys, "path", isolated.copy()):
            _module("examples/notes-rehearsal/stage2_driver.py")
            _module("examples/pilot-106/run_pilot_106.py")
            self.assertEqual(sys.path, isolated)

    def test_economical_defaults_live_only_in_repository_config(self):
        for stage, model in (
            ("stage2-coder", "deepseek-v4.1-flash:1214"),
            ("pilot-106-coder", "deepseek-v4.1-flash:1214"),
        ):
            with self.subTest(stage=stage):
                routes = resolve_rehearsal_routes(stage, ROOT, env={"OLLAMA_API_KEY": "symbolic-fixture"})
                self.assertEqual((routes.coder.provider, routes.coder.model), ("cloud-ollama", model))
                self.assertEqual(dict(routes.coder.route_sources)["model"], ".sensei.yml:llm.tools.manager.default")
                self.assertEqual(routes.review.stage, "primary")
                self.assertEqual(routes.review.model, "deepseek-v4.1-flash:cloud")
                self.assertEqual(dict(routes.review.route_sources)["model"], ".reviewsensei.yml:inference")

    def test_shared_file_beats_review_native_but_coder_env_does_not_leak(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".reviewsensei.yml").write_text(
                "schema: 1\ninference: {backend: cloud-ollama, model: native-review}\n", encoding="utf-8"
            )
            (root / ".sensei.yml").write_text("""schema: 1
llm:
  default: {provider: cloud-ollama, model: project-global}
  tools:
    review:
      stages:
        primary: {provider: cloud-ollama, model: child-model}
""", encoding="utf-8")
            routes = resolve_rehearsal_routes("stage2-coder", root, env={
                "SENSEI_MANAGER_STAGE2_CODER_PROVIDER": "openai-compatible",
                "SENSEI_MANAGER_STAGE2_CODER_MODEL": "gpt-4.1-mini",
                "OPENAI_API_KEY": "symbolic-openai",
                "OLLAMA_API_KEY": "symbolic-ollama",
            })
            self.assertEqual(routes.coder.model, "gpt-4.1-mini")
            self.assertEqual(routes.coder.endpoint, "https://api.openai.com/v1/chat/completions")
            self.assertEqual(review_cli_route_args(routes.review), [
                "--provider", "cloud-ollama", "--model", "child-model", "--base-url", "https://ollama.com",
            ])

    def test_legacy_aliases_remain_owner_and_stage_scoped(self):
        for stage, name in (("stage2-coder", "REVIEWSENSEI_CLOUD_MODEL"), ("pilot-106-coder", "PILOT_106_MODEL")):
            with self.subTest(stage=stage):
                routes = resolve_rehearsal_routes(stage, ROOT, env={
                    name: "coder-legacy",
                    "REVIEWSENSEI_PROVIDER": "openai-compatible", "REVIEWSENSEI_MODEL": "review-legacy",
                    "OLLAMA_API_KEY": "symbolic-ollama", "OPENAI_API_KEY": "symbolic-openai",
                })
                self.assertEqual(routes.coder.model, "coder-legacy")
                self.assertEqual(dict(routes.coder.route_sources)["model"], "env:" + name)
                self.assertEqual(review_cli_route_args(routes.review), [
                    "--provider", "openai-compatible", "--model", "review-legacy",
                    "--base-url", "https://api.openai.com/v1",
                ])

    def test_child_native_options_cannot_be_silently_dropped(self):
        with tempfile.TemporaryDirectory() as td, patch("urllib.request.urlopen") as send:
            root = Path(td)
            for setting in ("reasoning: medium", "provider_options: {openai: {reasoning_effort: low}}"):
                with self.subTest(setting=setting):
                    (root / ".reviewsensei.yml").write_text(
                        "schema: 1\ninference:\n  backend: openai-compatible\n  model: gpt-6.2-sol\n  "
                        + setting + "\n", encoding="utf-8",
                    )
                    with self.assertRaises(Refusal) as held:
                        resolve_rehearsal_routes("stage2-coder", root, env={
                            "SENSEI_MANAGER_PROVIDER": "cloud-ollama", "SENSEI_MANAGER_MODEL": "coder",
                        })
                    self.assertEqual(held.exception.code, "unsupported_route_option")
                    send.assert_not_called()

    def test_unqualified_review_key_is_refused_before_either_credential_lookup(self):
        class Inputs(dict):
            def get(self, name, default=None):
                if name.endswith("_KEY"):
                    raise AssertionError("credential lookup before all roles were admitted")
                return super().get(name, default)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".reviewsensei.yml").write_text(
                "schema: 1\ninference:\n  backend: openai-compatible\n  model: review-fixture\n"
                "advanced:\n  endpoint:\n    credential_env: OLLAMA_API_KEY\n",
                encoding="utf-8",
            )
            for stage in ("stage2-coder", "pilot-106-coder"):
                with self.subTest(stage=stage):
                    with self.assertRaises(Refusal) as refused:
                        resolve_rehearsal_routes(stage, root, env=Inputs(
                            SENSEI_MANAGER_PROVIDER="cloud-ollama",
                            SENSEI_MANAGER_MODEL="code-fixture",
                        ))
                    self.assertEqual(refused.exception.code, "unavailable_route")

    def test_native_review_openai_explicit_pair_uses_its_qualified_endpoint(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".reviewsensei.yml").write_text(
                "schema: 1\ninference: {backend: openai-compatible, model: gpt-4.1-mini}\n", encoding="utf-8"
            )
            routes = resolve_rehearsal_routes("pilot-106-coder", root, env={
                "SENSEI_MANAGER_PROVIDER": "cloud-ollama", "SENSEI_MANAGER_MODEL": "code-fixture-model",
                "OLLAMA_API_KEY": "symbolic-ollama", "OPENAI_API_KEY": "symbolic-openai",
            })
            self.assertEqual(routes.review.model, "gpt-4.1-mini")
            self.assertEqual(routes.review.endpoint, "https://api.openai.com/v1/chat/completions")
            self.assertEqual(dict(routes.review.route_sources)["provider"], ".reviewsensei.yml:inference")

    def test_request_and_usage_for_both_transports_and_frozen_route(self):
        for provider, model, body in (
            ("cloud-ollama", "ollama-model", {
                "model": "observed", "message": {"content": "{}"}, "prompt_eval_count": 5, "eval_count": 2,
            }),
            ("openai-compatible", "gpt-4.1-mini", {
                "model": "observed", "choices": [{"message": {"content": "{}"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            }),
        ):
            with self.subTest(provider=provider):
                env = {
                    "SENSEI_MANAGER_PROVIDER": provider, "SENSEI_MANAGER_MODEL": model,
                    "OLLAMA_API_KEY": "symbolic-ollama", "OPENAI_API_KEY": "symbolic-openai",
                }
                routes = resolve_rehearsal_routes("pilot-106-coder", ROOT, env=env)
                # A mid-run operator change cannot alter the reserved route.
                env["SENSEI_MANAGER_MODEL"] = "changed"
                coder = RehearsalCoder(routes.coder, HttpStageTransport(env=env))
                budget_charge = Mock()
                with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(body).encode())) as send:
                    text, attempt = coder.call(
                        system_prompt="Return an object.", user_prompt="Produce one JSON object.",
                        before_send=budget_charge, label="fixture-attempt",
                    )
                budget_charge.assert_called_once_with()
                send.assert_called_once()
                req = send.call_args.args[0]
                self.assertEqual(req.full_url, routes.coder.endpoint)
                request_body = json.loads(req.data)
                self.assertEqual(request_body["model"], model)
                if provider == "openai-compatible":
                    self.assertNotIn("temperature", request_body)
                    self.assertNotIn("max_tokens", request_body)
                    self.assertEqual(request_body["response_format"], {"type": "json_object"})
                else:
                    self.assertEqual(request_body["options"], {"temperature": 0})
                self.assertEqual(text, "{}")
                self.assertEqual(attempt["requested_model"], model)
                self.assertEqual(attempt["observed_model"], "observed")
                self.assertEqual(attempt["stage"], "pilot-106-coder")
                self.assertEqual([attempt["prompt_tokens"], attempt["completion_tokens"], attempt["total_tokens"]], [5, 2, 7])

    def test_native_custom_openai_compatible_wire_parameters_are_unchanged(self):
        env = {"OPENAI_API_KEY": "symbolic-openai"}
        route = resolve_stage_routes({"default": {
            "provider": "openai-compatible", "model": "custom",
            "endpoint": "https://compatible.example/v1/chat/completions",
        }}, env=env, repository_config={})["product"]
        data = io.BytesIO(b'{"choices":[{"message":{"content":"{}"}}]}')
        with patch("urllib.request.urlopen", return_value=data) as send:
            HttpStageTransport(env=env).call(route, [{"role": "user", "content": "Return JSON."}],
                                             max_response_bytes=2000)
        request_body = json.loads(send.call_args.args[0].data)
        self.assertEqual(request_body["temperature"], 0)
        self.assertEqual(request_body["response_format"], {"type": "json_object"})

    def test_non_inference_children_have_no_provider_or_routing_environment(self):
        ambient = {
            "PATH": "/usr/bin", "LANG": "C", "OPENAI_API_KEY": "synthetic-coder",
            "OLLAMA_API_KEY": "synthetic-review", "OTHER_API_KEY": "synthetic-unrelated",
            "SENSEI_MODEL": "parent", "SENSEI_STAGE_ROUTES": "{}", "GITHUB_OUTPUT": "output",
            "REVIEWSENSEI_MODEL": "child", "PYTHONPATH": "caller",
        }
        for script in ("notes-rehearsal/stage2_driver", "pilot-106/run_pilot_106"):
            module = _module(f"examples/{script}.py")
            with self.subTest(script=script), patch.dict("os.environ", ambient, clear=True), patch(
                "subprocess.run"
            ) as run:
                module._run_cmd(["review-sensei", "plan"])
                module._run_cmd(["code-sensei", "build-receipt"])
                module._run_cmd(["qa-sensei", "capabilities"])
                module._git(ROOT, "status")
                self.assertEqual(run.call_count, 4)
                for call in run.call_args_list:
                    child = call.kwargs["env"]
                    self.assertIsNotNone(child)
                    self.assertEqual(child["PATH"], "/usr/bin")
                    self.assertEqual(set(ambient).intersection(child), {"PATH", "LANG"})

    def test_stale_hosted_plan_holds_both_live_drivers_before_calls(self):
        ambient = {
            "GITHUB_ACTIONS": "true", "SENSEI_REHEARSAL_PLAN_SHA256": "0" * 64,
            "OLLAMA_API_KEY": "synthetic", "SENSEI_MANAGER_MODEL": "new",
        }
        stage = _module("examples/notes-rehearsal/stage2_driver.py")
        pilot = _module("examples/pilot-106/run_pilot_106.py")
        with patch.dict("os.environ", ambient, clear=True), patch.object(
            pilot, "_check_live_prerequisites", return_value=(True, [], {})
        ), patch("shutil.which", return_value=None), patch("urllib.request.urlopen") as send, patch(
            "subprocess.run", side_effect=AssertionError("Unexpected process")
        ):
            for invoke in (
                lambda: stage.run_stage_2_live(work_dir=None, manager_cmd=["unused"], live_llm=True),
                lambda: pilot.run_pilot(live=True, work_dir=None, max_provider_calls=1),
            ):
                report, rc = invoke()
                self.assertEqual(rc, 3)
                self.assertEqual(report["error"]["code"], "invalid_rehearsal_plan")
                self.assertEqual(report["metrics"]["provider_calls"], 0)
            send.assert_not_called()

    def test_typed_live_failures_do_not_fallback_or_call(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stage2 = _module("examples/notes-rehearsal/stage2_driver.py")
            pilot = _module("examples/pilot-106/run_pilot_106.py")
            with patch.dict("os.environ", {}, clear=True), patch("urllib.request.urlopen") as send, patch.object(
                stage2, "REPO_ROOT", root
            ):
                report, rc = stage2.run_stage_2_live(work_dir=None, manager_cmd=["unused"], live_llm=True)
                self.assertEqual((rc, report["error"]["code"]), (3, "unavailable_route"))
                self.assertEqual(report["metrics"]["provider_calls"], 0)
                send.assert_not_called()
            with patch("urllib.request.urlopen") as send, patch.dict("os.environ", {}, clear=True), patch.object(
                pilot, "_check_live_prerequisites", return_value=(True, [], {})
            ):
                report, rc = pilot.run_pilot(live=True, work_dir=None, max_provider_calls=1)
                self.assertEqual((rc, report["error"]["code"]), (3, "missing_credentials"))
                self.assertEqual(report["metrics"]["provider_calls"], 0)
                send.assert_not_called()

    def test_planner_api_explicit_route_precedes_all_environment_and_config(self):
        routes = resolve_stage_routes(
            {"default": {"provider": "local-ollama", "model": "file-native"}},
            env={"SENSEI_MANAGER_PM_MODEL": "env-stage"},
            repository_config={"schema": 1, "llm": {"default": {"model": "yaml-default"}}},
            invocation_route={"provider": "openai-compatible", "model": "gpt-4.1-mini"},
            require_credentials=False,
        )
        self.assertEqual(routes["product"].model, "gpt-4.1-mini")
        self.assertEqual(dict(routes["product"].route_sources)["model"], "invocation")

    def test_unknown_named_or_hosted_advice_override_is_rejected_before_calls(self):
        base = {"default": {"provider": "local-ollama", "model": "test-model"}}
        for env in (
            {"SENSEI_MANAGER_ADVICE_UNKNOWN_MODEL": "incorrect"},
            {"SENSEI_STAGE_ROUTES": '{"manager":{"advice-unknown":{"model":"incorrect"}}}'},
        ):
            with patch("urllib.request.urlopen") as send, self.assertRaises(Refusal) as caught:
                resolve_stage_routes(base, env=env, repository_config={})
            self.assertEqual(caught.exception.code, "invalid_route_stage")
            send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
