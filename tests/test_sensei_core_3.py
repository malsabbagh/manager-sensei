"""Offline evidence at the actual Manager HTTP, child-process and export boundaries."""
from __future__ import annotations

from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import urllib.request

from manager_sensei import cli, initiative_cli, planner_cli_transport, planner_transport
from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.journal_evolution import export_journal_archive
from manager_sensei.outbound_privacy import (
    PrivacyRefusal, UnsentPrivacyRefusal, current_privacy, outbound_privacy, require_export_clean,
)
from manager_sensei.planner_cli_profile import NativeCLIProfile, executable_digest
from manager_sensei.planner_contracts import PlannerBudget, PlannerDispatchHold, ResolvedStageRoute, SUPPORTED_PROVIDERS
from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.privacy_sanitizer import SanitizerSession
from manager_sensei.rehearsal_limits import ProviderBudget
from manager_sensei.rehearsal_routing import RehearsalCoder, review_cli_route_args
from manager_sensei.workspace_adapter import (
    _recover_planner_projection, bind_manager_run, resume_manager_run, sync_manager_exports,
)
from manager_sensei.workspace_contract import validate_checkpoint, validate_event
from manager_sensei.workspace_planner_journal import JOURNAL, PlannerAttemptJournal
from native_planner_fixture import NativePlannerFixtureCase
from test_planner_orchestrator import CFG, _arch, _delivery, _pm_brief, _request

EMAIL = "fixture-person@example.invalid"
PHONE = "+1 202-555-0123"
KEY = "ghp_" + "FixtureOnly0123456789ABCDEF"
PEM = "-----BEGIN PRIVATE KEY-----\nsynthetic-material\n-----END PRIVATE KEY-----"
PRIVATE_ID = "fixture-account-8293"
SPLIT = ["fixture-fragment-", "tail-2197"]
CANARIES = (EMAIL, PHONE, KEY, "synthetic-material", PRIVATE_ID, *SPLIT)
CODE = "def total(items):\n    return sum(items)"
POLICY = object()
DESTINATION = "https://provider.example.invalid/chat/completions"


class OfflinePrivacy:
    """Original synthetic recognizer. It tests composition, including split JSON values."""

    def __init__(self, namespace="a", *, behavior=None):
        self.namespace = namespace
        self.behavior = behavior
        self.calls = []
        self.closed = False

    @contextmanager
    def session(self):
        try:
            yield self
        finally:
            self.closed = True

    def sanitize(self, packet, *, native_action):
        if native_action != "continue":
            raise AssertionError("Native actions must stay authoritative.")
        if self.behavior == "error":
            raise RuntimeError(PRIVATE_ID)
        if self.behavior == "opaque":
            return {"wire": b"opaque"}
        if self.behavior == "forged_alias":
            return {"wire": "<REDACTED_EMAIL_1>"}
        return self._replace(packet)

    def _replace(self, value):
        placeholder = f"<fixture-{self.namespace}>"
        if value == SPLIT:
            return [placeholder, placeholder]
        if isinstance(value, dict):
            return {key: self._replace(child) for key, child in value.items()}
        if isinstance(value, list):
            return [self._replace(child) for child in value]
        if isinstance(value, str):
            if self.behavior == "expand" and PRIVATE_ID in value:
                return value.replace(PRIVATE_ID, "x" * 4096)
            return value.replace(PRIVATE_ID, placeholder)
        return value

    def require_clean(self, packet, *, policy, native_action):
        if policy is not POLICY or native_action != "continue":
            raise AssertionError("Missing explicit policy or native action.")
        self.calls.append(type(packet).__name__)
        raw = canonical(packet).decode()
        if any(value in raw for value in CANARIES):
            raise RuntimeError(PRIVATE_ID)
        if self.behavior == "mutating_verifier" and isinstance(packet, dict) and "headers" in packet:
            packet["headers"]["Accept"] = PRIVATE_ID

    def scope(self, check_access=lambda destination, paths: True, *, binding="a"):
        return outbound_privacy(self.session, require_clean=self.require_clean, policy_sha256=binding * 64,
                                policy=POLICY, check_access=check_access)


class _HTTPDouble:
    def __init__(self, *replies):
        self.requests = []
        self.replies = iter(replies)

    def open(self, request, *, timeout):
        self.requests.append((request.full_url, request.data, request.header_items()))
        message = {"content": canonical(next(self.replies)).decode()}
        if request.full_url.endswith("/api/chat"):
            return BytesIO(canonical({"model": "synthetic-model", "done": True,
                                      "done_reason": "stop", "message": message}))
        return BytesIO(canonical({"model": "synthetic-model", "choices": [{
            "finish_reason": "stop", "message": message,
        }]}))


def _route(**values):
    defaults = dict(stage="product", provider="openai-compatible", protocol="openai", model="synthetic-model",
                    endpoint=DESTINATION, api_key_env="FIXTURE_MODEL_KEY", timeout_seconds=5, overridden=False)
    return ResolvedStageRoute(**(defaults | values))


def _envelope(payload):
    return {"subject": {"repo": "example/project", "base": "a" * 40, "head": None},
            "upstream": [], "stage": "product", "request_digest": sha(payload), "payload": payload}


def _invoke(route, transport, payload, *, budget=None, method_guidance=None, attempt=1):
    task = current_privacy()
    return planner_transport.invoke_stage_call(
        stage=route.stage, route=route, transport=transport, budget=budget or PlannerBudget(),
        sanitizer=task.native if task is not None else SanitizerSession(), system_prompt=f"Plan carefully. {PRIVATE_ID}",
        prompt_version="fixture-1", envelope=_envelope(payload), projected_fields=list(payload),
        projected_fields_digest=sha(payload), operation_id="synthetic-operation", input_schema="input",
        output_schema="output", method_guidance=method_guidance, attempt=attempt,
    )


