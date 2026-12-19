"""Exercise the decision on the original installed transfer with an open Code run."""
from contextlib import closing
import json
import os
import signal
from pathlib import Path
from unittest.mock import patch

from manager_sensei import qa_adapter
from manager_sensei.core import Journal, Refusal
from manager_sensei.native import dispatch
from qualify_transfer import TransferFixture
from test_native import save, sha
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

    def test_frozen_qa_decision_does_not_expand_the_baseline_check_set(self):
        self.prepare()
        first = self.dispatch("implement", self.settings)["data"]
        original = self.cli("events")
        frozen = json.loads(Path(self.qa["plan"]).read_bytes())
        spec = frozen["spec"]
        check, = spec["checks"]
        # A second check can use the same interpreter and fixture, producing
        # an identical candidate digest without being in the baseline plan.
        for required in (True, False):
            with self.subTest(required=required):
                tag = "required" if required else "optional"
                path = self.root / (tag + "-plan.json")
                added = check | {"id": "additional", "required": required}
                request = self.root / (tag + "-spec.json")
                self.call(["qa-sensei", "plan", "--spec", save(request, spec | {"checks": [check, added]}),
                           "--out", path])
                manifest = self.root / (tag + "-candidate.json")
                self.call(["qa-sensei", "candidate", "--plan", path, "--base-commit", self.base, "--out", manifest])
                self.assertEqual(json.loads(manifest.read_bytes()), self.candidate)
                changed = self.qa | {"plan": str(path), "plan_sha256": sha(path.read_bytes())}
                if required:
                    refused = self.dispatch("qa", changed, expected=3)
                else:
                    refused = self.cli("submit", "--task-id", "qa", "--task-revision", 1,
                                       "--handoff-operation-id", "op-qa", "--command-id", "submit-qa",
                                       "--expected-revision", first["revision"],
                                       "--input", save(self.root / "settings.json", changed), expected=3)
                self.assertEqual(refused["error"]["code"], "qa_oracle_changed")
                self.assertEqual(self.cli("events"), original)
                self.assertEqual(self.cli("status")["data"], first)
                self.assertFalse((self.repo / self.observation_log).exists())
        for field in ("environment", "executable", "timeout"):
            with self.subTest(field=field):
                altered = json.loads(Path(self.qa["plan"]).read_bytes())
                if field == "environment":
                    altered["environment"]["git_sha256"] = "a" * 64
                elif field == "executable":
                    altered["checks"][0]["executable"]["sha256"] = "b" * 64
                else:
                    altered["spec"]["checks"][0]["timeout_seconds"] += 1
                path = self.root / "altered.json"
                save(path, altered)
                changed = self.qa | {"plan": str(path), "plan_sha256": sha(path.read_bytes())}
                self.assertEqual(self.dispatch("qa", changed, expected=3)["error"]["code"], "qa_oracle_changed")
        self.assertEqual(self.cli("events"), original)
        self.assertEqual(self.cli("status")["data"], first)
        self.assertFalse((self.repo / self.observation_log).exists())
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(sum(t == "qa-sensei" and a[0] == "run" for t, a in calls), 1)
        self.assertEqual(self.task(self.dispatch("qa", self.qa)["data"], "qa")["state"], "passed")
        self.assertEqual((self.repo / self.observation_log).read_text(), "5\n")

    def test_missing_baseline_after_candidate_selection_holds_the_original_qa_attempt(self):
        self.prepare()
        first = self.dispatch("implement", self.settings)["data"]
        probes = []
        failures = []
        invoke = qa_adapter.invoke

        def witness(tool, args, cwd, **bounds):
            result = invoke(tool, args, cwd, **bounds)
            probes.append(args[0])
            return result

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            read = journal.artifact

            def unavailable(key):
                if (key == self.baseline["plan_sha256"] and "candidate" in probes
                        and "run" not in probes and not failures):
                    failures.append(key)
                    raise Refusal("native_evidence", "Baseline unavailable.", 3)
                return read(key)

            with patch.object(qa_adapter, "invoke", side_effect=witness), patch.object(
                journal, "artifact", side_effect=unavailable
            ):
                report = dispatch(journal, "qa", "op-qa", first["revision"], self.qa)
        self.assertNotIn("run", probes)
        self.assertEqual(failures, [self.baseline["plan_sha256"]])
        self.assertEqual(report["handoffs_used"], first["handoffs_used"] + 1)
        row = self.task(report, "qa")
        self.assertEqual((row["state"], row["attempts"]), ("blocked", 1))
        self.assertEqual(row["receipt"]["effects"], "unknown")
        recovered = self.cli("resume")["data"]
        self.assertEqual(self.task(recovered, "qa")["attempts"], 1)
        self.assertEqual(self.task(recovered, "qa")["state"], "blocked")
        self.assertFalse((self.repo / self.observation_log).exists())

    def freeze_candidate_outcome(self, status):
        # Freeze the same checker for baseline and candidate before either runs.
        source = self.repo / "check_sum.py"
        self.assertEqual(source.read_text().count("'status':'passed'"), 1)
        source.write_text(source.read_text().replace(
            "'status':'passed'", f"'status': ({status!r} if value == 5 else 'passed')"))
        self.git("commit", "-qam", f"Freeze the {status} candidate observation")
        self.base = self.git("rev-parse", "HEAD")
        return source

    def test_original_review_settles_code_with_candidate_qa_already_incomplete(self):
        self.start()
        self.freeze_candidate_outcome("skipped")
        self.propose()
        self.dispatch("implement", self.settings)
        read = ("manager-handoff", "read", "--run-id", self.run)
        frozen = self.code(*read)["data"]
        self.assertEqual(frozen["state"], "candidate_observed")
        self.assertIs(frozen["independently_accepted"], False)
        self.assertEqual(frozen["candidate"], self.candidate)
        self.assertEqual(frozen["binding"]["operation_id"], "op-implement")

        # QA finishes first. Its hold belongs to QA even if Code later accepts the candidate.
        checked = self.dispatch("qa", self.qa)["data"]
        held = self.task(checked, "qa")
        self.assertEqual((held["state"], held["attempts"]), ("blocked", 1))
        self.assertEqual(json.loads(self.read_qa_export(checked, "qa", self.path))["verdict"], "incomplete")
        reviewed = self.dispatch("review", self.review)["data"]
        review_task = self.task(reviewed, "review")
        self.assertEqual((review_task["state"], review_task["attempts"]), ("passed", 1))
        review = review_task["receipt"]
        self.assertEqual(review["state"], "passed")
        self.assertEqual(review["candidate"], self.candidate)
        self.assertEqual(self.code(*read)["data"], frozen)
        kinds = {"result": "assessment", "outcome": "native_receipt", "typed": "typed_evidence"}
        self.assertCountEqual([a["kind"] for a in review["artifacts"]], kinds.values())
        originals = {a["kind"]: Path(a["path"]).read_bytes() for a in review["artifacts"]}

        report = self.cli("resume")["data"]
        accepted = self.code(*read)["data"]
        self.assertEqual((accepted["state"], accepted["run_id"]), ("accepted", self.run))
        self.assertIs(accepted["independently_accepted"], True)
        self.assertIsNone(accepted["publication"])
        self.assertEqual(accepted["native_app_approval"], "not_observed")
        self.assertEqual(accepted["binding"], frozen["binding"])
        self.assertEqual(accepted["frozen_sha256"], digest(frozen))
        imported = accepted["review"]
        self.assertEqual(imported["task_id"], review["task_id"])
        self.assertEqual(imported["attempt_id"], review_task["native_operation"]["attempt_id"])
        self.assertEqual((imported["operation_id"], imported["receipt_sha256"]),
                         (review["handoff_operation_id"], digest(review)))
        self.assertEqual(self.task(report, "implement")["state"], "passed")
        self.assertEqual(self.task(report, "qa"), held)
        self.assertEqual(self.task(report, "continuity")["state"], "blocked")
        self.assertEqual(self.cli("resume")["data"], report)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(sum(t == "review-sensei" and "--outcome" in a for t, a in calls), 1)
        self.assertEqual(sum(t == "qa-sensei" and a[0] == "run" for t, a in calls), 2)
        self.assertEqual(self.provider_calls.read_text().splitlines(), [self.settings["admission"]["request_digest"]])

        # Move only this test's temporary checkout and runs. Keep the journal and Code state available.
        self.manager = ["manager-sensei"]
        self.repo.rename(self.root / "source-offline")
        self.db.with_name(self.db.name + ".runs").rename(self.root / "runs-offline")
        events = self.cli("events")["data"]["events"]
        captures = [e for e in events if e["kind"] == "native_capture.v2"]
        self.assertEqual(len(captures), 1, "Expected one retained Review capture after both resumes")
        capture = captures[0]
        self.assertEqual(capture["payload"]["operation"], imported["operation_id"])
        self.assertEqual(imported["capture"], capture["payload"]["result"] | {"revision": capture["seq"]})
        for name, kind in kinds.items():
            key = imported["capture"][name]
            self.assertEqual(key, sha(originals[kind]))
            target = self.root / (name + ".json")
            self.cli("export-artifact", "--sha256", key, "--output", target)
            self.assertEqual(target.read_bytes(), originals[kind])
        self.assertEqual(self.code(*read)["data"], accepted)
        decision = self.cli("gate", "--decision", expected=3)["data"]
        self.assertEqual(decision["decision"], "blocked")
        self.assertIs(decision["delivery_authorized"], False)
        qa = self.task(decision, "qa")
        self.assertEqual(qa["receipt_sha256"], digest(held["receipt"]))
        self.assertEqual((qa["outcomes"], qa["effects"]), ({"sum": "skipped"}, "unknown"))
        self.assertIs(qa["verified_failure"], False)
        pending = [(o["task_id"], o["operation_id"]) for o in decision["unresolved_operations"]]
        self.assertEqual(pending, [("qa", "op-qa")])
        self.assertEqual(self.cli("events")["data"]["events"], events)

    def test_skipped_candidate_check_stays_incomplete_on_journal_replay(self):
        self.start()
        self.manager = ["manager-sensei"]  # Use the installed launcher directly.
        self.freeze_candidate_outcome("skipped")
        self.propose()
        self.dispatch("implement", self.settings)
        self.dispatch("review", self.review)
        ready = self.cli("resume")["data"]
        for task_id in ("qualify", "implement", "review"):
            self.assertEqual(self.task(ready, task_id)["state"], "passed")

        report = self.dispatch("qa", self.qa)["data"]
        qa = self.task(report, "qa")
        self.assertEqual((qa["state"], qa["attempts"]), ("blocked", 1))
        self.assertEqual(self.task(report, "continuity")["state"], "blocked")
        original_gate = self.call(["qa-sensei", "gate", "--bundle", qa["receipt"]["component_run_ref"]], expected=2)
        self.assertEqual(json.loads(original_gate)["verdict"], "incomplete")
        original = self.read_qa_export(report, "qa", self.path)
        check, = json.loads(original)["checks"]
        self.assertEqual((check["execution"], check["outcome"]), ("completed", "skipped"))
        events = self.cli("events")
        self.assertEqual(self.cli("resume")["data"], report)
        decision = self.cli("gate", "--decision", "--require-current", expected=3)["data"]
        self.assertEqual(decision["decision"], "blocked")
        self.assertIs(decision["delivery_authorized"], False)
        row = self.task(decision, "qa")
        self.assertEqual(row["outcomes"], {"sum": "skipped"})
        self.assertEqual(row["effects"], "unknown")
        self.assertIs(row["verified_failure"], False)
        pending, = decision["unresolved_operations"]
        self.assertEqual((pending["task_id"], pending["operation_id"]), ("qa", "op-qa"))

        offline = self.root / "source-offline"
        self.repo.rename(offline)
        self.db.with_name(self.db.name + ".runs").rename(self.root / "runs-offline")
        bundle = self.assert_journal_qa("qa", self.qa, self.candidate, original, entry_count=4,
                                        task_state="blocked", verdict="incomplete")
        # The recorded gate names the original bundle. A new gate names the restored one.
        gate_ref, = [a for a in qa["receipt"]["artifacts"] if a["kind"] == "qa_gate"]
        retained = self.root / "original-gate.json"
        self.cli("export-artifact", "--sha256", gate_ref["sha256"], "--output", retained)
        self.assertEqual(retained.read_bytes(), original_gate)
        native, = json.loads((bundle / "receipt.json").read_bytes())["checks"]
        self.assertEqual((native["exit_code"], native["reported_status"], native["required"]), (0, "skipped", True))
        self.assertEqual(native["observed"], native["expected"])
        replay = json.loads(self.call(["qa-sensei", "report", "--bundle", bundle]))
        self.assertEqual((replay["execution_status"], replay["evidence_integrity"], replay["verdict"]),
                         ("completed", "passed", "incomplete"))
        self.assertEqual(self.cli("gate", expected=3)["data"], report)
        self.assertEqual(self.cli("events"), events)
        self.assertEqual((offline / self.observation_log).read_text(), "5\n")

    def test_explicit_zero_exit_qa_failure_survives_reply_loss_and_missing_review(self):
        self.start()
        source = self.freeze_candidate_outcome("failed")
        oracle = sha(source.read_bytes())
        self.propose()
        self.dispatch("implement", self.settings)
        self.env["PILOT_REVIEW_FAULT"] = "missing-typed"
        held = self.dispatch("review", self.review)["data"]
        self.env.pop("PILOT_REVIEW_FAULT")
        self.assertEqual(self.task(held, "review")["state"], "blocked")

        args = ("submit", "--task-id", "qa", "--task-revision", "1", "--command-id", "submit-qa",
                "--handoff-operation-id", "op-qa", "--expected-revision", str(held["revision"]),
                "--input", save(self.root / "qa-request.json", self.qa))
        self.env["PILOT_LOSE_ACK"] = "qa-sensei"
        self.call([*self.manager, *args, "--db", self.db], expected=-signal.SIGKILL)
        self.env.pop("PILOT_LOSE_ACK")
        ack = self.cli(*args)
        report = self.cli("resume")["data"]
        qa = self.task(report, "qa")
        self.assertEqual((qa["state"], qa["attempts"]), ("failed", 1))
        self.assertEqual(qa["receipt"]["candidate"], self.candidate)
        refs = {r["kind"]: r["sha256"] for r in qa["receipt"]["artifacts"]}
        with closing(Journal(self.db)) as journal:
            native, = json.loads(journal.artifact(refs["native_receipt"]))["checks"]
            export = journal.artifact(refs["qa_export"])
            self.assertTrue(journal.artifact(refs["qa_complete_marker"]))
        self.assertEqual((native["exit_code"], native["reported_status"], native["reason"]),
                         (0, "failed", "reported_failed"))
        self.assertEqual(native["expected"], native["observed"])
        self.assertEqual(native["observed"], {"sum": 5})
        self.assertEqual(export, self.read_qa_export(report, "qa", self.path))
        self.assertEqual(json.loads(export)["verdict"], "failed")
        decision = self.cli("gate", "--decision", "--require-current", expected=3)["data"]
        self.assertEqual(decision["decision"], "failed")
        self.assertTrue(self.task(decision, "qa")["verified_failure"])
        self.assertEqual({x["task_id"] for x in decision["unresolved_operations"]}, {"implement", "review"})
        self.assertFalse(decision["delivery_authorized"])
        self.assertEqual(self.cli(*args), ack)
        self.assertEqual(self.cli("resume")["data"], report)
        self.assertEqual(sha(source.read_bytes()), oracle)
        self.assertEqual((self.root / "baseline-observations").read_text(), "-1\n")
        self.assertEqual((self.repo / self.observation_log).read_text(), "5\n")
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(sum(t == "qa-sensei" and a[0] == "run" for t, a in calls), 2)
        self.assertEqual(sum(t == "review-sensei" and "--outcome" in a for t, a in calls), 1)
        self.assertEqual(self.provider_calls.read_text().splitlines(), [self.settings["admission"]["request_digest"]])
