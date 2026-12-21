"""Stdlib-only tests for follow-up operation and common-subject gate projections."""
import json
from pathlib import Path
import re
import unittest

from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.native import digest
from protocol_examples import followup_operation, gate_projection, qa_observation
from test_native import pilot


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "schemas/protocol-v1.schema.json").read_text(encoding="utf-8"))
HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")
ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def assert_closed_operation(case, doc):
    defn = SCHEMA["$defs"]["operation"]
    case.assertEqual(set(doc), set(defn["required"]))
    case.assertEqual(doc["schema"], "sensei.operation/1.0")
    case.assertIn(doc["command"], defn["properties"]["command"]["enum"])
    case.assertIn(doc["effects"], defn["properties"]["effects"]["enum"])
    case.assertRegex(doc["command_id"], ID_RE)
    case.assertRegex(doc["handoff_operation_id"], ID_RE)
    case.assertRegex(doc["request_sha256"], HEX64)
    if doc["component_run_ref"] is not None:
        case.assertRegex(doc["component_run_ref"], ID_RE)
    subj = doc["subject"]
    case.assertEqual(set(subj), {"workflow_id", "task_id", "task_revision", "role"})
    case.assertIn(subj["role"], ("manager", "code", "review", "qa"))
    case.assertIs(type(subj["task_revision"]), int)
    case.assertGreaterEqual(subj["task_revision"], 1)


def assert_closed_gate(case, doc):
    defn = SCHEMA["$defs"]["gate"]
    case.assertEqual(set(doc), set(defn["required"]))
    case.assertEqual(doc["schema"], "sensei.gate/1.0")
    case.assertRegex(doc["workflow_id"], ID_RE)
    for key in ("candidate_sha256", "policy_sha256", "evidence_sha256"):
        case.assertRegex(doc[key], HEX64)
    case.assertIn(doc["decision"], defn["properties"]["decision"]["enum"])
    case.assertIs(type(doc["obligations"]), list)
    for item in doc["obligations"]:
        case.assertRegex(item, ID_RE)
    case.assertEqual(len(doc["obligations"]), len(set(doc["obligations"])))
    case.assertIs(doc["delivery_authorized"], False)


