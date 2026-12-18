"""Installed QA qualification at reservation, launch and recovery."""
from contextlib import closing
import hashlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

from manager_sensei import qa_adapter
from manager_sensei.core import Journal, Refusal, behavior_digest, canonical, sha
from manager_sensei.native import dispatch, invoke
from test_native import CLI, pilot


class InstalledAdmission(CLI):
    def setUp(self):
        super().setUp()
        self.make_product()
        self.plan = pilot(str(self.repo), self.base)
        self.init(self.plan)
        self.settings = self.freeze_qa("baseline")
        self.observed = self.repo / ".qa-observations"

    def test_first_probe_refuses_without_a_claim_or_candidate(self):
        before = self.cli("status")["data"]
        original = self.cli("events")
        for fault in ("capability", "duplicate", "schema", "profile", "source", "timeout", "output", "outcome", "limit"):
            calls = []

            def probe(tool, args, cwd, **kwargs):
                calls.append(args[0])
                self.assertIn(args[0], ("capabilities", "schema"))
                code, raw = invoke(tool, args, cwd, **kwargs)
                report = json.loads(raw)
                if args[0] == "capabilities":
                    if fault == "capability":
                        report["operations"].remove("verify-export")
                    elif fault == "duplicate":
                        report["operations"].append("run")
                    elif fault == "profile":
                        report["runner_profile"] = "unqualified"
                    elif fault == "source":
                        report["source"] = "unknown"
                    elif fault == "timeout":
                        report["limits"]["timeout_seconds_per_check"] = 600
                    elif fault == "output":
                        report["limits"]["combined_output_bytes_per_check"] *= 2
                    elif fault == "outcome":
                        report["canonical_outcomes"].remove("failed")
                    elif fault == "limit":
                        report["limits"]["plan_bytes"] = None
                elif fault == "schema":
                    report["properties"]["schema"]["const"] = "sensei.qa/2.0"
                return code, canonical(report)

            with self.subTest(fault=fault), closing(Journal(self.db)) as journal:
                with patch.object(qa_adapter, "invoke", side_effect=probe), self.assertRaises(Refusal):
                    dispatch(journal, "qualify", "op-qualify", 1, self.settings)
                self.assertIn("capabilities", calls)
                self.assertEqual(journal.report(), before)
                self.assertIsNone(journal.operation("op-qualify"))
                self.assertEqual(self.cli("events"), original)
                self.assertFalse(self.observed.exists())

    def test_effect_boundary_rechecks_a_previously_supported_operation(self):
        calls = []

        def change(tool, args, cwd, **bounds):
            calls.append(args[0])
            code, raw = invoke(tool, args, cwd, **bounds)
            if args[0] == "capabilities" and calls.count("capabilities") > 1:
                report = json.loads(raw)
                report["operations"].remove("verify-export")
                return code, canonical(report)
            return code, raw

        with closing(Journal(self.db)) as journal, patch.object(qa_adapter, "invoke", side_effect=change):
            report = dispatch(journal, "qualify", "op-qualify", 1, self.settings)
            self.assertEqual(report["handoffs_used"], 1)
            self.assertEqual(report["unresolved_operations"][0]["operation_id"], "op-qualify")
            self.assertEqual(self.task(report, "qualify")["receipt"]["effects"], "unknown")
            self.assertEqual(report, dispatch(journal, "qualify", "op-qualify", 1, self.settings))
        self.assertNotIn("run", calls)
        self.assertFalse(self.observed.exists())

    def test_record_binds_observed_cli_and_policy_without_private_paths(self):
        report = self.dispatch("qualify", self.settings)["data"]
        self.assertEqual(self.task(report, "qualify")["state"], "passed")
        with closing(Journal(self.db)) as journal:
            original = journal.operation("op-qualify", kind="dispatch.v1")
        record = original["native"]["qa_admission"]
        self.assertEqual(record["operation"], "qualify_route")
        self.assertEqual(record["authority_sha256"], sha(self.plan["approvals"]))
        self.assertEqual(record["profile_sha256"], sha(self.plan["routes"]["qa"]))
        self.assertEqual(record["launcher_sha256"], original["native"]["tool"]["sha256"])
        self.assertEqual(record["plan_sha256"], self.settings["plan_sha256"])
        self.assertEqual(record["limits"]["timeout_seconds_per_check"], 60)
        self.assertEqual(record["limits"]["plan_bytes"], 262144)
        self.assertEqual(record["handoffs"], self.plan["limits"])
        self.assertEqual(record["destination"], "trusted_local_process_group")
        self.assertNotIn(str(self.root), json.dumps(record))
        self.assertNotIn("fixture:existing", json.dumps(record))
        self.assertEqual(self.cli("resume")["data"], report)
        self.assertEqual(self.observed.read_text(), "-1\n")

    def test_public_submit_refuses_unsupported_or_unknown_cli_before_persisting_bytes(self):
        tools = self.root / "other-cli"
        tools.mkdir()
        executable = tools / "qa-sensei"
        settings = self.root / "request.json"
        settings.write_bytes(canonical(self.settings))
        captured = self.root / "probes"
        response = json.loads(self.call(["qa-sensei", "capabilities", "--json"]))
        self.env["PATH"] = str(tools) + os.pathsep + self.env["PATH"]
        before = self.cli("status")
        for code, value, reason in (
            (0, response | {"operations": ["run"]}, "qa_unsupported"),
            (1, response, "qa_capabilities_unknown"),
            (0, response | {"runner_profile": "unknown"}, "qa_unqualified"),
            (0, {}, "qa_capabilities_unknown"),
        ):
            with self.subTest(reason=reason, code=code):
                executable.write_text("#!" + sys.executable + "\nimport sys\n"
                                      f"with open({str(captured)!r},'a') as f: f.write(sys.argv[1]+'\\n')\n"
                                      f"print({json.dumps(value)!r})\nraise SystemExit({code})\n")
                executable.chmod(0o700)
                result = self.cli("submit", "--task-id", "qualify", "--task-revision", 1,
                                  "--command-id", "before", "--handoff-operation-id", "op-qualify",
                                  "--expected-revision", 1, "--input", settings, expected=3)
                self.assertEqual(result["error"]["code"], reason)
                self.assertEqual(before, self.cli("status"))
                self.assertFalse(self.observed.exists())
        self.assertEqual(captured.read_text().splitlines(), ["capabilities"] * 4)
        with closing(Journal(self.db)) as journal:
            self.assertEqual(journal.db.execute("SELECT count(*) FROM artifact").fetchone()[0], 0)

    def test_limits_apply_to_exact_bytes_and_required_time_before_reservation(self):
        path = Path(self.settings["plan"])
        original = path.read_bytes()
        too_slow = json.loads(original)
        too_slow["spec"]["checks"][0]["timeout_seconds"] = 61
        before = self.cli("status")
        for raw in (original.ljust(262145, b" "), canonical(too_slow)):
            with self.subTest(length=len(raw)):
                path.write_bytes(raw)
                request = self.settings | {"plan_sha256": hashlib.sha256(raw).hexdigest()}
                self.dispatch("qualify", request, expected=3)
                self.assertEqual(self.cli("status"), before)
                self.assertFalse(self.observed.exists())

    def test_recheck_after_candidate_holds_changed_authority_before_run(self):
        calls = []
        with closing(Journal(self.db)) as journal:
            original = journal._workflow
            revoked = False

            def read_authority():
                nonlocal revoked
                plan, revision = original()
                if revoked:
                    # Simulate a single inconsistent read at the effect boundary.
                    revoked = False
                    plan["approvals"]["implementation"] = None
                return plan, revision

            def revoke(tool, args, cwd, **kwargs):
                nonlocal revoked
                calls.append(args[0])
                code, raw = invoke(tool, args, cwd, **kwargs)
                if args[0] == "candidate":
                    revoked = True
                return code, raw

            with patch.object(qa_adapter, "invoke", side_effect=revoke), patch.object(
                journal, "_workflow", side_effect=read_authority
            ):
                report = dispatch(journal, "qualify", "op-qualify", 1, self.settings)
            self.assertEqual(calls.count("candidate"), 1)
            self.assertNotIn("run", calls)
            self.assertEqual(report["handoffs_used"], 1)
            receipt = self.task(report, "qualify")["receipt"]
            self.assertEqual(receipt["effects"], "unknown")
            self.assertIn("authority", receipt["reason"])
            self.assertFalse(self.observed.exists())
            self.assertEqual(report, dispatch(journal, "qualify", "op-qualify", 1, self.settings))

    def test_recheck_after_candidate_holds_changed_plan_before_run(self):
        calls = []

        def drift(tool, args, cwd, **kwargs):
            calls.append(args[0])
            code, raw = invoke(tool, args, cwd, **kwargs)
            if args[0] == "candidate":
                frozen = Path(cwd) / "plan.json"
                frozen.write_bytes(frozen.read_bytes() + b"\n")
            return code, raw

        with closing(Journal(self.db)) as journal, patch.object(qa_adapter, "invoke", side_effect=drift):
            report = dispatch(journal, "qualify", "op-qualify", 1, self.settings)
            self.assertEqual(report["handoffs_used"], 1)
            self.assertEqual(calls.count("candidate"), 1)
            self.assertNotIn("run", calls)
            self.assertEqual(self.task(report, "qualify")["receipt"]["effects"], "unknown")
            self.assertFalse(self.observed.exists())
            self.assertEqual(report, dispatch(journal, "qualify", "op-qualify", 1, self.settings))

    def test_changed_limit_after_run_blocks_export_until_readback_with_original_profile(self):
        calls = []

        def drift(tool, args, cwd, **kwargs):
            calls.append(args[0])
            code, raw = invoke(tool, args, cwd, **kwargs)
            if args[0] == "capabilities" and "run" in calls:
                report = json.loads(raw)
                report["limits"]["timeout_seconds_per_check"] += 1
                return code, canonical(report)
            return code, raw

        with closing(Journal(self.db)) as journal, patch.object(qa_adapter, "invoke", side_effect=drift):
            report = dispatch(journal, "qualify", "op-qualify", 1, self.settings)
            self.assertEqual(calls.count("run"), 1)
            self.assertNotIn("export", calls)
            self.assertEqual(report["handoffs_used"], 1)
            self.assertEqual(report["unresolved_operations"][0]["operation_id"], "op-qualify")
            self.assertEqual(self.task(report, "qualify")["receipt"]["effects"], "unknown")
            self.assertEqual(self.observed.read_text(), "-1\n")
        recovered = self.cli("resume")["data"]
        self.assertEqual(recovered["handoffs_used"], 1)
        self.assertEqual(recovered["unresolved_operations"], [])
        self.assertEqual(self.task(recovered, "qualify")["state"], "passed")
        self.assertEqual(self.observed.read_text(), "-1\n")
        self.assertEqual(self.cli("resume")["data"], recovered)

    def another_plan(self, name, **changes):
        self.db = self.root / (name + ".db")
        plan = pilot(str(self.repo), self.base)
        plan["tasks"][0].update(changes)
        for approval in plan["approvals"].values():
            approval["digest"] = behavior_digest(plan)
        self.init(plan)

    def test_missing_permission_refuses_before_a_probe_or_reservation(self):
        for effect in ("local_test", "read_source"):
            with self.subTest(only=effect):
                self.another_plan(effect, permitted_effects=[effect])
                before = self.cli("events")
                with closing(Journal(self.db)) as journal, patch.object(qa_adapter, "invoke") as probe:
                    with self.assertRaises(Refusal) as held:
                        dispatch(journal, "qualify", "probe", 1, self.settings)
                    self.assertEqual(held.exception.code, "qa_scope")
                    probe.assert_not_called()
                refusal = self.dispatch("qualify", self.settings, expected=3)
                self.assertEqual(refusal["error"]["code"], "qa_scope")
                self.assertEqual(self.cli("events"), before)
                self.assertEqual(self.cli("status")["data"]["handoffs_used"], 0)
                self.assertFalse(self.observed.exists())

    def test_operation_is_the_stage_not_the_free_text_task_description(self):
        private_text = "Private task description " + str(self.root)
        self.another_plan("custom", outcome=private_text)
        report = self.dispatch("qualify", self.settings)["data"]
        self.assertEqual(self.task(report, "qualify")["state"], "passed")
        with closing(Journal(self.db)) as journal:
            record = journal.operation("op-qualify", kind="dispatch.v1")["native"]["qa_admission"]
        self.assertEqual(record["operation"], "qualify_route")
        self.assertNotIn(str(self.root), json.dumps(record))

    def test_approval_is_for_the_original_task_route_and_source(self):
        self.dispatch("qualify", self.settings)
        with closing(Journal(self.db)) as journal:
            h = journal.operation("op-qualify", kind="dispatch.v1")
            for change in ({"source": h["source"] | {"base_commit": "a" * 40}},
                           {"profile_ref": "different"},
                           {"task": h["task"] | {"required_capabilities": ["verify_candidate"]}},
                           {"task_id": "qa"}, {"workflow_id": "unrelated"}):
                with self.subTest(field=next(iter(change))), patch.object(qa_adapter, "invoke", wraps=invoke) as probe:
                    with self.assertRaises(Refusal) as held:
                        qa_adapter.admit(h | change, journal)
                    self.assertIn("authority", held.exception.message)
                    probe.assert_not_called()
