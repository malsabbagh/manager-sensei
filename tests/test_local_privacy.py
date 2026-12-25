"""Synthetic model-source projection without changing local source identity."""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from manager_sensei.initiative_mapping import MappedProposalSource
from manager_sensei.initiative_plan import (
    AlternateDraftProposalSource,
    DeterministicProposalSource,
    build_initiative_plan,
)
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES, validate_initiative_plan
from manager_sensei.local_sanitizer import LocalSanitizer, active_sanitizer, privacy_task
from manager_sensei.planner_contracts import PlannerBudget, resolve_stage_routes
from manager_sensei.planner_orchestrator import ModelProposalSource
from manager_sensei.planner_projections import project_product_input
from manager_sensei.planner_transport import TransportResponse, invoke_stage_call
from manager_sensei.privacy_sanitizer import SanitizerSession


class _CapturingSource:
    def __init__(self) -> None:
        self.seen = None

    def propose(self, request, *, trusted_profiles=None):
        self.seen = copy.deepcopy(request)
        return DeterministicProposalSource().propose(request, trusted_profiles=trusted_profiles)


class _UntrustedDeterministicSubclass(DeterministicProposalSource):
    """Subclass without its own manages_local_projection marker must be projected."""

    def __init__(self) -> None:
        self.seen = None

    def propose(self, request, *, trusted_profiles=None):
        self.seen = copy.deepcopy(request)
        return super().propose(request, trusted_profiles=trusted_profiles)


class _CapturingTransport:
    def __init__(self) -> None:
        self.messages = None

    def call(self, route, messages, *, max_response_bytes):
        self.messages = messages
        text = json.dumps({"ok": True})
        return TransportResponse(
            text=text,
            response_bytes=len(text.encode("utf-8")),
            observed_provider=route.provider,
            observed_model=route.model,
            prompt_tokens=5,
            completion_tokens=5,
            total_tokens=10,
            cost_usd=None,
        )


def _sample_request() -> dict:
    return json.loads(
        (Path(__file__).resolve().parents[1] / "examples/initiative/small-fix-request.json").read_text()
    )


