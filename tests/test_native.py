"""Public CLI controls for the fixed plan. Optional pins exercise the owner CLIs."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from manager_sensei import qa_adapter
from manager_sensei.core import Journal, Refusal, behavior_digest, canonical, qa_manifest_entries
from manager_sensei.native import dispatch as native_dispatch, executable, invoke, resume as native_resume

ROOT = Path(__file__).resolve().parents[1]


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def save(path, data):
    path.write_text(json.dumps(data) + "\n")
    return str(path)


def pilot(repository, base, *, baseline_id="qualify", verify_id="qa"):
    def task(name, role, depends, inputs, capability, evidence):
        writes = ["arithmetic.py"] if role == "code" else []
        return {"task_id": name, "role": role, "outcome": capability, "dependencies": depends,
                "inputs": inputs, "acceptance": ["continuity" if role == "manager" else "sum"],
                "permitted_effects": ["read_source", "local_test"] + (["workspace_write"] if writes else []),
                "write_paths": writes, "max_attempts": 1, "required_capabilities": [capability],
                "required_evidence": evidence, "mandatory": True}

    tasks = [task(baseline_id, "qa", [], ["baseline"], "qualify_route", ["qualification_report", "effect_trace"]),
             task("implement", "code", [baseline_id], ["baseline"], "propose_patch",
                  ["native_receipt", "patch", "developer_tests", "candidate_manifest"]),
             task("review", "review", ["implement"], ["candidate"], "review_candidate", ["native_receipt", "assessment"]),
             task(verify_id, "qa", ["implement"], ["candidate"], "verify_candidate", ["native_receipt", "check_receipts", "effect_trace"]),
             task("continuity", "manager", ["review", verify_id], ["candidate"], "prove_continuity", ["resume_receipt"])]
    profiles = {"qa": "cli:qa-sensei", "code": "cli:code-sensei", "review": "cli:review-sensei:fixture",
                "manager": "cli:manager-sensei"}
    plan = {"schema": "sensei.manager.plan/1.0", "workflow_id": "addition-pilot",
            "behavior": {"goal": "Add two integers.",
                         "examples": ["Adding two and three returns five."],
                         "acceptance": {"sum": "Observe the expected sum.", "continuity": "Resume once."},
                         "non_goals": ["Publication and delivery."], "decision_owner": "fixture owner"},
            "source": {"repository": repository, "base_commit": base}, "limits": {"max_handoffs": 5, "repair_limit": 0},
            "routes": {role: {"profile_ref": profile, "available": True,
                              "capabilities": [t["required_capabilities"][0] for t in tasks if t["role"] == role],
                              "reason": "Local deterministic fixture."} for role, profile in profiles.items()},
            "tasks": tasks, "approvals": {}}
    for k in ("behavior", "implementation"):
        plan["approvals"][k] = {"digest": behavior_digest(plan), "authority_ref": "fixture:existing"}
    return plan


class CLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.db = self.root / "journal.db"
        self.env = os.environ.copy()
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")
        if self.env.get("MANAGER_CLI"):
            self.manager = [self.env["MANAGER_CLI"]]
            self.env.pop("PYTHONPATH", None)
        else:
            self.manager = [sys.executable, "-m", "manager_sensei"]
            self.env["PYTHONPATH"] = str(ROOT)

    def call(self, cmd, *, expected=0):
        p = subprocess.run(cmd, cwd=self.root, capture_output=True, env=self.env, timeout=60)
        self.assertEqual(p.returncode, expected, (cmd, p.stdout, p.stderr))
        return p.stdout

    def cli(self, *args, expected=0):
        return json.loads(self.call([*self.manager, *map(str, args), "--db", str(self.db)], expected=expected))

    def init(self, plan):
        self.cli("init", "--native", "--operation-id", "init", "--plan", save(self.root / "workflow.json", plan))

    def dispatch(self, task, settings, revision=None, *, expected=0):
        if revision is None:
            revision = self.cli("status")["data"]["revision"]
        return self.cli("dispatch", "--task-id", task, "--operation-id", "op-" + task,
                        "--expected-revision", revision, "--input", save(self.root / "settings.json", settings),
                        expected=expected)

    def task(self, report, name):
        return next(t for t in report["tasks"] if t["task_id"] == name)

    def assert_journal_qa(self, task_id, settings, candidate, original_export, *, entry_count,
                          task_state="passed", verdict=None):
        """Rebuild from public journal reads. Original files are unavailable."""
        self.assertFalse(self.repo.exists())
        task = self.task(self.cli("report")["data"], task_id)
        self.assertEqual(task["state"], task_state, task)
        receipt = task["receipt"]
        self.assertFalse(Path(receipt["component_run_ref"]).exists())
        self.assertEqual(receipt["candidate"], candidate)
        refs = {a["kind"]: a for a in receipt["artifacts"]}
        parent = self.root / ("restored-" + task_id)
        bundle = parent / "bundle"
        (bundle / "evidence").mkdir(parents=True)

        def restore(ref, target):
            self.cli("export-artifact", "--sha256", ref["sha256"], "--output", target)
            raw = target.read_bytes()
            self.assertEqual(sha(raw), ref["sha256"])
            return raw

        manifest = json.loads(restore(refs["qa_bundle_manifest"], bundle / "manifest.json"))
        self.assertEqual(manifest["plan_sha256"], settings["plan_sha256"])
        self.assertEqual(len(manifest["artifacts"]), entry_count)
        restore(refs["qa_complete_marker"], bundle / "COMPLETE")
        for entry in manifest["artifacts"]:
            self.assertRegex(entry["path"], r"\A(?:plan\.json|receipt\.json|evidence/[0-9a-f]{64}\.(?:stdout|stderr)\.log)\Z")
            raw = restore(entry, bundle / entry["path"])
            self.assertEqual(len(raw), entry["size"])
        exported = parent / "export.json"
        self.assertEqual(restore(refs["qa_export"], exported), original_export)
        capabilities = json.loads(self.call(["qa-sensei", "capabilities", "--json"]))
        self.assertIn("verify-export", capabilities["operations"], "Installed Q2 requires native export verification")
        expected = save(parent / "candidate.json", candidate)
        verified = self.call(["qa-sensei", "verify-export", "--bundle", bundle, "--candidate", expected,
                              "--export", exported, "--export-sha256", sha(original_export),
                              "--plan-sha256", settings["plan_sha256"], "--task-id", task_id,
                              "--suite", settings["suite"]])
        self.assertEqual(verified, original_export)
        if verdict is None:
            verdict = settings["expected_verdict"]
        expected_exit = {"passed": 0, "failed": 1, "incomplete": 2}[verdict]
        gate = self.call(["qa-sensei", "gate", "--bundle", bundle], expected=expected_exit)
        self.assertEqual(json.loads(gate)["verdict"], verdict)
        return bundle

    observation_log = ".qa-observations"

    def make_product(self):
        self.repo = self.root / "product"
        self.repo.mkdir()
        (self.repo / ".gitignore").write_text(".qa-observations\n")
        (self.repo / "arithmetic.py").write_text("def add(a, b):\n    return a - b\n")
        (self.repo / "check.py").write_text("from arithmetic import add\nassert add(2, 3) == 5\n")
        (self.repo / "check_sum.py").write_text(
            "import json,sys\nfrom pathlib import Path\nsys.dont_write_bytecode=True\n"
            "from arithmetic import add\nvalue=add(2,3)\n"
            f"with Path({self.observation_log!r}).open('a') as ledger: ledger.write(str(value)+'\\n')\n"
            "print(json.dumps({'version':1,'status':'passed','observed':{'sum':value},"
            "'effects':[{'kind':'observation','count':1}]}))\n")
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("add", ".")
        self.git("commit", "-qm", "Disposable addition baseline")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return self.call(["git", "-C", self.repo, *args]).decode().strip()

    def freeze_qa(self, tag, *, workflow_id="addition-pilot"):
        folder = self.root / tag
        folder.mkdir()
        spec = {"version": 1, "workflow_id": workflow_id, "repository": str(self.repo),
                "candidate_commit": self.git("rev-parse", "HEAD"), "checks": [{
                    "id": "sum", "required": True, "argv": [sys.executable, "check_sum.py"],
                    "expected": {"sum": 5}, "fixtures": ["check_sum.py"], "timeout_seconds": 10}]}
        plan = folder / "plan.json"
        self.call(["qa-sensei", "plan", "--spec", save(folder / "spec.json", spec), "--out", plan])
        return {"plan": str(plan), "plan_sha256": sha(plan.read_bytes()), "suite": "addition",
                "expected_verdict": "failed" if tag == "baseline" else "passed"}


@unittest.skipUnless(shutil.which("qa-sensei"), "requires installed qa-sensei")
class RetainedBundleTests(CLI):
    def setUp(self):
        super().setUp()
        self.make_product()
        settings = self.freeze_qa("baseline")
        original = self.root / "baseline"
        self.call(["qa-sensei", "candidate", "--plan", settings["plan"], "--base-commit", self.base,
                   "--out", original / "candidate.json"])
        self.call(["qa-sensei", "run", "--plan", settings["plan"], "--plan-sha256", settings["plan_sha256"],
                   "--out", original / "bundle"])
        raw = self.call(["qa-sensei", "export", "--candidate", original / "candidate.json",
                         "--bundle", original / "bundle", "--task-id", "qa", "--suite", "addition"])
        (original / "export.json").write_bytes(raw)
        self.copy = self.root / "copied"
        original.rename(self.copy)
        self.candidate = json.loads((self.copy / "candidate.json").read_bytes())
        self.init(pilot(str(self.repo), self.base, baseline_id="qa", verify_id="verify"))
        self.settings = {"bundle": str(self.copy / "bundle"), "export": str(self.copy / "export.json"),
                         "suite": "addition", "expected_verdict": "failed",
                         "plan_sha256": settings["plan_sha256"], "export_sha256": sha(raw)}

    def test_original_qa_bytes_survive_relocation_and_restart(self):
        report = self.dispatch("qa", self.settings)["data"]
        task = self.task(report, "qa")
        self.assertEqual(task["state"], "passed", task)
        self.assertEqual(task["receipt"]["candidate"], self.candidate)
        for kind, source in [("qa_export", "export.json"), ("native_receipt", "bundle/receipt.json"),
                             ("qa_bundle_manifest", "bundle/manifest.json")]:
            ref = next(a for a in task["receipt"]["artifacts"] if a["kind"] == kind)
            destination = self.root / kind
            self.cli("export-artifact", "--sha256", ref["sha256"], "--output", destination)
            self.assertEqual(destination.read_bytes(), (self.copy / source).read_bytes())
        stdout_sha = sha(next((self.copy / "bundle/evidence").glob("*.stdout.log")).read_bytes())
        shutil.rmtree(self.copy)
        self.assertEqual(self.cli("resume")["data"], report)
        self.assertEqual(self.dispatch("qa", self.settings, revision=0)["data"], report)
        self.assertEqual(self.cli("gate", expected=3)["data"]["handoffs_used"], 1)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE artifact SET content=X'01' WHERE sha256=?",
                       (stdout_sha,))
        self.assertEqual(self.task(self.cli("report")["data"], "qa")["state"], "blocked")

    def test_complete_qa_bundle_can_be_rebuilt_from_journal_bytes(self):
        source = self.copy / "bundle"
        original_export = (self.copy / "export.json").read_bytes()
        original_files = {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()}
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")
        shutil.rmtree(self.repo)
        report = self.dispatch("qa", self.settings)["data"]
        task = self.task(report, "qa")
        self.assertEqual(task["state"], "passed", task)
        refs = {ref["kind"]: ref for ref in task["receipt"]["artifacts"]}
        marker = refs["qa_complete_marker"]
        self.assertEqual(marker["sha256"], sha(original_files[Path("COMPLETE")]))
        shutil.rmtree(self.copy)
        shutil.rmtree(self.db.with_name(self.db.name + ".runs"))
        self.assertEqual(self.cli("resume")["data"], report)
        self.assertEqual(report["handoffs_used"], 1)
        rebuilt = self.assert_journal_qa("qa", self.settings, self.candidate, original_export, entry_count=4)
        self.assertEqual({p.relative_to(rebuilt): p.read_bytes() for p in rebuilt.rglob("*") if p.is_file()},
                         original_files)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM artifact WHERE sha256=?", (marker["sha256"],))
        state = self.task(self.cli("report")["data"], "qa")
        self.assertEqual(state["state"], "blocked")
        self.assertIn("retained_artifact_integrity", state["blockers"])

    def assert_marker_refused_before_observation(self, reason):
        with closing(Journal(self.db)) as journal, patch.object(
                qa_adapter, "invoke", side_effect=AssertionError("Invalid marker must not trigger CLI observation.")):
            report = native_dispatch(journal, "qa", "observe-bundle", 1, self.settings)
        receipt = self.task(report, "qa")["receipt"]
        self.assertEqual((receipt["state"], receipt["effects"]), ("blocked", "unknown"))
        self.assertIn(reason, receipt["reason"])
        self.assertEqual(receipt["artifacts"], [])
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")

    def test_missing_completion_marker_never_settles_a_native_qa_bundle(self):
        (self.copy / "bundle" / "COMPLETE").unlink()
        self.assert_marker_refused_before_observation("no readable completion marker")

    def test_completion_marker_for_another_plan_never_settles(self):
        path = self.copy / "bundle" / "COMPLETE"
        save(path, json.loads(path.read_bytes()) | {"plan_sha256": "0" * 64})
        self.assert_marker_refused_before_observation("does not commit the reserved plan")

    def test_completion_marker_must_stay_byte_stable_during_native_collection(self):
        path = self.copy / "bundle" / "COMPLETE"
        calls = []

        def alter_after_gate(tool, args, cwd):
            calls.append(args[0])
            code, raw = invoke(tool, args, cwd)
            if args[0] == "gate":
                path.write_bytes(path.read_bytes() + b"\n")
            return code, raw

        with closing(Journal(self.db)) as journal, patch.object(qa_adapter, "invoke", side_effect=alter_after_gate):
            report = native_dispatch(journal, "qa", "observe-bundle", 1, self.settings)
        receipt = self.task(report, "qa")["receipt"]
        self.assertIn("gate", calls)
        self.assertNotIn("run", calls)
        self.assertEqual((receipt["state"], receipt["effects"]), ("blocked", "unknown"))
        self.assertIn("completion marker changed", receipt["reason"])
        self.assertEqual(receipt["artifacts"], [])

    def test_retained_bundle_keeps_original_export_and_only_verifies_it(self):
        original = (self.copy / "export.json").read_bytes()
        calls = []

        def observe(tool, args, cwd, **bounds):
            calls.append(args[0])
            self.assertIn(args[0], {"capabilities", "schema", "verify-export", "gate"})
            return invoke(tool, args, cwd, **bounds)

        with closing(Journal(self.db)) as journal, patch.object(qa_adapter, "invoke", side_effect=observe):
            report = native_dispatch(journal, "qa", "observe-bundle", 1, self.settings)
            task = self.task(report, "qa")
            self.assertEqual(task["state"], "passed", task)
            ref = next(a for a in task["receipt"]["artifacts"] if a["kind"] == "qa_export")
            self.assertEqual(journal.artifact(ref["sha256"]), original)
        self.assertEqual(calls.count("verify-export"), 1)
        self.assertEqual(calls.count("gate"), 1)
        self.assertEqual((self.repo / ".qa-observations").read_bytes(), b"-1\n")

    def assert_export_verification_holds(self, fault, reason):
        observed = self.repo / ".qa-observations"
        original = (self.copy / "export.json").read_bytes()
        calls = []

        def observe(tool, args, cwd, **bounds):
            operation = args[0]
            calls.append(operation)
            code, raw = invoke(tool, args, cwd, **bounds)
            if operation == "capabilities" and fault == "unavailable":
                report = json.loads(raw)
                report["operations"].remove("verify-export")
                return code, json.dumps(report).encode()
            if operation == "verify-export" and fault == "different-bytes":
                self.assertEqual(raw, original)
                return code, raw + b"\n"
            return code, raw

        with closing(Journal(self.db)) as journal, patch.object(qa_adapter, "invoke", side_effect=observe):
            report = native_dispatch(journal, "qa", "observe-bundle", 1, self.settings)
        receipt = self.task(report, "qa")["receipt"]
        self.assertEqual((receipt["state"], receipt["effects"]), ("blocked", "unknown"))
        self.assertIn(reason, receipt["reason"])
        self.assertNotIn("gate", calls)
        self.assertNotIn("run", calls)
        self.assertNotIn("export", calls)
        self.assertEqual((self.copy / "export.json").read_bytes(), original)
        self.assertEqual(observed.read_bytes(), b"-1\n")

    def test_missing_native_export_verifier_cannot_settle_new_qa(self):
        self.assert_export_verification_holds("unavailable", "requires native verify-export")

    def test_changed_native_export_bytes_cannot_settle_new_qa(self):
        self.assert_export_verification_holds("different-bytes", "could not reproduce")

    def test_fresh_qa_resume_checks_the_verifier_before_export(self):
        # Restore only the completed synthetic producer evidence for a fresh
        # reservation whose caller lost the response. Recovery cannot run it.
        root = self.root / "unacknowledged"
        root.mkdir()
        tool = executable("qa-sensei")
        settings = {k: self.settings[k] for k in ("suite", "expected_verdict", "plan_sha256")}
        settings["plan"] = str(self.copy / "bundle" / "plan.json")
        calls = []

        def prepare(h):
            details = qa_adapter.prepare(h, settings, root, journal)
            return {"component": "qa-sensei", "tool": tool, "root": str(root), "settings": settings,
                    "created_at": "fixture", **details}

        def old_cli(tool, args, cwd, **bounds):
            calls.append(args[0])
            self.assertIn(args[0], {"capabilities", "schema"})
            code, raw = invoke(tool, args, cwd, **bounds)
            if args[0] == "capabilities":
                offered = json.loads(raw)
                offered["operations"].remove("verify-export")
                raw = canonical(offered)
            return code, raw

        with closing(Journal(self.db)) as journal:
            h, _ = journal.dispatch_intent("qa", "original-qa", 1, settings, prepare)
            shutil.copytree(self.copy / "bundle", Path(h["native"]["run_ref"]))
            shutil.copyfile(self.copy / "candidate.json", root / "candidate.json")
            with patch.object(qa_adapter, "invoke", side_effect=old_cli):
                report = native_resume(journal)
            task = self.task(report, "qa")
            self.assertEqual(task["receipt"]["effects"], "unknown")
            self.assertIn("requires native verify-export", task["receipt"]["reason"])
            self.assertEqual(report["handoffs_used"], 1)
            self.assertEqual([x["operation_id"] for x in report["unresolved_operations"]], ["original-qa"])
        self.assertIn("capabilities", calls)
        self.assertTrue({"export", "gate", "run", "verify-export"}.isdisjoint(calls))
        self.assertEqual((self.repo / ".qa-observations").read_bytes(), b"-1\n")

    def test_missing_evidence_and_schema_conflict(self):
        p = self.copy / "bundle/receipt.json"
        p.write_bytes(p.read_bytes() + b" ")
        report = self.dispatch("qa", self.settings)["data"]
        self.assertEqual(self.task(report, "qa")["receipt"]["effects"], "unknown")
        self.assertEqual(report["unresolved_operations"][0]["operation_id"], "op-qa")
        altered = self.settings | {"suite": "another"}
        self.assertEqual(self.dispatch("qa", altered, expected=3)["error"]["code"], "operation_conflict")

    def test_new_schema_rejected_before_reservation(self):
        p = self.copy / "export.json"
        doc = json.loads(p.read_bytes())
        doc["schema"] = "sensei.qa/2.0"
        save(p, doc)
        self.settings["export_sha256"] = sha(p.read_bytes())
        self.dispatch("qa", self.settings, expected=3)
        self.assertEqual(self.cli("report")["data"]["handoffs_used"], 0)

    def test_incomplete_frozen_plan_refused_before_reservation(self):
        path = self.copy / "bundle/plan.json"
        original = path.read_bytes()
        for edit in (lambda doc: doc.pop("spec"), lambda doc: doc.pop("checks"),
                     lambda doc: doc["checks"][0].pop("fixtures")):
            doc = json.loads(original)
            edit(doc)
            save(path, doc)
            refused = self.dispatch("qa", self.settings | {"plan_sha256": sha(path.read_bytes())}, expected=2)
            self.assertEqual(refused["error"]["code"], "invalid_contract")
        self.assertEqual(self.cli("status")["data"]["handoffs_used"], 0)

    def test_bundle_without_verify_export_still_requires_a_complete_gate(self):
        calls = []
        def incomplete_gate(tool, args, cwd):
            calls.append(args[0])
            code, raw = invoke(tool, args, cwd)
            gate = json.loads(raw)
            del gate["verdict"]
            return code, canonical(gate)
        with closing(Journal(self.db)) as journal, patch.object(qa_adapter, "capabilities",
                return_value=["candidate", "run", "gate", "export"]), patch.object(qa_adapter, "invoke", side_effect=incomplete_gate):
            report = native_dispatch(journal, "qa", "observe-bundle", 1, self.settings)
        self.assertEqual(calls, ["gate"])
        receipt = self.task(report, "qa")["receipt"]
        self.assertEqual((receipt["state"], receipt["effects"]), ("blocked", "unknown"))
        self.assertIn("QA gate", receipt["reason"])


class QAIndexLimits(unittest.TestCase):
    def test_manifest_limits_fail_without_truncation(self):
        entries = [{"path": f"entry-{i}", "sha256": sha(str(i).encode()), "size": 1 << 20}
                   for i in range(66)]
        self.assertEqual(qa_manifest_entries({"artifacts": entries}), entries)
        for name, invalid in (
            ("67 entries", entries + [entries[-1] | {"path": "extra"}]),
            ("oversized leaf", entries[:-1] + [entries[-1] | {"size": (1 << 20) + 1}]),
        ):
            with self.subTest(name=name), self.assertRaises(Refusal) as refused:
                qa_manifest_entries({"artifacts": invalid})
            self.assertEqual(refused.exception.code, "artifact_integrity")


class QAIndexFixture(CLI):
    # Combined stdout and stderr allowance per check in the pinned QA profile.
    COMBINED_OUTPUT_BYTES = 1 << 20

    def make_indexed_product(self, *, full_logs=False):
        """Prepare self.repo and self.base for the 32-check plan.

        Callers that need a Manager journal initialize their own pilot.
        Only the result projection needs the full per-check log allowance.
        """
        self.make_product()
        # Keep all 64 streams distinct so content deduplication cannot hide a
        # missing entry or turn this into another small-bundle test.
        diagnostic = "print(i, file=sys.stderr)\n"
        if full_logs:
            diagnostic = (
                "line = f'addition check {i:02d}\\n'.encode('ascii')\n"
                f"count, tail = divmod({self.COMBINED_OUTPUT_BYTES} - len(answer), len(line))\n"
                "sys.stderr.buffer.write(line * count + line[:tail])\n")
        (self.repo / "check_many.py").write_text(
            "import json, sys\nfrom arithmetic import add\n"
            "i = int(sys.argv[1])\n"
            "with open('.qa-observations', 'a') as ledger: print(i, file=ledger)\n"
            "answer = (json.dumps({'version': 1, 'status': 'passed', 'effects': [], "
            "'observed': {'sum': add(2, 3), 'index': i}}) + '\\n').encode('ascii')\n"
            "sys.stdout.buffer.write(answer)\n" + diagnostic)
        self.git("add", "check_many.py")
        self.git("commit", "-qm", "Distinct QA streams")
        self.base = self.git("rev-parse", "HEAD")

    def make_indexed_plan(self):
        checks = [{"id": f"sum-{i}" if i else "sum", "required": True, "fixtures": ["check_many.py"],
                   "argv": [sys.executable, "check_many.py", str(i)], "timeout_seconds": 10,
                   "expected": {"sum": 5, "index": i}} for i in range(32)]
        spec = {"version": 1, "workflow_id": "addition-pilot", "repository": str(self.repo),
                "candidate_commit": self.base, "checks": checks}
        plan = self.root / "plan.json"
        self.call(["qa-sensei", "plan", "--spec", save(self.root / "spec.json", spec), "--out", plan])
        candidate = self.root / "candidate.json"
        self.call(["qa-sensei", "candidate", "--plan", plan, "--base-commit", self.base, "--out", candidate])
        return plan, candidate, [check["id"] for check in checks]


@unittest.skipUnless(shutil.which("qa-sensei"), "requires installed qa-sensei")
class FullQAIndex(QAIndexFixture):
    def test_maximum_qa_index_survives_journal_only_replay(self):
        self.make_indexed_product()
        self.init(pilot(str(self.repo), self.base))
        plan, candidate, _ = self.make_indexed_plan()
        settings = {"plan": str(plan), "plan_sha256": sha(plan.read_bytes()),
                    "suite": "addition", "expected_verdict": "failed"}
        report = self.dispatch("qualify", settings)["data"]
        task = self.task(report, "qualify")
        self.assertEqual(task["state"], "passed", task)
        source = Path(task["receipt"]["component_run_ref"])
        export = self.call(["qa-sensei", "export", "--bundle", source, "--candidate", candidate,
                            "--task-id", "qualify", "--suite", "addition"])
        expected = json.loads(candidate.read_bytes())
        marker = (source / "COMPLETE").read_bytes()
        observations = (self.repo / ".qa-observations").read_text().splitlines()
        self.assertEqual(observations, list(map(str, range(32))))
        shutil.rmtree(self.repo)
        shutil.rmtree(self.db.with_name(self.db.name + ".runs"))
        plan.unlink()
        candidate.unlink()
        rebuilt = self.assert_journal_qa("qualify", settings, expected, export, entry_count=66)
        self.assertEqual((rebuilt / "COMPLETE").read_bytes(), marker)
        self.assertEqual(self.cli("resume")["data"], report)
        self.assertEqual(report["handoffs_used"], 1)


class CompatibilityTests(CLI):
    def setUp(self):
        super().setUp()
        self.plan = pilot(str(self.root), "a" * 40)
        self.plan_path = save(self.root / "workflow.json", self.plan)

    def test_legacy_journal_keeps_existing_routes_and_operations(self):
        self.cli("init", "--plan", self.plan_path, "--operation-id", "initialize")
        self.assertEqual(self.dispatch("qualify", {}, expected=3)["error"]["code"], "route_mismatch")
        h = self.cli("claim", "--task-id", "qualify", "--operation-id", "existing", "--expected-revision", 1)
        self.assertEqual(h["data"]["dispatch"], "not_performed")
        self.assertEqual(self.cli("resume")["data"]["dispatch"], "operator_driven_only")
        self.cli("init", "--native", "--plan", self.plan_path, "--operation-id", "upgrade",
                 "--expected-revision", 2, expected=3)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT attempts FROM task WHERE id='qualify'").fetchone()[0], 1)

    def test_native_journal_fences_old_clients_and_manual_bypass(self):
        self.init(self.plan)
        old_mode = self.cli("init", "--plan", self.plan_path, "--operation-id", "legacy",
                            "--expected-revision", 1, expected=3)
        self.assertEqual(old_mode["error"]["code"], "route_mismatch")
        self.cli("claim", "--task-id", "qualify", "--operation-id", "manual", "--expected-revision", 1, expected=3)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            with self.assertRaisesRegex(sqlite3.OperationalError, "manager_native_v1"):
                db.execute("SELECT * FROM workflow WHERE id=1").fetchone()
        self.assertEqual(self.cli("status")["data"]["handoffs_used"], 0)

    def test_native_journal_requires_both_candidate_gates_before_continuity(self):
        self.plan["tasks"][-1]["dependencies"] = ["review"]
        for approval in self.plan["approvals"].values():
            approval["digest"] = behavior_digest(self.plan)
        result = self.cli("init", "--native", "--plan", save(self.root / "workflow.json", self.plan),
                          "--operation-id", "incomplete-plan", expected=3)
        self.assertEqual(result["error"]["code"], "unsupported_native_plan")

    def test_unknown_version_fails_before_writes(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("PRAGMA user_version=17")
        self.assertEqual(self.cli("init", "--native", "--plan", self.plan_path, "--operation-id", "new",
                                  expected=3)["error"]["code"], "unsupported_journal")
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 17)
            self.assertEqual(db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0], 0)


@unittest.skipUnless(shutil.which("qa-sensei"), "requires installed qa-sensei")
class NativeObservationTests(CLI):
    def baseline(self, edit):
        self.make_product()
        script = self.repo / "check_sum.py"
        script.write_text(edit(script.read_text()))
        self.git("add", "check_sum.py")
        self.git("commit", "-qm", "Freeze the baseline oracle")
        self.base = self.git("rev-parse", "HEAD")
        self.init(pilot(str(self.repo), self.base))
        return self.dispatch("qualify", self.freeze_qa("baseline"))["data"]

    def test_oracle_can_report_its_observed_mismatch_and_exit_one(self):
        report = self.baseline(lambda script: script.replace("'status':'passed'", "'status':'failed'") + "raise SystemExit(1)\n")
        self.assertEqual(self.task(report, "qualify")["state"], "passed")

    def test_nonzero_exit_without_observations_cannot_qualify_the_bug(self):
        report = self.baseline(lambda script: "raise SystemExit(1)\n")
        self.assertEqual(self.task(report, "qualify")["state"], "failed")
        self.assertEqual(self.task(report, "implement")["state"], "blocked")

    def test_unsettled_effect_survives_resume_with_original_observations(self):
        report = self.baseline(lambda script: script.replace("'count':1", "'disposition':'unknown'"))
        receipt = self.task(report, "qualify")["receipt"]
        self.assertEqual((receipt["state"], receipt["effects"]), ("blocked", "unknown"))
        native = next(a for a in receipt["artifacts"] if a["kind"] == "native_receipt")
        self.cli("export-artifact", "--sha256", native["sha256"], "--output", self.root / "original.json")
        check = json.loads((self.root / "original.json").read_bytes())["checks"][0]
        self.assertEqual(check["effects"], [{"kind": "observation", "disposition": "unknown"}])
        self.assertEqual(self.cli("resume")["data"], report)
        self.assertEqual(self.cli("gate", expected=3)["data"]["unresolved_operations"][0]["effects"], "unknown")
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")
