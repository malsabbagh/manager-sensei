"""Opt-in four-installed-CLI control using disposable synthetic state only."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import sys
import time
from unittest.mock import patch

from manager_sensei.core import Journal, Refusal, TYPED_REVIEW_PROFILE, sha as document_sha
from manager_sensei.current_gate import current_gate
from manager_sensei.review_adapter import inventory, validate_inventory
from manager_sensei.review_install import VERSION, provenance
from test_native import CLI, pilot, save, sha


PILOT_READY = (
    all(os.environ.get(k) for k in ("CODE_SENSEI_FIXTURE_SOURCE", "MANAGER_CLI"))
    and all(shutil.which(n) for n in ("code-sensei", "review-sensei", "qa-sensei", "manager-sensei"))
)


class InstalledPilot(CLI):
    def setUp(self):
        if not PILOT_READY:
            if os.environ.get("MANAGER_REQUIRE_PILOT") == "1":
                self.fail("MANAGER_REQUIRE_PILOT=1 requires CODE_SENSEI_FIXTURE_SOURCE, "
                          "MANAGER_CLI, and all four Sensei CLIs on PATH")
            self.skipTest("needs four pinned installed CLIs and the published Code Sensei fixture worker")
        super().setUp()

    def code_cli(self, *args):
        return json.loads(self.call(["code-sensei", "--state-dir", self.root / "state", "--json", *map(str, args)]))["data"]

    def assert_native_inventory_framing(self):
        framing = self.root / "framing.patch"
        patch = (b"diff --git a/source.py b/source.py\nindex 1234567..2345678 100644\n"
                 b"--- a/source.py\n+++ b/source.py\n@@ -1 +1 @@\n-old\r\n"
                 + "+new\u2028continued\r\n".encode())
        args = ["review-sensei", "plan", "--diff", framing, "--json", "--diff-inventory-only"]
        framing.write_bytes(patch)
        observed = validate_inventory(self.call(args), patch)
        self.assertEqual(observed["diff_sha256"], sha(patch))
        self.assertEqual(observed["hunks"], [{"index": 1, "path": "source.py"}])
        transported = patch.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        framing.write_bytes(transported)
        self.call(args, expected=2)
        with self.assertRaisesRegex(Refusal, "LF-delimited Git diff headers"):
            inventory(transported)

    def fixture_run(self):
        # Same disposable synthetic worker protocol and admission as Code Sensei's
        # installed walkthrough. It can correct one generated arithmetic function.
        published = Path(os.environ["CODE_SENSEI_FIXTURE_SOURCE"]) / "tests/fixtures/fake_codex.py"
        worker = self.root / "worker"
        worker_text = published.read_text().replace("#!/usr/bin/env python3", "#!" + sys.executable, 1)
        worker.write_text(worker_text)
        worker.chmod(0o700)
        runner = self.root / "check-launcher"
        runner.write_text("#!" + sys.executable + "\nimport os,sys\na=sys.argv[sys.argv.index('--')+1:]\nos.execv(a[0],a)\n")
        runner.chmod(0o700)
        registration = self.root / "registration.json"
        registration.write_bytes(self.call(["code-sensei", "--state-dir", self.root / "state", "--json",
            "register-repository", self.repo, "--workspace-root", self.root / "worktrees"]))
        reg = json.loads(registration.read_bytes())["data"]
        fixture = {"profile_id": "addition-test-only", "qualification": "synthetic", "adapter": "codex-cli",
                   "executable_path": str(worker), "executable_sha256": sha(worker.read_bytes()),
                   "runtime_version": "0.163.0", "model": "synthetic", "reasoning_effort": "low",
                   "service_tier": None, "inference_destination_id": "local-fixture", "permission_policy": {},
                   "permission_policy_digest": sha(b"{}"), "toolchain_read_roots": [], "credential_source_ref": None,
                   "qualification_receipt_ids": []}
        profile = self.code_cli("register-profile", "--profile", save(self.root / "profile.json", fixture))
        self.code_cli("configure-sandbox", "--executable", runner)
        reviewer = Path(shutil.which("review-sensei"))
        self.assertEqual(reviewer.parent.resolve(), Path(sys.executable).parent.resolve())
        self.assertEqual(self.call([reviewer, "--version"]).strip(), VERSION.encode())
        self.reviewer = reviewer
        self.code_cli("configure-review", "--config", self.config, "--fixture-response", self.response,
                "--executable", reviewer, "--python-executable", reviewer.with_name("python"))
        spec = {"task_id": "addition-fix", "revision": 1, "goal": "Correct the addition function.",
                "non_goals": ["No network, publication or other changes."],
                "repository": {"registration_id": reg["registration_id"], "base_commit": self.base, "base_ref": "main"},
                "scope": {"files": ["arithmetic.py"], "operations": ["modify"]},
                "criteria": [{"id": "sum", "description": "Correct sum.", "check_ids": ["developer-total"]}],
                "checks": [{"id": "developer-total", "argv": [sys.executable, "-B", "check.py"], "cwd": ".",
                            "timeout_seconds": 10, "expected_exit_code": 0, "criterion_ids": ["sum"], "required": True}],
                "execution": {"adapter": "codex-cli", "profile_id": profile["profile_id"], "profile_digest": profile["digest"]},
                "permissions": {"local_edit": True, "local_commit": True, "inference_destination_id": "local-fixture",
                                "allowed_effects": ["execute", "verify", "commit_candidate"]},
                "budget": {"max_attempts": 1, "attempt_seconds": 15, "total_active_seconds": 60,
                           "max_output_bytes": 1048576, "hard_cost_usd": None, "hard_tokens": None},
                "review": {"required": True, "integration": "reviewsensei", "contract": VERSION + "/v1",
                           "config_digest": sha(self.config.read_bytes()), "require_full_coverage": True},
                "publication": None, "qualification": "synthetic"}
        path = self.root / "task.json"
        run = self.code_cli("submit", "--spec", save(path, spec), "--key", "fixture-submit")
        self.code_cli("authorize", run["run_id"], "--decision-digest", run["spec_digest"],
                "--scope", "execute", "verify", "commit_candidate")
        return {"state_dir": str(self.root / "state"), "registration": str(registration),
                "registration_sha256": sha(registration.read_bytes()), "spec": str(path), "spec_sha256": sha(path.read_bytes()),
                "spec_digest": run["spec_digest"], "run_id": run["run_id"], "run_revision": run["revision"],
                "candidate": str(self.root / "shared.json")}

    def read_qa_export(self, report, task_id, candidate_path):
        bundle = self.task(report, task_id)["receipt"]["component_run_ref"]
        return self.call(["qa-sensei", "export", "--bundle", bundle, "--candidate", candidate_path,
                          "--task-id", task_id, "--suite", "addition"])

    def instrument(self, *, keyed=False):
        # Kill only this test's Manager process after the real child CLI returns.
        # The production adapter has no crash switch or arbitrary command option.
        folder = self.root / "instrumented"
        folder.mkdir()
        self.calls = self.root / "calls.jsonl"
        wrappers = () if keyed else ("code-sensei", "qa-sensei")
        for name in wrappers:
            actual = shutil.which(name)
            script = folder / name
            script.write_text("#!" + sys.executable + "\nimport json,os,signal,subprocess,sys\n"
                + f"name={name!r}\nargs=sys.argv[1:]\n"
                + f"with open({str(self.calls)!r},'a') as f: f.write(json.dumps([name,args])+'\\n')\n"
                + f"program={actual!r}\n"
                + "rc=subprocess.call([program,*args])\n"
                + "if os.environ.get('PILOT_LOSE_ACK')==name and "
                  "(('start' in args and '--key' in args) or args[0]=='run' or '--outcome' in args):\n"
                  "    os.kill(os.getppid(),signal.SIGKILL)\nsys.exit(rc)\n")
            script.chmod(0o700)
        self.env["PATH"] = str(folder) + os.pathsep + self.env["PATH"]
        # Exercise the installed CLI's public main without replacing the
        # qualified Review launcher. Controls affect only this test process.
        # A keyed transfer verifies the actual QA and Code launchers. Observe the
        # adapter call inside this test process instead of replacing the CLI.
        keyed_observer = (
            "from manager_sensei import qa_adapter, current_gate, keyed_adapter\n"
            "owner_call = keyed_adapter.invoke\n"
            "def observe_owner(tool, args, cwd, **bounds):\n"
            f"    with open({str(self.calls)!r}, 'a') as stream:\n"
            "        stream.write(json.dumps(['code-sensei', list(map(str, args))]) + '\\n')\n"
            "    return owner_call(tool, args, cwd, **bounds)\n"
            "keyed_adapter.invoke = observe_owner\n"
            "qa_call = qa_adapter.invoke\n"
            "def observe_qa(tool, args, cwd, **bounds):\n"
            f"    with open({str(self.calls)!r}, 'a') as stream:\n"
            "        stream.write(json.dumps(['qa-sensei', list(map(str, args))]) + '\\n')\n"
            "    result = qa_call(tool, args, cwd, **bounds)\n"
            "    if args[0] == 'run' and os.environ.get('PILOT_LOSE_ACK') == 'qa-sensei':\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n"
            "    return result\n"
            "qa_adapter.invoke = current_gate.invoke = observe_qa\n"
        ) if keyed else ""
        hook = self.root / "manager_control.py"
        hook.write_text(
            "import json, os, signal, sys\n"
            "from manager_sensei.cli import main\n"
            "from manager_sensei import review_adapter, review_install\n"
            "from manager_sensei.core import Refusal\n"
            "call = review_adapter.isolated_call\n"
            "qualify = review_adapter.qualify_installation\n"
            "checks = 0\n"
            "def observe_qualification(tool, **options):\n"
            "    global checks\n"
            "    checks += 1\n"
            "    fault = os.environ.get('PILOT_REVIEW_FAULT')\n"
            "    if (fault, checks) in [('before-commit', 3), ('after-commit', 4)]:\n"
            "        raise Refusal('unqualified_review_cli', 'Synthetic install drift.', 3)\n"
            "    return qualify(tool, **options)\n"
            "review_adapter.qualify_installation = observe_qualification\n"
            "read = review_install.read\n"
            "def observe_read(path):\n"
            "    raw = read(path)\n"
            "    if path.name == 'direct_url.json' and os.environ.get('PILOT_REVIEW_FAULT') == 'wheel':\n"
            "        origin = json.loads(raw)\n"
            "        origin['archive_info'] = {'hashes': {'sha256': '0' * 64}}\n"
            "        return json.dumps(origin).encode()\n"
            "    if path.name == 'review_evidence.py' and os.environ.get('PILOT_REVIEW_FAULT') == 'typed-payload':\n"
            "        return raw + b'\\n'\n"
            "    if path.name == 'top_level.txt' and os.environ.get('PILOT_REVIEW_FAULT') == 'payload':\n"
            "        return raw + b'\\n'\n"
            "    return raw\n"
            "def observe_call(tool, args, cwd, **bounds):\n"
            f"    with open({str(self.calls)!r}, 'a') as stream:\n"
            "        stream.write(json.dumps(['review-sensei', list(map(str, args))]) + '\\n')\n"
            "    if '--diff-inventory-only' in args and os.environ.get('PILOT_REVIEW_FAULT') == 'inventory':\n"
            "        return 2, b''\n"
            "    if '--diff-inventory-only' in args and os.environ.get('PILOT_REVIEW_FAULT') == 'inventory-io':\n"
            "        raise OSError('synthetic inventory probe unavailable')\n"
            "    result = call(tool, args, cwd, **bounds)\n"
            "    if '--review-evidence' in args and os.environ.get('PILOT_REVIEW_FAULT') == 'missing-typed':\n"
            "        args[args.index('--review-evidence') + 1].unlink()\n"
            "    if '--outcome' in args and os.environ.get('PILOT_LOSE_ACK') == 'review-sensei':\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n"
            "    return result\n"
            "review_install.read = observe_read\n"
            "review_adapter.isolated_call = observe_call\n"
            + keyed_observer + "raise SystemExit(main())\n")
        self.manager = [sys.executable, "-I", hook]

    def interrupted(self, task, settings, binary):
        revision = self.cli("status")["data"]["revision"]
        self.env["PILOT_LOSE_ACK"] = binary
        try:
            self.call([*self.manager, "dispatch", "--task-id", task, "--db", self.db,
                       "--operation-id", "op-" + task, "--expected-revision", str(revision),
                       "--input", save(self.root / "settings.json", settings)], expected=-signal.SIGKILL)
        finally:
            self.env.pop("PILOT_LOSE_ACK")
        report = self.cli("gate", expected=3)["data"]
        self.assertEqual([o["operation_id"] for o in report["unresolved_operations"]], ["op-" + task])

    def assert_replay_subjects(self, final):
        """A single inconsistent read is a hold, not a reason to rerun a component."""
        calls = self.calls.read_bytes()
        with closing(Journal(self.db)) as journal:
            original = journal.operation
            subject = final["candidate"]
            for name in ("review", "qa", "continuity"):
                receipt = self.task(final, name)["receipt"]
                dispatch_id = receipt["handoff_operation_id"]
                settlement_id = "receipt." + document_sha(receipt)
                for key, change in (
                    (dispatch_id, {"candidate": subject | {"tree": "0" * 40}}),
                    (dispatch_id, {"candidate": subject | {"fixture_sha256": "0" * 64}}),
                    (settlement_id, {"state": "failed"}),
                    (settlement_id, {"task_id": "implement"}),
                ):
                    def read(op, key=key, change=change, **kwargs):
                        observed = original(op, **kwargs)
                        return observed | change if op == key else observed

                    with self.subTest(stage=name, change=change), patch.object(journal, "operation", side_effect=read):
                        held, status = current_gate(journal)
                        self.assertEqual(status, 3)
                        self.assertFalse(held["native_evidence_complete"])
                        self.assertIn("native_obligation_mismatch", self.task(held, name)["blockers"])
                        self.assertEqual(held["current_candidate"]["reason"], "no_complete_native_candidate")
            self.assertEqual(journal.report(), final)
        self.assertEqual(self.calls.read_bytes(), calls)

    def test_candidate_across_installed_components(self):
        self.run_pilot(typed=False)

    def test_typed_candidate_across_installed_components(self):
        self.run_pilot(typed=True)

    def run_pilot(self, *, typed):
        if os.environ.get("MANAGER_PILOT_OUT"):
            # An explicitly selected new output preserves the complete disposable
            # pilot for inspection; ordinary unittest runs clean up their fixtures.
            self.root = Path(os.environ["MANAGER_PILOT_OUT"] + ("-typed" if typed else "")).resolve()
            self.root.mkdir(mode=0o700, parents=False, exist_ok=False)
            self.db = self.root / "journal.db"

        self.assert_native_inventory_framing()
        self.make_product()
        self.config = self.root / "review.yml"
        self.config.write_text("schema: 1\n")
        self.response = self.root / "fixture.json"
        save(self.response, {"summary": "Checked the arithmetic correction.", "comments": []})
        original = pilot(str(self.repo), self.base)
        request = {k: original[k] for k in ("workflow_id", "behavior", "source", "routes", "limits")}
        request.update(schema="sensei.manager.request/1.0", write_paths=["arithmetic.py"])
        if typed:
            request["routes"]["review"]["profile_ref"] = TYPED_REVIEW_PROFILE
        planned = self.call([*self.manager, "plan", "--native", "--input", save(self.root / "request.json", request),
                             "--behavior-authority-ref", "fixture:existing", "--implementation-authority-ref", "fixture:existing"])
        plan = json.loads(planned)["data"]
        self.assertEqual(plan["routes"]["code"]["profile_ref"], "cli:code-sensei")
        self.init(plan)
        self.instrument()
        baseline = self.freeze_qa("baseline")
        baseline_path = self.root / "baseline-candidate.json"
        self.call(["qa-sensei", "candidate", "--plan", baseline["plan"], "--base-commit", self.base,
                   "--out", baseline_path])
        baseline_candidate = json.loads(baseline_path.read_bytes())
        first = self.dispatch("qualify", baseline)["data"]
        self.assertEqual(self.task(first, "qualify")["state"], "passed", self.task(first, "qualify"))
        baseline_export = self.read_qa_export(first, "qualify", baseline_path)
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")
        # Code Sensei registration also checks ignored files. Preserve this disposable
        # baseline observation outside its source before admitting the implementation.
        (self.repo / ".qa-observations").rename(self.root / "baseline-observations")
        settings = self.fixture_run()
        wrong_registration = json.loads(Path(settings["registration"]).read_bytes())
        wrong_registration["data"]["path"] = str(self.root / "other-checkout")
        wrong_file = Path(save(self.root / "other-registration.json", wrong_registration))
        self.dispatch("implement", settings | {"registration": str(wrong_file),
                      "registration_sha256": sha(wrong_file.read_bytes())}, expected=3)
        self.assertEqual(self.cli("status")["data"]["handoffs_used"], 1)
        self.interrupted("implement", settings, "code-sensei")
        deadline = time.monotonic() + 45
        while True:
            native = self.code_cli("status", settings["run_id"])
            if native["state"] in {"blocked", "failed", "accepted"} or time.monotonic() >= deadline:
                break
            time.sleep(.1)
        self.assertEqual(native["state"], "accepted", native["blockers"])
        # Code Sensei owns its worktree. Freeze a disposable checkout of its exact
        # committed candidate and let the public QA CLI supply the shared manifest.
        self.git("checkout", "--detach", native["candidate"]["commit"])
        qa = self.freeze_qa("candidate")
        self.call(["qa-sensei", "candidate", "--plan", qa["plan"], "--base-commit", self.base,
                   "--out", settings["candidate"]])
        code = self.cli("resume")["data"]
        implementation = self.task(code, "implement")
        self.assertEqual(implementation["state"], "passed", implementation)
        self.assertEqual(implementation["native_operation"]["component"], "code-sensei")
        self.assertEqual(implementation["receipt"]["component_run_ref"], settings["run_id"])
        artifacts = implementation["receipt"]["artifacts"]
        self.assertEqual({a["producer"] for a in artifacts}, {"code-sensei"})
        self.assertCountEqual([a["kind"] for a in artifacts], [
            "native_receipt", "candidate_manifest", "developer_tests", "patch",
            "code_sensei_status", "code_sensei_registration", "code_sensei_events",
        ])
        registration = next(a for a in artifacts if a["kind"] == "code_sensei_registration")
        self.assertEqual(registration["sha256"], settings["registration_sha256"])
        response = self.response
        if typed:
            response = self.root / "typed-response.json"
            save(response, {"summary": "Checked the arithmetic correction.", "candidates": []})
        review_settings = {"config": str(self.config), "config_sha256": sha(self.config.read_bytes()),
                           "fixture_response": str(response), "fixture_sha256": sha(response.read_bytes())}
        # Refuse missing inventory and same-version artifact substitutions
        # before changing the journal or starting Review. No foreign command
        # receives the candidate and no inference is performed.
        before = self.cli("report")["data"]
        events = self.cli("events")["data"]
        refusal_probes = (("wheel", "unqualified_review_cli", []),
                          ("payload", "unqualified_review_cli", []),
                          ("typed-payload", "unqualified_review_cli", []),
                          ("inventory-io", "review_inventory_unavailable", ["--version", "plan"]),
                          ("inventory", "review_inventory_unavailable", ["--version", "plan"]),
                          ("before-commit", "unqualified_review_cli", ["--version", "plan", "plan"]))
        for fault, code, probes in refusal_probes:
            with self.subTest(fault=fault):
                database = self.db.read_bytes()
                before_calls = len(self.calls.read_text().splitlines())
                self.env["PILOT_REVIEW_FAULT"] = fault
                try:
                    refusal = self.dispatch("review", review_settings, expected=3)
                    self.assertEqual(refusal["error"]["code"], code)
                finally:
                    self.env.pop("PILOT_REVIEW_FAULT")
                self.assertEqual(self.cli("report")["data"], before)
                self.assertEqual(self.cli("events")["data"], events)
                self.assertEqual(self.db.read_bytes(), database)
                added = [json.loads(line) for line in self.calls.read_text().splitlines()[before_calls:]]
                self.assertEqual([(name, args[0]) for name, args in added], [("review-sensei", op) for op in probes])
        # On a disposable journal copy the same refusal during launch preserves
        # the committed operation and its blocked receipt, but never invokes Review.
        main_db = self.db
        self.db = self.root / "launch-drift.db"
        with closing(sqlite3.connect(main_db)) as source, closing(sqlite3.connect(self.db)) as target:
            source.backup(target)
        before_calls = len(self.calls.read_text().splitlines())
        self.env["PILOT_REVIEW_FAULT"] = "after-commit"
        try:
            drifted = self.dispatch("review", review_settings)["data"]
        finally:
            self.env.pop("PILOT_REVIEW_FAULT")
        receipt = self.task(drifted, "review")["receipt"]
        self.assertEqual((receipt["state"], receipt["effects"]), ("blocked", "unknown"))
        self.assertEqual(drifted["handoffs_used"], before["handoffs_used"] + 1)
        self.assertEqual(self.dispatch("review", review_settings, revision=0)["data"], drifted)
        added = [json.loads(line) for line in self.calls.read_text().splitlines()[before_calls:]]
        self.assertEqual([(name, args[0]) for name, args in added],
                         [("review-sensei", op) for op in ("--version", "plan", "plan")])
        if typed:
            # A real successful process with a missing output must not be
            # represented by a partial v2 terminal checkpoint.
            self.db = self.root / "missing-typed.db"
            with closing(sqlite3.connect(main_db)) as source, closing(sqlite3.connect(self.db)) as target:
                source.backup(target)
            self.env["PILOT_REVIEW_FAULT"] = "missing-typed"
            try:
                missing = self.dispatch("review", review_settings)["data"]
            finally:
                self.env.pop("PILOT_REVIEW_FAULT")
            receipt = self.task(missing, "review")["receipt"]
            self.assertEqual((receipt["state"], receipt["effects"]), ("blocked", "unknown"))
            with closing(Journal(self.db)) as journal:
                self.assertIsNone(journal.operation("capture." + document_sha("op-review")))
                missing_root = Path(journal.operation("op-review", kind="dispatch.v1")["native"]["root"])
            self.assertIn("typed Review terminal capture", receipt["reason"])
            no_retry, frozen_db = self.calls.read_bytes(), self.db.read_bytes()
            self.assertEqual(self.cli("resume")["data"], missing)
            self.assertEqual(self.cli("gate", expected=3)["data"], missing)
            self.assertEqual(self.calls.read_bytes(), no_retry)
            self.assertEqual(self.db.read_bytes(), frozen_db)
        # A separate copy at this revision demonstrates the one-shot status gap.
        self.db = self.root / "lost-review.db"
        with closing(sqlite3.connect(main_db)) as source, closing(sqlite3.connect(self.db)) as target:
            source.backup(target)
        self.interrupted("review", review_settings, "review-sensei")
        if typed:
            with closing(Journal(self.db)) as journal:
                op = journal.operation("op-review", kind="dispatch.v1")
                self.assertIsNone(journal.operation("capture." + document_sha("op-review")))
                run_root = Path(op["native"]["root"])
                proof = json.loads((run_root / "typed.json").read_bytes())
                self.assertEqual(proof["stage_output"]["candidates"], [])
                self.assertEqual(proof["exit_code"], 0)
                # Even real output files are not trustworthy terminal evidence.
                (run_root / "result.json").unlink()
                (run_root / "outcome.json").unlink()
        lost_calls = self.calls.read_bytes()
        lost = self.cli("resume")["data"]
        self.assertEqual(self.task(lost, "review")["receipt"]["effects"], "unknown")
        self.assertFalse(self.cli("gate", expected=3)["data"]["complete"])
        self.dispatch("review", review_settings, revision=0)
        self.assertEqual(self.cli("resume")["data"]["revision"], lost["revision"])
        self.assertEqual(self.calls.read_bytes(), lost_calls)
        self.db = main_db
        # Lose just the journal settlement after the one-shot exit/documents were
        # durably captured. A new Manager process can verify the captured bytes.
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TRIGGER lose_settlement BEFORE INSERT ON event WHEN NEW.kind='native_receipt.v1' "
                       "BEGIN SELECT RAISE(ABORT, 'simulated lost settlement'); END")
        try:
            self.dispatch("review", review_settings, expected=4)
        finally:
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("DROP TRIGGER IF EXISTS lose_settlement")
        with closing(sqlite3.connect(self.db)) as db:
            h = json.loads(db.execute("SELECT result FROM operation WHERE id='op-review'").fetchone()[0])
        qualification = h["native"]["review_qualification"]
        expected = provenance(typed=typed)
        self.assertEqual({k: qualification[k] for k in expected}, expected)
        if typed:
            self.assertEqual(qualification["launcher_sha256"], sha(self.reviewer.read_bytes()))
            self.assertEqual(qualification["qualification"], "typed-v1-offline")
        self.assertEqual(qualification["diff_sha256"], h["candidate"]["diff_sha256"])
        self.assertEqual(qualification["policy"]["model"], "fixture-v1")
        self.assertEqual(h["native"]["tool"]["path"], str(self.reviewer.resolve()))
        with closing(Journal(self.db)) as journal:
            exported = next(a for a in artifacts if a["kind"] == "developer_tests")
            code_export = json.loads(journal.artifact(exported["sha256"]))
            (code_review,) = (item for item in code_export["evidence"] if item["type"] == "review")
            self.assertEqual(code_review["result"], "passed")
            self.assertEqual(code_review["subject"]["diff_sha256"], qualification["diff_sha256"])
            normalized, *originals = code_review["artifacts"]
            self.assertIn(qualification["inventory_sha256"], [a["sha256"] for a in originals])
            # The public Code export is a digest-only inventory. This private,
            # disposable fixture can compare the actual admitted receipt bytes.
            normalized_bytes = (Path(settings["state_dir"]) / "blobs" / normalized["sha256"]).read_bytes()
            self.assertEqual(sha(normalized_bytes), normalized["sha256"])
            code_receipt = json.loads(normalized_bytes)
            self.assertEqual(code_receipt["wheel_sha256"], provenance()["wheel_sha256"])
            self.assertEqual(code_receipt["version"], qualification["version"])
            self.assertEqual(code_receipt["executable_sha256"], sha(self.reviewer.read_bytes()))
            self.assertEqual(code_receipt["wheel_sha256"], qualification["wheel_sha256"])
            self.assertEqual(code_receipt["executable_sha256"], h["native"]["tool"]["sha256"])
            self.assertEqual(qualification["lock_sha256"], provenance()["lock_sha256"])
            kind = "native_capture.v2" if typed else "native_capture.v1"
            checkpoint = journal.operation("capture." + document_sha("op-review"), kind=kind)
            original = {k: v for k, v in checkpoint.items() if k != "revision"}
            names = ("result", "outcome", "typed") if typed else ("result", "outcome")
            blobs = {original[k]: journal.artifact(original[k]) for k in names}
            if typed:
                record = json.loads(blobs[original["typed"]])
                self.assertNotEqual(record["admission"]["invocation_id"], proof["admission"]["invocation_id"])
                self.assertEqual(record["admission"]["head_sha"], h["candidate"]["commit"])
                self.assertEqual(record["coverage"], json.loads(blobs[original["result"]])["coverage"])
                self.assertTrue(record["coverage"]["fully_reviewed"])
                self.assertEqual(json.loads(blobs[original["outcome"]])["provider_calls"], 1)
                self.assertEqual(record["stage_output"]["candidates"], [])
                self.assertEqual(record["exit_code"], original["exit_code"])
                self.assertEqual(original["exit_code"], 0)
            self.assertEqual(journal._capture_review("op-review", original, blobs, typed=typed), checkpoint)
            with self.assertRaises(Refusal) as refused:
                journal._capture_review("op-review", original | {"exit_code": 1}, blobs, typed=typed)
            self.assertEqual(refused.exception.code, "operation_conflict")
            self.assertEqual(journal.report()["revision"], checkpoint["revision"])
        shutil.rmtree(h["native"]["root"])
        # Recover the captured observation without a discoverable reviewer.
        recovery_calls = self.calls.read_bytes()
        with patch.dict(self.env, PATH=str(self.root / "no-tools")):
            self.assertIsNone(shutil.which("review-sensei", path=self.env["PATH"]))
            review = self.cli("resume")["data"]
        self.assertEqual(self.calls.read_bytes(), recovery_calls)
        if typed:
            refs = {a["kind"]: a["sha256"] for a in self.task(review, "review")["receipt"]["artifacts"]}
            self.assertEqual(refs, {"native_receipt": original["outcome"], "assessment": original["result"],
                                    "typed_evidence": original["typed"]})
        self.assertEqual(self.task(review, "review")["state"], "passed", self.task(review, "review"))
        self.assertFalse(review["complete"])
        self.interrupted("qa", qa, "qa-sensei")
        ledger = self.repo / ".qa-observations"
        before_resume = ledger.read_bytes()
        self.assertEqual(before_resume, b"5\n")
        verified = self.cli("resume")["data"]
        candidate_export = self.read_qa_export(verified, "qa", settings["candidate"])
        self.assertEqual(ledger.read_bytes(), before_resume)
        self.assertEqual(self.task(verified, "qa")["state"], "passed", self.task(verified, "qa"))
        self.dispatch("continuity", {})
        final = self.cli("gate")["data"]
        self.assertTrue(final["native_evidence_complete"])
        self.assertEqual(final["proof_scope"], "deterministic_fixture")
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(sum(name == "qa-sensei" and args[0] == "run" for name, args in calls), 2)
        self.assertEqual(sum(name == "code-sensei" and "start" in args for name, args in calls), 1)
        reviewed = [Path(args[args.index("--outcome") + 1]).parent
                    for name, args in calls if name == "review-sensei" and "--outcome" in args]
        if typed:
            self.assertEqual(reviewed, [missing_root, run_root, Path(h["native"]["root"])])
            self.assertEqual(len(set(reviewed)), 3)  # One invocation per disposable journal, no retries.
        else:
            self.assertEqual(len(reviewed), 2)
        self.assertEqual(sum(name == "review-sensei" and args == ["--version"] for name, args in calls),
                         len(reviewed) + 1 + sum("--version" in probes for _, _, probes in refusal_probes))
        self.assertEqual(final["unresolved_operations"], [])
        self.assertEqual(final["handoffs_used"], 5)
        self.assertEqual(final["candidate"], json.loads(Path(settings["candidate"]).read_bytes()))
        self.assertEqual(self.cli("resume")["data"], final)
        self.assert_replay_subjects(final)
        self.assertEqual(len(self.code_cli("status", settings["run_id"])["attempts"]), 1)
        if os.environ.get("MANAGER_PILOT_OUT"):
            (self.root / "final-report.json").write_bytes(self.call([*self.manager, "report", "--db", self.db]))
        # Independently remove each mandatory native result from a copy, leaving
        # the retained complete journal available to inspect.
        removals = [("implement", "developer_tests"), ("review", "assessment"), ("qa", "native_receipt")]
        if typed:
            removals.append(("review", "typed_evidence"))
        for name, kind in removals:
            with self.subTest(missing=kind):
                key = next(a["sha256"] for a in self.task(final, name)["receipt"]["artifacts"] if a["kind"] == kind)
                self.db = self.root / ("missing-" + name + "-" + kind + ".db")
                with closing(sqlite3.connect(main_db)) as source, closing(sqlite3.connect(self.db)) as target, target:
                    source.backup(target)
                    target.execute("DELETE FROM artifact WHERE sha256=?", (key,))
                self.assertFalse(self.cli("gate", expected=3)["data"]["native_evidence_complete"])
        if typed:
            # Do not trust an already-settled receipt if the runner's original
            # terminal checkpoint stops matching its event. All files remain.
            self.db = self.root / "typed-mismatched-exit.db"
            key = "capture." + document_sha("op-review")
            calls = self.calls.read_bytes()
            with closing(sqlite3.connect(main_db)) as source, closing(sqlite3.connect(self.db)) as target, target:
                source.backup(target)
                projection = json.loads(target.execute("SELECT result FROM operation WHERE id=?", (key,)).fetchone()[0])
                projection["exit_code"] = 1
                target.execute("UPDATE operation SET result=? WHERE id=?", (json.dumps(projection), key))
            self.assertFalse(self.cli("gate", expected=3)["data"]["native_evidence_complete"])
            self.assertEqual(self.calls.read_bytes(), calls)
        self.db = self.root / "missing-settlement.db"
        with closing(sqlite3.connect(main_db)) as source, closing(sqlite3.connect(self.db)) as target, target:
            source.backup(target)
            target.execute("UPDATE task SET receipt=NULL, active_operation=NULL WHERE id='qa'")
        damaged = self.cli("gate", expected=3)["data"]
        self.assertEqual(self.task(damaged, "qa")["state"], "blocked")
        self.assertFalse(damaged["native_evidence_complete"])
        self.db = main_db

        # Historical proof remains replayable even if the producer files go
        # away. Current readiness uses the retained plan and live source.
        Path(qa["plan"]).unlink()
        events = self.cli("events")["data"]
        database = self.db.read_bytes()
        before_calls = len(self.calls.read_text().splitlines())
        current = self.cli("gate", "--require-current")["data"]
        self.assertEqual(current.pop("current_candidate"), {"status": "verified", "reason": None})
        self.assertEqual(current, final)
        self.assertEqual(self.cli("gate", "--require-current")["data"]["current_candidate"]["status"], "verified")

        tracked = self.repo / "arithmetic.py"
        original = tracked.read_bytes()
        try:
            tracked.write_bytes(original + b"# edit after the workflow settled\n")
            drift = self.cli("gate", "--require-current", expected=3)["data"]
            self.assertEqual(drift["current_candidate"]["reason"], "qa_candidate_refused")
            self.assertTrue(drift["complete"], "The completed historical result is still readable.")
        finally:
            tracked.write_bytes(original)
        untracked = self.repo / "new-file"
        try:
            untracked.write_text("Untracked source.\n")
            extra = self.cli("gate", "--require-current", expected=3)["data"]
            self.assertEqual(extra["current_candidate"]["reason"], "qa_candidate_refused")
        finally:
            untracked.unlink()
        # A current check must not hydrate an incomplete Git clone.
        self.git("config", "--local", "remote.fixture.promisor", "true")
        try:
            partial = self.cli("gate", "--require-current", expected=3)["data"]
            self.assertEqual(partial["current_candidate"]["reason"], "unsupported_git_storage")
        finally:
            self.git("config", "--local", "--unset", "remote.fixture.promisor")
        moved = self.root / "moved-product"
        self.repo.rename(moved)
        try:
            unavailable = self.cli("gate", "--require-current", expected=3)["data"]
            self.assertEqual(unavailable["current_candidate"]["reason"], "checkout_unavailable")
            self.assertEqual(self.cli("gate")["data"], final)
            self.assertEqual(self.cli("resume")["data"], final)
        finally:
            moved.rename(self.repo)
        reviewer = self.root / "instrumented" / "qa-sensei"
        unavailable_reviewer = reviewer.with_suffix(".removed")
        reviewer.rename(unavailable_reviewer)
        try:
            unavailable = self.cli("gate", "--require-current", expected=3)["data"]
            self.assertEqual(unavailable["current_candidate"]["reason"], "qa_probe_unavailable")
        finally:
            unavailable_reviewer.rename(reviewer)
        self.assertEqual(self.cli("events")["data"], events)
        self.assertEqual(self.db.read_bytes(), database)
        added = [json.loads(line) for line in self.calls.read_text().splitlines()[before_calls:]]
        self.assertEqual([args[0] for name, args in added if name == "qa-sensei"],
                         ["capabilities", "candidate"] * 4)
        self.assertTrue(all(name == "qa-sensei" for name, _ in added))

        # Q2 replays both sides of the same workflow. Hide the entire run
        # directory and checkout, including the producer's original bundles.
        runs = self.db.with_name(self.db.name + ".runs")
        archived = self.root / "moved-runs"
        before_replay = len(self.calls.read_text().splitlines())
        self.repo.rename(moved)
        try:
            runs.rename(archived)
            try:
                self.assert_journal_qa("qualify", baseline, baseline_candidate, baseline_export, entry_count=4)
                self.assert_journal_qa("qa", qa, final["candidate"], candidate_export, entry_count=4)
                self.assertEqual(self.cli("resume")["data"], final)
            finally:
                archived.rename(runs)
        finally:
            moved.rename(self.repo)
        replay = [json.loads(line) for line in self.calls.read_text().splitlines()[before_replay:]]
        self.assertEqual([(name, args[0]) for name, args in replay],
                         [("qa-sensei", op) for op in ("capabilities", "verify-export", "gate")] * 2)
        self.assertEqual(ledger.read_bytes(), before_resume)
        self.assertEqual(self.cli("events")["data"], events)
        self.assertEqual(self.db.read_bytes(), database)
