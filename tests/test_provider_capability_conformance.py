"""Exercise each shared provider contract vector against Manager's Chat transport."""
from __future__ import annotations

from hashlib import sha256
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from manager_sensei.core import Refusal
from manager_sensei.llm_routing import load_route_yaml, resolve_route_fields
from manager_sensei.planner_contracts import resolve_stage_routes
from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.planner_transport import HttpStageTransport
from manager_sensei.workspace_planner_journal import PlannerAttemptJournal, load_attempts
from test_planner_orchestrator import ScriptedTransport, _arch, _delivery, _pm_brief, _request

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "manager_sensei/data/capabilities.json"
FIXTURE = ROOT / "tests/fixtures/llm-routing/provider-capability-vectors-v1.json"
CATALOG_SHA = "a7242fc947f456945a5566251934fd3379f4e5b0bea9aaaaadbe14203fbf416f"
VECTORS_SHA = "d49e6896b76b09d17744ce65bc9dd88f54b549d54516be0acd12f1e40cdc1935"


class ProviderCapabilityConformance(unittest.TestCase):
    def test_exact_shared_assets(self):
        self.assertEqual(sha256(CATALOG.read_bytes()).hexdigest(), CATALOG_SHA)
        self.assertEqual(sha256(FIXTURE.read_bytes()).hexdigest(), VECTORS_SHA)

    def test_shared_wire_vectors(self):
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
        for row in fixture["wire"]:
            with self.subTest(id=row["id"]), patch("urllib.request.OpenerDirector.open") as send:
                profile = catalog["profiles"][row["profile"]]
                expect = row["expect"]
                pair = {"provider": profile["provider_identity"]}
                if row["model"] is not None:
                    pair["model"] = row["model"]
                # Protocol ownership is explicit: this repository's adapter
                # never interprets a Responses fixture as a Chat request.
                is_chat = profile["api"] == "chat-completions"
                if not is_chat or "endpoint_origin" in row:
                    pair["endpoint"] = profile["endpoint"]
                if "endpoint_origin" in row and is_chat:
                    # A custom origin tests the compatible adapter, not the
                    # newly explicit first-party selector, which refuses the URL.
                    pair["provider"] = "openai-compatible"
                    pair["endpoint"] = row["endpoint_origin"] + "/v1/chat/completions"
                if "reasoning" in row:
                    pair["reasoning"] = row["reasoning"]
                if "native_logical_effort" in row:
                    pair["provider_options"] = {profile["provider_identity"]: {
                        profile["effort_field"]: row["native_logical_effort"],
                    }}
                native = {"default": pair} if "endpoint" in pair else {}
                invocation = None if native else pair

                def select():
                    return resolve_stage_routes(native, env={}, repository_config={}, invocation_route=invocation,
                                                require_credentials=False)["product"]

                if not is_chat or "outcome" in expect:
                    with self.assertRaises(Refusal) as caught:
                        select()
                    outcome = "missing_route" if row["model"] is None else expect.get("outcome")
                    code = "unavailable_route" if not is_chat or outcome == "missing_route" else {
                        "unsupported_option": "unsupported_route_option",
                        "not_first_party_or_unqualified": "unsupported_route_option",
                        "option_conflict": "conflicting_route_options",
                    }[outcome]
                    self.assertEqual(caught.exception.code, code)
                    send.assert_not_called()
                    continue

                route = select()
                self.assertEqual(route.options.capability_profile, row["profile"])
                self.assertEqual(route.options.capability_catalog_sha256, CATALOG_SHA)
                send.return_value = io.BytesIO(b'{"choices":[{"message":{"content":"{}"}}]}')
                HttpStageTransport(env={}).call(route, [{"role": "user", "content": "Return JSON."}],
                                                max_response_bytes=2000)
                send.assert_called_once()
                body = json.loads(send.call_args.args[0].data)
                for key in expect.get("omit", ()):
                    self.assertNotIn(key, body)
                if "wire_path" in expect:
                    self.assertEqual(body[expect["wire_path"]], expect["wire_value"])

    def test_shared_resolution_vectors(self):
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        for row in fixture["resolution"]:
            with self.subTest(id=row["id"]), patch("urllib.request.OpenerDirector.open") as send:
                if "layers_low_to_high" in row:
                    layers = [(layer["source"], {k: v for k, v in layer.items() if k != "source"})
                              for layer in row["layers_low_to_high"]]
                    route, sources = resolve_route_fields("manager", "pm", native_layers=layers,
                                                          repository_config={}, env={})
                    expect = row["expect"]
                    self.assertEqual(route.get("reasoning"), expect["reasoning"])
                    if "discarded_source" in expect:
                        self.assertIn(expect["discarded_source"], route["discarded_route_options"].values())
                    if "source" in expect:
                        self.assertEqual(sources["reasoning"], expect["source"])
                    # Exercise real capability/transport preflight too, above a
                    # separately explicit provider and model selection.
                    selected = resolve_stage_routes({}, env={}, repository_config={},
                        invocation_route={k: v for k, v in route.items() if k != "discarded_route_options"},
                        require_credentials=False)["product"]
                    if expect.get("forbid_native_effort"):
                        self.assertNotIn("reasoning_effort", dict(selected.options.request_fields))
                elif row["id"] == "off-string-vs-false":
                    with TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        for raw, expected in zip(row["inputs"], row["expect"], strict=True):
                            f = root / "route.yml"
                            f.write_text(raw + "\n", encoding="utf-8")
                            settings = load_route_yaml(f)
                            args = {"provider": "openai", "model": "gpt-5.1", **settings}
                            if expected == "typed_error_no_calls":
                                with self.assertRaises(Refusal) as caught:
                                    resolve_stage_routes({}, env={}, repository_config={}, invocation_route=args,
                                                         require_credentials=False)
                                self.assertEqual(caught.exception.code, "invalid_llm_config")
                            else:
                                route = resolve_stage_routes({}, env={}, repository_config={}, invocation_route=args,
                                                             require_credentials=False)["product"]
                                self.assertEqual(route.options.reasoning, expected)
                else:
                    req = _request()
                    brief = _pm_brief(req)
                    arch = _arch(req, brief)
                    with TemporaryDirectory() as tmp:
                        path = Path(tmp) / "attempts.json"
                        journal = PlannerAttemptJournal(path, binding={}, context_sha="fixture-publication")
                        tx = ScriptedTransport([brief, arch, _delivery(req, arch)])
                        receipt, rc = run_model_planner(
                            req, planner_config={}, transport=tx, attempt_journal=journal,
                            env={"SENSEI_PROVIDER": "openai", "SENSEI_MODEL": "gpt-6.2-sol",
                                 "SENSEI_REASONING": "medium"},
                        )
                        self.assertEqual(rc, 0)
                        original = receipt["receipt"]
                        journal.seal_projection({"receipt": original})
                        with patch.dict("os.environ", {"SENSEI_MODEL": "not-the-retained-model"}, clear=True):
                            saved = load_attempts(path)["publication"]["receipt"]
                        self.assertEqual(saved, original)
                        self.assertEqual(saved["executed_routes"]["product"]["model"], "gpt-6.2-sol")
                        self.assertEqual(saved["executed_routes"]["product"]["capability_catalog_sha256"], CATALOG_SHA)
                send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
