"""Exercise the real Manager call boundaries with synthetic API and native results."""
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import sys
import urllib.error

from manager_sensei.core import Refusal, canonical
from manager_sensei import planner_cli_transport, planner_transport
from manager_sensei.planner_cli_profile import NativeCLIProfile, executable_digest
from manager_sensei.planner_contracts import PlannerBudget
from manager_sensei.planner_provider import Price, ProviderRefusal, provider_integration, usage_totals
from manager_sensei.workspace_planner_journal import PlannerAttemptJournal
from test_sensei_core_3 import OfflinePrivacy, _invoke, _route


class LocalCapabilities:
    def __init__(self, *, unsupported=()):
        self.requests = []
        self.unsupported = unsupported

    def confirm(self, request):
        self.requests.append(request)
        return request.digest if set(request.required).isdisjoint(self.unsupported) else None


@contextmanager
def adapters(*, capabilities=None, authorize=lambda request: True, prices=()):
    with OfflinePrivacy().scope(), provider_integration(
        capabilities or LocalCapabilities(), policy_sha256="b" * 64, task_sha256="a" * 64,
        authorize=authorize, prices=prices,
    ):
        yield


class HTTP:
    def __init__(self, *, error=None, usage=None):
        self.sent = []
        self.error = error
        self.usage = usage or {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70}

    def open(self, request, *, timeout):
        self.sent.append(request.data)
        if self.error:
            raise self.error
        return BytesIO(canonical({
            "model": "synthetic-model",
            "choices": [{"finish_reason": "stop", "message": {"content": '{"result":"ok"}'}}],
            "usage": self.usage,
        }))


def native_route(root):
    reply = {"session_id": "fixture", "response": '{"result":"ok"}', "fixture_primary_model": "synthetic-model",
             "stats": {"models": {"synthetic-model": {"api": {"totalRequests": 1, "totalErrors": 0},
                                                      "tokens": {"prompt": 50, "candidates": 20, "total": 70}}},
                       "tools": {"totalCalls": 0}}}
    program = root / "planner-m4-fixture"
    program.write_text(f"""#!{sys.executable}
import sys
if sys.argv[1:] == ["--version"]:
    print("1.2.3")
else:
    sys.stdin.buffer.read()
    print({canonical(reply).decode()!r})
""")
    program.chmod(0o700)
    profile = NativeCLIProfile(program, executable_digest(program), "1.2.3", None, None, provider="gemini-cli")
    return _route(provider="gemini-cli", protocol="gemini-headless-json/1", endpoint="", cli_profile=profile)


