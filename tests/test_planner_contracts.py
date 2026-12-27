"""Tests for #113 planner route resolution, envelopes, projections, and sanitized transport."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.initiative_plan import build_initiative_plan
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES
from manager_sensei.planner_contracts import (
    ARCHITECTURE_INPUT_SCHEMA,
    DELIVERY_INPUT_SCHEMA,
    ENVELOPE_FIELDS,
    PLANNER_CONFIG_SCHEMA,
    PRODUCT_INPUT_SCHEMA,
    STAGE_RECEIPT_SCHEMA,
    PlannerBudget,
    build_planner_budget,
    resolve_stage_routes,
    validate_stage_input_envelope,
)
from manager_sensei.planner_projections import (
    MAX_PINNED_EVIDENCE_BYTES,
    project_architecture_input,
    project_delivery_input,
    project_product_input,
)
from manager_sensei.planner_transport import TransportResponse, invoke_stage_call
from manager_sensei.privacy_sanitizer import SanitizerSession, unavailable_sanitizer_session

BASE_COMMIT = "1111111111111111111111111111111111111111"
SYNTH_KEY = "sk-" + "proj-" + "SentinelKey99887766554433"
SYNTH_EMAIL = "owner.sentinel@example.test"


class CapturingTransport:
    """Fake transport that records exact outbound messages and returns valid JSON."""

    def __init__(self, response_obj: dict, *, observed_model: str | None = "obs-model-1") -> None:
        self.calls: list[dict] = []
        self._response_obj = response_obj
        self._observed_model = observed_model

    def call(self, route, messages, *, max_response_bytes):
        self.calls.append({"route": route, "messages": messages})
        text = json.dumps(self._response_obj)
        return TransportResponse(
            text=text,
            response_bytes=len(text.encode("utf-8")),
            observed_model=self._observed_model,
            observed_provider=route.provider if self._observed_model else None,
            prompt_tokens=12,
            completion_tokens=20,
            total_tokens=32,
            cost_usd=None,
        )


def _sample_request() -> dict:
    return {
        "initiative_id": "planner-contract-test",
        "input_kind": "prd",
        "title": "Exact-line evidence",
        "goal": "Materialize changed-line evidence accurately.",
        "requirement_ref": "docs/req.md",
        "repository": "malsabbagh/review-sensei",
        "base_commit": BASE_COMMIT,
        "decision_owner": "owner",
        "requirements": [
            "Preserve exact changed-line anchors on repeated lines.",
            "Report renames and deletions without guessed fragments.",
        ],
        "examples": ["Repeated lines keep distinct hunk offsets."],
        "constraints": ["Read-only analysis."],
        "non_goals": ["No automatic approval."],
        "write_paths": ["src/evidence.py"],
        "chat_history": ["SENTINEL_HISTORY_MUST_NOT_CROSS"],
        "raw_notes": "SENTINEL_UNUSED_INTAKE_FIELD",
        "irrelevant_source": "SENTINEL_IRRELEVANT_SOURCE",
    }


def _sample_pm_brief() -> dict:
    return {
        "outcomes": [
            {"outcome_id": "O1", "requirement_ids": ["R1"], "statement": "Exact changed-line anchors"},
        ],
        "criteria": [
            {
                "criterion_id": "C-R1",
                "requirement_id": "R1",
                "observable_outcome": "Distinct offsets on repeated lines",
                "priority": "must",
                "origin": "supplied",
            },
        ],
        "non_goals": ["No automatic approval."],
        "assumptions": ["SENTINEL_PM_ASSUMPTION_MUST_NOT_CROSS"],
        "unresolved_questions": ["SENTINEL_PM_QUESTION_MUST_NOT_CROSS"],
        "decision_summary": "SENTINEL_PM_RAW_SUMMARY_MUST_NOT_CROSS",
    }


def _sample_arch_proposal() -> dict:
    return {
        "summary": "SENTINEL_ARCH_SUMMARY_MUST_NOT_CROSS",
        "rationale": "SENTINEL_ARCH_RATIONALE_MUST_NOT_CROSS",
        "trade_offs": ["SENTINEL_ARCH_TRADEOFF_MUST_NOT_CROSS"],
        "risks": ["SENTINEL_ARCH_RISK_MUST_NOT_CROSS"],
        "modules": [
            {
                "module_id": "M1",
                "name": "evidence-builder",
                "responsibility": "Compute exact line anchors",
                "allowed_paths": ["src/evidence.py"],
                "criterion_ids": ["C-R1"],
            }
        ],
        "interfaces": [
            {
                "interface_id": "I1",
                "producer_module_id": "M1",
                "consumer_module_ids": ["M2"],
                "artifact_name": "anchors.json",
            }
        ],
        "dependencies": [{"from_module_id": "M2", "to_module_id": "M1", "reason": "uses anchors"}],
        "integration_obligations": [{"obligation_id": "IO1", "criterion_ids": ["C-R1"], "description": "verify anchors"}],
    }


class TestPlannerRoutesAndBudget(unittest.TestCase):
    def test_route_inheritance_and_explicit_overrides(self) -> None:
        cfg = {
            "schema": PLANNER_CONFIG_SCHEMA,
            "planner": {
                "default": {"provider": "cloud-ollama", "model": "deepseek-v4.1-flash:1214-cloud"},
                "stages": {
                    "architect": {"provider": "local-ollama", "model": "qwen2.5-coder:14b"},
                    "tech_lead": {"model": "glm-5.2:cloud"},
                },
            },
        }
        routes = resolve_stage_routes(cfg, env={"OLLAMA_API_KEY": "dummy-local-test-val"})
        self.assertEqual(routes["product"].provider, "cloud-ollama")
        self.assertEqual(routes["product"].model, "deepseek-v4.1-flash:1214-cloud")
        self.assertFalse(routes["product"].overridden)

        self.assertEqual(routes["architect"].provider, "local-ollama")
        self.assertEqual(routes["architect"].model, "qwen2.5-coder:14b")
        self.assertEqual(routes["architect"].endpoint, "http://127.0.0.1:11434/api/chat")
        self.assertIsNone(routes["architect"].api_key_env)
        self.assertTrue(routes["architect"].overridden)

        self.assertEqual(routes["tech_lead"].provider, "cloud-ollama")
        self.assertEqual(routes["tech_lead"].model, "glm-5.2:cloud")
        self.assertTrue(routes["tech_lead"].overridden)

    def test_missing_credentials_and_invalid_routes_refuse_without_fallback(self) -> None:
        # Missing credential
        with self.assertRaises(Refusal) as ctx:
            resolve_stage_routes(
                {"default": {"provider": "cloud-ollama", "model": "glm-5.2:cloud"}},
                env={},
            )
        self.assertEqual(ctx.exception.code, "missing_credentials")
        self.assertEqual(ctx.exception.exit_code, 3)

        # Unsupported provider
        with self.assertRaises(Refusal) as ctx2:
            resolve_stage_routes({"default": {"provider": "unknown-vendor", "model": "x"}}, env={})
        self.assertEqual(ctx2.exception.code, "unavailable_route")
        self.assertEqual(ctx2.exception.exit_code, 3)

        # Missing model
        with self.assertRaises(Refusal) as ctx3:
            resolve_stage_routes({"default": {"provider": "local-ollama", "model": "  "}}, env={})
        self.assertEqual(ctx3.exception.code, "unavailable_route")

        # Non-loopback local-ollama without allow_custom_endpoint
        with self.assertRaises(Refusal) as ctx4:
            resolve_stage_routes(
                {"default": {"provider": "local-ollama", "model": "m", "endpoint": "https://evil.example/api/chat"}},
                env={},
            )
        self.assertEqual(ctx4.exception.code, "unavailable_route")

        # openai-compatible without explicit endpoint
        with self.assertRaises(Refusal) as ctx5:
            resolve_stage_routes(
                {"default": {"provider": "openai-compatible", "model": "m"}},
                env={"OPENAI_API_KEY": "k"},
            )
        self.assertEqual(ctx5.exception.code, "unavailable_route")

        # Unknown stage override
        with self.assertRaises(Refusal) as ctx6:
            resolve_stage_routes(
                {"default": {"provider": "local-ollama", "model": "m"}, "stages": {"manager": {"model": "x"}}},
                env={},
            )
        self.assertEqual(ctx6.exception.code, "unavailable_route")

    def test_budget_limits_enforced(self) -> None:
        budget = build_planner_budget({"limits": {"max_calls": 1, "max_request_bytes": 50, "max_response_bytes": 40, "max_total_bytes": 80}})
        with self.assertRaises(Refusal) as ctx_req:
            budget.record_attempt(request_bytes=60)
        self.assertEqual(ctx_req.exception.code, "budget_exceeded")

        self.assertEqual(budget.record_attempt(request_bytes=30), 1)
        with self.assertRaises(Refusal) as ctx_calls:
            budget.record_attempt(request_bytes=10)
        self.assertEqual(ctx_calls.exception.code, "budget_exceeded")

        with self.assertRaises(Refusal) as ctx_resp:
            budget.record_response(response_bytes=50)
        self.assertEqual(ctx_resp.exception.code, "budget_exceeded")

        expired = PlannerBudget(max_total_seconds=0.0)
        with self.assertRaises(Refusal) as ctx_time:
            expired.check_before_call(request_bytes=1)
        self.assertEqual(ctx_time.exception.code, "budget_exceeded")


class TestPlannerProjectionsAndTransport(unittest.TestCase):
    def test_wire_capture_blocks_sentinels_across_all_three_stages(self) -> None:
        req = _sample_request()
        pm_brief = _sample_pm_brief()
        arch = _sample_arch_proposal()
        routes = resolve_stage_routes({"default": {"provider": "local-ollama", "model": "m1"}}, env={})

        env1, fields1, pd1 = project_product_input(req)
        self.assertEqual(env1["schema"], PRODUCT_INPUT_SCHEMA)
        self.assertEqual(tuple(env1.keys()), ENVELOPE_FIELDS)
        validate_stage_input_envelope(env1, expected_stage="product")

        env2, fields2, pd2 = project_architecture_input(req, pm_brief)
        self.assertEqual(env2["schema"], ARCHITECTURE_INPUT_SCHEMA)
        validate_stage_input_envelope(env2, expected_stage="architect")

        env3, fields3, pd3 = project_delivery_input(
            req,
            pm_brief,
            arch,
            available_profiles=KNOWN_INITIATIVE_PROFILES,
        )
        self.assertEqual(env3["schema"], DELIVERY_INPUT_SCHEMA)
        validate_stage_input_envelope(env3, expected_stage="tech_lead")

        budget = PlannerBudget()
        sanitizer = SanitizerSession()
        sentinels = (
            "SENTINEL_HISTORY_MUST_NOT_CROSS",
            "SENTINEL_UNUSED_INTAKE_FIELD",
            "SENTINEL_IRRELEVANT_SOURCE",
            "SENTINEL_PM_ASSUMPTION_MUST_NOT_CROSS",
            "SENTINEL_PM_QUESTION_MUST_NOT_CROSS",
            "SENTINEL_PM_RAW_SUMMARY_MUST_NOT_CROSS",
            "SENTINEL_ARCH_SUMMARY_MUST_NOT_CROSS",
            "SENTINEL_ARCH_RATIONALE_MUST_NOT_CROSS",
            "SENTINEL_ARCH_TRADEOFF_MUST_NOT_CROSS",
            "SENTINEL_ARCH_RISK_MUST_NOT_CROSS",
        )
        for stage, env, fields, pd in (
            ("product", env1, fields1, pd1),
            ("architect", env2, fields2, pd2),
            ("tech_lead", env3, fields3, pd3),
        ):
            tx = CapturingTransport({"ok": True})
            out, rcpt = invoke_stage_call(
                stage=stage,
                route=routes[stage],
                budget=budget,
                sanitizer=sanitizer,
                transport=tx,
                system_prompt="Persona prompt.",
                prompt_version="test/1.0",
                envelope=env,
                projected_fields=fields,
                projected_fields_digest=pd,
                operation_id=f"op-{stage}",
            )
            self.assertEqual(out, {"ok": True})
            self.assertEqual(rcpt["schema"], STAGE_RECEIPT_SCHEMA)
            self.assertEqual(rcpt["requested_route"], {"provider": "local-ollama", "model": "m1"})
            self.assertEqual(rcpt["observed_route"], {"provider": "local-ollama", "model": "obs-model-1"})
            self.assertIsNone(rcpt["usage"]["cost_usd"])
            self.assertEqual(rcpt["subject"], {"repo": req["repository"], "base": BASE_COMMIT, "head": None})
            wire = json.dumps(tx.calls[0]["messages"])
            for sentinel in sentinels:
                self.assertNotIn(sentinel, wire, f"{sentinel} leaked into stage {stage}")

    def test_outbound_sanitization_covers_all_components_and_fails_closed(self) -> None:
        req = _sample_request()
        req["examples"] = [f"Notify {SYNTH_EMAIL} with {SYNTH_KEY}"]
        env, fields, pd = project_product_input(req)
        routes = resolve_stage_routes({"default": {"provider": "local-ollama", "model": "m1"}}, env={})
        tx = CapturingTransport({"ok": True})

        _, rcpt = invoke_stage_call(
            stage="product",
            route=routes["product"],
            budget=PlannerBudget(),
            sanitizer=SanitizerSession(),
            transport=tx,
            system_prompt=f"System citing {SYNTH_EMAIL}",
            prompt_version="test/1.0",
            envelope=env,
            projected_fields=fields,
            projected_fields_digest=pd,
            operation_id="op-san",
            method_guidance=[{"skill_id": "s1", "version": "1.0", "content_sha256": "a" * 64, "text": f"Ref {SYNTH_KEY}"}],
            repair_diagnostics=[{"code": "err", "field_or_id": "R1", "reason": f"Bad value for {SYNTH_EMAIL}"}],
        )
        wire = json.dumps(tx.calls[0]["messages"]) + json.dumps(rcpt)
        self.assertNotIn(SYNTH_EMAIL, wire)
        self.assertNotIn(SYNTH_KEY, wire)
        self.assertEqual(rcpt["sanitizer"]["status"], "sanitized")
        self.assertEqual(
            rcpt["sanitizer"]["covered_components"],
            ["system_prompt", "envelope", "method_guidance", "repair_diagnostics"],
        )

        # Unavailable sanitizer fails closed before touching transport!
        tx_blocked = CapturingTransport({"ok": True})
        with self.assertRaises(Refusal) as ctx:
            invoke_stage_call(
                stage="product",
                route=routes["product"],
                budget=PlannerBudget(),
                sanitizer=unavailable_sanitizer_session(),
                transport=tx_blocked,
                system_prompt="sys",
                prompt_version="test/1.0",
                envelope=env,
                projected_fields=fields,
                projected_fields_digest=pd,
                operation_id="op-fail",
            )
        self.assertEqual(ctx.exception.code, "sanitization_unavailable")
        self.assertEqual(len(tx_blocked.calls), 0)

    def test_pinned_evidence_byte_limit_enforced(self) -> None:
        oversized = [{"path": "src/a.py", "excerpt": "x" * (MAX_PINNED_EVIDENCE_BYTES + 10)}]
        with self.assertRaises(Refusal) as ctx:
            project_architecture_input(_sample_request(), _sample_pm_brief(), pinned_evidence=oversized)
        self.assertEqual(ctx.exception.code, "budget_exceeded")

    def test_offline_mode_makes_zero_transport_calls(self) -> None:
        req = json.loads((Path(__file__).resolve().parents[1] / "examples/initiative/small-fix-request.json").read_text())
        with patch("urllib.request.urlopen") as mock_url:
            plan = build_initiative_plan(req, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
            self.assertEqual(plan["schema"], "sensei.manager.initiative.plan/1.0")
            mock_url.assert_not_called()

    def test_cli_model_flag_requires_explicit_route_and_validates_credentials(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        req_path = repo_root / "examples/initiative/small-fix-request.json"
        # No env or config route -> typed launch refusal before dispatch.
        proc1 = subprocess.run(
            [sys.executable, "-m", "manager_sensei", "initiative", "plan",
             "--input", str(req_path), "--proposal-source", "model", "--json"],
            cwd=str(repo_root),
            env={k: v for k, v in os.environ.items() if not k.startswith("SENSEI_")},
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc1.returncode, 3)
        self.assertEqual(json.loads(proc1.stdout)["error"]["code"], "unavailable_route")

        # Valid cloud config without credentials -> refuses with missing_credentials (exit 3, zero fallback).
        with TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "planner.json"
            cfg.write_text(json.dumps({"default": {"provider": "cloud-ollama", "model": "deepseek-v4.1-flash:1214-cloud"}}))
            env = {k: v for k, v in os.environ.items() if k != "OLLAMA_API_KEY" and not k.startswith("SENSEI_")}
            proc2 = subprocess.run(
                [sys.executable, "-m", "manager_sensei", "initiative", "plan",
                 "--input", str(req_path), "--proposal-source", "model",
                 "--planner-config", str(cfg), "--json"],
                cwd=str(repo_root),
                env=env,
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(proc2.returncode, 3)
            self.assertEqual(json.loads(proc2.stdout)["error"]["code"], "missing_credentials")

    def test_delivery_input_projects_owner_decisions_and_changes_digest(self) -> None:
        req = _sample_request()
        pm_brief = _sample_pm_brief()
        arch = _sample_arch_proposal()

        env_base, fields_base, _ = project_delivery_input(
            req, pm_brief, arch, available_profiles=KNOWN_INITIATIVE_PROFILES,
        )
        validate_stage_input_envelope(env_base, expected_stage="tech_lead")
        self.assertIn("owner_decisions", fields_base)
        self.assertEqual(env_base["payload"]["owner_decisions"], [])

        env_dec, _, _ = project_delivery_input(
            req, pm_brief, arch, available_profiles=KNOWN_INITIATIVE_PROFILES,
            owner_decisions=[{
                "question_id": "CF-1",
                "scope": "tech_lead",
                "owner": "owner",
                "answer": "Isolate rename helper in src/evidence/rename_audit.py.",
                "extra_unlisted": "SENTINEL_UNLISTED_DECISION_FIELD",
            }],
        )
        validate_stage_input_envelope(env_dec, expected_stage="tech_lead")
        self.assertNotEqual(env_dec["request_digest"], env_base["request_digest"])
        self.assertEqual(env_dec["payload"]["owner_decisions"], [{
            "question_id": "CF-1",
            "scope": "tech_lead",
            "owner": "owner",
            "answer": "Isolate rename helper in src/evidence/rename_audit.py.",
        }])
        serialized = json.dumps(env_dec)
        self.assertNotIn("SENTINEL_UNLISTED_DECISION_FIELD", serialized)
        self.assertNotIn("SENTINEL_PM_ASSUMPTION_MUST_NOT_CROSS", serialized)
        self.assertNotIn("SENTINEL_ARCH_RATIONALE_MUST_NOT_CROSS", serialized)


if __name__ == "__main__":
    unittest.main()
