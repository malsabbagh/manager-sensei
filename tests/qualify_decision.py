"""Exercise the decision on the original installed transfer with an open Code run."""
import json
from pathlib import Path

from qualify_transfer import TransferFixture
from test_gate_decision import digest


class InstalledDecision(TransferFixture):
    def test_zero_exit_failure_and_unresolved_code_are_both_retained(self):
        self.start()
        (self.repo / "check.py").write_text("from arithmetic import add\nassert add(1, 4) == 5\n")
        self.git("commit", "-qam", "Separate developer example from independent oracle")
        self.base = self.git("rev-parse", "HEAD")
        self.propose(task="Exercise the developer-only example.",
                     postimage="def add(a, b):\n    return b + 1\n",
                     patch_sha="7cdaa0c08aa6e340d02b260603002c0ce4290c86e8b68e52a8152790b5463c8d")
        frozen = self.dispatch("implement", self.settings)["data"]
        self.assertEqual(self.task(frozen, "implement")["next_action"], "awaiting_independent_review")
        self.assertEqual(self.cli("gate", "--decision", expected=3)["data"]["decision"], "blocked")
        failed = self.dispatch("qa", self.qa)["data"]
        checked = self.task(failed, "qa")
        self.assertEqual(checked["state"], "failed")
        check, = json.loads(self.read_qa_export(failed, "qa", self.path))["checks"]
        self.assertEqual((check["id"], check["observed"]), ("sum", {"sum": 4}))
        bundle = Path(checked["receipt"]["component_run_ref"])
        native, = json.loads((bundle / "receipt.json").read_bytes())["checks"]
        self.assertEqual((native["exit_code"], native["status"]), (0, "failed"))
        history = self.cli("events")
        calls = self.calls.read_bytes(), self.provider_calls.read_bytes()
        for flags in ([], ["--require-current"]):
            decision = self.cli("gate", "--decision", *flags, expected=3)["data"]
            self.assertEqual(decision["decision"], "failed")
            self.assertEqual(decision["candidate_sha256"], digest(self.candidate))
            qa = self.task(decision, "qa")
            self.assertEqual(qa["outcomes"], {"sum": "failed"})
            self.assertEqual(qa["receipt_sha256"], digest(checked["receipt"]))
            self.assertEqual(qa["native_operation_sha256"], digest(checked["native_operation"]))
            self.assertEqual(decision["unresolved_operations"], [
                {"operation_id": "op-implement", "task_id": "implement", "action": "awaiting_independent_review"}
            ])
            self.assertIs(decision["delivery_authorized"], False)
        self.assertEqual(self.cli("events"), history)
        self.assertEqual((self.calls.read_bytes(), self.provider_calls.read_bytes()), calls)

    def test_complete_gate_binds_every_role_and_refuses_new_checkout_drift(self):
        self.prepare()
        self.dispatch("implement", self.settings)
        self.dispatch("review", self.review)
        self.cli("resume")
        self.dispatch("qa", self.qa)
        self.dispatch("continuity", {})
        report = self.cli("gate")["data"]
        plan = json.loads((self.root / "workflow.json").read_bytes())
        log = self.cli("events")
        accepted = self.cli("gate", "--require-current", "--decision")["data"]
        self.assertEqual(accepted["decision"], "passed")
        self.assertEqual(accepted["current_candidate"], {"status": "verified", "reason": None})
        self.assertIs(accepted["delivery_authorized"], False)
        self.assertEqual(accepted["evidence_sha256"], digest(report))
        self.assertEqual(accepted["plan_sha256"], digest(plan))
        behavior = digest({k: v for k, v in plan.items() if k != "approvals"})
        self.assertEqual(accepted["behavior_sha256"], behavior)
        self.assertEqual(accepted["policy_sha256"], digest({
            "schema": "sensei.manager.decision/1.0", "behavior_sha256": behavior,
            "approvals": plan["approvals"], "require_current": True,
        }))
        self.assertEqual(accepted["unresolved_operations"], [])
        for task in plan["tasks"]:
            item = self.task(accepted, task["task_id"])
            self.assertEqual(item["task_revision"], 1)
            self.assertEqual(item["required_criteria"], task["acceptance"])
            route = plan["routes"][task["role"]]
            self.assertEqual(item["profile_sha256"], digest(route))
            self.assertEqual(item["expected_producer"], route["profile_ref"].split(":")[1])
            self.assertEqual(item["outcomes"], dict.fromkeys(task["acceptance"], "passed"))
            receipt = self.task(report, task["task_id"])["receipt"]
            self.assertEqual(item["receipt_sha256"], digest(receipt))
            self.assertEqual(item["subject_sha256"], digest(receipt["candidate"]))
        self.assertNotEqual(self.task(accepted, "qualify")["subject_sha256"], accepted["candidate_sha256"])
        self.assertNotIn(str(self.root), json.dumps(accepted))
        calls = self.provider_calls.read_bytes()
        (self.repo / "unexpected").write_text("unexpected input\n")
        drift = self.cli("gate", "--decision", "--require-current", expected=3)["data"]
        self.assertEqual(drift["decision"], "blocked")
        self.assertEqual(drift["current_candidate"]["reason"], "qa_candidate_refused")
        self.assertEqual(drift["evidence_sha256"], digest(report))
        self.repo.rename(self.root / "offline")
        missing = self.cli("gate", "--decision", "--require-current", expected=3)["data"]
        self.assertEqual(missing["decision"], "blocked")
        self.assertEqual(missing["current_candidate"]["reason"], "checkout_unavailable")
        self.assertEqual(missing["evidence_sha256"], digest(report))
        self.assertEqual(self.cli("gate", "--decision")["data"]["decision"], "passed")
        self.assertEqual(self.cli("events"), log)
        self.assertEqual(self.provider_calls.read_bytes(), calls)