class FollowupProjectionTests(unittest.TestCase):
    def setUp(self):
        self.request_bytes = b'{"suite":"addition"}\n'
        self.base_followup = {
            "schema": "sensei.manager.followup/1.0",
            "workflow_id": "addition-pilot",
            "task_id": "qualify",
            "task_revision": 1,
            "attempt_id": "qualify.1",
            "command_id": "cmd-1",
            "submission_id": "submit-1",
            "handoff_operation_id": "qa-once",
            "handoff_sha256": "a" * 64,
            "request_sha256": digest(self.request_bytes),
            "component": "qa-sensei",
            "native_run_id": None,
            "action": "observe",
            "outcome": "observed",
            "unresolved": True,
            "effects": "unknown",
            "cancellation_confirmed": False,
            "receipt_sha256": None,
        }
        self.candidate = {
            "schema": "sensei.candidate/1.0",
            "repository": "/fixture/repo",
            "base_commit": "a" * 40,
            "commit": "b" * 40,
            "tree": "c" * 40,
            "dirty": False,
            "untracked_sha256": sha([]),
        }
        self.settled_qa_receipt = {
            "schema": "sensei.manager.receipt/1.0",
            "workflow_id": "addition-pilot",
            "task_id": "qualify",
            "handoff_operation_id": "qa-once",
            "component_run_ref": "/fixture/bundle",
            "state": "passed",
            "effects": "confirmed",
            "candidate": self.candidate,
            "criteria": {"sum": "passed"},
            "obligations": [],
            "artifacts": [],
            "reason": "QA observation confirmed.",
        }

    def test_cancel_and_reconcile_preserve_unknown_and_not_sent_without_run_ids(self):
        for effects in ("unknown", "not_sent"):
            for action, outcome in (("observe", "observed"), ("cancel", "cancellation_unsupported"),
                                    ("reconcile", "reconciliation_requested")):
                with self.subTest(effects=effects, action=action):
                    doc = self.base_followup | {"action": action, "outcome": outcome, "effects": effects}
                    op = followup_operation(doc, None, self.request_bytes, role="qa", expected_action=action)
                    assert_closed_operation(self, op)
                    self.assertEqual(op["command"], action)
                    self.assertEqual(op["effects"], effects)
                    self.assertIsNone(op["component_run_ref"])
                    self.assertEqual(op["request_sha256"], digest(self.request_bytes))
                    self.assertEqual(op["subject"]["role"], "qa")

    def test_settled_reconcile_and_observe_bind_receipt_digest(self):
        receipt_digest = sha(self.settled_qa_receipt)
        for action, outcome in (("observe", "observed"), ("reconcile", "already_recorded")):
            with self.subTest(action=action):
                doc = self.base_followup | {
                    "action": action, "outcome": outcome, "unresolved": False,
                    "effects": "confirmed", "receipt_sha256": receipt_digest,
                }
                op = followup_operation(doc, self.settled_qa_receipt, self.request_bytes,
                                        role="qa", expected_action=action)
                assert_closed_operation(self, op)
                self.assertEqual(op["effects"], "confirmed")
                self.assertIsNone(op["component_run_ref"])
                if action == "observe":
                    self.assertEqual(qa_observation(doc, self.settled_qa_receipt, self.request_bytes), op)

    def test_code_cancel_preserves_native_run_id_and_pending_obligation(self):
        run_id = "run-1234"
        receipt = self.settled_qa_receipt | {
            "task_id": "implement", "handoff_operation_id": "op-implement",
            "component_run_ref": run_id, "obligations": ["awaiting independent review"],
        }
        doc = self.base_followup | {
            "task_id": "implement", "handoff_operation_id": "op-implement",
            "component": "code-sensei", "native_run_id": run_id,
            "action": "cancel", "outcome": "cancellation_unsupported",
            "unresolved": True, "effects": "confirmed", "receipt_sha256": sha(receipt),
        }
        op = followup_operation(doc, receipt, self.request_bytes, role="code", expected_action="cancel")
        assert_closed_operation(self, op)
        self.assertEqual(op["component_run_ref"], run_id)
        self.assertEqual(op["effects"], "confirmed")
        self.assertEqual(op["subject"]["role"], "code")

    def test_refuses_manufactured_confirmation_and_mismatched_bindings(self):
        receipt = self.settled_qa_receipt
        bad_cases = [
            ("confirmed_cancel", self.base_followup | {"action": "cancel", "outcome": "cancellation_unsupported",
                                                       "cancellation_confirmed": True}, None, "qa"),
            ("cancel_bad_outcome", self.base_followup | {"action": "cancel", "outcome": "cancelled"}, None, "qa"),
            ("pending_effect", self.base_followup | {"effects": "pending"}, None, "qa"),
            ("not_requested_effect", self.base_followup | {"effects": "not_requested"}, None, "qa"),
            ("confirmed_no_receipt", self.base_followup | {"effects": "confirmed"}, None, "qa"),
            ("already_recorded_no_receipt", self.base_followup | {"action": "reconcile", "outcome": "already_recorded",
                                                                  "unresolved": False}, None, "qa"),
            ("reconcile_mismatch", self.base_followup | {"action": "reconcile", "outcome": "already_recorded",
                                                         "unresolved": True}, None, "qa"),
            ("qa_run_id", self.base_followup | {"native_run_id": "bundle-path"}, None, "qa"),
            ("role_component_mismatch", self.base_followup | {"component": "review-sensei"}, None, "qa"),
            ("bad_request_bytes", self.base_followup | {"request_sha256": "0" * 64}, None, "qa"),
            ("unresolved_mismatch", self.base_followup | {"effects": "confirmed", "unresolved": True,
                                                          "receipt_sha256": sha(receipt)}, receipt, "qa"),
            ("receipt_digest_mismatch", self.base_followup | {"effects": "confirmed", "unresolved": False,
                                                              "receipt_sha256": "f" * 64}, receipt, "qa"),
            ("missing_receipt_digest", self.base_followup | {"receipt_sha256": "f" * 64}, None, "qa"),
        ]
        for label, doc, rcpt, role in bad_cases:
            with self.subTest(case=label), self.assertRaises(Refusal):
                followup_operation(doc, rcpt, self.request_bytes, role=role)


