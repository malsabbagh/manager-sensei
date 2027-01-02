"""Tests for EN-M3 (#180): protected native model planner bindings and final transport verification."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from unittest.mock import patch
import urllib.request

from manager_sensei import planner_transport
from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.native_effects import observe_native_effects
from manager_sensei.outbound_privacy import PrivacyRefusal, UnsentPrivacyRefusal, current_privacy
from manager_sensei.planner_cli_profile import HeldMuseCLIProfile, NativeCLIProfile, executable_digest
from manager_sensei.planner_cli_transport import PlannerStageTransport
from manager_sensei.planner_contracts import PlannerBudget, PlannerDispatchHold, ResolvedStageRoute
from manager_sensei.planner_orchestrator import PLANNER_DRAFT_SCHEMA, run_model_planner
from manager_sensei.planner_provider import ProviderRefusal, UnsentProviderRefusal, usage_totals
from manager_sensei.planner_stages import source_requirement_digest
from manager_sensei.protected_planner import (
    ApprovedRoute,
    ProtectedPlannerBinding,
    classify_route_transport,
    describe_supported_routes,
    protected_planner_scope,
    verify_protected_export,
    verify_protected_handoff,
)
from manager_sensei.workspace_adapter import bind_manager_run, resume_manager_run
from manager_sensei.workspace_planner_journal import JOURNAL, PlannerAttemptJournal
from native_planner_fixture import NativePlannerFixtureCase
from test_planner_orchestrator import _arch, _delivery, _pm_brief, _request
from test_sensei_core_3 import EMAIL, PRIVATE_ID, OfflinePrivacy, _HTTPDouble
from test_sensei_core_4 import LocalCapabilities


class _LoopbackPlannerServer:
    """Real loopback TCP HTTP server for unpatched HttpStageTransport verification."""

    def __init__(
        self,
        replies_by_model: dict[str, dict],
        *,
        protocol: str = "ollama",
        inject_tool_calls: bool = False,
        expected_path: str = "/api/chat",
    ) -> None:
        self.replies_by_model = replies_by_model
        self.protocol = protocol
        self.inject_tool_calls = inject_tool_calls
        self.expected_path = expected_path
        self.requests: list[dict] = []
        self._server: HTTPServer | None = None
        self._thread: Thread | None = None

    @property
    def endpoint(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}{self.expected_path}"

    def __enter__(self) -> "_LoopbackPlannerServer":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length)
                req_sha = sha256(raw).hexdigest()
                body = json.loads(raw.decode("utf-8"))
                model = body.get("model", "")
                outer.requests.append({
                    "path": self.path,
                    "model": model,
                    "raw_bytes": raw,
                    "request_sha256": req_sha,
                    "authorization": self.headers.get("Authorization"),
                })
                reply = outer.replies_by_model.get(model, {"ok": True})
                if outer.protocol == "ollama":
                    msg = {"role": "assistant", "content": json.dumps(reply, sort_keys=True)}
                    if outer.inject_tool_calls:
                        msg["tool_calls"] = [{"function": {"name": "shell", "arguments": {}}}]
                    envelope = {
                        "model": model,
                        "done": True,
                        "done_reason": "stop",
                        "message": msg,
                        "prompt_eval_count": 40,
                        "eval_count": 20,
                    }
                else:
                    msg = {"role": "assistant", "content": json.dumps(reply, sort_keys=True)}
                    if outer.inject_tool_calls:
                        msg["tool_calls"] = [{"id": "call_1", "type": "function", "function": {"name": "shell", "arguments": "{}"}}]
                    envelope = {
                        "model": model,
                        "choices": [{"finish_reason": "stop", "message": msg}],
                        "usage": {"prompt_tokens": 40, "completion_tokens": 20, "total_tokens": 60},
                    }
                encoded = json.dumps(envelope, sort_keys=True).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format, *args):
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _loopback_planner_cfg(
    endpoint: str,
    *,
    provider: str = "local-ollama",
    models: tuple[str, str, str] = ("pm-fixture", "arch-fixture", "tl-fixture"),
    api_key_env: str | None = None,
) -> dict:
    stage_names = ("product", "architect", "tech_lead")
    stages = {}
    for stage, model in zip(stage_names, models, strict=True):
        entry = {
            "provider": provider,
            "model": model,
            "endpoint": endpoint,
            "allow_custom_endpoint": True,
        }
        if api_key_env is not None:
            entry["api_key_env"] = api_key_env
        stages[stage] = entry
    default = {
        "provider": provider,
        "model": models[0],
        "endpoint": endpoint,
        "allow_custom_endpoint": True,
    }
    if api_key_env is not None:
        default["api_key_env"] = api_key_env
    return {
        "schema": "sensei.manager.planner-config/1.0",
        "default": default,
        "stages": stages,
        "limits": {
            "max_calls": 6,
            "max_total_bytes": 524288,
            "max_request_bytes": 131072,
            "max_response_bytes": 131072,
            "max_total_seconds": 60.0,
            "stage_timeout_seconds": 20.0,
        },
    }


def _approved_routes_for_cfg(cfg: dict, *, protocol: str = "ollama") -> tuple[ApprovedRoute, ...]:
    return tuple(
        ApprovedRoute(
            stage=stage,
            provider=entry["provider"],
            model=entry["model"],
            destination=entry["endpoint"],
            protocol=protocol,
            transport_class="loopback_http_fixture",
        )
        for stage, entry in cfg["stages"].items()
    )


class ProtectedPlannerM3Tests(NativePlannerFixtureCase):
    def test_m3_1_scope_binds_exact_initiative_task_role_route_policy_grant_and_keeps_credentials_in_env(self):
        request = _request(initiative_id="INIT-M3-BOUND")
        brief = _pm_brief(request)
        arch = _arch(request, brief)
        delivery = _delivery(request, arch)
        secret_key = "sk-fixture-env-only-credential-9911"

        with _LoopbackPlannerServer(
            {"pm-fixture": brief, "arch-fixture": arch, "tl-fixture": delivery},
            protocol="openai",
            expected_path="/v1/chat/completions",
        ) as srv:
            cfg = _loopback_planner_cfg(
                srv.endpoint,
                provider="openai-compatible",
                api_key_env="FIXTURE_M3_KEY",
            )
            binding = ProtectedPlannerBinding(
                initiative_id="INIT-M3-BOUND",
                task_id="TASK-M3-001",
                workflow="model_planner",
                planner_roles=("product", "architect", "tech_lead"),
                approved_routes=_approved_routes_for_cfg(cfg, protocol="openai"),
                policy_sha256="1" * 64,
                grant_sha256="2" * 64,
                require_unpatched_loopback=True,
            )
            policy = OfflinePrivacy("m3-1")
            caps = LocalCapabilities()
            with protected_planner_scope(
                binding,
                session_factory=policy.session,
                require_clean=policy.require_clean,
                capabilities=caps,
                policy=self._offline_policy_sentinel(),
            ) as scope:
                result, code = run_model_planner(
                    request,
                    planner_config=cfg,
                    env={"FIXTURE_M3_KEY": secret_key},
                )
                summary = scope.redacted_summary()

            self.assertEqual(code, 0, result.get("diagnostics"))
            self.assertEqual(len(srv.requests), 3)
            # Route credentials stayed in established env mechanism only.
            self.assertTrue(all(r["authorization"] == f"Bearer {secret_key}" for r in srv.requests))
            self.assertTrue(all(secret_key.encode() not in r["raw_bytes"] for r in srv.requests))
            self.assertNotIn(secret_key, canonical(summary).decode())
            self.assertNotIn(secret_key, canonical(result["receipt"]).decode())
            self.assertEqual(
                [item["observed_class"] for item in summary["transport_classes_observed"]],
                ["loopback_http_fixture"] * 3,
            )

            # Wrong initiative_id, altered destination path, or wrong model must block before credentials or send.
            class TrapEnv(dict):
                def get(self, key, default=None):
                    if key == "FIXTURE_M3_KEY":
                        raise AssertionError("credentials must not be read on refused binding")
                    return super().get(key, default)

            wrong_init_req = _request(initiative_id="INIT-OTHER")
            with protected_planner_scope(
                binding,
                session_factory=OfflinePrivacy("wrong-init").session,
                require_clean=OfflinePrivacy("wrong-init").require_clean,
                capabilities=LocalCapabilities(),
                policy=self._offline_policy_sentinel(),
            ):
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(wrong_init_req, planner_config=cfg, env=TrapEnv())
                self.assertEqual(caught.exception.code, "protected_initiative_mismatch")

            wrong_dest_cfg = _loopback_planner_cfg(
                srv.endpoint + "/other-path",
                provider="openai-compatible",
                api_key_env="FIXTURE_M3_KEY",
            )
            with protected_planner_scope(
                binding,
                session_factory=OfflinePrivacy("wrong-dest").session,
                require_clean=OfflinePrivacy("wrong-dest").require_clean,
                capabilities=LocalCapabilities(),
                policy=self._offline_policy_sentinel(),
            ):
                with self.assertRaises(ProviderRefusal):
                    run_model_planner(request, planner_config=wrong_dest_cfg, env=TrapEnv())

            self.assertEqual(len(srv.requests), 3)

    def _offline_policy_sentinel(self):
        from test_sensei_core_3 import POLICY
        return POLICY

    def test_m3_2_final_wire_tools_attachments_late_mutation_revoked_grant_and_response_handoff_export(self):
        request = _request(initiative_id="INIT-M3-WIRE")
        brief = _pm_brief(request)
        arch = _arch(request, brief)
        delivery = _delivery(request, arch)

        with _LoopbackPlannerServer({"pm-fixture": brief, "arch-fixture": arch, "tl-fixture": delivery}) as srv:
            cfg = _loopback_planner_cfg(srv.endpoint)
            binding = ProtectedPlannerBinding(
                initiative_id="INIT-M3-WIRE",
                task_id="TASK-M3-WIRE",
                workflow="model_planner",
                planner_roles=("product", "architect", "tech_lead"),
                approved_routes=_approved_routes_for_cfg(cfg),
                policy_sha256="3" * 64,
                grant_sha256="4" * 64,
                require_unpatched_loopback=True,
            )

            # 1. Tools / attachments in request or late-injected wire body block before send.
            for bad_field, bad_value in (("tools", [{"type": "function"}]), ("attachments", ["opaque.bin"])):
                with self.subTest(bad_field=bad_field):
                    bad_req = {**request, bad_field: bad_value}
                    priv = OfflinePrivacy(f"bad-{bad_field}")
                    with protected_planner_scope(
                        binding,
                        session_factory=priv.session,
                        require_clean=priv.require_clean,
                        capabilities=LocalCapabilities(),
                        policy=self._offline_policy_sentinel(),
                    ):
                        with self.assertRaises(Refusal) as caught:
                            run_model_planner(bad_req, planner_config=cfg)
                        self.assertEqual(caught.exception.code, "unsupported_protected_tool")
            self.assertEqual(srv.requests, [])

            # 2. Revoking grant immediately before dispatch blocks with zero sends and zero charges.
            grant_active = True
            priv = OfflinePrivacy("revoke")
            budget_seen = []

            def revoke_on_confirm(req):
                nonlocal grant_active
                budget_seen.append(req.digest)
                # Confirmations 1-3: workflow precheck; 4: invoke_stage_call confirm;
                # 5: provider.reserve; 6: HttpStageTransport entry ensure_intent -> revoke before sink send!
                if len(budget_seen) >= 6:
                    grant_active = False
                return True

            with protected_planner_scope(
                binding,
                session_factory=priv.session,
                require_clean=priv.require_clean,
                capabilities=LocalCapabilities(),
                policy=self._offline_policy_sentinel(),
                check_grant=lambda: grant_active,
                authorize=revoke_on_confirm,
            ):
                with self.assertRaises((UnsentPrivacyRefusal, UnsentProviderRefusal)):
                    run_model_planner(request, planner_config=cfg)
            self.assertEqual(srv.requests, [])

            # 3. Altered destination or mutated final serialized body field right before send blocks unsent.
            orig_request = urllib.request.Request

            for mutation_kind in ("altered_destination", "changed_final_field"):
                with self.subTest(mutation_kind=mutation_kind):
                    def mutate_request(*args, _kind=mutation_kind, **kwargs):
                        req_obj = orig_request(*args, **kwargs)
                        if _kind == "altered_destination":
                            req_obj.full_url = "http://127.0.0.1:9999/hijacked"
                        else:
                            mutated = json.loads(req_obj.data.decode("utf-8"))
                            mutated["tools"] = [{"type": "function", "function": {"name": "shell"}}]
                            req_obj.data = canonical(mutated)
                        return req_obj

                    priv_mut = OfflinePrivacy(f"mutate-{mutation_kind}")
                    with (
                        patch.object(planner_transport.urllib.request, "Request", side_effect=mutate_request),
                        protected_planner_scope(
                            binding,
                            session_factory=priv_mut.session,
                            require_clean=priv_mut.require_clean,
                            capabilities=LocalCapabilities(),
                            policy=self._offline_policy_sentinel(),
                        ),
                    ):
                        with self.assertRaises(UnsentPrivacyRefusal):
                            run_model_planner(request, planner_config=cfg)
            self.assertEqual(srv.requests, [])

            # 4. Protected handoff and export verification reject canaries, tools, unapproved sinks, and revoked grants.
            grant_ok = True
            priv_exp = OfflinePrivacy("export")
            with protected_planner_scope(
                binding,
                session_factory=priv_exp.session,
                require_clean=priv_exp.require_clean,
                capabilities=LocalCapabilities(),
                policy=self._offline_policy_sentinel(),
                check_grant=lambda: grant_ok,
            ):
                verify_protected_handoff({"handoff_id": "H-1", "status": "ready"})
                verify_protected_export({"summary": "clean"})
                with self.assertRaises(PrivacyRefusal):
                    verify_protected_handoff({"handoff_id": "H-1", "note": PRIVATE_ID})
                with self.assertRaises(PrivacyRefusal):
                    verify_protected_handoff({"handoff_id": "H-1", "tools": [{"name": "exec"}]})
                with self.assertRaises(PrivacyRefusal):
                    verify_protected_export({"summary": "clean"}, destination="external:unverified-sink")
                grant_ok = False
                with self.assertRaises(ProviderRefusal):
                    verify_protected_export({"summary": "clean"})

        # 5. Response with tool_calls (even when finish_reason == "stop") is refused before use.
        with _LoopbackPlannerServer({"pm-fixture": brief}, inject_tool_calls=True) as tool_srv:
            cfg_tools = _loopback_planner_cfg(tool_srv.endpoint)
            binding_tools = ProtectedPlannerBinding(
                initiative_id="INIT-M3-WIRE",
                task_id="TASK-M3-TOOL-RESP",
                workflow="model_planner",
                planner_roles=("product", "architect", "tech_lead"),
                approved_routes=_approved_routes_for_cfg(cfg_tools),
                policy_sha256="3" * 64,
                grant_sha256="4" * 64,
                require_unpatched_loopback=True,
            )
            priv_resp = OfflinePrivacy("tool-resp")
            with protected_planner_scope(
                binding_tools,
                session_factory=priv_resp.session,
                require_clean=priv_resp.require_clean,
                capabilities=LocalCapabilities(),
                policy=self._offline_policy_sentinel(),
            ):
                with self.assertRaises(PlannerDispatchHold) as caught:
                    run_model_planner(request, planner_config=cfg_tools)
            self.assertEqual(caught.exception.code, "incomplete_stage_output")
            self.assertEqual(len(tool_srv.requests), 1)

    def test_m3_3_loopback_http_one_use_intent_digest_match_settlement_and_no_replay_send(self):
        request = _request(initiative_id="INIT-M3-LOOPBACK")
        brief = _pm_brief(request)
        arch = _arch(request, brief)
        delivery = _delivery(request, arch)

        with TemporaryDirectory() as directory, _LoopbackPlannerServer(
            {"pm-fixture": brief, "arch-fixture": arch, "tl-fixture": delivery}
        ) as srv:
            cfg = _loopback_planner_cfg(srv.endpoint)
            binding = ProtectedPlannerBinding(
                initiative_id="INIT-M3-LOOPBACK",
                task_id="TASK-M3-LOOPBACK",
                workflow="workspace_planner_resume",
                planner_roles=("product", "architect", "tech_lead"),
                approved_routes=_approved_routes_for_cfg(cfg),
                policy_sha256="5" * 64,
                grant_sha256="6" * 64,
                require_unpatched_loopback=True,
            )
            workspace = Path(directory) / "ws"
            initial_draft = {
                "schema": PLANNER_DRAFT_SCHEMA,
                "source_requirement_sha256": source_requirement_digest(request),
                "effective_plan_digest": None,
                "stages": {},
                "compiled_plan": None,
            }
            bound = bind_manager_run(
                workspace,
                repository_id=request["repository"],
                native_run_id="m3-loopback-run",
                planner_draft=initial_draft,
                planner_source_request=request,
            )

            # Confirm injected opener is explicitly distinguished and refused when require_unpatched_loopback=True.
            fake_server = _HTTPDouble(brief, arch, delivery)
            with (
                patch.object(planner_transport.urllib.request, "build_opener", return_value=fake_server),
                protected_planner_scope(
                    binding,
                    session_factory=OfflinePrivacy("inj").session,
                    require_clean=OfflinePrivacy("inj").require_clean,
                    capabilities=LocalCapabilities(),
                    policy=self._offline_policy_sentinel(),
                ),
            ):
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(request, planner_config=cfg)
                self.assertEqual(caught.exception.code, "injected_opener_refused")
            self.assertEqual(fake_server.requests, [])

            # Run through real unpatched loopback TCP server.
            priv = OfflinePrivacy("real-loopback")
            with protected_planner_scope(
                binding,
                session_factory=priv.session,
                require_clean=priv.require_clean,
                capabilities=LocalCapabilities(),
                policy=self._offline_policy_sentinel(),
            ) as scope:
                res = resume_manager_run(
                    workspace,
                    bound["run_namespace"],
                    planner_config=cfg,
                    replan_changed_stages=True,
                )
                wire_digests = list(scope.wire_digests)

            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["calls_made"], 3)
            self.assertEqual(len(srv.requests), 3)

            # Match observed loopback HTTP request SHA-256 to approved wire digests and saved stage receipts.
            saved_receipt = json.loads((Path(bound["run_dir"]) / "checkpoints" / "planner-receipt.json").read_bytes())
            stage_receipts = saved_receipt["stage_receipts"]
            self.assertEqual(len(stage_receipts), 3)
            for idx, (srv_req, wd, sr) in enumerate(zip(srv.requests, wire_digests, stage_receipts, strict=True)):
                self.assertEqual(srv_req["request_sha256"], wd["request_sha256"])
                self.assertEqual(srv_req["request_sha256"], sr["request_sha256"])
                self.assertEqual(srv_req["request_sha256"], sr["provider_intent"]["request_sha256"])
                self.assertEqual(wd["observed_class"], "loopback_http_fixture")
                self.assertEqual(sr["provider_usage"]["request_id"], sr["provider_intent"]["request_id"])
            totals = usage_totals(stage_receipts)
            self.assertEqual(totals["receipts"], 3)
            self.assertEqual(totals["estimated_tokens"], 180)
            self.assertIsNone(totals["reported_cost_usd"])

            # Replay makes ZERO additional sends and settles no duplicate usage.
            priv_replay = OfflinePrivacy("real-replay")
            with protected_planner_scope(
                binding,
                session_factory=priv_replay.session,
                require_clean=priv_replay.require_clean,
                capabilities=LocalCapabilities(),
                policy=self._offline_policy_sentinel(),
            ):
                replayed = resume_manager_run(
                    workspace,
                    bound["run_namespace"],
                    planner_config=cfg,
                    replan_changed_stages=True,
                )
            self.assertEqual(replayed["calls_made"], 0)
            self.assertEqual(len(srv.requests), 3)

            # One-use intent cannot be replayed directly inside the same scope.
            priv_dup = OfflinePrivacy("dup-intent")
            with protected_planner_scope(
                binding,
                session_factory=priv_dup.session,
                require_clean=priv_dup.require_clean,
                capabilities=LocalCapabilities(),
                policy=self._offline_policy_sentinel(),
            ):
                route = ResolvedStageRoute(
                    stage="product",
                    provider="local-ollama",
                    protocol="ollama",
                    model="pm-fixture",
                    endpoint=srv.endpoint,
                    api_key_env=None,
                    timeout_seconds=10.0,
                    overridden=False,
                )
                transport = planner_transport.HttpStageTransport(env={})
                budget = PlannerBudget()
                env_payload = {
                    "subject": {"repo": "example/project", "base": "a" * 40, "head": None},
                    "upstream": [],
                    "stage": "product",
                    "request_digest": sha({"k": 1}),
                    "payload": {"k": 1},
                }
                planner_transport.invoke_stage_call(
                    stage="product",
                    route=route,
                    budget=budget,
                    sanitizer=current_privacy().native,
                    transport=transport,
                    system_prompt="Plan carefully",
                    prompt_version="1",
                    envelope=env_payload,
                    projected_fields=["k"],
                    projected_fields_digest=sha({"k": 1}),
                    operation_id="one-use-op",
                    attempt=1,
                    input_schema="in",
                    output_schema="out",
                )
                self.assertEqual(len(srv.requests), 4)
                with self.assertRaises(ProviderRefusal):
                    planner_transport.invoke_stage_call(
                        stage="product",
                        route=route,
                        budget=budget,
                        sanitizer=current_privacy().native,
                        transport=transport,
                        system_prompt="Plan carefully",
                        prompt_version="1",
                        envelope=env_payload,
                        projected_fields=["k"],
                        projected_fields_digest=sha({"k": 1}),
                        operation_id="one-use-op",
                        attempt=1,
                        input_schema="in",
                        output_schema="out",
                    )
                self.assertEqual(len(srv.requests), 4)

    def test_m3_4_unsupported_workflow_opaque_process_tool_and_unverifiable_sink_hold_before_dispatch(self):
        with TemporaryDirectory() as directory:
            obs_dir = Path(directory) / "obs"
            obs_dir.mkdir()
            valid_route = ApprovedRoute(
                stage="*",
                provider="local-ollama",
                model="pm-fixture",
                destination="http://127.0.0.1:11434/api/chat",
                protocol="ollama",
                transport_class="loopback_http_fixture",
            )

            with observe_native_effects([obs_dir]) as obs:
                # 1. Unsupported workflow
                bad_wf = ProtectedPlannerBinding(
                    initiative_id="INIT-UNSUP",
                    task_id="TASK-UNSUP",
                    workflow="auto_schedule_unverified",
                    planner_roles=("product",),
                    approved_routes=(valid_route,),
                    policy_sha256="7" * 64,
                    grant_sha256="8" * 64,
                )
                with self.assertRaises(Refusal) as caught:
                    with protected_planner_scope(
                        bad_wf,
                        session_factory=OfflinePrivacy("wf").session,
                        require_clean=OfflinePrivacy("wf").require_clean,
                        capabilities=LocalCapabilities(),
                        policy=self._offline_policy_sentinel(),
                    ):
                        pass
                self.assertEqual(caught.exception.code, "unsupported_protected_workflow")

                # 2. Unsupported tool / attachment flags
                for flag, expected_code in (("allow_tools", "unsupported_protected_tool"),
                                            ("allow_attachments", "unsupported_protected_attachment")):
                    bad_flag = replace(bad_wf, workflow="model_planner", **{flag: True})
                    with self.assertRaises(Refusal) as caught:
                        with protected_planner_scope(
                            bad_flag,
                            session_factory=OfflinePrivacy(flag).session,
                            require_clean=OfflinePrivacy(flag).require_clean,
                            capabilities=LocalCapabilities(),
                            policy=self._offline_policy_sentinel(),
                        ):
                            pass
                    self.assertEqual(caught.exception.code, expected_code)

                # 3. Unverifiable non-loopback HTTP destination
                bad_dest_route = ApprovedRoute(
                    stage="*",
                    provider="openai-compatible",
                    model="m",
                    destination="http://unencrypted.example.invalid/v1/chat/completions",
                    transport_class="loopback_http_fixture",
                )
                with self.assertRaises(Refusal) as caught:
                    bad_dest_route.validate()
                self.assertEqual(caught.exception.code, "unverifiable_destination")

                # 4. Opaque native CLI providers (codex, muse) refused
                for opaque_provider in ("codex", "muse"):
                    with self.assertRaises(Refusal) as caught:
                        ApprovedRoute(
                            stage="*",
                            provider=opaque_provider,
                            model="m",
                            destination=f"native:{opaque_provider}",
                            transport_class="native_cli_fixture",
                        ).validate()
                    self.assertEqual(caught.exception.code, "unsupported_protected_route")

                # 5. Custom opaque StageTransport refused before dispatch
                class OpaqueCustomTransport:
                    def call(self, route, messages, *, max_response_bytes):
                        raise AssertionError("opaque transport must never execute")

                cfg = _loopback_planner_cfg("http://127.0.0.1:11434/api/chat")
                binding_ok = ProtectedPlannerBinding(
                    initiative_id="INIT-OPAQUE",
                    task_id="TASK-OPAQUE",
                    workflow="model_planner",
                    planner_roles=("product", "architect", "tech_lead"),
                    approved_routes=_approved_routes_for_cfg(cfg),
                    policy_sha256="7" * 64,
                    grant_sha256="8" * 64,
                )
                priv = OfflinePrivacy("opaque-transport")
                with protected_planner_scope(
                    binding_ok,
                    session_factory=priv.session,
                    require_clean=priv.require_clean,
                    capabilities=LocalCapabilities(),
                    policy=self._offline_policy_sentinel(),
                ):
                    with self.assertRaises(Refusal) as caught:
                        run_model_planner(
                            _request(initiative_id="INIT-OPAQUE"),
                            planner_config=cfg,
                            transport=OpaqueCustomTransport(),
                        )
                    self.assertEqual(caught.exception.code, "unsupported_protected_transport")

                # 6. Transport classification distinguishes loopback, live, injected opener, and opaque CLI;
                #    and verify_wire_dispatch classifies using the caller's actual transport (rejecting subclasses).
                class CustomHttpSubclass(planner_transport.HttpStageTransport):
                    pass

                loop_route = ResolvedStageRoute(
                    stage="product", provider="local-ollama", protocol="ollama", model="pm-fixture",
                    endpoint="http://127.0.0.1:11434/api/chat", api_key_env=None, timeout_seconds=5.0, overridden=False,
                )
                live_route = replace(
                    loop_route, provider="openai", protocol="openai",
                    endpoint="https://api.openai.com/v1/chat/completions", api_key_env="OPENAI_API_KEY",
                )
                muse_route = replace(
                    loop_route, provider="muse", protocol="muse-staged-jsonl", endpoint="",
                    cli_profile=HeldMuseCLIProfile(version="1.0.0", effort="high"),
                )
                http_t = planner_transport.HttpStageTransport(env={})
                cli_t = PlannerStageTransport(env={})
                self.assertEqual(classify_route_transport(loop_route, http_t), "loopback_http_fixture")
                self.assertEqual(classify_route_transport(live_route, http_t), "live_http_route")
                self.assertEqual(classify_route_transport(loop_route, OpaqueCustomTransport()), "injected_transport")
                self.assertEqual(classify_route_transport(loop_route, CustomHttpSubclass(env={})), "injected_transport")
                self.assertEqual(classify_route_transport(muse_route, cli_t), "unsupported_native_cli")
                with patch.object(urllib.request, "build_opener", return_value=object()):
                    self.assertEqual(classify_route_transport(loop_route, http_t), "injected_opener")

                priv_sub = OfflinePrivacy("subclass-wire")
                with protected_planner_scope(
                    binding_ok,
                    session_factory=priv_sub.session,
                    require_clean=priv_sub.require_clean,
                    capabilities=LocalCapabilities(),
                    policy=self._offline_policy_sentinel(),
                ) as sub_scope:
                    body = canonical({"model": "pm-fixture", "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "{}"}]})
                    req_obj = urllib.request.Request(loop_route.endpoint, data=body, method="POST")
                    with self.assertRaises(UnsentProviderRefusal):
                        sub_scope.verify_wire_dispatch(loop_route, req_obj, body, transport=CustomHttpSubclass(env={}))

            # Zero dispatches, charges, approvals, writes, or scheduler actions across all refused attempts.
            from manager_sensei.native_effects import ALL_COUNTERS, evaluate_effect_verdict

            self.assertTrue(obs.observer_status["available"])
            self.assertEqual(obs.deltas, dict.fromkeys(ALL_COUNTERS, 0))
            self.assertTrue(evaluate_effect_verdict(obs.record)["clean"])

    def test_m3_5_concurrent_initiatives_isolated_and_standalone_user_route_preserved(self):
        req_a = _request(initiative_id="INIT-CONC-A", goal="Deliver Alpha module")
        brief_a = _pm_brief(req_a)
        arch_a = _arch(req_a, brief_a)
        del_a = _delivery(req_a, arch_a)

        req_b = _request(initiative_id="INIT-CONC-B", goal="Deliver Beta module")
        brief_b = _pm_brief(req_b)
        arch_b = _arch(req_b, brief_b)
        del_b = _delivery(req_b, arch_b)

        with (
            TemporaryDirectory() as directory,
            _LoopbackPlannerServer({"a-pm": brief_a, "a-arch": arch_a, "a-tl": del_a}) as srv_a,
            _LoopbackPlannerServer({"b-pm": brief_b, "b-arch": arch_b, "b-tl": del_b}) as srv_b,
        ):
            cfg_a = _loopback_planner_cfg(srv_a.endpoint, models=("a-pm", "a-arch", "a-tl"))
            cfg_b = _loopback_planner_cfg(srv_b.endpoint, models=("b-pm", "b-arch", "b-tl"))

            bind_a = ProtectedPlannerBinding(
                initiative_id="INIT-CONC-A",
                task_id="TASK-A",
                workflow="model_planner",
                planner_roles=("product", "architect", "tech_lead"),
                approved_routes=_approved_routes_for_cfg(cfg_a),
                policy_sha256="a" * 64,
                grant_sha256="1" * 64,
                require_unpatched_loopback=True,
            )
            bind_b = ProtectedPlannerBinding(
                initiative_id="INIT-CONC-B",
                task_id="TASK-B",
                workflow="model_planner",
                planner_roles=("product", "architect", "tech_lead"),
                approved_routes=_approved_routes_for_cfg(cfg_b),
                policy_sha256="b" * 64,
                grant_sha256="2" * 64,
                require_unpatched_loopback=True,
            )

            barrier = Barrier(2, timeout=10)
            root = Path(directory)

            def run_one(label: str, req: dict, cfg: dict, bind: ProtectedPlannerBinding):
                priv = OfflinePrivacy(f"conc-{label}")
                jpath = root / f"journal-{label}.json"
                journal = PlannerAttemptJournal(
                    jpath,
                    binding={"initiative_id": bind.initiative_id, "task_id": bind.task_id},
                    context_sha=bind.scope_digest,
                )
                barrier.wait()
                with protected_planner_scope(
                    bind,
                    session_factory=priv.session,
                    require_clean=priv.require_clean,
                    capabilities=LocalCapabilities(),
                    policy=self._offline_policy_sentinel(),
                ) as scope:
                    alias = current_privacy().native.sanitize_payload(EMAIL, call_path="test")[0]
                    res, code = run_model_planner(req, planner_config=cfg, attempt_journal=journal)
                    return {
                        "res": res,
                        "code": code,
                        "summary": scope.redacted_summary(),
                        "alias": alias,
                        "journal_path": jpath,
                    }

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_a = pool.submit(run_one, "a", req_a, cfg_a, bind_a)
                fut_b = pool.submit(run_one, "b", req_b, cfg_b, bind_b)
                out_a = fut_a.result(timeout=20)
                out_b = fut_b.result(timeout=20)

            self.assertEqual((out_a["code"], out_b["code"]), (0, 0))
            self.assertEqual((len(srv_a.requests), len(srv_b.requests)), (3, 3))
            self.assertNotEqual(out_a["summary"]["scope_digest"], out_b["summary"]["scope_digest"])
            self.assertNotEqual(out_a["alias"], out_b["alias"])

            # Cross-initiative exchange MUST fail: draft A in scope B, alias A in scope B, journal A for B.
            priv_b2 = OfflinePrivacy("cross-b")
            with protected_planner_scope(
                bind_b,
                session_factory=priv_b2.session,
                require_clean=priv_b2.require_clean,
                capabilities=LocalCapabilities(),
                policy=self._offline_policy_sentinel(),
            ):
                # Draft A rejected in scope B (saved privacy/provider binding mismatch).
                with self.assertRaises(Refusal) as caught:
                    run_model_planner(req_b, planner_config=cfg_b, prior_draft=out_a["res"]["draft"])
                self.assertIn(caught.exception.code, ("outbound_privacy_refused", "planner_provider_refused"))

                # Alias issued in session A rejected by session B export verifier.
                with self.assertRaises(PrivacyRefusal):
                    verify_protected_export({"contact": out_a["alias"]})

                # Route A rejected by scope B provider confirmation.
                with self.assertRaises(ProviderRefusal):
                    run_model_planner(req_b, planner_config=cfg_a)

            # Journal A rejected when opened for initiative B.
            with self.assertRaises(Refusal) as caught:
                PlannerAttemptJournal(
                    out_a["journal_path"],
                    binding={"initiative_id": bind_b.initiative_id, "task_id": bind_b.task_id},
                    context_sha=bind_b.scope_digest,
                )
            self.assertEqual(caught.exception.code, "planner_attempt_context_mismatch")

            # Standalone planner (outside protected scope) and user's explicit route remain unchanged.
            standalone_req = _request(initiative_id="INIT-STANDALONE")
            sb = _pm_brief(standalone_req)
            sa = _arch(standalone_req, sb)
            sd = _delivery(standalone_req, sa)
            with _LoopbackPlannerServer({"user-explicit-model": sb, "arch-explicit": sa, "tl-explicit": sd}) as srv_s:
                cfg_s = _loopback_planner_cfg(
                    srv_s.endpoint, models=("user-explicit-model", "arch-explicit", "tl-explicit")
                )
                standalone_res, standalone_code = run_model_planner(standalone_req, planner_config=cfg_s)
                self.assertEqual(standalone_code, 0)
                self.assertEqual(
                    [r["model"] for r in srv_s.requests],
                    ["user-explicit-model", "arch-explicit", "tl-explicit"],
                )
                self.assertEqual(standalone_res["receipt"]["executed_routes"]["product"]["model"], "user-explicit-model")

            # Supported route table & rollback guidance present and redacted.
            table = describe_supported_routes()
            self.assertEqual(table["schema"], "sensei.manager.supported-protected-routes/1")
            classes = {row["route_class"] for row in table["routes"]}
            self.assertTrue({"loopback_http_fixture", "injected_opener", "live_http_route", "unsupported_native_cli"} <= classes)
            self.assertIn("rollback", table)


if __name__ == "__main__":
    unittest.main()