class OutboundPrivacyTest(NativePlannerFixtureCase):
    def test_http_wire_native_parity_nested_split_linkage_and_original(self):
        payload = {"nested": [EMAIL, PHONE, KEY, PEM, {"account": PRIVATE_ID, "pieces": SPLIT}, CODE]}
        snapshot = canonical(payload)
        normalized_wires = []
        task_ids = []
        for namespace in ("first", "second"):
            policy = OfflinePrivacy(namespace)
            server = _HTTPDouble({"accepted": True}, {"accepted": True})
            auth = "synthetic-auth-header-only"
            with patch.object(planner_transport.urllib.request, "build_opener", return_value=server), policy.scope():
                for _ in range(2):
                    output, receipt = _invoke(_route(), planner_transport.HttpStageTransport(
                        env={"FIXTURE_MODEL_KEY": auth}), payload)
                    self.assertEqual(output, {"accepted": True})
                    self.assertTrue(receipt["sanitizer"]["outbound_privacy"]["changed"])
                    _, wire, headers = server.requests[-1]
                    self.assertEqual(dict(headers)["Authorization"], f"Bearer {auth}")
                    self.assertNotIn(auth.encode(), wire)
                    self.assertEqual((receipt["request_bytes"], receipt["request_sha256"]),
                                     (len(wire), sha256(wire).hexdigest()))
                    self.assertTrue(all(canary.encode() not in wire for canary in CANARIES))
                    self.assertTrue(all(canary.encode() not in canonical(receipt) for canary in CANARIES))
                    messages = json.loads(wire)["messages"]
                    nested = json.loads(messages[1]["content"])["envelope"]["payload"]["nested"]
                    self.assertEqual(nested[-1], CODE)
                    self.assertEqual(nested[-2]["pieces"], [nested[-2]["account"]] * 2)
                    self.assertIn(nested[-2]["account"], messages[0]["content"])
            self.assertTrue(policy.closed)
            self.assertEqual(server.requests[0][1], server.requests[1][1])
            self.assertEqual(server.requests[0][1].count(f"<fixture-{namespace}>".encode()), 4)
            wire = server.requests[0][1]
            label = re.search(rb"<REDACTED_EMAIL_([0-9A-F]{32})_1>", wire)
            self.assertIsNotNone(label, f"Missing task-local email alias in {namespace} request")
            task_ids.append(label.group(1))
            # Keep field order, alias categories, ordinals and all non-alias bytes.
            normalized_wires.append(
                wire.replace(f"<fixture-{namespace}>".encode(), b"<fixture>")
                .replace(b"_" + label.group(1) + b"_", b"_TASK_")
            )
        self.assertNotEqual(*task_ids)
        self.assertEqual(*normalized_wires)
        self.assertEqual(canonical(payload), snapshot)

    def test_closed_local_sanitizer_refuses_clean_data_and_planner_dispatch(self):
        with OfflinePrivacy().scope():
            local = current_privacy().local
            local.project({"contact": EMAIL})
            local.clear()
            for item in ("benign", EMAIL, {}, []):
                with self.subTest(kind=type(item).__name__), self.assertRaises(PrivacyRefusal):
                    local.project(item)
            with self.assertRaises(PrivacyRefusal):
                local.text("benign")
            budget = PlannerBudget()
            with patch.object(planner_transport.urllib.request, "build_opener") as opener:
                with self.assertRaises(PrivacyRefusal):
                    _invoke(_route(), planner_transport.HttpStageTransport(), {}, budget=budget)
                opener.assert_not_called()
            self.assertEqual((budget.calls_used, budget.attempts), (0, []))

    def test_native_aliases_require_exact_current_task_at_export(self):
        legacy = SanitizerSession().sanitize_payload(EMAIL, call_path="test")[0]
        with OfflinePrivacy().scope():
            previous = current_privacy().native.sanitize_payload(EMAIL, call_path="test")[0]
        with OfflinePrivacy().scope():
            task = current_privacy()
            issued = task.native.sanitize_payload(EMAIL, call_path="test")[0]
            unissued = re.sub(r"_\d+>$", "_999>", issued)
            require_export_clean({"notes": [issued]}, destination="manager:fixture")
            for foreign in (legacy, previous, unissued):
                for packet in ({"notes": [foreign]}, {foreign: "key"}):
                    with self.subTest(alias=foreign), self.assertRaises(PrivacyRefusal):
                        require_export_clean(packet, destination="manager:fixture")
            for source_alias in (legacy, previous):
                with self.subTest(reissued=source_alias):
                    reissued = task.project({"notes": [source_alias, source_alias]}, destination=DESTINATION)
                    first, second = reissued.value["notes"]
                    self.assertTrue(reissued.changed)
                    self.assertEqual(first, second)
                    self.assertNotEqual(first, source_alias)
                    task.verify(reissued.value)
                    require_export_clean(reissued.value, destination="manager:fixture")

    def test_optional_export_verifier_and_required_planner_scope(self):
        from manager_sensei.planner_evidence import EvidenceRefusal, planner_evidence
        from manager_sensei.planner_provider import ProviderRefusal, provider_integration
        from test_sensei_core_4 import LocalCapabilities

        packet = {"note": PRIVATE_ID}
        require_export_clean(packet, destination="manager:fixture")
        with OfflinePrivacy().scope(), self.assertRaises(PrivacyRefusal):
            require_export_clean(packet, destination="manager:fixture")

        capabilities = LocalCapabilities()
        load_snapshot = Mock(side_effect=AssertionError("snapshot read without an active privacy scope"))
        load_grant = Mock(side_effect=AssertionError("grant read without an active privacy scope"))
        with patch.object(planner_transport.urllib.request, "build_opener") as opener:
            with provider_integration(
                capabilities, policy_sha256="b" * 64, task_sha256="a" * 64, authorize=lambda request: True,
            ), self.assertRaises(ProviderRefusal):
                run_model_planner(_request(), planner_config=CFG)
            with planner_evidence(load_snapshot, load_grant, selection={}), self.assertRaises(EvidenceRefusal):
                run_model_planner(_request(), planner_config=CFG)
        self.assertEqual(capabilities.requests, [])
        load_snapshot.assert_not_called()
        load_grant.assert_not_called()
        opener.assert_not_called()

    def test_normal_planner_personas_and_repair_pass_the_guard(self):
        request = _request(examples=[PRIVATE_ID])
        product = _pm_brief(request)
        architect = _arch(request, product)
        delivery = _delivery(request, architect)
        server = _HTTPDouble({}, product, architect, delivery)
        with patch.object(planner_transport.urllib.request, "build_opener", return_value=server), OfflinePrivacy().scope():
            result, code = run_model_planner(request, planner_config=CFG, transport=planner_transport.HttpStageTransport())
        self.assertEqual(code, 0, result.get("diagnostics"))
        self.assertEqual(len(server.requests), 4)
        self.assertTrue(all(PRIVATE_ID.encode() not in body for _, body, _ in server.requests))
        self.assertIn(b"repair_diagnostics", server.requests[1][1])

    def test_refusals_leave_no_http_send_or_budget_charge(self):
        for mode, code in (("error", "outbound_privacy_refused"), ("opaque", "outbound_privacy_refused"),
                           ("forged_alias", "outbound_privacy_refused"),
                           ("expand", "budget_exceeded"), ("mutating_verifier", "outbound_privacy_refused")):
            with self.subTest(mode=mode):
                budget = PlannerBudget(max_request_bytes=2048)
                server = _HTTPDouble()
                output = StringIO()
                with patch.object(planner_transport.urllib.request, "build_opener", return_value=server), \
                        OfflinePrivacy(behavior=mode).scope(), redirect_stdout(output):
                    with self.assertRaises(Refusal) as caught:
                        _invoke(_route(), planner_transport.HttpStageTransport(), {"imported_task": PRIVATE_ID},
                                budget=budget)
                    print(caught.exception)
                self.assertEqual(caught.exception.code, code)
                self.assertNotIn(PRIVATE_ID, output.getvalue())
                self.assertEqual((budget.calls_used, budget.attempts, server.requests), (0, [], []))

    def test_grant_revocation_inaccessible_evidence_and_http_mutation_are_unsent(self):
        original = urllib.request.Request
        server = _HTTPDouble()

        with TemporaryDirectory() as directory:
            source = Path(directory) / "synthetic.txt"
            source.write_text(PRIVATE_ID)
            payload = {"pinned_evidence": [{"path": str(source), "excerpt": source.read_text()}]}
            for faults in ("inaccessible", "revoked", "mutated"):
                with self.subTest(faults=faults):
                    active = faults != "inaccessible"
                    budget = PlannerBudget()
                    request = None
                    original_bodies = []

                    def capture(*args, **kwargs):
                        nonlocal request
                        request = original(*args, **kwargs)
                        return request

                    def revoke(index, size):
                        nonlocal active
                        active = False

                    if faults == "revoked":
                        budget.before_dispatch = revoke

                    def check_access(destination, paths):
                        if faults == "mutated" and request is not None:
                            original_bodies.append(request.data)
                            request.data = b"changed after projection"
                        return active and paths == (str(source),)

                    with patch.object(planner_transport.urllib.request, "build_opener", return_value=server), \
                            patch.object(planner_transport.urllib.request, "Request", capture), \
                            OfflinePrivacy().scope(check_access):
                        failure = PrivacyRefusal if faults == "inaccessible" else UnsentPrivacyRefusal
                        with self.assertRaises(failure):
                            _invoke(_route(), planner_transport.HttpStageTransport(), payload, budget=budget)
                    if faults == "mutated":
                        self.assertIsNotNone(request)
                        self.assertEqual(len(original_bodies), 1)
                        self.assertIn(b'"messages"', original_bodies[0])
                        self.assertNotIn(PRIVATE_ID.encode(), original_bodies[0])
                        self.assertEqual(request.data, b"changed after projection")
                    self.assertEqual(budget.calls_used, 0)
                    self.assertEqual(source.read_text(), PRIVATE_ID)
            self.assertEqual(server.requests, [])

    def test_closed_http_wire_rejects_implicit_tools_and_opaque_attachments(self):
        server = _HTTPDouble()
        original_body = planner_transport._build_request_body

        def add_tools(route, messages):
            return {**original_body(route, messages), "tools": [{"type": "function"}]}

        with patch.object(planner_transport.urllib.request, "build_opener", return_value=server), OfflinePrivacy().scope():
            with patch.object(planner_transport, "_build_request_body", add_tools):
                with self.assertRaises(PrivacyRefusal):
                    _invoke(_route(), planner_transport.HttpStageTransport(), {})
            with self.assertRaises(PrivacyRefusal):
                _invoke(_route(), planner_transport.HttpStageTransport(), {"attachments": ["fixture.bin"]})
        self.assertEqual(server.requests, [])

    def test_saved_planner_stages_bind_their_privacy_policy(self):
        request = _request()
        product = _pm_brief(request)
        architect = _arch(request, product)
        delivery = _delivery(request, architect)
        server = _HTTPDouble(product, architect, delivery)
        transport = planner_transport.HttpStageTransport()
        with patch.object(planner_transport.urllib.request, "build_opener", return_value=server):
            with OfflinePrivacy().scope():
                result, code = run_model_planner(request, planner_config=CFG, transport=transport)
                self.assertEqual(code, 0)
            with self.assertRaises(Refusal) as unconfigured:
                run_model_planner(request, planner_config=CFG, transport=transport, prior_draft=result["draft"])
            self.assertEqual(unconfigured.exception.code, "outbound_privacy_refused")
            publication = {
                "kind": "compiled_plan", "exit_code": code,
                "draft": result["draft"], "receipt": result["receipt"],
                "result": {k: v for k, v in result.items() if k not in ("draft", "receipt")},
            }
            with TemporaryDirectory() as directory, self.assertRaises(PrivacyRefusal):
                run_dir = Path(directory)
                _recover_planner_projection(run_dir, run_dir, {}, publication,
                                            planner_request=request, clarifications=None,
                                            configured_stages=None, inline_prompts_sha256=None)
            with OfflinePrivacy().scope(binding="b"):
                with self.assertRaises(Refusal) as changed_policy:
                    run_model_planner(request, planner_config=CFG, transport=transport, prior_draft=result["draft"])
            self.assertEqual(changed_policy.exception.code, "outbound_privacy_refused")
            with OfflinePrivacy().scope():
                replay, code = run_model_planner(request, planner_config=CFG, transport=transport,
                                                 prior_draft=result["draft"])
                self.assertEqual((code, replay["receipt"]["calls_made"]), (0, 0))
        self.assertEqual(len(server.requests), 3)

    def test_response_privacy_failure_holds_without_repair(self):
        server = _HTTPDouble({"response": PRIVATE_ID})
        with patch.object(planner_transport.urllib.request, "build_opener", return_value=server), OfflinePrivacy().scope():
            with self.assertRaises(PlannerDispatchHold) as failure:
                run_model_planner(_request(), planner_config=CFG, transport=planner_transport.HttpStageTransport())
        self.assertEqual(failure.exception.code, "outbound_privacy_refused")
        self.assertNotIn(PRIVATE_ID, canonical(failure.exception.receipt).decode())
        self.assertEqual(len(server.requests), 1)

    def test_http_credential_in_projected_body_or_url_refuses_before_reservation(self):
        from manager_sensei.planner_provider import current_provider, provider_integration
        from test_sensei_core_4 import LocalCapabilities

        credential = "opaque-fixture-authorization"
        env = {"FIXTURE_MODEL_KEY": credential}
        root = Path(self.enterContext(TemporaryDirectory()))
        for transport in (planner_transport.HttpStageTransport(env=env),
                          planner_cli_transport.PlannerStageTransport(env=env)):
            for location in ("body", "url"):
                with self.subTest(transport=type(transport).__name__, location=location):
                    route = _route(endpoint=f"{DESTINATION}/{credential}") if location == "url" else _route()
                    payload = {"imported_task": credential} if location == "body" else {}
                    budget = PlannerBudget()
                    path = root / f"{type(transport).__name__}-{location}.json"
                    journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
                    journal.bind_workflow("b" * 64, budget)
                    server = _HTTPDouble()
                    with (
                        OfflinePrivacy().scope(),
                        provider_integration(LocalCapabilities(), policy_sha256="b" * 64,
                                             task_sha256="a" * 64, authorize=lambda _: True),
                        patch.object(current_provider(), "reserve", wraps=current_provider().reserve) as reserve,
                        patch.object(budget, "begin_dispatch", wraps=budget.begin_dispatch) as begin,
                        patch.object(planner_transport.urllib.request, "build_opener", return_value=server) as opener,
                        self.assertRaises(UnsentPrivacyRefusal) as refused,
                    ):
                        journal.invoke("product", 1, budget, lambda: (*_invoke(
                            route, transport, payload, budget=budget,
                        ), {}))
                    reserve.assert_not_called()
                    begin.assert_not_called()
                    opener.assert_not_called()
                    self.assertEqual(server.requests, [])
                    self.assertNotIn(credential, str(refused.exception))
                    self.assertEqual((budget.calls_used, budget.bytes_sent, budget.bytes_received), (0, 0, 0))
                    self.assertEqual((budget.attempts, journal.new_sends, journal.receipts()), ([], 0, []))
                    self.assertFalse(path.exists())

    def test_http_transport_rolls_back_when_credential_changes_after_admission(self):
        credential = "opaque-fixture-authorization"
        benign = "Review the public fixture."
        env = {"FIXTURE_MODEL_KEY": credential}
        transport = planner_transport.HttpStageTransport(env=env)
        native_call = transport.call
        route = _route()
        root = Path(self.enterContext(TemporaryDirectory()))

        def open_journal(path):
            journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
            budget = PlannerBudget()
            journal.bind_workflow("b" * 64, budget)
            return journal, budget

        def invoke(journal, budget, attempt, text):
            return journal.invoke("product", attempt, budget, lambda: (*_invoke(
                route, transport, {"imported_task": text}, budget=budget, attempt=attempt,
            ), {}))

        for reopen in (False, True):
            with self.subTest(reopen=reopen), OfflinePrivacy().scope():
                path = root / ("reopened.json" if reopen else "fresh.json")
                journal, budget = open_journal(path)
                previous_bytes = None
                previous_receipts = []
                attempt = 1
                if reopen:
                    allowed = _HTTPDouble({"accepted": True})
                    with patch.object(planner_transport.urllib.request, "build_opener", return_value=allowed):
                        self.assertEqual(invoke(journal, budget, 1, benign)[0], {"accepted": True})
                    (_, wire, headers), = allowed.requests
                    self.assertIn(benign.encode(), wire)
                    self.assertNotIn(credential.encode(), wire)
                    self.assertEqual(dict(headers)["Authorization"], f"Bearer {credential}")
                    previous_bytes, previous_receipts = path.read_bytes(), journal.receipts()
                    retained, = previous_receipts
                    self.assertEqual(retained["state"], "completed")

                    attempt = 2
                    interrupted = Mock(side_effect=RuntimeError("fixture interruption before send"))
                    with self.assertRaisesRegex(RuntimeError, "fixture interruption before send"):
                        journal.invoke("product", attempt, budget, interrupted)
                    self.assertEqual(json.loads(path.read_bytes())["attempts"]["product:2"], {"state": "prepared"})
                    journal, budget = open_journal(path)
                    self.assertEqual(journal.invoke("product", 1, budget, self.fail)[0], {"accepted": True})

                charged = (budget.calls_used, budget.bytes_sent, budget.bytes_received, budget.attempts.copy())
                self.assertEqual(budget.calls_used, len(previous_receipts))
                self.assertEqual(journal.new_sends, 0)
                server = _HTTPDouble()

                def build_recording_opener(*args):
                    entry = json.loads(path.read_bytes())["attempts"][f"product:{attempt}"]
                    self.assertEqual((journal.new_sends, entry["state"]), (1, "possibly_sent"))
                    return server

                env["FIXTURE_MODEL_KEY"] = "initial-fixture-authorization"

                def rotate_credential_and_call(*args, **kwargs):
                    env["FIXTURE_MODEL_KEY"] = credential
                    return native_call(*args, **kwargs)

                with (patch.object(planner_transport.urllib.request, "build_opener", side_effect=build_recording_opener) as opener,
                      patch.object(transport, "call", side_effect=rotate_credential_and_call) as call,
                      self.assertRaises(UnsentPrivacyRefusal) as refused):
                    invoke(journal, budget, attempt, credential)

                call.assert_called_once()
                opener.assert_called_once()
                self.assertNotIn(credential, str(refused.exception))
                self.assertEqual(server.requests, [])
                self.assertEqual((budget.calls_used, budget.bytes_sent, budget.bytes_received, budget.attempts), charged)
                self.assertEqual((journal.new_sends, journal.receipts()), (0, previous_receipts))
                if reopen:
                    self.assertEqual(path.read_bytes(), previous_bytes)
                else:
                    self.assertFalse(path.exists())

    def test_private_method_receipt_reference_refuses_before_dispatch(self):
        text = "Check the proposed plan against the requirements."
        method = {"skill_id": PRIVATE_ID, "version": "1.0", "content_sha256": sha256(text.encode()).hexdigest(),
                  "text": text}
        transport = planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": "fixture-authorization"})
        server = _HTTPDouble({"accepted": True})
        path = Path(self.enterContext(TemporaryDirectory())) / "method-attempt.json"
        budget = PlannerBudget()
        journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
        journal.bind_workflow("b" * 64, budget)

        with (patch.object(planner_transport.urllib.request, "build_opener", return_value=server),
              OfflinePrivacy().scope(), self.assertRaises(PrivacyRefusal) as refused):
            journal.invoke("product", 1, budget, lambda: (*_invoke(
                _route(), transport, {}, budget=budget, method_guidance=[method],
            ), {}))

        self.assertEqual(refused.exception.code, "outbound_privacy_refused")
        self.assertNotIn(PRIVATE_ID, str(refused.exception))
        self.assertEqual(server.requests, [])
        self.assertEqual((budget.calls_used, budget.bytes_sent, budget.bytes_received), (0, 0, 0))
        self.assertEqual((budget.attempts, journal.new_sends, journal.receipts()), ([], 0, []))
        self.assertFalse(path.exists())

    def test_projected_method_text_keeps_selection_without_claiming_observation(self):
        text = f"Check the proposed plan against {PRIVATE_ID}."
        reference = {"skill_id": "fixture.method", "version": "1.0", "content_sha256": sha256(text.encode()).hexdigest()}
        server = _HTTPDouble({"accepted": True})
        transport = planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": "fixture-authorization"})

        with patch.object(planner_transport.urllib.request, "build_opener", return_value=server), OfflinePrivacy().scope():
            output, receipt = _invoke(_route(), transport, {}, method_guidance=[{**reference, "text": text}])

        self.assertEqual(output, {"accepted": True})
        (_, wire, _), = server.requests
        message = json.loads(json.loads(wire)["messages"][1]["content"])
        self.assertEqual(message["method_guidance"], [{**reference, "text": text.replace(PRIVATE_ID, "<fixture-a>")}])
        self.assertEqual(receipt["method_guidance"], {"selected": [reference], "observed": [], "omitted": []})
        self.assertNotIn(PRIVATE_ID.encode(), canonical(receipt))
        self.assertNotIn(b"Check the proposed plan", canonical(receipt))

    def test_reflected_http_credential_is_withheld_from_attempt_and_journal(self):
        credential = "opaque-fixture-authorization"
        transport = planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": credential})
        server = _HTTPDouble({"echo": credential})
        path = Path(self.enterContext(TemporaryDirectory())) / "reflected-attempt.json"
        budget = PlannerBudget()
        journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
        journal.bind_workflow("b" * 64, budget)

        with (patch.object(planner_transport.urllib.request, "build_opener", return_value=server),
              OfflinePrivacy().scope(), self.assertRaises(PrivacyRefusal) as reflected):
            journal.invoke("product", 1, budget, lambda: (*_invoke(_route(), transport, {}, budget=budget), {}))

        self.assertNotIn(credential, str(reflected.exception))
        self.assertEqual((len(server.requests), budget.calls_used, journal.new_sends), (1, 1, 1))
        _, wire, headers = server.requests[0]
        self.assertEqual(dict(headers)["Authorization"], f"Bearer {credential}")
        self.assertNotIn(credential.encode(), wire)

        attempt, = budget.attempts
        self.assertEqual(attempt["finish_reason"], "privacy_blocked_response")
        self.assertGreater(attempt["response_bytes"], 0)
        self.assertNotIn(credential.encode(), canonical(attempt))
        receipt, = journal.receipts()
        self.assertEqual((receipt["state"], receipt["finish_reason"], receipt["refusal_code"]),
                         ("rejected", "privacy_blocked_response", "outbound_privacy_refused"))
        self.assertNotIn(credential.encode(), path.read_bytes())

    def test_decoded_provider_credential_is_withheld_from_stage_and_receipt(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        sentinel = "opaque-fixture-marker"
        transport = planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": sentinel})
        for form, artifact in (
            ("nested-value", {"items": [{"echo": sentinel}]}),
            ("fenced-key", {"items": [{sentinel: "fixture"}]}),
        ):
            with self.subTest(form=form):
                encoded = canonical(artifact).decode().replace(sentinel, sentinel.replace("-", r"\u002d"))
                self.assertNotIn(sentinel, encoded)
                reply = f"```json\n{encoded}\n```" if form == "fenced-key" else encoded
                response = canonical({
                    "choices": [{"message": {"content": reply}, "finish_reason": "stop"}],
                })
                opener = Mock()
                opener.open.return_value = BytesIO(response)
                path = root / f"{form}.json"
                budget = PlannerBudget()
                journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
                journal.bind_workflow("b" * 64, budget)

                with (patch.object(planner_transport.urllib.request, "build_opener", return_value=opener),
                      OfflinePrivacy().scope(), self.assertRaises(PrivacyRefusal) as refused):
                    journal.invoke("product", 1, budget, lambda: (*_invoke(_route(), transport, {}, budget=budget), {}))
                self.assertNotIn(sentinel, str(refused.exception))
                opener.open.assert_called_once()
                outbound = opener.open.call_args.args[0]
                self.assertNotIn(sentinel.encode(), outbound.data)
                self.assertEqual(dict(outbound.header_items())["Authorization"], f"Bearer {sentinel}")
                self.assertEqual((budget.calls_used, budget.bytes_received, journal.new_sends), (1, len(response), 1))
                receipt, = journal.receipts()
                self.assertEqual((receipt["state"], receipt["finish_reason"], receipt["refusal_code"]),
                                 ("rejected", "privacy_blocked_response", "outbound_privacy_refused"))
                self.assertEqual((receipt["response_bytes"], receipt["response_sha256"]),
                                 (len(response), sha256(response).hexdigest()))
                self.assertNotIn(sentinel.encode(), path.read_bytes())

                reopened = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
                resumed_budget = PlannerBudget()
                reopened.bind_workflow("b" * 64, resumed_budget)
                with self.assertRaises(Refusal) as replay:
                    reopened.invoke("product", 1, resumed_budget, self.fail)
                self.assertEqual(replay.exception.code, "outbound_privacy_refused")
                self.assertEqual((resumed_budget.calls_used, reopened.new_sends), (1, 0))

    def test_rehearsal_coder_and_opaque_peer(self):
        spec = SUPPORTED_PROVIDERS["openai-compatible"]
        from manager_sensei.planner_contracts import OPENAI_FIRST_PARTY_ENDPOINT
        route = _route(stage="stage2-coder", api_key_env=spec["default_api_key_env"],
                       endpoint=OPENAI_FIRST_PARTY_ENDPOINT)
        server = _HTTPDouble({"files": {}})
        with patch.object(planner_transport.urllib.request, "build_opener", return_value=server), OfflinePrivacy().scope():
            coder = RehearsalCoder(route, planner_transport.HttpStageTransport(env={}))
            coder.call(system_prompt="Plan a patch", user_prompt=f"{PRIVATE_ID} {KEY}", before_send=lambda: None,
                       label="synthetic")
            with self.assertRaises(PrivacyRefusal):
                review_cli_route_args(route)
        self.assertEqual(len(server.requests), 1)
        self.assertNotIn(PRIVATE_ID.encode(), server.requests[0][1])
        self.assertNotIn(KEY.encode(), server.requests[0][1])

    def test_rehearsal_projects_its_native_alias_for_reply_verification(self):
        from manager_sensei.planner_contracts import OPENAI_FIRST_PARTY_ENDPOINT

        route = _route(stage="stage2-coder", endpoint=OPENAI_FIRST_PARTY_ENDPOINT,
                       api_key_env=SUPPORTED_PROVIDERS["openai-compatible"]["default_api_key_env"])

        class EchoHTTP:
            def open(self, request, *, timeout):
                prompt = json.loads(request.data)["messages"][-1]["content"]
                return BytesIO(canonical({"choices": [{"finish_reason": "stop",
                                                       "message": {"content": prompt}}]}))

        with OfflinePrivacy().scope(), patch.object(
            planner_transport.urllib.request, "build_opener", return_value=EchoHTTP()
        ):
            coder = RehearsalCoder(route, planner_transport.HttpStageTransport(env={}))
            text, _ = coder.call(system_prompt="Plan a patch", user_prompt=EMAIL,
                                 before_send=lambda: None, label="synthetic")
            self.assertNotIn(EMAIL, text)
            self.assertRegex(text, r"^<REDACTED_FIELD_[0-9A-F]{32}_1>$")
            require_export_clean(text, destination="manager:fixture")

    def test_rehearsal_rolls_back_the_coder_charge_on_a_final_refusal(self):
        from manager_sensei.planner_contracts import OPENAI_FIRST_PARTY_ENDPOINT

        route = _route(stage="stage2-coder", endpoint=OPENAI_FIRST_PARTY_ENDPOINT,
                       api_key_env=SUPPORTED_PROVIDERS["openai-compatible"]["default_api_key_env"])
        server = _HTTPDouble()
        budget = ProviderBudget()
        policy = OfflinePrivacy(behavior="mutating_verifier")
        with patch.object(planner_transport.urllib.request, "build_opener", return_value=server), policy.scope():
            coder = RehearsalCoder(route, planner_transport.HttpStageTransport(env={}))
            with self.assertRaises(PrivacyRefusal):
                coder.generate_files(label="synthetic", feedback=["Fixture feedback"], budget=budget, default_retries=1,
                                     render=lambda feedback, previous: ("Plan a patch", PRIVATE_ID), decode=json.loads)
        self.assertEqual((budget.used, budget.hold["dispatches"], coder.attempts, server.requests), (0, 0, [], []))

    def test_shared_export_is_withheld_and_private_source_is_untouched(self):
        with TemporaryDirectory() as directory, OfflinePrivacy().scope():
            original = Path(directory) / "original.json"
            target = Path(directory) / "story.md"
            original.write_bytes(canonical({"private": PRIVATE_ID}))
            with self.assertRaises(PrivacyRefusal):
                initiative_cli._maybe_render(str(target), f"# Story\n{PRIVATE_ID}", (original,))
            self.assertFalse(target.exists())
            initiative_cli._maybe_render(str(target), "# Story\nSynthetic", (original,))
            self.assertEqual(target.read_text(), "# Story\nSynthetic")
            output = StringIO()
            with patch.object(cli, "execute", return_value=({"story": PRIVATE_ID}, 0)), redirect_stdout(output):
                self.assertEqual(cli.main(["report", "--db", str(original)]), 3)
            logged = json.loads(output.getvalue())
            self.assertEqual(logged["error"]["code"], "outbound_privacy_refused")
            self.assertNotIn(PRIVATE_ID, output.getvalue())
            self.assertEqual(original.read_bytes(), canonical({"private": PRIVATE_ID}))

    def test_workspace_story_and_opaque_archive_never_write_private_originals(self):
        with TemporaryDirectory() as directory, OfflinePrivacy().scope():
            root = Path(directory)
            workspace = root / "workspace"
            native = root / "local.sqlite"
            archive = root / "archive"
            native.write_bytes(PRIVATE_ID.encode())
            with self.assertRaises(PrivacyRefusal):
                bind_manager_run(workspace, repository_id="example/project", native_run_id="fixture",
                                 story_snapshots=[{"title": PRIVATE_ID, "payload": {"body": "synthetic"}}])
            with self.assertRaises(PrivacyRefusal):
                export_journal_archive(native, archive, archive_id="fixture")
            self.assertFalse(workspace.exists())
            self.assertFalse(archive.exists())
            self.assertEqual(native.read_bytes(), PRIVATE_ID.encode())

    def test_terminal_read_only_replay_screens_existing_workspace_records(self):
        from test_sensei_core_5 import JournalHTTP, file_state, initial_draft, planning_fixture, scoped

        with TemporaryDirectory() as directory:
            root = Path(directory)
            inputs, request = planning_fixture(root)
            workspace = root / "workspace"
            bound = bind_manager_run(workspace, repository_id=request["repository"], native_run_id="privacy-replay",
                                     planner_draft=initial_draft(request), planner_source_request=request)
            run_dir = Path(bound["run_dir"])
            checkpoints = run_dir / "checkpoints"
            events_path = run_dir / "events" / "events.jsonl"
            brief = _pm_brief(request)
            arch = _arch(request, brief)
            server = JournalHTTP(checkpoints / JOURNAL, brief, arch, _delivery(request, arch))
            opts = {"planner_config": CFG, "replan_changed_stages": True}
            with patch.object(planner_transport.urllib.request, "build_opener", return_value=server):
                with scoped(inputs, lambda: inputs["raw"]):
                    result = resume_manager_run(workspace, bound["run_namespace"], **opts)
                self.assertEqual((result["calls_made"], len(server.requests)), (3, 3))
                self.assertEqual({url for url, _, _ in server.requests}, {"http://127.0.0.1:11434/api/chat"})
                self.assertTrue(all("Authorization" not in dict(headers) for _, _, headers in server.requests))
                checkpoint_path = next(checkpoints.glob("*.checkpoint.json"))
                with self.subTest(record="checkpoint"):
                    original = checkpoint_path.read_bytes()
                    doc = json.loads(original)
                    doc["redacted_reason"] = PRIVATE_ID
                    validate_checkpoint(doc, run_dir=run_dir, verify_bytes=True)
                    checkpoint_path.write_bytes(canonical(doc) + b"\n")
                    state = file_state(workspace)
                    with scoped(inputs, lambda: inputs["raw"]), self.assertRaises(PrivacyRefusal):
                        resume_manager_run(workspace, bound["run_namespace"], **opts)
                    self.assertEqual(file_state(workspace), state)
                    checkpoint_path.write_bytes(original)
                with self.subTest(record="event"):
                    lines = events_path.read_bytes().splitlines()
                    event = json.loads(lines[0])
                    event["summary"] = PRIVATE_ID
                    validate_event(event)
                    lines[0] = canonical(event)
                    events_path.write_bytes(b"\n".join(lines) + b"\n")
                    state = file_state(workspace)
                    with scoped(inputs, lambda: inputs["raw"]), self.assertRaises(PrivacyRefusal):
                        resume_manager_run(workspace, bound["run_namespace"], **opts)
                    self.assertEqual(file_state(workspace), state)
                self.assertEqual(len(server.requests), 3)

    def test_native_fixture_reads_sanitized_stdin_and_held_routes_stay_closed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            program = root / "planner-fixture"
            observed = root / "stdin"
            response = canonical({
                "session_id": "fixture", "response": "{}",
                "stats": {"models": {"synthetic-model": {"api": {"totalRequests": 1, "totalErrors": 0}}},
                          "tools": {"totalCalls": 0}},
            }).decode()
            program.write_text(f"""#!{sys.executable}
import pathlib, sys
if sys.argv[1:] == ["--version"]:
    print("1.2.3")
else:
    pathlib.Path({str(observed)!r}).write_bytes(sys.stdin.buffer.read())
    print({response!r})
""")
            program.chmod(0o700)
            profile = NativeCLIProfile(program, executable_digest(program), "1.2.3", None, None, provider="gemini-cli")
            route = _route(provider="gemini-cli", protocol="gemini-headless-json/1", endpoint="", cli_profile=profile)
            transport = planner_cli_transport.PlannerStageTransport(env={"GEMINI_CLI_API_KEY": "fixture-auth"})
            with OfflinePrivacy().scope():
                output, receipt = _invoke(route, transport, {"source": f"{CODE}\n# {EMAIL}\n# {PRIVATE_ID}"})
                stdin = observed.read_bytes()
                self.assertNotIn(PRIVATE_ID.encode(), stdin)
                self.assertNotIn(EMAIL.encode(), stdin)
                self.assertIn(b"# <fixture-a>", stdin)
                self.assertEqual(receipt["request_sha256"], sha256(stdin).hexdigest())
                self.assertEqual(output, {})
                self.assertTrue(receipt["process_cleanup_confirmed"])
                for denied in (replace(profile, live_admission="held"), replace(profile, provider="codex")):
                    observed.unlink(missing_ok=True)
                    with patch.object(planner_cli_transport.subprocess, "Popen") as spawn:
                        with self.assertRaises(PrivacyRefusal):
                            _invoke(replace(route, provider=denied.provider, cli_profile=denied), transport, {})
                        spawn.assert_not_called()
                    self.assertFalse(observed.exists())

            original_prepare = planner_cli_transport.prepare_gemini_home

            def add_file(cwd, model):
                original_prepare(cwd, model)
                (cwd / "extra-context").write_text(PRIVATE_ID)

            with patch.object(planner_cli_transport, "prepare_gemini_home", add_file), OfflinePrivacy().scope():
                budget = PlannerBudget()
                with patch.object(planner_cli_transport.subprocess, "Popen") as spawn:
                    with self.assertRaises(PrivacyRefusal):
                        _invoke(route, transport, {}, budget=budget)
                    spawn.assert_not_called()
                self.assertEqual(budget.calls_used, 0)
                self.assertFalse(observed.exists())

    def test_privacy_only_gemini_deadline_before_spawn_releases_attempt(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        program = root / "planner-fixture"
        program.write_text("#!/bin/sh\nprintf '1.2.3\\n'\n")
        program.chmod(0o700)
        profile = NativeCLIProfile(program, executable_digest(program), "1.2.3", None, None, provider="gemini-cli")
        route = _route(provider="gemini-cli", protocol="gemini-headless-json/1", endpoint="", cli_profile=profile)
        transport = planner_cli_transport.PlannerStageTransport(env={"GEMINI_CLI_API_KEY": "fixture-auth"})
        admitted = {(profile.provider, profile.executable, profile.executable_sha256, profile.version, None, route.model)}
        now = 100.0
        original_prepare = planner_cli_transport.prepare_gemini_home

        def expire_after_preparing_home(cwd, model):
            nonlocal now
            original_prepare(cwd, model)
            now += route.timeout_seconds + 1

        with (
            OfflinePrivacy().scope(),
            patch.object(planner_cli_transport.time, "monotonic", side_effect=lambda: now),
            patch.object(transport, "_checked_profiles", admitted),
            patch.object(planner_cli_transport, "prepare_gemini_home", side_effect=expire_after_preparing_home),
            patch.object(planner_cli_transport.subprocess, "Popen") as spawn,
            patch.object(planner_cli_transport, "check_wire") as verify,
        ):
            budget = PlannerBudget()
            path = root / "planner-attempts.json"
            journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
            journal.bind_workflow("b" * 64, budget)
            with self.assertRaises(Refusal) as refused:
                journal.invoke("product", 1, budget, lambda: _invoke(route, transport, {}, budget=budget))
            self.assertEqual(refused.exception.code, "budget_exceeded")
            self.assertIn("No request sent.", str(refused.exception))
            self.assertEqual((budget.calls_used, budget.bytes_sent, budget.bytes_received, budget.attempts), (0, 0, 0, []))
            self.assertEqual(journal.new_sends, 0)
            self.assertFalse(path.exists())

            probe = planner_cli_transport._run([str(program), "--version"], cwd=root, env={}, payload=b"",
                                               deadline=now, cap=8192)
            self.assertEqual((probe.raw, probe.status, probe.failure), (b"", -1, "interrupted_cli_output"))
            spawn.assert_not_called()
            verify.assert_not_called()

    def test_decoded_gemini_cli_credential_is_withheld_from_stage_and_receipt(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        sentinel = "opaque-fixture-marker"
        encoded = canonical({"items": [{"echo": sentinel}]}).decode().replace(
            sentinel, sentinel.replace("-", r"\u002d")
        )
        self.assertNotIn(sentinel, encoded)
        envelope = canonical({
            "session_id": "fixture", "response": encoded,
            "stats": {"models": {"synthetic-model": {"api": {"totalRequests": 1, "totalErrors": 0}}},
                      "tools": {"totalCalls": 0}},
        }).decode()
        program = root / "gemini-reflect-fixture"
        program.write_text(f"""#!{sys.executable}
import sys
if sys.argv[1:] == ["--version"]:
    print("1.2.3")
else:
    sys.stdin.read()
    print({envelope!r})
""")
        program.chmod(0o700)
        profile = NativeCLIProfile(program, executable_digest(program), "1.2.3", None, None, provider="gemini-cli")
        route = _route(provider="gemini-cli", protocol="gemini-headless-json/1", endpoint="", cli_profile=profile)
        transport = planner_cli_transport.PlannerStageTransport(env={"GEMINI_CLI_API_KEY": sentinel})
        path = root / "gemini-reflected.json"
        budget = PlannerBudget()
        journal = PlannerAttemptJournal(path, binding={}, context_sha="a" * 64)
        journal.bind_workflow("b" * 64, budget)

        with OfflinePrivacy().scope(), self.assertRaises(PrivacyRefusal) as refused:
            journal.invoke("product", 1, budget, lambda: (*_invoke(route, transport, {}, budget=budget), {}))

        self.assertNotIn(sentinel, str(refused.exception))
        self.assertEqual((budget.calls_used, journal.new_sends), (1, 1))
        receipt, = journal.receipts()
        self.assertEqual((receipt["state"], receipt["finish_reason"], receipt["refusal_code"]),
                         ("rejected", "privacy_blocked_response", "outbound_privacy_refused"))
        self.assertNotIn(sentinel.encode(), path.read_bytes())

    def test_sync_manager_exports_screens_planner_draft_and_derived_status(self):
        from test_sensei_core_5 import JournalHTTP, file_state, initial_draft, planning_fixture, scoped

        with TemporaryDirectory() as directory:
            root = Path(directory)
            inputs, request = planning_fixture(root)
            workspace = root / "workspace"
            bound = bind_manager_run(workspace, repository_id=request["repository"], native_run_id="privacy-sync",
                                     planner_draft=initial_draft(request), planner_source_request=request)
            run_dir = Path(bound["run_dir"])
            checkpoints = run_dir / "checkpoints"
            events_path = run_dir / "events" / "events.jsonl"
            brief = _pm_brief(request)
            arch = _arch(request, brief)
            server = JournalHTTP(checkpoints / JOURNAL, brief, arch, _delivery(request, arch))
            opts = {"planner_config": CFG, "replan_changed_stages": True}
            with patch.object(planner_transport.urllib.request, "build_opener", return_value=server):
                with scoped(inputs, lambda: inputs["raw"]):
                    resume_manager_run(workspace, bound["run_namespace"], **opts)

            # Clean sync screens derived and rendered timeline markdown.
            seen: list[object] = []
            real_clean = require_export_clean

            def spy(packet, *, destination):
                seen.append(packet)
                return real_clean(packet, destination=destination)

            with (scoped(inputs, lambda: inputs["raw"]),
                  patch("manager_sensei.workspace_adapter.require_export_clean", side_effect=spy)):
                synced = sync_manager_exports(workspace, bound["run_namespace"])
            self.assertIn(synced["derived_status"], seen)
            self.assertTrue(any(isinstance(item, str) and item.startswith("# Sensei Workspace Timeline ") for item in seen))

            checkpoint_path = next(checkpoints.glob("*.checkpoint.json"))
            with self.subTest(record="checkpoint"):
                original = checkpoint_path.read_bytes()
                doc = json.loads(original)
                doc["redacted_reason"] = PRIVATE_ID
                validate_checkpoint(doc, run_dir=run_dir, verify_bytes=True)
                checkpoint_path.write_bytes(canonical(doc) + b"\n")
                state = file_state(workspace)
                with scoped(inputs, lambda: inputs["raw"]), self.assertRaises(PrivacyRefusal):
                    sync_manager_exports(workspace, bound["run_namespace"])
                self.assertEqual(file_state(workspace), state)
                checkpoint_path.write_bytes(original)

            with self.subTest(record="event"):
                original_events = events_path.read_bytes()
                lines = original_events.splitlines()
                event = json.loads(lines[0])
                event["summary"] = PRIVATE_ID
                validate_event(event)
                lines[0] = canonical(event)
                events_path.write_bytes(b"\n".join(lines) + b"\n")
                state = file_state(workspace)
                with scoped(inputs, lambda: inputs["raw"]), self.assertRaises(PrivacyRefusal):
                    sync_manager_exports(workspace, bound["run_namespace"])
                self.assertEqual(file_state(workspace), state)
                events_path.write_bytes(original_events)

            with self.subTest(record="sibling_derived"):
                sibling = bind_manager_run(workspace, repository_id=request["repository"], native_run_id="sibling-run",
                                           planner_draft=initial_draft(request), planner_source_request=request)
                sib_events = Path(sibling["run_dir"]) / "events" / "events.jsonl"
                sib_event = json.loads(events_path.read_bytes().splitlines()[0])
                sib_event["event_id"] = "ev-sibling-canary"
                sib_event["run_id"] = sibling["manifest"]["native_run_id"]
                sib_event["run_namespace"] = sibling["run_namespace"]
                sib_event["summary"] = PRIVATE_ID
                validate_event(sib_event)
                sib_events.parent.mkdir(parents=True, exist_ok=True)
                sib_events.write_bytes(canonical(sib_event) + b"\n")
                state = file_state(workspace)
                with scoped(inputs, lambda: inputs["raw"]), self.assertRaises(PrivacyRefusal):
                    sync_manager_exports(workspace, bound["run_namespace"])
                self.assertEqual(file_state(workspace), state)

    def test_explicit_zero_cost_does_not_fall_through_to_cost_usd(self):
        transport = planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": "fixture-auth"})
        for zero in (0, 0.0):
            with self.subTest(cost=zero):
                response = canonical({
                    "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": zero, "cost_usd": 5.0},
                })
                opener = Mock()
                opener.open.return_value = BytesIO(response)
                with patch.object(planner_transport.urllib.request, "build_opener", return_value=opener):
                    result = transport.call(_route(), [{"role": "user", "content": "{}"}], max_response_bytes=8192)
                self.assertEqual(result.cost_usd, 0.0)


if __name__ == "__main__":
    unittest.main()