class LocalPrivacyTests(unittest.TestCase):
    def test_custom_source_receives_only_sanitized_projection(self) -> None:
        request = _sample_request()
        original = "avery.person@example.invalid"
        request["examples"] = [f"Contact {original} about this sample."]
        source = _CapturingSource()
        plan = build_initiative_plan(
            request,
            source=source,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            sanitizer=LocalSanitizer(),
        )
        self.assertNotIn(original, json.dumps(source.seen))
        self.assertNotIn(original, json.dumps(plan))
        self.assertIn(original, json.dumps(request))
        result = validate_initiative_plan(
            plan,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            for_admission=True,
            return_diagnostics=True,
        )
        self.assertTrue(result["valid"], result["diagnostics"])

    def test_default_sanitizer_projects_custom_and_untrusted_subclass(self) -> None:
        original = "default.path@example.invalid"
        for source in (_CapturingSource(), _UntrustedDeterministicSubclass()):
            request = _sample_request()
            request["examples"] = [f"Notify {original} after review."]
            build_initiative_plan(
                request,
                source=source,
                trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            )
            self.assertNotIn(original, json.dumps(source.seen))
            self.assertIn("[SENSEI_PRIVATE_", json.dumps(source.seen))
            self.assertIn(original, json.dumps(request))

    def test_builtin_sources_declare_own_projection_marker(self) -> None:
        for cls in (
            DeterministicProposalSource,
            AlternateDraftProposalSource,
            MappedProposalSource,
            ModelProposalSource,
        ):
            self.assertIs(cls.__dict__.get("manages_local_projection"), True)
        self.assertNotIn("manages_local_projection", _UntrustedDeterministicSubclass.__dict__)

        # Deterministic and Alternate retain exact original request identity.
        req = _sample_request()
        req["examples"] = ["Owner avery.person@example.invalid"]
        for source in (DeterministicProposalSource(), AlternateDraftProposalSource()):
            seen_requests = []
            orig_propose = source.propose

            def _wrap(r, *, trusted_profiles=None, _orig=orig_propose, _seen=seen_requests):
                _seen.append(r)
                return _orig(r, trusted_profiles=trusted_profiles)

            with patch.object(source, "propose", side_effect=_wrap):
                build_initiative_plan(req, source=source, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
            self.assertIs(seen_requests[0], req)

        # MappedProposalSource receives exact original request object so sha(request) matches.
        mapper = MappedProposalSource({"request_sha256": "unused"})
        seen_mapped = []
        with patch.object(
            mapper,
            "propose",
            side_effect=lambda r, *, trusted_profiles=None: (
                seen_mapped.append(r) or DeterministicProposalSource().propose(r, trusted_profiles=trusted_profiles)
            ),
        ):
            build_initiative_plan(req, source=mapper, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        self.assertIs(seen_mapped[0], req)

    def test_nested_sensitive_keys_ambiguity_and_surrogate_removal(self) -> None:
        san = LocalSanitizer()
        payload = {
            "nested": {
                "api_token": "custom-opaque-value",
                "items": [{"password": "not-matching-regex"}],
                "note": "secret: ",
                "bad_utf8": "prefix-\ud800-suffix",
                "safe_count": 3,
            }
        }
        projected, replacements, removed = san.project(payload)
        self.assertEqual(projected["nested"]["api_token"], "[SENSEI_FIELD_REMOVED]")
        self.assertEqual(projected["nested"]["items"][0]["password"], "[SENSEI_FIELD_REMOVED]")
        self.assertEqual(projected["nested"]["note"], "[SENSEI_FIELD_REMOVED]")
        self.assertEqual(projected["nested"]["bad_utf8"], "[SENSEI_FIELD_REMOVED]")
        self.assertEqual(projected["nested"]["safe_count"], 3)
        self.assertEqual(replacements, 0)
        self.assertEqual(removed, 4)

    def test_partial_overlap_keeps_first_label_and_redacts_tail(self) -> None:
        san = LocalSanitizer()
        # _PERSON matches "Alice Bob" [0, 9) and _EMAIL matches "Bob@example.invalid" [6, 25).
        sample = "Alice Bob@example.invalid"
        spans = san._spans(sample)
        self.assertEqual(spans, [(0, 9), (9, 25)])
        out = san.text(sample)
        self.assertEqual(out.replacements, 2)
        self.assertEqual(out.removed_fields, 0)
        self.assertNotIn("Alice", out.text)
        self.assertNotIn("Bob", out.text)
        self.assertNotIn("example.invalid", out.text)
        expected_first = san._label(sample[0:9])
        expected_tail = san._label(sample[9:25])
        self.assertEqual(out.text, f"{expected_first}{expected_tail}")
        # Identical standalone occurrence keeps the exact same first-span label.
        self.assertEqual(san.text("Alice Bob").text, expected_first)

    def test_privacy_task_isolation_and_label_stability(self) -> None:
        email = "task.owner@example.invalid"
        with privacy_task() as s1:
            self.assertIs(active_sanitizer(), s1)
            a = s1.text(f"a={email}").text
            b = active_sanitizer().text(f"b={email}").text
            self.assertEqual(a.split("=", 1)[1], b.split("=", 1)[1])
        with privacy_task() as s2:
            self.assertIsNot(s1, s2)
            c = s2.text(f"c={email}").text
            self.assertNotEqual(a.split("=", 1)[1], c.split("=", 1)[1])

    def test_planner_transport_composes_without_corrupting_prompt_or_method_guidance(self) -> None:
        req = _sample_request()
        req["examples"] = ["Reach Alice Smith at alice.smith@example.invalid."]
        env, fields, proj_digest = project_product_input(req)
        routes = resolve_stage_routes(
            {"default": {"provider": "local-ollama", "model": "pm-model"}},
            require_credentials=False,
        )
        tx = _CapturingTransport()
        method_text = "Always Apply Prove It Works before declaring completion."
        _, receipt = invoke_stage_call(
            stage="product",
            route=routes["product"],
            budget=PlannerBudget(),
            sanitizer=SanitizerSession(),
            transport=tx,
            system_prompt="You are the Product Manager and Technical Lead.",
            prompt_version="test/1.0",
            envelope=env,
            projected_fields=fields,
            projected_fields_digest=proj_digest,
            operation_id="op-compose-1",
            method_guidance=[{"skill_id": "test.method", "text": method_text}],
        )
        self.assertIn("coordinated_local_sanitizer", receipt["sanitizer"])
        self.assertEqual(receipt["sanitizer"]["coordinated_local_sanitizer"]["module"], "manager_sensei.local_sanitizer")
        self.assertGreaterEqual(receipt["sanitizer"]["coordinated_local_sanitizer"]["replacements"], 1)
        self.assertEqual(tx.messages[0]["content"], "You are the Product Manager and Technical Lead.")
        self.assertIn(method_text, tx.messages[1]["content"])
        self.assertNotIn("Alice Smith", tx.messages[1]["content"])
        self.assertNotIn("alice.smith@example.invalid", tx.messages[1]["content"])

        # Missing envelope or missing payload fails closed (RS-C4042C / RS-45E7E5).
        from manager_sensei.core import Refusal
        from manager_sensei.planner_transport import _apply_optional_local_sanitizer

        for bad_packet in ({}, {"envelope": {}}, {"envelope": "not-a-dict"}):
            with self.assertRaises(Refusal) as ctx:
                _apply_optional_local_sanitizer(bad_packet)
            self.assertEqual(ctx.exception.code, "sanitization_unavailable")


if __name__ == "__main__":
    unittest.main()
