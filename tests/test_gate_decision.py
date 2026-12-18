"""Optional gate decision receipts through the operator CLI."""
import hashlib
import json
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import patch

from manager_sensei import decision
from manager_sensei.core import Journal
from test_native import CLI, pilot


def digest(document):
    raw = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


class GateDecisionTests(CLI):
    def test_decision_uses_the_entire_immutable_plan_even_before_work(self):
        plan = pilot(str(self.root), "a" * 40, baseline_id="before", verify_id="after")
        self.init(plan)
        before = self.cli("gate", expected=3)["data"]
        start = datetime.now(UTC)
        record = self.cli("gate", "--decision", expected=3)["data"]
        self.assertLessEqual(start, datetime.fromisoformat(record["evaluated_at"]))
        self.assertLessEqual(datetime.fromisoformat(record["evaluated_at"]), datetime.now(UTC))
        self.assertEqual(record["decision"], "blocked")
        self.assertEqual(record["plan_sha256"], digest(plan))
        self.assertEqual(record["evidence_sha256"], digest(before))
        self.assertIsNone(record["candidate_sha256"])
        self.assertEqual(record["revision"], before["revision"])
        self.assertEqual(record["proof_scope"], "deterministic_fixture")
        self.assertIsNone(record["current_candidate"])
        self.assertIs(record["delivery_authorized"], False)
        self.assertEqual([(item["task_id"], item["role"], item["purpose"], item["required_criteria"])
                          for item in record["tasks"]],
                         [(task["task_id"], task["role"], task["required_capabilities"][0], task["acceptance"])
                          for task in plan["tasks"]])
        self.assertEqual(record["tasks"][0]["state"], "ready")
        self.assertIn("dependency:before", record["tasks"][1]["reasons"])
        self.assertNotIn(str(self.root), json.dumps(record))
        again = self.cli("gate", "--decision", expected=3)["data"]
        for response in (record, again):
            del response["evaluated_at"]
        self.assertEqual(again, record)
        self.assertEqual(self.cli("report")["data"], before)

    def test_unknown_observation_is_an_outstanding_decision_without_native_proof(self):
        plan = pilot(str(self.root), "a" * 40)
        self.init(plan)
        receipt = {"schema": "sensei.manager.receipt/1.0", "workflow_id": plan["workflow_id"],
                   "task_id": "qualify", "handoff_operation_id": "first",
                   "component_run_ref": str(self.root / "private"),
                   "state": "needs_decision", "candidate": None, "effects": "unknown",
                   "criteria": {"sum": "failed"}, "artifacts": [], "reason": str(self.root),
                   "obligations": ["account for original " + str(self.root)]}
        doc = self.root / "observation.json"
        doc.write_text(json.dumps(receipt))
        self.cli("observe", "--receipt", doc, "--operation-id", "ack", "--expected-revision", 1)
        before = self.cli("events")
        decision = self.cli("gate", "--decision", "--require-current", expected=3)["data"]
        self.assertEqual(decision["decision"], "needs_decision")
        self.assertEqual(decision["current_candidate"],
                         {"status": "not_verified", "reason": "no_complete_native_candidate"})
        history = self.cli("gate", "--decision", expected=3)["data"]
        self.assertEqual(history["decision"], "needs_decision")
        self.assertIsNone(history["current_candidate"])
        self.assertEqual(decision["unresolved_operations"], [
            {"task_id": "qualify", "operation_id": "first", "action": "reconcile_existing_component; do_not_redispatch"}
        ])
        first = decision["tasks"][0]
        self.assertEqual(first["receipt_sha256"], digest(receipt))
        self.assertEqual(first["obligation_sha256"], [digest(receipt["obligations"][0])])
        self.assertEqual(first["effects"], "unknown")
        self.assertIsNone(first["native_operation_sha256"])
        self.assertEqual(decision["usage"], {"status": "not_aggregated", "tokens": None, "cost": None})
        self.assertNotIn(str(self.root), json.dumps(decision))
        self.assertEqual(self.cli("events"), before)

    def test_authority_or_freshness_change_requires_a_distinct_decision(self):
        plan = pilot(str(self.root), "a" * 40)
        self.init(plan)
        original = self.db
        first = self.cli("gate", "--decision", expected=3)["data"]
        current = self.cli("gate", "--decision", "--require-current", expected=3)["data"]
        plan["approvals"]["behavior"]["authority_ref"] = "fixture:second-decision"
        self.db = self.root / "second.db"
        self.init(plan)
        second = self.cli("gate", "--decision", expected=3)["data"]
        self.assertEqual(len({row["policy_sha256"] for row in (first, current, second)}), 3)
        self.assertEqual(len({row["evidence_sha256"] for row in (first, current, second)}), 1)
        self.assertNotEqual(first["plan_sha256"], second["plan_sha256"])
        self.db = original
        self.assertEqual(self.cli("gate", "--decision", expected=3)["data"]["plan_sha256"], first["plan_sha256"])
        self.cli("gate", "--decision", "--task-id", "review", expected=2)
        self.db = self.root / "operator.db"
        path = self.root / "operator.json"
        path.write_text(json.dumps(plan))
        self.cli("init", "--plan", path, "--operation-id", "init")
        self.assertEqual(self.cli("gate", "--decision", expected=3)["error"]["code"], "native_plan_required")

    def test_current_check_uses_the_captured_report_and_refuses_an_incomplete_probe(self):
        self.init(pilot(str(self.root), "a" * 40))
        with closing(Journal(self.db)) as journal:
            report = journal.report()
            with patch.object(journal, "report", side_effect=AssertionError("Repeated initial read")):
                data, code = decision.decide(journal, require_current=True)
            self.assertEqual((code, data["current_candidate"]["reason"]), (3, "no_complete_native_candidate"))
            for reply in (None, report, report | {"current_candidate": {}},
                          report | {"current_candidate": {"status": "verified", "reason": "inconsistent"}}):
                with self.subTest(reply=type(reply)), patch.object(decision, "current_gate", return_value=(reply, 0)):
                    data, code = decision.decide(journal, require_current=True)
                    self.assertEqual(code, 3)
                    self.assertEqual(data["current_candidate"], {"status": "not_verified", "reason": "no_current_check"})
            changed = report | {"revision": report["revision"] + 1,
                                "current_candidate": {"status": "verified", "reason": None}}
            with patch.object(decision, "current_gate", return_value=(changed, 0)):
                data, code = decision.decide(journal, require_current=True)
                self.assertEqual((code, data["current_candidate"]["reason"]), (3, "workflow_changed"))
                self.assertEqual(data["evidence_sha256"], digest(report))
                self.assertIn("current_candidate", changed)
