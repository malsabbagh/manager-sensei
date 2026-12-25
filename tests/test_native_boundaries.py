"""Benign contract and concurrency controls for the fixed CLI handoffs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import os
import sys
from threading import Barrier, current_thread
from unittest.mock import Mock, patch

from manager_sensei import code_adapter, continuity, qa_adapter
from manager_sensei.core import Journal, Refusal, behavior_digest, canonical, sha, validate, validate_native_plan
from manager_sensei.native import Evidence, collect, digest, file_digest, invoke, read
from manager_sensei.review_adapter import inventory
from test_native import CLI, pilot, save


class ContractTests(CLI):
    def test_fixed_plan_refuses_missing_routes_and_unproved_criteria(self):
        valid = pilot(str(self.root), "a" * 40)
        for edit, expected in (
            (lambda p: p["routes"].pop("review"), "invalid_contract"),
            (lambda p: p["routes"]["qa"].pop("profile_ref"), "invalid_contract"),
            (lambda p: p["tasks"][-1].update(acceptance=["sum"]), "uncovered_criterion"),
            (lambda p: p["tasks"][2].update(acceptance=["continuity"]), "unsupported_native_plan"),
            (lambda p: p["tasks"][-1].update(mandatory=False), "uncovered_criterion"),
            (lambda p: p["routes"]["review"].update(profile_ref="cli:unselected"), "unsupported_adapter"),
        ):
            plan = deepcopy(valid)
            plan["approvals"] = {"behavior": None, "implementation": None}
            edit(plan)
            with self.subTest(expected=expected), self.assertRaises(Refusal) as refused:
                validate_native_plan(plan)
            self.assertEqual(refused.exception.code, expected)

    def test_keyed_fixture_requires_an_approved_admission_and_the_typed_route(self):
        from manager_sensei.core import KEYED_CODE_PROFILE, TYPED_REVIEW_PROFILE, build_plan
        plan = pilot(str(self.root), "a" * 40)
        request = {k: plan[k] for k in ("workflow_id", "source", "behavior", "routes", "limits")}
        request.update(schema="sensei.manager.request/1.0", write_paths=["arithmetic.py"])
        request["routes"]["code"]["profile_ref"] = KEYED_CODE_PROFILE
        with self.assertRaises(Refusal):
            build_plan(request, native=True)
        request["code_admission_sha256"] = "b" * 64
        with self.assertRaises(Refusal):
            build_plan(request, native=True)
        request["routes"]["review"]["profile_ref"] = TYPED_REVIEW_PROFILE
        result = build_plan(request, native=True)
        self.assertIn("code-admission:" + "b" * 64, result["tasks"][1]["inputs"])
        self.assertIn("code_freeze", result["tasks"][1]["required_evidence"])
        self.assertIn("typed_evidence", result["tasks"][2]["required_evidence"])
        for bad in (None, True, "", "b" * 63, "g" * 64):
            with self.subTest(bad=bad), self.assertRaises(Refusal):
                build_plan(request | {"code_admission_sha256": bad}, native=True)
        result["tasks"][1]["inputs"].append("code-admission:" + "c" * 64)
        with self.assertRaises(Refusal):
            validate_native_plan(result)
        request["routes"]["code"]["profile_ref"] = "cli:code-sensei"
        with self.assertRaises(Refusal):
            build_plan(request, native=True)

    def _retired_plan(self):
        plan = pilot(str(self.root), "a" * 40)
        plan["routes"]["code"]["profile_ref"] = "cli:taskalong"
        for approval in plan["approvals"].values():
            approval["digest"] = behavior_digest(plan)
        return plan

    def test_in_flight_retired_native_code_route_refuses_before_resume_or_mutation(self):
        plan = self._retired_plan()
        # Seed a historical native journal through the same transaction and
        # reservation code, before the Code Sensei-only route check existed.
        with (closing(Journal(self.db, create=True)) as journal,
              patch("manager_sensei.core.validate_native_plan", side_effect=validate),
              patch("manager_sensei.core._require_current_native_code_route")):
            journal.init(plan, "init", native=True)
            handoff, _ = journal.dispatch_intent("qualify", "prior-qa", 1, {}, lambda _h: {
                "component": "qa-sensei", "run_ref": "prior-run", "settings": {}, "created_at": "fixture",
            })
            evidence = Evidence(handoff)
            retained = b"original QA observation\n"
            evidence.add("qa_export", retained, self.root / "prior-qa.json")
            receipt = evidence.receipt("blocked", "Original run needs reconciliation.", effects="unknown")
            recorded = journal.record(receipt, "prior-observation", 2, native_blobs=evidence.blobs)
        before = self.db.read_bytes()
        # The operation ledger can acknowledge the exact original payload
        # without preparing a component or interpreting the old plan.
        with closing(Journal(self.db)) as journal:
            prepare = Mock(side_effect=AssertionError("replay must never prepare a component"))
            replay, launch = journal.dispatch_intent("qualify", "prior-qa", 1, {}, prepare)
            self.assertEqual(replay, handoff)
            self.assertFalse(launch)
            self.assertEqual(journal.record(receipt, "prior-observation", 2, native_blobs={}), recorded)
            with self.assertRaises(Refusal) as conflict:
                journal.dispatch_intent("qualify", "prior-qa", 1, {"changed": True}, prepare)
            self.assertEqual(conflict.exception.code, "operation_conflict")
            with self.assertRaises(Refusal) as retired:
                journal.dispatch_intent("qualify", "new-qa", 3, {}, prepare)
            self.assertEqual(retired.exception.code, "retired_native_code_route")
            prepare.assert_not_called()
        self.assertEqual(self.db.read_bytes(), before)
        archive = self.cli("events")["data"]
        self.assertEqual(set(archive), {"events"})
        self.assertEqual([(e["operation_id"], e["kind"]) for e in archive["events"]],
                         [("init", "native_init.v1"), ("prior-qa", "dispatch.v1"),
                          ("prior-observation", "native_receipt.v1")])
        output = self.root / "exported-observation.json"
        exported = self.cli("export-artifact", "--sha256", digest(retained), "--output", output)["data"]
        self.assertEqual(exported, {"sha256": digest(retained), "bytes": len(retained), "output": str(output)})
        self.assertEqual(output.read_bytes(), retained)
        settings = save(self.root / "settings.json", {})
        reinit = self.cli("init", "--native", "--operation-id", "init",
                          "--plan", save(self.root / "original.json", plan), expected=3)
        self.assertEqual(reinit["error"]["code"], "retired_native_code_route")
        for cmd in ("status", "report", "resume", "gate"):
            with self.subTest(cmd=cmd):
                refused = self.cli(cmd, expected=3)
                self.assertEqual(refused["error"]["code"], "retired_native_code_route")
                self.assertNotIn("data", refused)
                self.assertIn("events or export-artifact", refused["error"]["message"])
                self.assertIn("exact original Manager and TaskAlong versions", refused["error"]["message"])
        for op in ("prior-qa", "another-qa"):
            with self.subTest(op=op):
                refused = self.cli("dispatch", "--task-id", "qualify", "--operation-id", op,
                                   "--expected-revision", 3, "--input", settings, expected=3)
                self.assertEqual(refused["error"]["code"], "retired_native_code_route")
        self.assertEqual(self.cli("events")["data"], archive)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertFalse(self.db.with_name(self.db.name + ".runs").exists())

    def test_retired_native_code_route_precedes_active_operation_conflict(self):
        plan = self._retired_plan()
        with (closing(Journal(self.db, create=True)) as journal,
              patch("manager_sensei.core.validate_native_plan", side_effect=validate),
              patch("manager_sensei.core._require_current_native_code_route")):
            journal.init(plan, "init", native=True)
            with journal._write_transaction():
                journal.db.execute(
                    "UPDATE task SET state='running', attempts=1, active_operation='reserved-only' WHERE id='qualify'"
                )
        before = self.db.read_bytes()
        with closing(Journal(self.db)) as journal:
            with self.assertRaises(Refusal) as refusal:
                journal.claim("qualify", "reserved-only", 1)
            self.assertEqual(refusal.exception.code, "retired_native_code_route")
        self.assertEqual(self.db.read_bytes(), before)

    def test_retired_native_journal_replays_only_the_original_observation(self):
        plan = self._retired_plan()
        receipt = {"schema": "sensei.manager.receipt/1.0", "workflow_id": plan["workflow_id"],
                   "task_id": "qualify", "handoff_operation_id": "prior-qa", "component_run_ref": "prior-run",
                   "state": "blocked", "candidate": None, "effects": "unknown", "obligations": ["reconcile"],
                   "criteria": {"sum": "not_run"}, "artifacts": [], "reason": "Lost the original response."}
        with (closing(Journal(self.db, create=True)) as journal,
              patch("manager_sensei.core.validate_native_plan", side_effect=validate),
              patch("manager_sensei.core._require_current_native_code_route")):
            journal.init(plan, "init", native=True)
            recorded = journal.record(receipt, "observe", 1, external_observation=True)
        before = self.db.read_bytes()
        path = save(self.root / "observation.json", receipt)
        args = ("observe", "--receipt", path, "--expected-revision", 1, "--operation-id")
        self.assertEqual(self.cli(*args, "observe")["data"], recorded)
        self.assertEqual(self.cli(*args, "new", expected=3)["error"]["code"], "retired_native_code_route")
        save(self.root / "observation.json", receipt | {"reason": "Different payload."})
        self.assertEqual(self.cli(*args, "observe", expected=3)["error"]["code"], "operation_conflict")
        self.assertEqual(self.db.read_bytes(), before)

    def test_native_retirement_refuses_old_plan_but_keeps_manual_history_and_new_journal(self):
        plan = save(self.root / "legacy.json", self._retired_plan())
        refused = self.cli("init", "--native", "--operation-id", "init", "--plan", plan, expected=3)
        self.assertEqual(refused["error"]["code"], "retired_native_code_route")
        self.cli("init", "--operation-id", "init", "--plan", plan)
        manual = self.cli("claim", "--task-id", "qualify", "--operation-id", "baseline",
                          "--expected-revision", 1)["data"]
        self.assertEqual(manual["dispatch"], "not_performed")
        self.assertEqual(self.cli("status")["data"]["proof_scope"], "operator_attestations")

        self.db = self.root / "fresh.db"
        self.init(pilot(str(self.root), "a" * 40))
        report = self.cli("status")["data"]
        self.assertEqual((report["dispatch"], report["revision"]), ("fixed_native_cli", 1))

    def test_native_code_scope_and_check_links(self):
        task = {"write_paths": ["pkg"], "acceptance": ["sum"]}
        spec = {"repository": {}, "publication": None, "permissions": {}, "scope": {"files": ["pkg/add.py"]},
                "criteria": [{"id": "sum", "check_ids": ["developer"]}],
                "checks": [{"id": "developer", "required": True, "criterion_ids": ["sum"]}]}
        self.assertIn("developer", code_adapter.bind_spec(spec, task))
        for path, approved in [("pkg", "pkg/add.py"), ("pkg/subtract.py", "pkg/add.py")]:
            with self.subTest(path=path), self.assertRaises(Refusal):
                code_adapter.bind_spec(spec | {"scope": {"files": [path]}}, task | {"write_paths": [approved]})
        for criterion, checks in [("other", ["sum"]), ("sum", ["other"])]:
            changed = deepcopy(spec)
            changed["criteria"][0]["id"] = criterion
            changed["checks"][0]["criterion_ids"] = checks
            with self.assertRaises(Refusal):
                code_adapter.bind_spec(changed, task)

    def test_incomplete_code_sensei_envelopes_are_refused(self):
        envelope = {"kind": "command_result", "schema_version": "1.0", "ok": True, "errors": [],
                    "command": "status", "data": {}, "run_id": "native-run"}
        for key in envelope.keys() - {"run_id"}:
            changed = envelope.copy()
            del changed[key]
            with self.subTest(key=key), self.assertRaisesRegex(Refusal, "incompatible envelope"):
                code_adapter.command_result(canonical(changed), "status")

    def test_code_sensei_export_requires_command_evidence_fields(self):
        run = {"qualification": "synthetic"}
        row = {"type": "command", "inputs": {"check_digest": "f" * 64}, "subject": {},
               "result": "passed", "qualification": "synthetic"}
        manifest = {"kind": "run_export", "schema_version": "1.0", "run": run, "evidence": [row]}
        self.assertEqual(code_adapter.command_evidence(manifest, run), [row])
        for missing in row:
            with self.subTest(missing=missing), self.assertRaisesRegex(Refusal, "Incomplete Code Sensei"):
                code_adapter.command_evidence(manifest | {"evidence": [{k: v for k, v in row.items() if k != missing}]}, run)
        with self.assertRaisesRegex(Refusal, "evidence inventory"):
            code_adapter.command_evidence(manifest | {"evidence": {}}, run)

    def test_failed_code_sensei_attempt_has_a_failed_receipt(self):
        registration = self.root / "registration.json"
        registration.write_bytes(b'{}')
        h = {"workflow_id": "w", "task_id": "code", "operation_id": "op", "task": {"acceptance": ["sum"]},
             "native": {"settings": {"spec_digest": "s", "registration_sha256": digest(b'{}')},
                        "run_ref": "r", "registration_id": "reg", "root": str(self.root),
                        "created_at": "fixture", "component": "code-sensei"}}
        run = {"kind": "task_run", "schema_version": "1.0", "run_id": "r", "revision": 4, "state": "failed",
               "spec_digest": "s", "repository_registration_id": "reg", "pending_effect_ids": [],
               "active_attempt_id": None, "blockers": [], "attempts": [{"attempt_id": "a1"}]}
        result = {"kind": "result_view", "schema_version": "2.2", "run_id": "r", "revision": 4,
                  "state": "failed", "outcome": "failed"}
        result["digest"] = sha(result)
        events = {"events": [{"type": "attempt.prepared", "seq": 1, "event_id": "prepare", "run_id": "r", "operation_key": "op",
                              "payload": {"attempt_id": "a1"}},
                             {"type": "executor.failed", "seq": 2, "event_id": "finish", "run_id": "r",
                              "payload": {"attempt_id": "a1", "termination_confirmed": True}}]}
        def observed(handoff, command, *args):
            envelope = {"data": {"status": run, "result": result, "events": events}[command]}
            return envelope, canonical(envelope)
        with patch.object(code_adapter, "call", side_effect=observed):
            receipt = code_adapter.observe(h, None, Evidence(h))
            events["events"].pop()
            with self.assertRaisesRegex(Refusal, "confirmed terminal event"):
                code_adapter.observe(h, None, Evidence(h))
        self.assertEqual((receipt["state"], receipt["criteria"]), ("failed", {"sum": "failed"}))

    def test_continuity_proves_only_its_criterion_with_both_candidate_gates(self):
        native = {"component": "manager-sensei", "run_ref": str(self.root), "root": str(self.root),
                  "tool": {}, "created_at": "fixture"}
        h = {"profile_ref": "cli:manager-sensei", "workflow_id": "w", "task_id": "recover", "operation_id": "check",
             "task": {"acceptance": ["continuity"], "required_capabilities": ["prove_continuity"],
                      "dependencies": ["inspect", "verify"]}, "candidate": {"commit": "candidate"},
             "behavior_digest": "bound", "native": native}
        self.assertEqual(continuity.prepare(h, {}, self.root, None)["run_ref"], str(self.root))
        with self.assertRaises(Refusal):
            continuity.prepare(h, {"extra": True}, self.root, None)
        rows = []
        for task_id, role in [("build", "code"), ("inspect", "review"), ("verify", "qa")]:
            receipt = {"state": "passed", "effects": "confirmed", "obligations": [], "candidate": h["candidate"],
                       "task_id": task_id, "handoff_operation_id": task_id, "component_run_ref": task_id}
            rows.append({"task_id": task_id, "role": role, "state": "passed", "receipt": receipt,
                         "native_operation": {"operation_id": task_id, "component_run_ref": task_id}})
        report = {"schema": "sensei.manager.report/1.0", "behavior_digest": "bound", "workflow_id": "w",
                  "candidate": h["candidate"], "unresolved_operations": [{"operation_id": "check", "task_id": "recover"}],
                  "tasks": rows}
        def observe(body):
            envelope = canonical({"schema": "sensei.manager.command/1.0", "command": "report", "ok": True, "data": body})
            with patch.object(continuity, "invoke", return_value=(0, envelope)) as called:
                receipt = continuity.observe(h, Mock(path=self.db), Evidence(h))
                called.assert_called_once_with(native["tool"], ["report", "--db", self.db], str(self.root))
                return receipt
        self.assertEqual(observe(report)["criteria"], {"continuity": "passed"})
        for change in (
            lambda r: r.update(unresolved_operations=r["unresolved_operations"] + [{"operation_id": "another"}]),
            lambda r: r["tasks"][2].update(task_id="baseline"),
            lambda r: r["tasks"][0].update(receipt=None),
            lambda r: r.pop("tasks"),
        ):
            changed = deepcopy(report)
            change(changed)
            with self.assertRaises(Refusal):
                observe(changed)

    def test_stdout_limits_and_timeout_preserve_uncertain_effects(self):
        tool = {"path": sys.executable, "sha256": file_digest(sys.executable)}
        with self.assertRaises(Refusal):
            invoke(tool, ["-c", {}], self.root)
        with patch("manager_sensei.native.MAX_BYTES", 16):
            with self.assertRaisesRegex(Refusal, "stdout exceeded"):
                invoke(tool, ["-c", "print('ordinary text output')"], self.root)
        with self.assertRaises(Refusal) as refused:
            invoke(tool, ["-c", "import time; time.sleep(1)"], self.root, timeout=0.05)
        self.assertEqual(refused.exception.code, "native_timeout")
        # macOS killpg() can raise PermissionError after a fast child exits before reaping.
        with patch("manager_sensei.native.MAX_BYTES", 16), patch(
            "manager_sensei.native.os.killpg", side_effect=PermissionError(1, "Operation not permitted")
        ):
            with self.assertRaisesRegex(Refusal, "stdout exceeded"):
                invoke(tool, ["-c", "print('ordinary text output')"], self.root)

    def test_native_file_validation_uses_the_open_descriptor(self):
        source = self.root / "check.json"
        source.write_bytes(b"{}\n")
        with patch("manager_sensei.native.os.open", wraps=os.open) as opened:
            self.assertEqual(read(source), b"{}\n")
        flags = opened.call_args.args[1]
        self.assertTrue(flags & os.O_NOFOLLOW)
        self.assertTrue(flags & os.O_NONBLOCK)
        with self.assertRaisesRegex(Refusal, "regular native"):
            read(self.root)

    def test_expected_value_mismatch_at_successful_checker_exit(self):
        check = {"status": "failed", "reported_status": "passed", "reason": "expected_mismatch", "exit_code": 0,
                 "expected": {"sum": 5}, "observed": {"sum": -1}}
        self.assertTrue(qa_adapter.witnessed_mismatch(check))
        self.assertFalse(qa_adapter.witnessed_mismatch(check | {"observed": {"sum": 5}}))

    def test_newline_only_change_has_one_reviewable_hunk(self):
        patch_bytes = (b"diff --git a/sum.py b/sum.py\n--- a/sum.py\n+++ b/sum.py\n"
                       b"@@ -1 +1 @@\n-total = 5\n\\ No newline at end of file\n+total = 5\n")
        self.assertEqual(inventory(patch_bytes), (["sum.py"], [(1, "sum.py")]))


class JournalSettlementTests(CLI):
    def setUp(self):
        super().setUp()
        self.init(pilot(str(self.root), "a" * 40))
        with closing(Journal(self.db)) as journal:
            def reserve(h):
                return {"component": "qa-sensei", "run_ref": "baseline-run", "root": str(self.root),
                        "created_at": "fixture", "tool": {"sha256": "0" * 64}, "settings": {}}
            self.h, first = journal.dispatch_intent("qualify", "baseline", 1, {}, reserve)
            self.assertTrue(first)

    def test_qa_bundle_member_refusals_leave_the_original_operation_pending(self):
        # Restrict the fixture to one harmless artifact inside the bundle. Exercise
        # the real bundle reader and settlement boundary without launching a CLI.
        bundle = self.root / "bundle"
        logs = bundle / "logs"
        logs.mkdir(parents=True)
        artifact = logs / "result.txt"
        artifact.write_bytes(b"fixture")
        (logs / "alias.txt").symlink_to(artifact.name)
        (bundle / "log-alias").symlink_to(logs.name, target_is_directory=True)
        self.assertEqual(qa_adapter.bundle_bytes(bundle, "logs/result.txt"), b"fixture")

        for member in ("logs/../logs/result.txt", "logs/alias.txt", "log-alias/result.txt"):
            def observe(_handoff, _journal, _evidence):
                qa_adapter.bundle_bytes(bundle, member)
                self.fail("QA accepted an aliased bundle member")
            with self.subTest(member=member), closing(Journal(self.db)) as journal, patch.object(
                    qa_adapter, "observe", side_effect=observe) as observed:
                self.assertEqual((bundle / member).resolve(strict=True), artifact)
                collect(journal, self.h)
                observed.assert_called_once()
                report = journal.report()
                receipt = self.task(report, "qualify")["receipt"]
                self.assertEqual((receipt["state"], receipt["effects"], receipt["artifacts"]),
                                 ("blocked", "unknown", []))
                self.assertEqual([op["operation_id"] for op in report["unresolved_operations"]],
                                 [self.h["operation_id"]])

    def test_concurrent_observers_cannot_replace_a_settled_native_receipt(self):
        barrier = Barrier(2)
        def observe(h, journal, evidence):
            barrier.wait(timeout=5)
            return evidence.receipt("failed", "Observation " + current_thread().name)
        def reconcile(_):
            with closing(Journal(self.db)) as journal:
                try:
                    collect(journal, self.h)
                    return "recorded"
                except Refusal as exc:
                    return exc.code
        with patch.object(qa_adapter, "observe", side_effect=observe), ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(reconcile, range(2)), ["recorded", "native_receipt_conflict"])
        final = self.cli("resume")["data"]
        self.assertEqual(final["unresolved_operations"], [])
        self.assertEqual(self.task(final, "qualify")["state"], "failed")
        self.assertEqual(final["handoffs_used"], 1)

    def test_receipt_and_capture_are_bound_to_the_reserved_run_and_bytes(self):
        evidence = Evidence(self.h)
        evidence.add("qa_export", b"{}", self.root / "export.json")
        receipt = evidence.receipt("blocked", "Waiting", effects="unknown")
        with closing(Journal(self.db)) as journal:
            for changed, blobs, code in [(receipt | {"component_run_ref": "different-run"}, evidence.blobs, "handoff_mismatch"),
                                         (receipt, evidence.blobs | {digest(b"other"): b"other"}, "artifact_integrity"),
                                         (receipt, {digest(b"{}"): "{}"}, "artifact_integrity"),
                                         (receipt, {}, "artifact_integrity")]:
                with self.assertRaises(Refusal) as refused:
                    journal.record(changed, "observation", 2, native_blobs=blobs)
                self.assertEqual(refused.exception.code, code)
            with self.assertRaises(Refusal) as refused:
                journal._capture_review(self.h["operation_id"], {"exit_code": 0}, {})
            self.assertEqual(refused.exception.code, "handoff_mismatch")
            self.assertEqual(journal.report()["revision"], 2)

    def test_older_incomplete_receipt_cannot_be_used_to_reconcile(self):
        evidence = Evidence(self.h)
        receipt = evidence.receipt("blocked", "Missing observations", effects="unknown")
        with closing(Journal(self.db)) as journal:
            journal.record(receipt, "observation", 2, native_blobs={})
            journal.db.execute("UPDATE task SET receipt=? WHERE id='qualify'",
                               (canonical(receipt | {"artifacts": [None]}).decode(),))
            with self.assertRaises(Refusal) as refused:
                journal.record(receipt, "next-observation", 3, native_blobs={})
            self.assertEqual(refused.exception.code, "invalid_contract")
            with self.assertRaises(Refusal):
                journal.report()

    def test_incomplete_native_manifest_rolls_back_before_settlement(self):
        with closing(Journal(self.db)) as journal:
            for data in ({}, {"artifacts": {}}, {"artifacts": [{}, {}]}):
                evidence = Evidence(self.h)
                evidence.add("qa_bundle_manifest", canonical(data), self.root / "manifest.json")
                receipt = evidence.receipt("blocked", "Missing observations", effects="unknown")
                with self.assertRaises(Refusal) as refused:
                    journal.record(receipt, "observation", 2, native_blobs=evidence.blobs)
                self.assertEqual(refused.exception.code, "artifact_integrity")
                self.assertEqual(journal.report()["revision"], 2)

    def test_code_cutover_does_not_apply_to_non_code_evidence(self):
        evidence = Evidence(self.h)
        evidence.add("taskalong_status", b"extra QA fixture evidence", self.root / "audit.txt")
        receipt = evidence.receipt("failed", "QA failed its expected check.")
        with closing(Journal(self.db)) as journal:
            journal.record(receipt, "qa-observation", 2, native_blobs=evidence.blobs)
        reported = self.task(self.cli("report")["data"], "qualify")
        self.assertEqual((reported["state"], reported["receipt"]), ("failed", receipt))

    def _passing_baseline(self):
        # Provide a baseline verdict and retain its complete two-leaf QA bundle
        # so the normal reservation gate, not a manually reset state, runs.
        qa = Evidence(self.h)
        for kind in ("qualification_report", "effect_trace", "native_receipt", "qa_export", "qa_gate"):
            qa.add(kind, kind.encode(), self.root / (kind + ".json"))
        leaves = [
            {"path": name, "sha256": ref["sha256"], "size": ref["bytes"]}
            for name, ref in zip(("plan.json", "receipt.json"), qa.refs[:2])
        ]
        qa.add("qa_bundle_manifest", canonical({"artifacts": leaves}), self.root / "manifest.json")
        baseline = {"schema": "sensei.candidate/1.0", **self.h["source"],
                    "commit": self.h["source"]["base_commit"], "tree": "c" * 40,
                    "diff_sha256": digest(b""), "dirty": False, "untracked_sha256": sha([]),
                    "fixture_sha256": "e" * 64, "environment_sha256": "f" * 64}
        receipt = qa.receipt("passed", "Baseline independently qualified.", candidate=baseline,
                             criteria={"sum": "passed"})
        return receipt, qa.blobs

    def _reserve_code(self, journal):
        receipt, blobs = self._passing_baseline()
        journal.record(receipt, "receipt." + sha(receipt), 2, native_blobs=blobs)
        handoff, launch = journal.dispatch_intent(
            "implement", "code", 3, {},
            lambda _h: {"component": "code-sensei", "run_ref": "code-run", "root": str(self.root),
                        "created_at": "fixture", "tool": {"sha256": "0" * 64}, "settings": {}},
        )
        self.assertTrue(launch)
        return handoff

    def test_native_snapshot_keeps_the_original_policy_inventory_and_revision(self):
        with closing(Journal(self.db)) as journal:
            plan, revision = journal._workflow()
            rows = journal._rows()
            new_policy = deepcopy(plan)
            new_policy["approvals"]["behavior"] = None
            new_checks = deepcopy(plan)
            new_checks["behavior"]["acceptance"]["extra"] = "Additional required criterion."
            for task in new_checks["tasks"]:
                if task["role"] != "manager":
                    task["acceptance"].append("extra")
            for approval in new_checks["approvals"].values():
                approval["digest"] = behavior_digest(new_checks)
            validate_native_plan(new_checks)
            for name, snapshot, inventory in (
                ("policy", (new_policy, revision), rows),
                ("criteria", (new_checks, revision), rows),
                ("revision", (plan, revision - 1), rows),
                ("incomplete", (plan, revision), {k: r for k, r in rows.items() if k != "qa"}),
                ("extra", (plan, revision), rows | {"other": rows["qualify"]}),
            ):
                with (self.subTest(name=name), patch.object(journal, "_workflow", return_value=snapshot),
                      patch.object(journal, "_rows", return_value=inventory)):
                    with self.assertRaises(Refusal) as rejected:
                        journal.report()
                    self.assertEqual(rejected.exception.code, "native_snapshot_mismatch")
                    self.assertEqual(rejected.exception.exit_code, 3)
            self.assertEqual(journal.report()["revision"], revision)

    def test_native_pass_requires_the_original_subject_producer_and_confirmed_work(self):
        receipt, blobs = self._passing_baseline()
        with closing(Journal(self.db)) as journal:
            before = journal.report()
            for edit, expected in (
                ({"effects": "not_sent"}, "native_obligation_mismatch"),
                ({"candidate": None}, "native_obligation_mismatch"),
                ({"candidate": receipt["candidate"] | {"commit": "b" * 40}}, "native_obligation_mismatch"),
                ({"artifacts": [a | {"producer": "review-sensei"} for a in receipt["artifacts"]]},
                 "native_obligation_mismatch"),
                ({"artifacts": receipt["artifacts"] + receipt["artifacts"][:1]}, "native_obligation_mismatch"),
                ({"criteria": {}}, "coverage_mismatch"),
                *(({"criteria": {"sum": result}}, "incomplete_acceptance")
                  for result in ("skipped", "flaky", "not_run", "failed", "blocked")),
            ):
                amended = receipt | edit
                with self.subTest(edit=edit):
                    with self.assertRaises(Refusal) as rejected:
                        journal.record(amended, "receipt." + sha(amended), 2, native_blobs=blobs)
                    self.assertEqual(rejected.exception.code, expected)
            self.assertEqual(journal.report(), before)
            # A known failure and an unknown effect are independent facts.
            failure = receipt | {"state": "failed", "criteria": {"sum": "failed"}, "effects": "unknown",
                                 "obligations": ["Verify outstanding usage."], "reason": "Baseline not qualified."}
            journal.record(failure, "receipt." + sha(failure), 2, native_blobs=blobs)
        held = self.cli("gate", "--require-current", expected=3)["data"]
        self.assertEqual(self.task(held, "qualify")["state"], "failed")
        self.assertEqual([h["operation_id"] for h in held["unresolved_operations"]], ["baseline"])
        self.assertFalse(held["native_evidence_complete"])

    def test_replay_rechecks_baseline_task_role_criteria_and_dispatch(self):
        with closing(Journal(self.db)) as journal:
            self._reserve_code(journal)
            original = journal.report()
            self.assertEqual(self.task(original, "qualify")["state"], "passed")
            lookup = journal.operation
            intent = lookup("baseline")
            for key, edit in (
                ("task", {"role": "review"}),
                ("task", {"required_capabilities": ["verify_candidate"]}),
                ("task", {"acceptance": []}),
                ("task", {"acceptance": ["sum", "sum"]}),
                ("native", {"component": "review-sensei"}),
                ("native", {"settings": {"suite": "other"}}),
                ("source", {"base_commit": "b" * 40}),
            ):
                changed = intent | {key: intent[key] | edit}

                def read(op, changed=changed, **kwargs):
                    return changed if op == "baseline" else lookup(op, **kwargs)

                with self.subTest(edit=edit), patch.object(journal, "operation", side_effect=read):
                    report = journal.report()
                    self.assertEqual(self.task(report, "qualify")["state"], "blocked")
                    self.assertIn("native_obligation_mismatch", self.task(report, "qualify")["blockers"])
                    self.assertEqual(report["unresolved_operations"], original["unresolved_operations"])
            self.assertEqual(journal.report(), original)

    def test_malformed_passed_projections_are_held_without_reopening_work(self):
        with closing(Journal(self.db)) as journal:
            self._reserve_code(journal)
            before = journal.report()
            plan, _ = journal._workflow()
            rows = journal._rows()
            receipt = self.task(before, "qualify")["receipt"]
            lookup = journal.operation
            settlement = "receipt." + sha(receipt)

            def assert_held():
                report = journal.report()
                task = self.task(report, "qualify")
                self.assertEqual(task["state"], "blocked")
                self.assertIn("native_obligation_mismatch", task["blockers"])
                self.assertEqual(report["unresolved_operations"], before["unresolved_operations"])
                self.assertEqual(report["revision"], before["revision"])

            for edit in ({"artifacts": {}}, {"artifacts": [{}]}, {"criteria": []},
                         {"candidate": []}, {"handoff_operation_id": []}):
                changed = receipt | edit
                row = rows["qualify"] | {"receipt": canonical(changed).decode()}
                with self.subTest(edit=edit), patch.object(journal, "_rows", return_value=rows | {"qualify": row}):
                    assert_held()
                    self.assertFalse(journal._native_pass_matches(plan, self.h["task"], row, changed, self.h))

            for key, value in (("baseline", []), ("baseline", self.h | {"native": "unknown"}),
                               ("baseline", self.h | {"native": {"run_ref": "baseline-run"}}),
                               (settlement, []), (settlement, {"state": "passed"})):
                def read(op, key=key, value=value, **kwargs):
                    return value if op == key else lookup(op, **kwargs)

                with self.subTest(key=key, value=value), patch.object(journal, "operation", side_effect=read):
                    assert_held()
            self.assertEqual(journal.report(), before)

    def test_malformed_native_code_artifacts_are_refused_on_write_and_read(self):
        with closing(Journal(self.db)) as journal:
            handoff = self._reserve_code(journal)
            receipt = Evidence(handoff).receipt("failed", "No implementation.")
            del receipt["artifacts"]
            for fields, expected in (({}, "invalid_contract"), ({"artifacts": None}, "invalid_receipt"),
                                     ({"artifacts": [None]}, "invalid_contract"),
                                     ({"artifacts": [{}]}, "invalid_contract")):
                malformed = receipt | fields
                with self.subTest(fields=fields):
                    with self.assertRaises(Refusal) as refused:
                        journal.record(malformed, "code-observation", 4, native_blobs={})
                    self.assertEqual(refused.exception.code, expected)
                    self.assertIsNone(journal.operation("code-observation"))
                    journal.db.execute("UPDATE task SET receipt=? WHERE id='implement'",
                                       (canonical(malformed).decode(),))
                    with self.assertRaises(Refusal) as refused:
                        journal.report()
                    self.assertEqual(refused.exception.code, expected)
                    journal.db.execute("UPDATE task SET receipt=NULL WHERE id='implement'")
            self.assertEqual(journal.report()["revision"], 4)

    def test_retired_code_artifact_kinds_cannot_be_recorded(self):
        with closing(Journal(self.db)) as journal:
            handoff = self._reserve_code(journal)
            for kind in ("taskalong_status", "taskalong_events", "taskalong_registration"):
                with self.subTest(kind=kind):
                    evidence = Evidence(handoff)
                    evidence.add(kind, b"pre-cutover Code evidence", self.root / "status.json")
                    with self.assertRaises(Refusal) as refused:
                        journal.record(evidence.receipt("failed", "Code did not implement."),
                                       "code-observation", 4, native_blobs=evidence.blobs)
                    self.assertEqual(refused.exception.code, "retired_artifact_kind")
        report = self.cli("report")["data"]
        self.assertEqual(report["revision"], 4)
        self.assertEqual(self.task(report, "implement")["state"], "running")

    def test_retired_code_artifact_in_retained_native_receipt_refuses_reads(self):
        with closing(Journal(self.db)) as journal:
            evidence = Evidence(self._reserve_code(journal))
            evidence.add("taskalong_status", b"legacy status", self.root / "status.json")
            receipt = evidence.receipt("failed", "Old implementation.")
            journal.db.execute("UPDATE task SET receipt=? WHERE id='implement'", (canonical(receipt).decode(),))
        before = self.db.read_bytes()
        for cmd in ("status", "report", "gate"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.cli(cmd, expected=3)["error"]["code"], "retired_artifact_kind")
        self.assertEqual(self.db.read_bytes(), before)

    def test_native_code_evidence_is_required_even_when_plan_does_not_list_it(self):
        with closing(Journal(self.db)) as journal:
            handoff = self._reserve_code(journal)
            for kind in ("code_sensei_status", "code_sensei_events", "code_sensei_registration"):
                with self.subTest(missing_kind=kind):
                    evidence = Evidence(handoff)
                    self.assertNotIn(kind, handoff["task"]["required_evidence"])
                    kinds = set(handoff["task"]["required_evidence"]) | {
                        "code_sensei_status", "code_sensei_events", "code_sensei_registration",
                    }
                    for retained in sorted(kinds - {kind}):
                        evidence.add(retained, retained.encode(), self.root / (retained + ".json"))
                    with self.assertRaises(Refusal) as refused:
                        journal.record(evidence.receipt("passed", "Implementation complete.",
                                                       criteria={"sum": "passed"}),
                                       "code-observation", 4, native_blobs=evidence.blobs)
                    self.assertEqual(refused.exception.code, "missing_evidence")
        self.assertEqual(self.cli("report")["data"]["revision"], 4)