class ProviderIntegrationTests(TestCase):
    def test_api_and_native_match_their_standalone_controls(self):
        with TemporaryDirectory() as directory:
            cli_route = native_route(Path(directory))
            for enabled in (False, True):
                for route, transport in (
                    (_route(), planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": "fixture-auth"})),
                    (cli_route, planner_cli_transport.PlannerStageTransport(env={"GEMINI_CLI_API_KEY": "fixture-auth"})),
                ):
                    with self.subTest(enabled=enabled, provider=route.provider), ExitStack() as stack:
                        server = HTTP()
                        stack.enter_context(patch.object(planner_transport.urllib.request, "build_opener",
                                                         return_value=server))
                        capability = LocalCapabilities()
                        if enabled:
                            stack.enter_context(adapters(capabilities=capability))
                        result, receipt = _invoke(route, transport, {})
                        self.assertEqual(result, {"result": "ok"})
                        self.assertEqual(receipt["usage"]["total_tokens"], 70)
                        self.assertEqual(len(server.sent), 1 if route.cli_profile is None else 0)
                        if enabled:
                            self.assertEqual(receipt["provider_usage"]["total_basis"], "measured")
                            self.assertEqual(receipt["provider_usage"]["total_tokens"], 70)
                            self.assertIsNone(receipt["provider_usage"]["cost_usd"])
                            self.assertEqual(receipt["provider_intent"]["request_sha256"], receipt["request_sha256"])
                            self.assertTrue(all(item.schema == "sensei.manager.provider-resolution/1"
                                                for item in capability.requests))
                        else:
                            self.assertNotIn("provider_usage", receipt)

    def test_denied_capability_revoked_endpoint_and_zero_budget_skip_credentials(self):
        class CredentialTrap(dict):
            def get(self, key, default=None):
                raise AssertionError("credential was read before admission")

        transport = planner_transport.HttpStageTransport(env=CredentialTrap())
        for case, scope, budget, expected in (
            ("capability", adapters(capabilities=LocalCapabilities(unsupported={"json_object"})),
             PlannerBudget(), "planner_provider_refused"),
            ("endpoint", adapters(authorize=lambda req: req.origin == "https://other.example.invalid"),
             PlannerBudget(), "planner_provider_refused"),
            ("budget", adapters(), PlannerBudget(max_calls=0), "budget_exceeded"),
        ):
            with self.subTest(case=case), scope, patch.object(planner_transport.urllib.request, "build_opener") as open:
                with self.assertRaises(Refusal) as failure:
                    _invoke(_route(), transport, {}, budget=budget)
                self.assertEqual(failure.exception.code, expected)
                open.assert_not_called()
                self.assertEqual(budget.calls_used, 0)

    def test_duplicate_intent_and_usage_replay_and_inclusive_details(self):
        usage = {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70,
                 "prompt_tokens_details": {"cached_tokens": 15},
                 "completion_tokens_details": {"reasoning_tokens": 7}}
        price = Price("openai-compatible", "synthetic-model", "c" * 64, Decimal("2"), Decimal("4"), Decimal("1"))
        with adapters(prices=(price,)), patch.object(planner_transport.urllib.request, "build_opener") as opener:
            server = HTTP(usage=usage)
            opener.return_value = server
            transport = planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": "fixture-auth"})
            budget = PlannerBudget()
            _, first = _invoke(_route(), transport, {}, budget=budget)
            with self.assertRaises(ProviderRefusal):
                _invoke(_route(), transport, {"changed": True}, budget=budget)
            from manager_sensei.outbound_privacy import current_privacy
            from test_sensei_core_3 import _envelope
            _, second = planner_transport.invoke_stage_call(
                stage="product", route=_route(), transport=transport, budget=budget,
                sanitizer=current_privacy().native, system_prompt="Plan carefully", prompt_version="1",
                envelope=_envelope({}), projected_fields=[], projected_fields_digest="d" * 64,
                operation_id="synthetic-operation", attempt=2, input_schema="input", output_schema="output",
            )
            self.assertEqual(len(server.sent), 2)
            totals = usage_totals([first, first, second])
            self.assertEqual((totals["receipts"], totals["measured_tokens"]), (2, 140))
            self.assertIsNone(totals["reported_cost_usd"])
            # Two unique receipts. Per receipt, (35 uncached × 2 + 15 cached × 1
            # + 20 completion × 4) per million. The 7 reasoning tokens are already in completion.
            self.assertEqual(Decimal(totals["estimated_cost_usd"]), Decimal("0.000330"))
            row = first["provider_usage"]
            self.assertEqual((row["cached_input_tokens"], row["reasoning_tokens"], row["price_sha256"]),
                             (15, 7, price.version_sha256))
            with self.assertRaises(Refusal):
                usage_totals([first, {"provider_usage": row | {"total_tokens": 5}}])

    def test_spawn_refusal_releases_and_uncertain_api_retains_native_attempt(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            route = native_route(root)
            transport = planner_cli_transport.PlannerStageTransport(env={"GEMINI_CLI_API_KEY": "fixture-auth"})
            budget = PlannerBudget()
            with adapters():
                transport.preflight(route, deadline=planner_cli_transport.time.monotonic() + 5)
                with patch.object(planner_cli_transport.subprocess, "Popen", side_effect=OSError("fixture")):
                    with self.assertRaises(ProviderRefusal):
                        _invoke(route, transport, {}, budget=budget)
                self.assertEqual((budget.calls_used, budget.attempts), (0, []))

            server = HTTP(error=urllib.error.URLError("fixture lost acknowledgement"))
            path = root / "planner-attempts.json"
            budget = PlannerBudget()
            with adapters(), patch.object(planner_transport.urllib.request, "build_opener", return_value=server):
                intent_journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
                intent_journal.bind_workflow("b" * 64, budget)
                with self.assertRaises(Refusal) as unknown:
                    intent_journal.invoke("product", 1, budget, lambda: _invoke(
                        _route(), planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": "fixture-auth"}),
                        {}, budget=budget))
                self.assertEqual(unknown.exception.code, "planner_attempt_uncertain")
            record = json.loads(path.read_bytes())["attempts"]["product:1"]
            self.assertEqual(record["state"], "possibly_sent")
            self.assertEqual(record["provider_intent"]["request_sha256"], budget.attempts[0]["request_sha256"])
            restarted = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
            restored = PlannerBudget()
            restarted.bind_workflow("b" * 64, restored)
            with self.assertRaises(Refusal) as replay:
                restarted.invoke("product", 1, restored, self.fail)
            self.assertEqual(replay.exception.code, "planner_attempt_uncertain")
            self.assertEqual((len(server.sent), restored.calls_used, restarted.new_sends), (1, 1, 0))
