"""Exercise the real Manager call boundaries with synthetic API and native results."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, chdir, contextmanager
from contextvars import copy_context
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, BrokenBarrierError
from unittest import TestCase
from unittest.mock import patch
import json
import sys
import urllib.error

from manager_sensei.core import Refusal, canonical
from manager_sensei import planner_cli_transport, planner_transport
from manager_sensei.outbound_privacy import PrivacyRefusal, UnsentPrivacyRefusal, current_privacy
from manager_sensei.planner_cli_profile import NativeCLIProfile, executable_digest
from manager_sensei.planner_contracts import OPENAI_FIRST_PARTY_ENDPOINT, PlannerBudget, SUPPORTED_PROVIDERS
from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.planner_provider import (
    Price, ProviderRefusal, UnsentProviderRefusal, current_provider, provider_integration, usage_totals,
)
from manager_sensei.rehearsal_limits import ProviderBudget
from manager_sensei.rehearsal_routing import RehearsalCoder
from manager_sensei.workspace_planner_journal import PlannerAttemptJournal
from test_planner_orchestrator import CFG, _arch, _delivery, _pm_brief, _request
from test_planner_personas import _specialist_overlay
from test_sensei_core_3 import OfflinePrivacy, _HTTPDouble, _invoke, _route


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


class RehearsalBoundaryTests(TestCase):
    route = _route(stage="stage2-coder", endpoint=OPENAI_FIRST_PARTY_ENDPOINT,
                   api_key_env=SUPPORTED_PROVIDERS["openai-compatible"]["default_api_key_env"])

    def test_coder_rolls_back_provider_refusal_before_http(self):
        budget = ProviderBudget()
        server = HTTP()
        with adapters():
            # Rehearsal has no bound planner intent in this provider scope.
            provider = current_provider()
            with (
                patch.object(provider, "reserve", wraps=provider.reserve) as reserve,
                patch.object(budget, "consume", wraps=budget.consume) as debit,
                patch.object(budget, "cancel_unsent_coder", wraps=budget.cancel_unsent_coder) as refund,
                patch.object(planner_transport.urllib.request, "build_opener", return_value=server) as opener,
            ):
                coder = RehearsalCoder(self.route, planner_transport.HttpStageTransport(env={}))
                original_sanitizer = coder.sanitizer
                with self.assertRaises(UnsentProviderRefusal):
                    coder.generate_files(
                        label="fixture", feedback=["Synthetic finding"], budget=budget, default_retries=1,
                        render=lambda feedback, previous: ("Plan a patch", "Synthetic input"), decode=json.loads,
                    )
            self.assertEqual(provider.used, set())
        debit.assert_called_once_with("code", "fixture-a1")
        refund.assert_called_once_with()
        reserve.assert_not_called()
        opener.assert_not_called()
        self.assertEqual(server.sent, [])
        self.assertEqual((budget.used, budget.hold["dispatches"], coder.attempts), (0, 0, []))
        self.assertIs(coder.sanitizer, original_sanitizer)

    def test_coder_rechecks_privacy_after_before_send(self):
        for change in ("close_scope", "revoke_destination"):
            with self.subTest(change=change), ExitStack() as privacy_scope:
                server = HTTP()
                budget = ProviderBudget()
                revoked = False
                privacy_scope.enter_context(OfflinePrivacy().scope(
                    lambda destination, paths: not (revoked and destination == self.route.endpoint)
                ))
                coder = RehearsalCoder(self.route, planner_transport.HttpStageTransport(env={}))
                original_sanitizer = coder.sanitizer
                events = []

                def before_send():
                    nonlocal revoked
                    budget.consume("code", "fixture")
                    events.append("charge")
                    if change == "close_scope":
                        privacy_scope.close()
                    else:
                        revoked = True

                    def refund():
                        self.assertEqual(budget.used, 1)
                        events.append("refund")
                        budget.cancel_unsent_coder()

                    return refund

                with patch.object(planner_transport.urllib.request, "build_opener", return_value=server):
                    with self.assertRaises(UnsentPrivacyRefusal):
                        coder.call(system_prompt="Plan a patch", user_prompt="Synthetic input",
                                   before_send=before_send, label="fixture")
                self.assertEqual(events, ["charge", "refund"])
                self.assertEqual(server.sent, [])
                self.assertEqual((budget.used, coder.attempts), (0, []))
                self.assertIs(coder.sanitizer, original_sanitizer)

    def test_coder_keeps_charge_on_ambiguous_http_failure(self):
        budget = ProviderBudget()
        server = HTTP(error=TimeoutError())
        with OfflinePrivacy().scope(), patch.object(
            planner_transport.urllib.request, "build_opener", return_value=server,
        ):
            coder = RehearsalCoder(self.route, planner_transport.HttpStageTransport(env={}))
            with self.assertRaises(Refusal) as failure:
                coder.generate_files(label="fixture", feedback=["Synthetic finding"], budget=budget, default_retries=1,
                                     render=lambda feedback, previous: ("Plan a patch", "Synthetic input"),
                                     decode=json.loads)
        self.assertEqual(failure.exception.code, "provider_transport_error")
        self.assertEqual((len(server.sent), budget.used, budget.hold["dispatches"]), (1, 1, 1))
        self.assertEqual([(row["status"], row["error_code"]) for row in coder.attempts],
                         [("failed", "provider_transport_error")])


class ProviderIntegrationTests(TestCase):
    def test_shared_privacy_task_keeps_wire_aliases_distinct(self):
        counter_reads = Barrier(2, timeout=1)

        class InterleavedCounters(dict):
            def get(self, key, default=None):
                count = super().get(key, default)
                if key == "sensitive_field":
                    # Without an allocation lock both calls read the same counter.
                    try:
                        counter_reads.wait()
                    except BrokenBarrierError:
                        pass
                return count

        aliases = ("<REDACTED_EMAIL_9001>", "<REDACTED_PHONE_9002>")
        server = HTTP()
        transport = planner_transport.HttpStageTransport(env={})
        start = Barrier(2, timeout=5)
        budgets = [PlannerBudget(), PlannerBudget()]

        def send(index):
            start.wait()
            return _invoke(_route(), transport, {"index": index, "marker": aliases[index]}, budget=budgets[index])

        def projected_markers():
            return [
                json.loads(json.loads(wire)["messages"][-1]["content"])["envelope"]["payload"]
                for wire in server.sent
            ]

        with OfflinePrivacy().scope(), patch.object(
            planner_transport.urllib.request, "build_opener", return_value=server,
        ):
            task = current_privacy()
            with patch.object(task.native, "_counters", InterleavedCounters()), ThreadPoolExecutor(2) as pool:
                calls = [pool.submit(copy_context().run, send, index) for index in range(2)]
                for call, budget in zip(calls, budgets, strict=True):
                    output, receipt = call.result(timeout=10)
                    self.assertEqual((output, budget.calls_used, receipt["calls"]), ({"result": "ok"}, 1, 1))

                projected = {row["index"]: row["marker"] for row in projected_markers()}
                self.assertEqual(len(set(projected.values())), 2)
                self.assertTrue(set(projected.values()).isdisjoint(aliases))
                _invoke(_route(), transport, {"index": 0, "marker": aliases[0]})
                self.assertEqual(projected_markers()[-1]["marker"], projected[0])

        with self.assertRaises(PrivacyRefusal):
            task.native.placeholder_for("sensitive_field", aliases[0])

    def test_retained_alias_holds_replay_after_issuing_scope_closes(self):
        route = _route()
        transport = planner_transport.HttpStageTransport(env={})
        legacy = "<REDACTED_EMAIL_9001>"

        class EchoRecord(_HTTPDouble):
            def open(self, request, *, timeout):
                message = json.loads(request.data)["messages"][-1]["content"]
                payload = json.loads(message)["envelope"]["payload"]
                self.replies = iter([payload])
                return super().open(request, timeout=timeout)

        for record in ({"marker": "plain"}, {legacy: [legacy, f'Quoted "{legacy}"']}):
            has_alias = legacy in record
            with self.subTest(has_alias=has_alias), TemporaryDirectory() as directory:
                path = Path(directory) / "planner-attempts.json"
                server = EchoRecord()

                def reopen():
                    journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
                    budget = PlannerBudget()
                    journal.bind_workflow("b" * 64, budget)
                    return journal, budget

                with patch.object(planner_transport.urllib.request, "build_opener", return_value=server):
                    journal, budget = reopen()
                    with OfflinePrivacy().scope(binding="a"):
                        def send():
                            artifact, receipt = _invoke(route, transport, {"record": record}, budget=budget)
                            return artifact, receipt, {}

                        output, receipt, _ = journal.invoke("product", 1, budget, send)
                        if has_alias:
                            issued, = output["record"]
                            self.assertNotEqual(issued, legacy)
                            self.assertEqual(output["record"][issued], [issued, f'Quoted "{issued}"'])
                        self.assertEqual((journal.new_sends, len(server.requests)), (1, 1))

                        original = path.read_bytes(), path.stat().st_mtime_ns
                        self.assertNotIn(legacy.encode(), original[0])
                        live, live_budget = reopen()
                        self.assertEqual(live.invoke("product", 1, live_budget, self.fail), (output, receipt, {}))
                        self.assertEqual(live.new_sends, 0)

                    restarted, restored = reopen()
                    with OfflinePrivacy().scope(binding="a"):
                        if has_alias:
                            with self.assertRaises(PrivacyRefusal) as refused:
                                restarted.invoke("product", 1, restored, self.fail)
                            self.assertEqual(refused.exception.code, "outbound_privacy_refused")
                        else:
                            self.assertEqual(restarted.invoke("product", 1, restored, self.fail), (output, receipt, {}))

                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), original)
                self.assertEqual((restarted.new_sends, len(server.requests), restored.calls_used), (0, 1, 1))
                self.assertEqual(restarted.receipts(), journal.receipts())
                self.assertEqual([entry["state"] for entry in restarted.doc["attempts"].values()], ["completed"])

    def test_host_projection_denial_stops_before_planner_and_coder_accounting(self):
        class DenyingPolicy(OfflinePrivacy):
            def sanitize(self, packet, *, native_action):
                raise PrivacyRefusal()

        transport = planner_transport.HttpStageTransport(env={})
        budget = PlannerBudget()
        policy = DenyingPolicy()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "planner-attempts.json"
            journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
            journal.bind_workflow("b" * 64, budget)
            with (
                policy.scope(),
                patch.object(policy, "sanitize", wraps=policy.sanitize) as sanitize,
                patch.object(planner_transport.urllib.request, "build_opener") as opener,
            ):
                with self.assertRaises(PrivacyRefusal) as planner_refusal:
                    journal.invoke(
                        "product", 1, budget, lambda: (*_invoke(_route(), transport, {}, budget=budget), {}),
                    )
                coder = RehearsalCoder(RehearsalBoundaryTests.route, transport)
                with self.assertRaises(PrivacyRefusal) as coder_refusal:
                    coder.call(system_prompt="Synthetic plan", user_prompt="Synthetic task",
                               before_send=self.fail, label="fixture")
            self.assertFalse(path.exists())
        for refusal in (planner_refusal.exception, coder_refusal.exception):
            self.assertIs(type(refusal), PrivacyRefusal)
            self.assertEqual(refusal.code, "outbound_privacy_refused")
        self.assertEqual([call.kwargs for call in sanitize.call_args_list], [{"native_action": "continue"}] * 2)
        opener.assert_not_called()
        self.assertEqual((budget.calls_used, budget.bytes_sent, budget.attempts), (0, 0, []))
        self.assertEqual((journal.new_sends, journal.receipts(), coder.attempts), (0, [], []))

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
                        opener = stack.enter_context(patch.object(
                            planner_transport.urllib.request, "build_opener", return_value=server,
                        ))
                        launch = stack.enter_context(patch.object(
                            planner_cli_transport.subprocess, "Popen", wraps=planner_cli_transport.subprocess.Popen,
                        ))
                        capability = LocalCapabilities()
                        if enabled:
                            stack.enter_context(adapters(capabilities=capability))
                        result, receipt = _invoke(route, transport, {})
                        self.assertEqual(result, {"result": "ok"})
                        self.assertEqual(receipt["usage"]["total_tokens"], 70)
                        if route.cli_profile is None:
                            opener.assert_called_once()
                            launch.assert_not_called()
                            self.assertEqual(len(server.sent), 1)
                        else:
                            opener.assert_not_called()
                            self.assertEqual(server.sent, [])
                            executable = str(route.cli_profile.executable)
                            self.assertEqual([call.args[0] for call in launch.call_args_list], [
                                [executable, "--version"],
                                [executable, f"--model={route.model}", "--output-format", "json"],
                            ])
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

    def test_wire_decoder_failure_is_unsent(self):
        server = HTTP()
        budget = PlannerBudget()
        native_channels = planner_transport._wire_channels
        observed = []

        def describe(route, payload):
            observed.append(payload)
            if len(observed) == 2:
                b"\xff".decode("utf-8")
            return native_channels(route, payload)

        with adapters(), patch.object(planner_transport, "_wire_channels", side_effect=describe), \
                patch.object(planner_transport.urllib.request, "build_opener", return_value=server):
            with self.assertRaises(UnsentPrivacyRefusal):
                _invoke(_route(), planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": "fixture-auth"}),
                        {}, budget=budget)
            self.assertEqual(current_provider().used, set())
        self.assertEqual(len(observed), 2)
        self.assertEqual(observed[0], observed[1])
        self.assertEqual((budget.calls_used, budget.attempts, server.sent), (0, [], []))

    def test_overlay_replan_checks_new_route_before_credential_lookup_or_dispatch(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(chdir(directory))
        request = _request()
        brief = _pm_brief(request)
        architecture = _arch(request, brief)
        delivery = _delivery(request, architecture)
        initial = _HTTPDouble(brief, architecture, delivery)
        with adapters(), patch.object(planner_transport.urllib.request, "build_opener", return_value=initial):
            result, code = run_model_planner(request, planner_config=CFG, env={})
        self.assertEqual(code, 0)
        self.assertEqual(len(initial.requests), 3)

        class NoCredentialLookup(dict):
            def get(self, key, default=None):
                if key == "OPENAI_API_KEY":
                    raise AssertionError("provider credential was read before authorization")
                return super().get(key, default)

        capability = LocalCapabilities()
        origin = "https://unapproved.example.invalid"
        overlay = _specialist_overlay(route={
            "provider": "openai-compatible", "model": "overlay-specialist", "endpoint": origin + "/chat/completions",
        })
        with adapters(capabilities=capability, authorize=lambda req: req.origin != origin), \
                patch.object(planner_transport.urllib.request, "build_opener") as opener:
            with self.assertRaises(ProviderRefusal):
                run_model_planner(request, planner_config=CFG, env=NoCredentialLookup(),
                                  prior_draft=result["draft"], persona_overlay=overlay, replan_changed_stages=True)
        self.assertIn(("overlay-specialist", origin), [(req.model, req.origin) for req in capability.requests])
        opener.assert_not_called()

    def test_route_grant_is_reconfirmed_at_the_http_sink(self):
        server = HTTP()
        budget = PlannerBudget()
        allowed = True

        def build_opener(*handlers):
            nonlocal allowed
            allowed = False
            return server

        with adapters(authorize=lambda req: allowed), \
                patch.object(planner_transport.urllib.request, "build_opener", side_effect=build_opener) as opener:
            with self.assertRaises(UnsentProviderRefusal):
                _invoke(_route(), planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": "fixture-auth"}),
                        {}, budget=budget)
            self.assertEqual(current_provider().used, set())
        opener.assert_called_once()
        self.assertEqual((budget.calls_used, budget.attempts, server.sent), (0, [], []))

    def test_http_scope_closure_refunds_bound_intent_without_a_send(self):
        def exercise(boundary):
            server = HTTP()
            budget = PlannerBudget()
            transport = planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": "fixture-auth"})
            call = transport.call
            closed = []

            def close_provider():
                saved = json.loads(path.read_bytes())["attempts"]["product:1"]
                self.assertEqual(saved["state"], "possibly_sent")
                self.assertIn("provider_intent", saved)
                provider_scope.close()
                closed.append(boundary)

            class ClosingPrivacy(OfflinePrivacy):
                def require_clean(self, packet, **kwargs):
                    super().require_clean(packet, **kwargs)
                    if boundary == "final_verification" and isinstance(packet, dict) and "headers" in packet:
                        close_provider()

            def call_after_close(*args, **kwargs):
                close_provider()
                return call(*args, **kwargs)

            with (
                TemporaryDirectory() as directory,
                ExitStack() as provider_scope,
                ClosingPrivacy().scope(),
                ExitStack() as stack,
            ):
                provider_scope.enter_context(provider_integration(
                    LocalCapabilities(), policy_sha256="b" * 64, task_sha256="a" * 64, authorize=lambda _: True,
                ))
                opener = stack.enter_context(patch.object(
                    planner_transport.urllib.request, "build_opener", return_value=server,
                ))
                if boundary == "entry":
                    stack.enter_context(patch.object(transport, "call", side_effect=call_after_close))
                path = Path(directory) / "planner-attempts.json"
                journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
                journal.bind_workflow("b" * 64, budget)
                with self.assertRaises(UnsentProviderRefusal):
                    journal.invoke("product", 1, budget, lambda: _invoke(_route(), transport, {}, budget=budget))
                self.assertIsNone(current_provider())
                self.assertFalse(path.exists())
            self.assertEqual(closed, [boundary])
            self.assertEqual(opener.call_count, int(boundary == "final_verification"))
            self.assertEqual(server.sent, [])
            self.assertEqual((budget.calls_used, budget.bytes_sent, budget.bytes_received, journal.new_sends), (0, 0, 0, 0))
            self.assertEqual(budget.attempts, [])

        for boundary in ("entry", "final_verification"):
            with self.subTest(boundary=boundary):
                exercise(boundary)

    def test_provider_confirmation_cannot_outlive_the_privacy_scope(self):
        for boundary in ("entry", "final"):
            with self.subTest(boundary=boundary), ExitStack() as privacy_scope:
                server = HTTP()
                budget = PlannerBudget()
                privacy_scope.enter_context(OfflinePrivacy().scope())

                def authorize(_):
                    # Only confirmation of a reserved intent runs inside the adapter.
                    if current_provider().used and (boundary == "entry" or opener.called):
                        privacy_scope.close()
                    return True

                with (
                    patch.object(planner_transport.urllib.request, "build_opener", return_value=server) as opener,
                    provider_integration(LocalCapabilities(), policy_sha256="b" * 64,
                                         task_sha256="a" * 64, authorize=authorize),
                ):
                    with self.assertRaises(UnsentProviderRefusal):
                        _invoke(_route(), planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": "fixture-auth"}),
                                {}, budget=budget)
                    self.assertIsNone(current_privacy())
                    self.assertEqual(current_provider().used, set())
                    self.assertEqual(opener.called, boundary == "final")
                    self.assertEqual((server.sent, budget.calls_used, budget.bytes_sent, budget.attempts), ([], 0, 0, []))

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

    def test_retained_usage_costs_enforce_reported_and_estimate_bounds(self):
        valid = {"request_id": "a" * 64, "total_basis": "measured", "total_tokens": 70,
                 "cost_usd": "1000000.000000000000000000", "estimated_cost_usd": None}
        report = usage_totals([{"provider_usage": valid}])
        self.assertEqual(report["reported_cost_usd"], valid["cost_usd"])
        for field, value in (
            ("cost_usd", "1000001"),
            ("cost_usd", "1000000.000000000000000001"),
            ("cost_usd", "0.0000000000000000001"),
            ("cost_usd", "1e1000000"),
            ("cost_usd", 1),
            ("estimated_cost_usd", "0." + "0" * 24 + "1"),
            ("estimated_cost_usd", "9" * (sys.int_info.default_max_str_digits + 2)),
            ("estimated_cost_usd", "1E+3"),
        ):
            with self.subTest(field=field, sample=str(value)[:28]):
                bad = {"provider_usage": valid | {field: value}}
                with self.assertRaises(Refusal) as caught:
                    usage_totals([bad])
                self.assertEqual(caught.exception.code, "planner_usage_conflict")

        with self.assertRaises(Refusal) as caught:
            usage_totals([{"provider_usage": valid}, {"provider_usage": valid | {"cost_usd": float("nan")}}])
        self.assertEqual(caught.exception.code, "planner_usage_conflict")

    def test_replayed_estimates_preserve_native_precision_and_range(self):
        max_tokens = "9" * sys.int_info.default_max_str_digits
        for tokens, dollars, expected in (
            (1, "0.000000000000000001", "0.000000000000000000000001"),
            (1_000_001, "1000000", "1000001"),
            (int(max_tokens), "1000000", max_tokens),
        ):
            with self.subTest(estimate_digits=len(expected), rate=dollars):
                rate = Decimal(dollars)
                price = Price("openai-compatible", "synthetic-model", "c" * 64, rate, rate, rate)
                server = HTTP(usage={"prompt_tokens": tokens, "completion_tokens": 0})
                with adapters(prices=(price,)), patch.object(
                    planner_transport.urllib.request, "build_opener", return_value=server,
                ):
                    _, receipt = _invoke(
                        _route(), planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": "fixture-auth"}),
                        {}, budget=PlannerBudget(),
                    )
                self.assertEqual(receipt["provider_usage"]["estimated_cost_usd"], expected)
                replay = json.loads(canonical(receipt))
                total = usage_totals([receipt, replay])
                self.assertEqual((total["receipts"], total["estimated_cost_usd"]), (1, expected))
                self.assertIsNone(total["reported_cost_usd"])

    def test_estimated_total_preserves_carry_and_fraction_across_retained_range(self):
        integer_digits = sys.int_info.default_max_str_digits + 1
        base = {"request_id": "a" * 64, "total_basis": "measured", "total_tokens": 70,
                "cost_usd": None, "estimated_cost_usd": "9" * integer_digits + "." + "9" * 24}
        tiny = {**base, "request_id": "b" * 64, "estimated_cost_usd": "0." + "0" * 23 + "2"}
        reported = {**base, "request_id": "c" * 64, "cost_usd": "0.125", "estimated_cost_usd": None}
        total = usage_totals([{"provider_usage": row} for row in (base, base, tiny, reported)])

        self.assertEqual(total["receipts"], 3)
        self.assertEqual(total["estimated_cost_usd"], "1" + "0" * integer_digits + "." + "0" * 23 + "1")
        self.assertEqual((total["reported_cost_usd"], total["unknown_cost_receipts"]), (None, 2))

    def test_spawn_refusal_releases_and_uncertain_api_retains_native_attempt(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            route = native_route(root)
            transport = planner_cli_transport.PlannerStageTransport(env={"GEMINI_CLI_API_KEY": "fixture-auth"})
            budget = PlannerBudget()
            profile = route.cli_profile
            checked = {(profile.provider, profile.executable, profile.executable_sha256,
                        profile.version, None, route.model)}
            # This case starts with an admitted profile. The parity test
            # separately proves the version probe and normal turn launch.
            with adapters(), patch.object(transport, "_checked_profiles", checked), \
                    patch.object(transport, "preflight"), patch.object(
                        planner_cli_transport.subprocess, "Popen", side_effect=OSError("fixture")
                    ) as launch:
                with self.assertRaises(UnsentProviderRefusal):
                    _invoke(route, transport, {}, budget=budget)
                launch.assert_called_once()
                self.assertEqual(launch.call_args.args[0], [
                    str(profile.executable), f"--model={route.model}", "--output-format", "json",
                ])
                self.assertEqual(current_provider().used, set())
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