class GateProjectionTests(unittest.TestCase):
    def _fixture(self, *, decision_state="passed", current=None):
        plan = pilot("/fixture/repo", "a" * 40)
        baseline = {
            "schema": "sensei.candidate/1.0", "repository": "/fixture/repo",
            "base_commit": "a" * 40, "commit": "a" * 40, "tree": "1" * 40,
            "dirty": False, "untracked_sha256": sha([]),
        }
        candidate = {
            "schema": "sensei.candidate/1.0", "repository": "/fixture/repo",
            "base_commit": "a" * 40, "commit": "b" * 40, "tree": "2" * 40,
            "dirty": False, "untracked_sha256": sha([]),
        }
        behavior_digest = sha({k: v for k, v in plan.items() if k != "approvals"})
        report_tasks = []
        decision_tasks = []
        for task in plan["tasks"]:
            subj = baseline if task["task_id"] == "qualify" else candidate
            state = "passed"
            if decision_state != "passed" and task["task_id"] == "qa":
                state = "failed" if decision_state == "failed" else "blocked"
            receipt = {
                "schema": "sensei.manager.receipt/1.0",
                "workflow_id": plan["workflow_id"],
                "task_id": task["task_id"],
                "handoff_operation_id": "op-" + task["task_id"],
                "component_run_ref": "run-" + task["task_id"],
                "state": state,
                "effects": "confirmed",
                "candidate": subj,
                "criteria": dict.fromkeys(task["acceptance"], "failed" if state == "failed" else "passed"),
                "obligations": [] if state == "passed" else ["resolve qa"],
                "artifacts": [],
                "reason": "fixture",
            }
            report_tasks.append({
                "task_id": task["task_id"], "role": task["role"],
                "state": state, "receipt": receipt, "blockers": [],
            })
            decision_tasks.append({
                "task_id": task["task_id"], "role": task["role"], "task_revision": 1,
                "subject_sha256": sha(subj), "receipt_sha256": sha(receipt),
                "verified_failure": state == "failed", "outcomes": receipt["criteria"],
                "effects": receipt["effects"],
                "obligation_sha256": [sha(item) for item in receipt["obligations"]],
                "required_criteria": task["acceptance"], "state": state, "reasons": [],
            })
        unresolved = [] if decision_state == "passed" else [
            {"task_id": "qa", "operation_id": "op-qa", "action": "reconcile"}
        ]
        report = {
            "workflow_id": plan["workflow_id"], "revision": 12,
            "dispatch": "fixed_native_cli", "behavior_digest": behavior_digest,
            "candidate": candidate, "tasks": report_tasks,
            "proof_scope": "deterministic_fixture",
            "native_evidence_complete": decision_state == "passed",
            "complete": decision_state == "passed",
            "unresolved_operations": unresolved,
        }
        policy = {
            "schema": "sensei.manager.decision/1.0",
            "require_current": current is not None,
            "behavior_sha256": behavior_digest,
            "approvals": plan["approvals"],
        }
        decision = {
            "schema": policy["schema"], "workflow_id": plan["workflow_id"],
            "revision": report["revision"], "plan_sha256": sha(plan),
            "policy_sha256": sha(policy), "behavior_sha256": behavior_digest,
            "candidate_sha256": sha(candidate), "evidence_sha256": sha(report),
            "tasks": decision_tasks, "proof_scope": report["proof_scope"],
            "current_candidate": current, "decision": decision_state,
            "unresolved_operations": unresolved, "delivery_authorized": False,
        }
        return decision, report, plan, candidate

    def test_passing_common_subject_gate_projection(self):
        decision, report, plan, candidate = self._fixture(
            decision_state="passed", current={"status": "verified", "reason": None}
        )
        gate = gate_projection(decision, report, plan)
        assert_closed_gate(self, gate)
        self.assertEqual(gate["decision"], "passed")
        self.assertEqual(gate["obligations"], [])
        self.assertEqual(gate["candidate_sha256"], sha(candidate))
        self.assertEqual(gate["evidence_sha256"], sha(report))
        self.assertEqual(gate["policy_sha256"], decision["policy_sha256"])
        self.assertIs(gate["delivery_authorized"], False)

    def test_drift_and_failure_remain_blocked_with_obligations(self):
        decision, report, plan, _ = self._fixture(
            decision_state="blocked", current={"status": "not_verified", "reason": "qa_candidate_refused"}
        )
        gate = gate_projection(decision, report, plan)
        assert_closed_gate(self, gate)
        self.assertEqual(gate["decision"], "blocked")
        self.assertEqual(gate["obligations"], ["current_candidate", "qa"])
        self.assertIs(gate["delivery_authorized"], False)

    def test_refuses_tampered_gate_inputs(self):
        decision, report, plan, candidate = self._fixture(
            decision_state="passed", current={"status": "verified", "reason": None}
        )
        other_candidate = candidate | {"commit": "d" * 40}
        tampered_report = json.loads(canonical(report))
        tampered_report["tasks"][2]["receipt"]["candidate"] = other_candidate
        tampered_decision = json.loads(canonical(decision))
        tampered_decision["evidence_sha256"] = sha(tampered_report)
        tampered_decision["tasks"][2]["receipt_sha256"] = sha(tampered_report["tasks"][2]["receipt"])
        tampered_decision["tasks"][2]["subject_sha256"] = sha(other_candidate)

        for label, dec, rep in (
            ("delivery_authorized", decision | {"delivery_authorized": True}, report),
            ("policy_mismatch", decision | {"policy_sha256": "0" * 64}, report),
            ("evidence_mismatch", decision | {"evidence_sha256": "0" * 64}, report),
            ("plan_mismatch", decision | {"plan_sha256": "0" * 64}, report),
            ("unverified_current", decision | {"current_candidate": {"status": "not_verified", "reason": "drift"}}, report),
            ("split_candidate_subject", tampered_decision, tampered_report),
        ):
            with self.subTest(case=label), self.assertRaises(Refusal):
                gate_projection(dec, rep, plan)
