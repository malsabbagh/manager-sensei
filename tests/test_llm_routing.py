"""Offline conformance tests for ManagerSensei's shared and native route layers."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

from manager_sensei.core import Refusal
from manager_sensei.planner_contracts import resolve_stage_routes


def _local(model):
    return {"provider": "local-ollama", "model": model}


class ManagerRoutingTests(unittest.TestCase):
    def test_precedence_stage_tool_global_yaml_native(self):
        native = {"default": _local("native"), "stages": {"architect": _local("native-architect")}}
        shared = {
            "schema": 1, "llm": {
                "default": _local("shared"),
                "tools": {"manager": {"default": _local("shared-manager"),
                                      "stages": {"architect": _local("shared-architect")}}},
            },
        }
        with TemporaryDirectory() as td:
            self.assertEqual(resolve_stage_routes(native, env={}, repository_root=Path(td))["architect"].model,
                             "native-architect")
        routes = resolve_stage_routes(native, env={}, repository_config=shared)
        self.assertEqual(routes["architect"].model, "shared-architect")
        self.assertEqual(routes["product"].model, "shared-manager")
        global_only = {"schema": 1, "llm": {"default": _local("shared")}}
        self.assertEqual(resolve_stage_routes(native, env={}, repository_config=global_only)["architect"].model,
                         "shared")
        env = {"SENSEI_PROVIDER": "local-ollama", "SENSEI_MODEL": "global-env",
               "SENSEI_MANAGER_MODEL": "manager-env", "SENSEI_MANAGER_PM_MODEL": "pm-env",
               "SENSEI_MANAGER_ARCHITECT_MODEL": "  "}
        routes = resolve_stage_routes(native, env=env, repository_config=shared)
        self.assertEqual({k: v.model for k, v in routes.items()},
                         {"product": "pm-env", "architect": "manager-env", "tech_lead": "manager-env"})
        self.assertEqual(dict(routes["product"].route_sources)["model"], "env:SENSEI_MANAGER_PM_MODEL")

    def test_provider_change_rejects_inherited_incompatible_model_without_call(self):
        native = {"default": _local("only-local")}
        with patch("urllib.request.OpenerDirector.open") as dispatch, self.assertRaises(Refusal) as caught:
            resolve_stage_routes(native, env={"SENSEI_PROVIDER": "openai-compatible"},
                                 repository_config={})
        self.assertEqual(caught.exception.code, "unavailable_route")
        dispatch.assert_not_called()

    def test_env_only_selects_explicit_first_party_profile_without_network(self):
        env = {"SENSEI_PROVIDER": "openai-compatible", "SENSEI_MODEL": "operator-chosen"}
        with patch("urllib.request.OpenerDirector.open") as dispatch:
            routes = resolve_stage_routes({}, env=env, require_credentials=False, repository_config={})
        dispatch.assert_not_called()
        for route in routes.values():
            self.assertEqual((route.provider, route.model), ("openai-compatible", "operator-chosen"))
            self.assertEqual(route.endpoint, "https://api.openai.com/v1/chat/completions")
            self.assertEqual(route.api_key_env, "OPENAI_API_KEY")

    def test_registered_advice_id_support_and_collision(self):
        native = {"default": _local("default")}
        env = {"SENSEI_MANAGER_ADVICE_EDGE_CASES_MODEL": "specific"}
        routes = resolve_stage_routes(native, env=env, extra_stages=("edge-cases",), repository_config={})
        self.assertEqual(routes["edge-cases"].model, "specific")
        self.assertEqual(routes["architect"].model, "default")
        with self.assertRaises(Refusal) as caught:
            resolve_stage_routes(native, env=env, extra_stages=("edge-cases", "edge_cases"),
                                 repository_config={})
        self.assertEqual(caught.exception.code, "ambiguous_route_stage")

    def test_missing_route_has_typed_error_and_no_dispatch(self):
        with patch("urllib.request.OpenerDirector.open") as dispatch, self.assertRaises(Refusal) as caught:
            resolve_stage_routes({}, env={}, repository_config={})
        self.assertEqual(caught.exception.code, "unavailable_route")
        dispatch.assert_not_called()

    def test_checked_in_yaml_is_real_yaml_and_inherited_from_checkout_root(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            (root / ".git").mkdir()
            child = root / "subdirectory"
            child.mkdir()
            (root / ".sensei.yml").write_text(
                "schema: 1\nllm:\n  default:\n    provider: local-ollama\n    model: explicit-yaml\n",
                encoding="utf-8",
            )
            self.assertEqual(resolve_stage_routes({}, env={}, repository_root=child)["product"].model,
                             "explicit-yaml")

    def test_manager_checkout_defaults_match_qualified_routes_and_advice_can_override(self):
        root = Path(__file__).resolve().parents[1]
        expected = {
            "product": "deepseek-v4.1-flash:1214",
            "architect": "deepseek-v4.1-flash:1214",
            "tech_lead": "deepseek-v4.1-flash:1214",
            "integration_specialist": "deepseek-v4.1-flash:1214",
        }
        with patch("urllib.request.OpenerDirector.open") as send:
            picked = resolve_stage_routes({}, env={}, repository_root=root,
                                          extra_stages=("integration_specialist",), require_credentials=False)
            self.assertEqual({sid: route.model for sid, route in picked.items()}, expected)
            self.assertTrue(all(route.provider == "cloud-ollama" for route in picked.values()))
            overridden = resolve_stage_routes(
                {}, env={"SENSEI_MANAGER_ADVICE_INTEGRATION_SPECIALIST_PROVIDER": "local-ollama",
                         "SENSEI_MANAGER_ADVICE_INTEGRATION_SPECIALIST_MODEL": "kimi-k3:cloud"},
                repository_root=root, extra_stages=("integration_specialist",), require_credentials=False,
            )
            self.assertEqual(overridden["integration_specialist"].model, "kimi-k3:cloud")
            self.assertEqual(overridden["integration_specialist"].provider, "local-ollama")
            from manager_sensei.llm_routing import load_route_yaml
            benchmark = resolve_stage_routes(
                {}, env={}, repository_config=load_route_yaml(root / "examples/initiative/historical-qualification.sensei.yml"),
                require_credentials=False,
            )
            self.assertEqual(benchmark["architect"].model, "glm-5.2:cloud")
            self.assertEqual(benchmark["tech_lead"].model, "deepseek-v4-pro:cloud")
            self.assertEqual(benchmark["product"].provider, "local-ollama")
            env_routes = resolve_stage_routes({}, env={
                "SENSEI_MANAGER_PROVIDER": "openai-compatible", "SENSEI_MANAGER_MODEL": "gpt-4.1-mini",
            }, repository_root=root, require_credentials=False)
            self.assertTrue(all(route.provider == "openai-compatible" and route.model == "gpt-4.1-mini"
                                for route in env_routes.values()))
            send.assert_not_called()

class SharedManagerConformance(unittest.TestCase):
    def test_all_shared_vectors(self):
        import json
        from manager_sensei.core import sha
        from manager_sensei.initiative_plan import build_initiative_plan
        from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES
        from manager_sensei.llm_routing import resolve_route_fields
        from manager_sensei.planner_contracts import build_planner_budget
        from manager_sensei.workspace_planner_journal import PlannerAttemptJournal

        fixture = Path(__file__).parent / "fixtures/llm-routing/route-conformance-v1.json"
        vectors = json.loads(fixture.read_text(encoding="utf-8"))["vectors"]
        open_request = "urllib.request.OpenerDirector.open"
        for row in vectors:
            name, expected = row["id"], row["expect"]
            with self.subTest(vector=name), patch(open_request) as dispatch:
                if row.get("live") is False:
                    request = fixture.parents[3] / "examples/initiative/small-fix-request.json"
                    result = build_initiative_plan(json.loads(request.read_text()), trusted_profiles=KNOWN_INITIATIVE_PROFILES)
                    self.assertEqual(result["schema"], "sensei.manager.initiative.plan/1.0")
                elif "registeredStageIds" in row:
                    with self.assertRaises(Refusal) as err:
                        resolve_stage_routes({}, env={}, extra_stages=tuple(row["registeredStageIds"]),
                                             repository_config={})
                    self.assertEqual(err.exception.code, "ambiguous_route_stage")
                elif "admitted" in row:
                    with TemporaryDirectory() as td:
                        path = Path(td) / "attempts.json"
                        journal = PlannerAttemptJournal(path, binding={}, context_sha="context")
                        admitted = row["admitted"]
                        journal.bind_workflow(sha(admitted), build_planner_budget())
                        journal._persist()
                        resumed = PlannerAttemptJournal(path, binding={}, context_sha="context")
                        changed, _ = resolve_route_fields("manager", "pm", repository_config={},
                                                          env=row["env_after_admission"])
                        with self.assertRaises(Refusal) as err:
                            resumed.bind_workflow(sha(changed), build_planner_budget())
                        self.assertEqual(err.exception.code, "planner_attempt_context_mismatch")
                        self.assertEqual(admitted["provider"], expected["provider"])
                        self.assertEqual(admitted["model"], expected["model"])
                else:
                    native = row.get("native", {})
                    shared = row.get("shared", {})
                    env = {k.replace("_TOOL", "_MANAGER").replace("_STAGE_", "_PM_"): v
                           for k, v in row["env"].items()}
                    aliases = {
                        "invocation": "invocation", "native.stage": "native.stage",
                        ".sensei.yml:llm.default": "shared.global",
                        ".sensei.yml:llm.tools.manager.default": "shared.tool",
                        ".sensei.yml:llm.tools.manager.stages.pm": "shared.stage",
                    }

                    def origin(value):
                        if value.startswith("env:SENSEI_MANAGER_PM_"):
                            return "env.stage"
                        if value.startswith("env:SENSEI_MANAGER_"):
                            return "env.tool"
                        if value.startswith("env:SENSEI_"):
                            return "env.global"
                        return aliases[value]

                    def resolve():
                        return resolve_route_fields(
                            "manager", "pm", native_layers=[("native.stage", native.get("stage", {}))],
                            invocation=row.get("invocation"), env=env, repository_config={
                                "schema": 1, "llm": {
                                    "default": shared.get("global", {}),
                                    "tools": {"manager": {"default": shared.get("tool", {}),
                                                          "stages": {"pm": shared.get("stage", {})}}},
                                },
                            },
                        )

                    if "error" in expected:
                        with self.assertRaises(Refusal) as err:
                            resolve()
                        code = expected["error"]
                        self.assertEqual(err.exception.code, code if code == "incompatible_model" else "unavailable_route")
                    else:
                        route, sources = resolve()
                        for k in ("provider", "model"):
                            self.assertEqual(route[k], expected[k])
                            self.assertEqual(origin(sources[k]), expected.get(f"{k}_source", expected.get("source")))
                dispatch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
