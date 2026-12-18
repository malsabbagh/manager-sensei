"""Manual decision drill with installed CLIs. No new Manager authority or retry path."""
from contextlib import closing
import json

from manager_sensei.core import Journal, sha
from qualify_transfer import TransferFixture


class Remediation(TransferFixture):
    def parent(self, report, task_id, criterion):
        task = self.task(report, task_id)
        receipt = task["receipt"]
        return {"workflow": report["workflow_id"], "revision": report["revision"],
                "report_sha256": sha(report), "candidate": report["candidate"],
                "task": task_id, "attempt": task["native_operation"]["attempt_id"],
                "operation": receipt["handoff_operation_id"], "decision": task["state"],
                "reason": receipt["reason"], "criterion": criterion, "receipt_sha256": sha(receipt),
                "native": {a["kind"]: a["sha256"] for a in receipt["artifacts"]},
                "pending": report["unresolved_operations"], "charged": report["handoffs_used"]}

    @staticmethod
    def correction(parent):
        return {"parent": parent, "workflow": "addition-repair", "task": "implement",
                "scope": "arithmetic.py", "policy": "fixture", "handoffs": 5,
                "owner": "fixture:owner", "correction": "Compute the sum using both inputs."}

    def reserve(self, decision, *, scope="arithmetic.py", policy="fixture", available=9):
        # Test-only stand-in for one operator's durable, exclusive decision log.
        original = self.cli("gate", expected=3)["data"]
        parent = decision["parent"]
        if (original["unresolved_operations"] or self.task(original, "qa")["state"] != "failed"):
            return "hold"
        receipt = self.task(original, "qa")["receipt"]
        export, = [item["sha256"] for item in receipt["artifacts"] if item["kind"] == "qa_export"]
        with closing(Journal(self.db)) as journal:
            check, = json.loads(journal.artifact(export))["checks"]
        if (parent != self.parent(original, "qa", check)
                or decision != self.correction(parent)
                or scope != decision["scope"] or policy != decision["policy"]
                or available - original["handoffs_used"] < decision["handoffs"]):
            return "hold"
        record = self.db.with_name("one-correction.json")
        try:
            with record.open("x") as log:
                json.dump(decision, log)
        except FileExistsError:
            try:
                return "read" if json.loads(record.read_bytes()) == decision else "hold"
            except (ValueError, OSError):
                return "hold"
        return "reserved"

    def counts(self):
        calls = []
        for index, line in enumerate(self.calls.read_text().splitlines(), 1):
            try:
                record = json.loads(line)
            except ValueError:
                self.fail(f"Invalid CLI call JSON at line {index}")
            if (not isinstance(record, list) or len(record) != 2
                    or record[0] not in ("code-sensei", "review-sensei", "qa-sensei")
                    or not isinstance(record[1], list) or not all(isinstance(arg, str) for arg in record[1])):
                self.fail(f"Invalid CLI call record at line {index}")
            calls.append(record)
        return (len(self.provider_calls.read_text().splitlines()),
                sum(name == "review-sensei" and "--outcome" in args for name, args in calls),
                sum(name == "qa-sensei" and args[:1] == ["run"] for name, args in calls))

    def test_counts_ignore_empty_arguments_and_refuse_damaged_logs(self):
        self.calls = self.root / "calls.jsonl"
        self.provider_calls = self.root / "provider-calls"
        self.provider_calls.touch()
        self.calls.write_text('["qa-sensei", []]\n["qa-sensei", ["run"]]\n')
        self.assertEqual(self.counts(), (0, 0, 1))
        for bad in ("invalid", "[]", '["qa-sensei", "run"]'):
            self.calls.write_text('["code-sensei", ["--version"]]\n' + bad)
            with self.subTest(record=bad), self.assertRaisesRegex(AssertionError, "Invalid CLI call .*line 2"):
                self.counts()

    def test_verified_review_finding_holds_the_original_candidate(self):
        self.prepare(finding=True)
        self.dispatch("implement", self.settings)
        report = self.dispatch("review", self.review)["data"]
        with closing(Journal(self.db)) as journal:
            capture = journal.operation("capture." + sha("op-review"), kind="native_capture.v2")
            typed = json.loads(journal.artifact(capture["typed"]))
        self.assertEqual(capture["exit_code"], 1)
        finding, = typed["stage_output"]["candidates"]
        decision, = typed["verification"]["decisions"]
        self.assertEqual((finding["severity"], decision["disposition"]), ("high", "confirmed"))
        self.assertTrue(decision["actionable"] and decision["evidence_valid"])
        parent = self.parent(report, "review", {"finding": sha(finding), "capture": capture})
        self.assertEqual({op["task_id"] for op in parent["pending"]}, {"review", "implement"})
        self.assertEqual(self.reserve(self.correction(parent)), "hold")
        self.assertEqual(self.cli("resume")["data"], report)
        self.assertEqual(self.cli("gate", expected=3)["data"], report)
        self.assertEqual((parent["charged"], self.counts()), (3, (1, 1, 1)))

    def test_failed_behavior_gets_one_linked_correction(self):
        self.start()
        # Freeze a developer example distinct from QA's 2 + 3, before any run.
        (self.repo / "check.py").write_text("from arithmetic import add\nassert add(1, 4) == 5\n")
        self.git("commit", "-qam", "Separate developer example from independent oracle")
        self.base = self.git("rev-parse", "HEAD")
        oracle = (self.repo / "check_sum.py").read_bytes()
        self.propose(task="Exercise the developer-only example.",
                     postimage="def add(a, b):\n    return b + 1\n",
                     patch_sha="7cdaa0c08aa6e340d02b260603002c0ce4290c86e8b68e52a8152790b5463c8d")
        self.dispatch("implement", self.settings)
        self.dispatch("review", self.review)
        self.cli("resume")
        failed = self.dispatch("qa", self.qa)["data"]
        self.assertEqual(self.task(failed, "review")["state"], "passed")
        self.assertEqual(self.task(failed, "qa")["state"], "failed")
        check, = json.loads(self.read_qa_export(failed, "qa", self.path))["checks"]
        self.assertEqual((check["id"], check["expected"], check["observed"]),
                         ("sum", {"sum": 5}, {"sum": 4}))
        parent = self.parent(failed, "qa", check)
        self.assertEqual((parent["charged"], parent["pending"]), (4, []))
        decision = self.correction(parent)
        for changed in ({"scope": "check_sum.py"}, {"policy": "live"}, {"available": 8}):
            with self.subTest(change=changed):
                self.assertEqual(self.reserve(decision, **changed), "hold")
        altered = parent | {"criterion": check | {"observed": {"sum": 5}}}
        self.assertEqual(self.reserve(self.correction(altered)), "hold")
        self.assertEqual(self.reserve(decision | {"owner": "other"}), "hold")
        self.assertEqual(self.reserve(decision | {"handoffs": 1}), "hold")
        self.assertEqual(self.reserve(decision), "reserved")
        # Simulate a lost reservation response. A duplicate may only read it.
        self.assertEqual(self.reserve(decision), "read")
        self.assertEqual(self.reserve(decision | {"workflow": "other"}), "hold")
        self.assertEqual(self.counts(), (1, 1, 2))

        old_db, old_run, old_review = self.db, self.run, self.review
        (self.repo / ".qa-observations").rename(self.root / "failed-observations")
        self.root = self.root / decision["workflow"]
        self.root.mkdir()
        self.db = self.root / "journal.db"
        self.base = parent["candidate"]["commit"]
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        link = sha(decision)
        self.propose(task=decision["correction"], workflow_id=decision["workflow"], baseline="4",
                     command_id="repair-" + link, authority="fixture:owner/" + link,
                     patch_sha="aa0aeaee0fd18410672ff312f39ad1603807ff3177633919542c894d1545a454")
        self.assertNotEqual(self.run, old_run)
        # Discard the acknowledgement and recover the preexisting observation.
        self.dispatch("implement", self.settings)
        frozen = self.cli("resume")["data"]
        self.assertEqual(frozen["candidate"]["base_commit"], parent["candidate"]["commit"])
        self.assertNotEqual(frozen["candidate"], parent["candidate"])
        self.assertEqual(self.task(frozen, "review")["state"], "ready")
        self.assertEqual(self.dispatch("implement", self.settings)["data"], frozen)
        self.assertEqual(self.cli("gate", expected=3)["data"], frozen)
        self.assertEqual(self.review["config_sha256"], old_review["config_sha256"])
        self.dispatch("review", self.review)
        self.cli("resume")
        self.dispatch("qa", self.qa)
        self.dispatch("continuity", {})
        final = self.cli("gate", "--require-current")["data"]
        self.assertEqual(final.pop("current_candidate"), {"status": "verified", "reason": None})
        self.assertEqual(self.cli("resume")["data"], final)
        self.assertEqual(final["proof_scope"], "deterministic_fixture")
        self.assertTrue(final["native_evidence_complete"])
        self.assertEqual(parent["charged"] + final["handoffs_used"], 9)
        self.assertEqual((self.repo / "check_sum.py").read_bytes(), oracle)
        for task_id in ("review", "qa"):
            self.assertEqual(self.task(final, task_id)["receipt"]["candidate"], self.candidate)
        self.db = old_db
        self.assertEqual(self.cli("gate", expected=3)["data"], failed)
        self.assertEqual(self.reserve(decision), "read")
        self.assertEqual(self.counts(), (2, 2, 4))
