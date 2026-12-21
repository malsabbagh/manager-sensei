"""Stdlib-only unit tests for live_keyed_policy (#9, #17, #18, #19)."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from manager_sensei import live_keyed_policy as lkp
from manager_sensei import review_install
from manager_sensei.core import Refusal, canonical, sha

POLICY_SHA = "2" * 64
CONTEXT_SHA = "3" * 64
BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
TREE_SHA = "c" * 40
DIFF_BYTES = b"diff --git a/arithmetic.py b/arithmetic.py\n--- a/arithmetic.py\n+++ b/arithmetic.py\n@@ -1,2 +1,2 @@\n-    return a - b\n+    return a + b\n"
DIFF_SHA = hashlib.sha256(DIFF_BYTES).hexdigest()


def _profile(**overrides):
    doc = {
        "schema": lkp.LIVE_PROFILE_SCHEMA,
        "qualification": lkp.LIVE_QUALIFICATION,
        "code_provider": "codex",
        "code_model": "gpt-5.4",
        "review_provider": "openrouter",
        "review_model": "glm-5.3-flash",
        "review_wheel_sha256": review_install.WHEEL_SHA256,
        "review_policy_sha256": POLICY_SHA,
        "controller_submissions": 1,
    }
    doc.update(overrides)
    return doc


def _envelope(command, data, *, ok=True, errors=None):
    return canonical({
        "kind": "command_result",
        "schema_version": "1.0",
        "command": command,
        "operation_key": None,
        "ok": ok,
        "disposition": "observed" if ok else "rejected",
        "run_id": data.get("run_id") if isinstance(data, dict) else None,
        "run_revision": None,
        "state": data.get("state") if isinstance(data, dict) else None,
        "data": data if isinstance(data, dict) else {},
        "errors": [] if errors is None else errors,
        "warnings": [],
        "next_actions": [],
        "extensions": {},
    })


def _policy_data(profile):
    return {
        "schema": lkp.CODE_POLICY_SCHEMA,
        "version": "0.1.0a1",
        "scope": "reader_requirements",
        "qualification": lkp.LIVE_QUALIFICATION,
        "live_supported": True,
        "dispatch_authorized": False,
        "publication": None,
        "receipt_schema": lkp.LIVE_HANDOFF_SCHEMA,
        "profile_sha256": sha(profile),
        "code": {
            "provider": profile["code_provider"],
            "requested_model": profile["code_model"],
            "controller_submissions": 1,
        },
        "review": {
            "version": review_install.VERSION,
            "wheel_sha256": review_install.WHEEL_SHA256,
            "payload_sha256": review_install.PAYLOAD_SHA256,
            "provider": profile["review_provider"],
            "model": profile["review_model"],
            "policy_sha256": profile["review_policy_sha256"],
            "request_schema": lkp.REVIEW_REQUEST_ENVELOPE_SCHEMA,
            "evidence_schema": lkp.REVIEW_RESULT_ENVELOPE_SCHEMA,
        },
    }


def _candidate():
    return {
        "schema": "sensei.candidate/1.0",
        "repository": "/tmp/repo",
        "base_commit": BASE_SHA,
        "commit": HEAD_SHA,
        "tree": TREE_SHA,
        "diff_sha256": DIFF_SHA,
        "dirty": False,
        "untracked_sha256": sha([]),
        "fixture_sha256": sha({"criterion": "sum"}),
        "environment_sha256": sha({"os": "linux"}),
    }


def _binding(candidate):
    return {
        "workflow_id": "wf-live",
        "task_id": "task-code",
        "attempt_id": "task-code.1",
        "operation_id": "op-1",
        "behavior_digest": "1" * 64,
        "approval_sha256": "7" * 64,
        "baseline_sha256": "8" * 64,
        "journal_sha256": "5" * 64,
        "admission_sha256": "6" * 64,
        "dispatch_sha256": "4" * 64,
        "candidate_sha256": sha(candidate),
    }


def _review_import(candidate, *, accepted=True, verdict="approved", coverage_complete=True,
                   effect_certainty="none", recovery_state="none", exit_code=0,
                   obligations=None, publication_status="not_requested", head_sha=None):
    return {
        "schema": lkp.REVIEW_IMPORT_SCHEMA,
        "accepted": accepted,
        "zero_inference": True,
        "reviews_started": 0,
        "coverage_complete": coverage_complete,
        "effect_certainty": effect_certainty,
        "recovery_state": recovery_state,
        "exit_code": exit_code,
        "verdict": verdict,
        "obligations": [] if obligations is None else list(obligations),
        "publication_status": publication_status,
        "candidate": {
            "base_sha": candidate["base_commit"],
            "merge_base_sha": candidate["base_commit"],
            "head_sha": candidate["commit"] if head_sha is None else head_sha,
            "diff_sha256": candidate["diff_sha256"],
        },
    }


def _fake_tool(tmp_path: Path):
    exe = tmp_path / "code-sensei"
    exe.write_bytes(b"#!/bin/sh\nexit 0\n")
    exe.chmod(0o700)
    return {"path": str(exe), "sha256": hashlib.sha256(exe.read_bytes()).hexdigest()}


class TestInspectLivePair(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tool = _fake_tool(Path(self.tmp.name))

    def test_accepts_qualified_live_profile_and_admission_metadata(self):
        profile = _profile()
        calls = []

        def fake_invoke(tool, argv, cwd, **kwargs):
            calls.append((argv, kwargs.get("env", {})))
            self.assertNotIn("OLLAMA_API_KEY", kwargs.get("env", {}))
            self.assertNotIn("PYTHONPATH", kwargs.get("env", {}))
            return 0, _envelope("manager-handoff-policy", _policy_data(profile))

        with patch.dict("os.environ", {"OLLAMA_API_KEY": "secret-should-not-leak", "PYTHONPATH": "/evil"}):
            result = lkp.inspect_live_pair(
                profile,
                disclosure={"destination": "openrouter:approved", "approved": True, "authority_ref": "auth:1"},
                requested_context={"sha256": CONTEXT_SHA},
                observed_context={"sha256": "4" * 64, "narrowed": True, "redaction_reason": "secrets stripped"},
                budget={"max_calls": 1, "max_retries": 0, "timeout_seconds": 120},
                accounting={"provider_calls": 0, "cost_usd": None},
                code_tool=self.tool,
                invoke_fn=fake_invoke,
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["schema"], lkp.LIVE_POLICY_SCHEMA)
        self.assertTrue(result["live_supported"])
        self.assertFalse(result["dispatch_authorized"])
        self.assertFalse(result["delivery_authorized"])
        self.assertIsNone(result["publication"])
        self.assertEqual(result["model_submissions"], 0)
        self.assertEqual(result["admission"]["accounting"]["cost_usd"], None)
        self.assertTrue(result["admission"]["context"]["narrowed"])

    def test_refuses_disallowed_routes_and_metadata_with_zero_dispatches(self):
        calls = []

        def fail_if_called(*args, **kwargs):
            calls.append(args)
            raise AssertionError("Must refuse before invoking code-sensei")

        cases = [
            ("muse", _profile(code_provider="muse"), {}, "route_unqualified"),
            ("fixture-code", _profile(code_provider="fixture"), {}, "fixture_in_production"),
            ("fixture-review", _profile(review_provider="fixture"), {}, "fixture_in_production"),
            ("excluded-code", _profile(excluded_providers=["codex"]), {}, "route_excluded"),
            ("excluded-review", _profile(excluded_providers=["openrouter"]), {}, "route_excluded"),
            ("wrong-wheel", _profile(review_wheel_sha256="0" * 64), {}, "review_artifact_mismatch"),
            ("bad-disclosure", _profile(), {"disclosure": {"destination": "unknown", "approved": True, "authority_ref": "a"}}, "disclosure_unapproved"),
            ("unapproved-disclosure", _profile(), {"disclosure": {"destination": "openrouter", "approved": False, "authority_ref": "a"}}, "disclosure_unapproved"),
            ("context-drift", _profile(), {"requested_context": {"sha256": "1" * 64}, "observed_context": {"sha256": "2" * 64}}, "context_mismatch"),
            ("negative-budget", _profile(), {"budget": {"max_calls": -1}}, "invalid_budget"),
            ("bool-accounting", _profile(), {"accounting": {"provider_calls": True}}, "invalid_accounting"),
        ]
        for label, prof, extra, expected_code in cases:
            with self.subTest(case=label), self.assertRaises(Refusal) as err:
                lkp.inspect_live_pair(prof, code_tool=self.tool, invoke_fn=fail_if_called, **extra)
            self.assertEqual(err.exception.code, expected_code)
            self.assertEqual(calls, [])

    def test_refuses_tampered_reader_response_and_drift(self):
        profile = _profile()
        bad = _policy_data(profile)
        bad["dispatch_authorized"] = True

        with self.assertRaises(Refusal) as err:
            lkp.inspect_live_pair(
                profile,
                code_tool=self.tool,
                invoke_fn=lambda *a, **kw: (0, _envelope("manager-handoff-policy", bad)),
            )
        self.assertEqual(err.exception.code, "live_reader_mismatch")

        with patch.object(lkp, "file_digest", return_value="f" * 64):
            with self.assertRaises(Refusal) as drift:
                lkp.inspect_live_pair(
                    profile,
                    code_tool=self.tool,
                    invoke_fn=lambda *a, **kw: (0, _envelope("manager-handoff-policy", _policy_data(profile))),
                )
        self.assertEqual(drift.exception.code, "live_installation_changed")


class TestFreezeAndSettleLiveCandidate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.tool = _fake_tool(self.root)
        self.profile = _profile()
        self.candidate = _candidate()
        self.binding = _binding(self.candidate)
        self.freeze_packet = {"binding": self.binding, "candidate": self.candidate}
        self.frozen = {
            "schema": lkp.LIVE_HANDOFF_SCHEMA,
            "run_id": "11111111-1111-4111-8111-111111111111",
            "binding": self.binding,
            "candidate": self.candidate,
            "state": "candidate_observed",
            "independently_accepted": False,
            "publication": None,
            "qa_required_for_delivery": True,
        }
        self.review_imp = _review_import(self.candidate)
        self.settled = {
            "schema": lkp.LIVE_HANDOFF_SCHEMA,
            "run_id": self.frozen["run_id"],
            "binding": self.binding,
            "candidate": self.candidate,
            "state": "accepted",
            "independently_accepted": True,
            "frozen_sha256": sha(self.frozen),
            "publication": None,
            "qa_required_for_delivery": True,
            "review_import": self.review_imp,
        }

    def _proj(self, status, accepted):
        return {
            "schema": lkp.CHECKPOINT_SCHEMA,
            "checkpoint_status": status,
            "publication": None,
            "independently_accepted": accepted,
            "qa_required_for_delivery": True,
            "task": {"schema": lkp.TASK_SCHEMA},
            "result": {"schema": lkp.RESULT_SCHEMA},
        }

    def test_full_freeze_import_settle_and_projections(self):
        seen = []

        def fake_invoke(tool, argv, cwd, **kwargs):
            if "manager-handoff-policy" in argv:
                seen.append("policy")
                return 0, _envelope("manager-handoff-policy", _policy_data(self.profile))
            if "protocol-projection" in argv:
                if "--settled-receipt" in argv:
                    seen.append("proj:accepted")
                    return 0, _envelope("protocol-projection", self._proj("accepted", True))
                if "--candidate-receipt" in argv:
                    seen.append("proj:observed")
                    return 0, _envelope("protocol-projection", self._proj("candidate_observed", False))
                seen.append("proj:awaiting")
                return 0, _envelope("protocol-projection", self._proj("awaiting_candidate_freeze", False))
            if "manager-handoff-live" in argv and "freeze" in argv:
                seen.append("freeze")
                return 0, _envelope("manager-handoff-live", self.frozen)
            if "review-envelope-import" in argv:
                seen.append("import")
                return 0, _envelope("review-envelope-import", self.review_imp)
            if "manager-handoff-live" in argv and "settle" in argv:
                seen.append("settle")
                return 0, _envelope("manager-handoff-live", self.settled)
            raise AssertionError(f"Unexpected argv: {argv}")

        out = lkp.freeze_and_settle_live_candidate(
            state_dir=self.root / "state",
            run_id=self.frozen["run_id"],
            live_profile=self.profile,
            freeze_packet=self.freeze_packet,
            diff_bytes=DIFF_BYTES,
            review_request_envelope={"schema": lkp.REVIEW_REQUEST_ENVELOPE_SCHEMA},
            review_result_envelope={"schema": lkp.REVIEW_RESULT_ENVELOPE_SCHEMA},
            review_result_bytes=b"{}",
            review_outcome_bytes=b"{}",
            review_wheel_sha256=review_install.WHEEL_SHA256,
            review_capabilities={"version": review_install.VERSION, "capabilities": ["diff_inventory_v1"]},
            import_key="imp-1",
            projection_request={
                "provider": "codex",
                "request": {},
                "key": "proposal-1",
                "spec": {},
                "expected_plan_digest": "1" * 64,
                "expected_configuration_digest": "2" * 64,
                "handoff_digest": "3" * 64,
            },
            code_tool=self.tool,
            invoke_fn=fake_invoke,
        )
        self.assertEqual(seen, ["policy", "proj:awaiting", "freeze", "proj:observed", "import", "settle", "proj:accepted"])
        self.assertFalse(out["frozen"]["independently_accepted"])
        self.assertTrue(out["settled"]["independently_accepted"])
        self.assertFalse(out["delivery_authorized"])
        self.assertIsNone(out["publication"])
        self.assertEqual(out["reviews_started"], 0)

    def test_refuses_partial_review_import_before_settle(self):
        seen = []

        def fake_invoke(tool, argv, cwd, **kwargs):
            if "manager-handoff-policy" in argv:
                seen.append("policy")
                return 0, _envelope("manager-handoff-policy", _policy_data(self.profile))
            if "manager-handoff-live" in argv and "freeze" in argv:
                seen.append("freeze")
                return 0, _envelope("manager-handoff-live", self.frozen)
            if "review-envelope-import" in argv:
                seen.append("import")
                return 3, _envelope(
                    "review-envelope-import", {}, ok=False,
                    errors=[{"code": "review_coverage_incomplete", "message": "partial"}],
                )
            raise AssertionError(f"Must not settle after refused import: {argv}")

        with self.assertRaises(Refusal) as err:
            lkp.freeze_and_settle_live_candidate(
                state_dir=self.root / "state",
                run_id=self.frozen["run_id"],
                live_profile=self.profile,
                freeze_packet=self.freeze_packet,
                diff_bytes=DIFF_BYTES,
                review_request_envelope={},
                review_result_envelope={},
                review_result_bytes=b"{}",
                review_outcome_bytes=b"{}",
                review_wheel_sha256=review_install.WHEEL_SHA256,
                review_capabilities={"version": review_install.VERSION, "capabilities": ["diff_inventory_v1"]},
                import_key="imp-1",
                code_tool=self.tool,
                invoke_fn=fake_invoke,
            )
        self.assertEqual(err.exception.code, "review_coverage_incomplete")
        self.assertEqual(seen, ["policy", "freeze", "import"])

    def test_read_live_handoff_recovers_after_lost_ack(self):
        def fake_invoke(tool, argv, cwd, **kwargs):
            self.assertIn("read", argv)
            return 0, _envelope("manager-handoff-live", self.settled)

        got = lkp.read_live_handoff(
            state_dir=self.root / "state",
            run_id=self.frozen["run_id"],
            code_tool=self.tool,
            invoke_fn=fake_invoke,
        )
        self.assertEqual(got, self.settled)

    def test_publication_effect_symmetry_accepted_and_rejected(self):
        for pub, eff in (("not_requested", "none"), ("unpublished", "confirmed")):
            with self.subTest(accepted=(pub, eff)):
                rev_imp = _review_import(
                    self.candidate, publication_status=pub, effect_certainty=eff
                )
                settled = {**self.settled, "review_import": rev_imp}

                def fake_invoke(tool, argv, cwd, _imp=rev_imp, _sat=settled, **kwargs):
                    if "manager-handoff-policy" in argv:
                        return 0, _envelope("manager-handoff-policy", _policy_data(self.profile))
                    if "manager-handoff-live" in argv and "freeze" in argv:
                        return 0, _envelope("manager-handoff-live", self.frozen)
                    if "review-envelope-import" in argv:
                        return 0, _envelope("review-envelope-import", _imp)
                    if "manager-handoff-live" in argv and "settle" in argv:
                        return 0, _envelope("manager-handoff-live", _sat)
                    raise AssertionError(f"Unexpected argv: {argv}")

                out = lkp.freeze_and_settle_live_candidate(
                    state_dir=self.root / "state",
                    run_id=self.frozen["run_id"],
                    live_profile=self.profile,
                    freeze_packet=self.freeze_packet,
                    diff_bytes=DIFF_BYTES,
                    review_request_envelope={},
                    review_result_envelope={},
                    review_result_bytes=b"{}",
                    review_outcome_bytes=b"{}",
                    review_wheel_sha256=review_install.WHEEL_SHA256,
                    review_capabilities={"version": review_install.VERSION, "capabilities": ["diff_inventory_v1"]},
                    import_key=f"imp-{pub}-{eff}",
                    code_tool=self.tool,
                    invoke_fn=fake_invoke,
                )
                self.assertTrue(out["settled"]["independently_accepted"])

        for pub, eff in (
            ("not_requested", "confirmed"),
            ("unpublished", "none"),
            ("unknown", "confirmed"),
            ("not_requested", "unknown"),
            ("published", "confirmed"),
        ):
            with self.subTest(rejected=(pub, eff)):
                rev_imp = _review_import(
                    self.candidate, publication_status=pub, effect_certainty=eff
                )

                def fake_invoke(tool, argv, cwd, _imp=rev_imp, **kwargs):
                    if "manager-handoff-policy" in argv:
                        return 0, _envelope("manager-handoff-policy", _policy_data(self.profile))
                    if "manager-handoff-live" in argv and "freeze" in argv:
                        return 0, _envelope("manager-handoff-live", self.frozen)
                    if "review-envelope-import" in argv:
                        return 0, _envelope("review-envelope-import", _imp)
                    raise AssertionError(f"Must not settle bad pair {(pub, eff)}: {argv}")

                with self.assertRaises(Refusal) as err:
                    lkp.freeze_and_settle_live_candidate(
                        state_dir=self.root / "state",
                        run_id=self.frozen["run_id"],
                        live_profile=self.profile,
                        freeze_packet=self.freeze_packet,
                        diff_bytes=DIFF_BYTES,
                        review_request_envelope={},
                        review_result_envelope={},
                        review_result_bytes=b"{}",
                        review_outcome_bytes=b"{}",
                        review_wheel_sha256=review_install.WHEEL_SHA256,
                        review_capabilities={"version": review_install.VERSION, "capabilities": ["diff_inventory_v1"]},
                        import_key=f"imp-bad-{pub}-{eff}",
                        code_tool=self.tool,
                        invoke_fn=fake_invoke,
                    )
                self.assertEqual(err.exception.code, "review_import_rejected")


class TestLiveGateReadiness(unittest.TestCase):
    def setUp(self):
        self.candidate = _candidate()
        self.cand_sha = sha(self.candidate)
        self.code_settled = {
            "state": "accepted",
            "independently_accepted": True,
            "publication": None,
            "candidate": self.candidate,
        }
        self.review_imp = _review_import(self.candidate)
        self.qa_pass = {
            "candidate_sha256": self.cand_sha,
            "verdict": "passed",
            "execution_status": "completed",
            "effects": "confirmed",
            "obligations": [],
        }

    def test_common_subject_pass_keeps_delivery_unauthorized(self):
        gate = lkp.evaluate_live_gate_readiness(
            workflow_id="wf-live",
            policy_sha256=POLICY_SHA,
            candidate_sha256=self.cand_sha,
            code_settled=self.code_settled,
            review_import=self.review_imp,
            qa_verdict=self.qa_pass,
            continuity_verified=True,
        )
        self.assertEqual(gate["schema"], lkp.GATE_SCHEMA)
        self.assertEqual(gate["decision"], "passed")
        self.assertEqual(gate["obligations"], [])
        self.assertFalse(gate["delivery_authorized"])
        self.assertIsNone(gate["publication"])

    def test_exit_zero_verified_failure_and_drift_holds(self):
        qa_fail = {**self.qa_pass, "verdict": "failed"}
        failed_gate = lkp.evaluate_live_gate_readiness(
            workflow_id="wf-live",
            policy_sha256=POLICY_SHA,
            candidate_sha256=self.cand_sha,
            code_settled=self.code_settled,
            review_import=self.review_imp,
            qa_verdict=qa_fail,
            continuity_verified=True,
        )
        self.assertEqual(failed_gate["decision"], "failed")
        self.assertIn("qa.verified_failure", failed_gate["obligations"])
        self.assertFalse(failed_gate["delivery_authorized"])

        # Verified failure on a mismatched candidate digest must not be masked as blocked (RS-806100).
        mismatched_fail = lkp.evaluate_live_gate_readiness(
            workflow_id="wf-live",
            policy_sha256=POLICY_SHA,
            candidate_sha256=self.cand_sha,
            code_settled=self.code_settled,
            review_import=self.review_imp,
            qa_verdict={**self.qa_pass, "verdict": "failed", "candidate_sha256": "e" * 64},
            continuity_verified=True,
        )
        self.assertEqual(mismatched_fail["decision"], "failed")
        self.assertIn("qa.subject_mismatch", mismatched_fail["obligations"])
        self.assertIn("qa.verified_failure", mismatched_fail["obligations"])
        self.assertFalse(mismatched_fail["delivery_authorized"])

        drifted = lkp.evaluate_live_gate_readiness(
            workflow_id="wf-live",
            policy_sha256=POLICY_SHA,
            candidate_sha256=self.cand_sha,
            code_settled=self.code_settled,
            review_import=self.review_imp,
            qa_verdict=self.qa_pass,
            continuity_verified=True,
            current_candidate_status="not_verified",
            current_candidate_reason="candidate_mismatch",
        )
        self.assertEqual(drifted["decision"], "blocked")
        self.assertIn("current_candidate.candidate_mismatch", drifted["obligations"])

        swapped = lkp.evaluate_live_gate_readiness(
            workflow_id="wf-live",
            policy_sha256=POLICY_SHA,
            candidate_sha256=self.cand_sha,
            code_settled=self.code_settled,
            review_import=_review_import(self.candidate, head_sha="f" * 40),
            qa_verdict=self.qa_pass,
            continuity_verified=True,
        )
        self.assertEqual(swapped["decision"], "blocked")
        self.assertIn("review.subject_mismatch", swapped["obligations"])

    def test_refuses_unauthorized_publication_claims(self):
        with self.assertRaises(Refusal) as err:
            lkp.evaluate_live_gate_readiness(
                workflow_id="wf-live",
                policy_sha256=POLICY_SHA,
                candidate_sha256=self.cand_sha,
                code_settled={**self.code_settled, "publication": "authorized"},
                review_import=self.review_imp,
                qa_verdict=self.qa_pass,
                continuity_verified=True,
            )
        self.assertEqual(err.exception.code, "publication_unauthorized")

    def test_publication_effect_symmetry(self):
        for pub, eff in (("not_requested", "none"), ("unpublished", "confirmed")):
            with self.subTest(accepted=(pub, eff)):
                gate = lkp.evaluate_live_gate_readiness(
                    workflow_id="wf-live",
                    policy_sha256=POLICY_SHA,
                    candidate_sha256=self.cand_sha,
                    code_settled=self.code_settled,
                    review_import=_review_import(
                        self.candidate, publication_status=pub, effect_certainty=eff
                    ),
                    qa_verdict=self.qa_pass,
                    continuity_verified=True,
                )
                self.assertEqual(gate["decision"], "passed")
                self.assertFalse(gate["delivery_authorized"])
                self.assertIsNone(gate["publication"])

        for pub, eff in (
            ("not_requested", "confirmed"),
            ("unpublished", "none"),
            ("unknown", "confirmed"),
            ("not_requested", "unknown"),
        ):
            with self.subTest(blocked=(pub, eff)):
                gate = lkp.evaluate_live_gate_readiness(
                    workflow_id="wf-live",
                    policy_sha256=POLICY_SHA,
                    candidate_sha256=self.cand_sha,
                    code_settled=self.code_settled,
                    review_import=_review_import(
                        self.candidate, publication_status=pub, effect_certainty=eff
                    ),
                    qa_verdict=self.qa_pass,
                    continuity_verified=True,
                )
                self.assertEqual(gate["decision"], "blocked")
                self.assertIn("review.not_accepted", gate["obligations"])

        with self.assertRaises(Refusal) as err:
            lkp.evaluate_live_gate_readiness(
                workflow_id="wf-live",
                policy_sha256=POLICY_SHA,
                candidate_sha256=self.cand_sha,
                code_settled=self.code_settled,
                review_import=_review_import(
                    self.candidate, publication_status="published", effect_certainty="confirmed"
                ),
                qa_verdict=self.qa_pass,
                continuity_verified=True,
            )
        self.assertEqual(err.exception.code, "publication_unauthorized")


if __name__ == "__main__":
    unittest.main()
