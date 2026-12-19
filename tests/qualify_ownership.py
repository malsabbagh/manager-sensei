"""Independent checks on the installed, synthetic transfer. No provider access."""
import copy
from importlib import metadata
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from qualify_transfer import AFTER, TransferFixture
from test_native import pilot, save, sha


def files(root, *, checkout=False):
    """Observe ordinary files, directories and their modes without following links."""
    result = {}
    for path in (root, *root.rglob("*")):
        name = path.relative_to(root)
        if checkout and name.parts[:1] == (".git",):
            continue
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            result[str(name)] = (mode, None)
        elif stat.S_ISREG(mode):
            result[str(name)] = (mode, sha(path.read_bytes()))
        else:
            raise AssertionError(f"Unexpected entry in disposable fixture: {name}")
    return result


def manager_wheel(origins, environment):
    """The pilot needs one positional wheel install, even when versions match."""
    message = (f"Install the Manager wheel by file path in the {environment} environment "
               "so direct_url.json records its archive SHA-256.")
    try:
        origin, = origins
        digest = json.loads(origin)["archive_info"]["hashes"]["sha256"]
    except (KeyError, TypeError, ValueError):
        raise AssertionError(message) from None
    if not isinstance(digest, str) or len(digest) != 64 or set(digest) - set("0123456789abcdef"):
        raise AssertionError(message)
    return digest


class InstalledOwnership(TransferFixture):
    def setUp(self):
        super().setUp()
        # Give the check its own observation sink outside the frozen checkout.
        output = self.root / "qa-output"
        output.mkdir()
        self.observation_log = str(output / "sum")
        self.runs = self.db.with_name(self.db.name + ".runs")

    def instrument(self):
        # Use the actual entry points. No command wrappers or fault hooks.
        for tool in ("manager", "code", "review", "qa"):
            self.assertEqual(Path(shutil.which(tool + "-sensei")).parent, Path(sys.executable).parent)
        self.assertEqual(self.manager, [shutil.which("manager-sensei")])

    def source(self):
        return (self.git("rev-parse", "HEAD"), self.git("rev-parse", "HEAD^{tree}"),
                self.git("ls-files", "--stage", "-z"), files(self.repo, checkout=True))

    def standalone_manager(self):
        tools = Path(os.environ["MANAGER_STANDALONE_BIN"]).resolve()
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        env = {"PATH": str(tools) + os.pathsep + os.defpath, "HOME": scratch, "TMPDIR": scratch,
               "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONSAFEPATH": "1"}
        # Both environments must use the same Manager archive. Check actual
        # import resolution too, so a missing launcher alone cannot pass.
        probe = ("import json\n"
                 "from importlib import metadata, util\n"
                 "modules = ('code_sensei', 'review_sensei', 'qasensei', 'qasensei_contracts')\n"
                 "found = [m for m in modules if util.find_spec(m) is not None]\n"
                 "origins = [d.read_text('direct_url.json') for d in metadata.distributions(name='manager-sensei')]\n"
                 "print(json.dumps([found, origins]))")
        found, origins = json.loads(subprocess.check_output(
            [tools / "python", "-I", "-B", "-c", probe], cwd=self.root, env=env, timeout=10))
        self.assertEqual(found, [], "Unexpected peer modules in standalone Manager")
        shared = [d.read_text("direct_url.json") for d in metadata.distributions(name="manager-sensei")]
        self.assertEqual(manager_wheel(origins, "standalone"), manager_wheel(shared, "shared"))
        for peer in ("code-sensei", "review-sensei", "qa-sensei"):
            self.assertIsNone(shutil.which(peer, path=env["PATH"]))

        def standalone(args, expected):
            result = subprocess.run([tools / "manager-sensei", *args], cwd=self.root, env=env,
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, expected, (result.stdout, result.stderr))
            return json.loads(result.stdout)

        return standalone

    def test_manager_alone_refuses_new_work_but_replays_submissions(self):
        standalone = self.standalone_manager()
        self.prepare()
        for task, peer, settings in (("implement", "code-sensei", self.settings),
                                     ("review", "review-sensei", self.review),
                                     ("qa", "qa-sensei", self.qa)):
            with self.subTest(task=task):
                before = self.cli("status")["data"]
                pending = self.task(before, task)
                self.assertEqual((pending["state"], pending["attempts"], pending["receipt"]), ("ready", 0, None))
                path = self.root / (task + "-request.json")
                save(path, settings)
                request_sha = sha(path.read_bytes())
                args = ("submit", "--task-id", task, "--task-revision", "1", "--command-id", "submit-" + task,
                        "--handoff-operation-id", "op-" + task, "--expected-revision", str(before["revision"]),
                        "--input", path, "--db", self.db)
                # The plan offers the route, but the selected executable is absent.
                original = files(self.root)
                refused = standalone(args, 3)
                self.assertEqual(refused["command"], "submit")
                self.assertIs(refused["ok"], False)
                self.assertNotIn("data", refused)
                self.assertEqual(refused["error"]["code"], "native_evidence")
                self.assertIn(peer, refused["error"]["message"])
                self.assertIn("unavailable", refused["error"]["message"])
                self.assertEqual(files(self.root), original)

                # The same request, including both operation IDs, still works once.
                accepted = json.loads(self.call([*self.manager, *args]))
                self.assertIs(accepted["ok"], True)
                receipt = accepted["data"]
                self.assertEqual(receipt["acknowledgement"], "reserved")
                self.assertEqual(receipt["request_sha256"], request_sha)
                self.assertEqual((receipt["task_id"], receipt["command_id"], receipt["handoff_operation_id"]),
                                 (task, "submit-" + task, "op-" + task))
                # A reservation only acknowledges the command (docs/native-submit.md).
                # Check this fixture's actual outcomes separately through status.
                after = self.cli("status")["data"]
                current = self.task(after, task)
                self.assertEqual(after["handoffs_used"], before["handoffs_used"] + 1)
                self.assertEqual(current["attempts"], 1)
                if task == "implement":
                    self.assertEqual(current["state"], "blocked")
                    self.assertEqual(current["next_action"], "awaiting_independent_review")
                else:
                    self.assertEqual(current["state"], "passed")
                    self.assertIsNotNone(current["receipt"])
                self.assertIs(self.cli("gate", "--decision", expected=3)["data"]["delivery_authorized"], False)

                committed = files(self.root)
                self.assertEqual(standalone(args, 0), accepted)
                self.assertEqual(files(self.root), committed)
        self.assertEqual(self.provider_calls.read_text().splitlines(), [self.settings["admission"]["request_digest"]])
        self.assertEqual(len(list(self.runs.rglob("typed.json"))), 1)
        self.assertEqual(Path(self.observation_log).read_text(), "5\n")

    def test_installed_verifiers_write_only_their_outputs_on_one_candidate(self):
        # Run the two installed tools directly, without a Manager journal or Code worker.
        tools = Path(sys.executable).parent
        # macOS toolchain scratch files (e.g. xcrun_db) belong outside the fixture.
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.env = {"PATH": str(tools) + os.pathsep + os.defpath, "HOME": str(self.root),
                    "TMPDIR": scratch, "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        self.make_product()
        (self.repo / "arithmetic.py").write_text(AFTER)
        self.git("commit", "-qam", "Implement addition")
        frozen = self.source()
        head, tree = frozen[:2]

        # QA requires a clean Git tree. Keep the unversioned inputs beside it.
        qa = self.freeze_qa("inputs")
        inputs = self.root / "inputs"
        candidate = inputs / "candidate.json"
        self.call([tools / "qa-sensei", "candidate", "--plan", qa["plan"], "--base-commit", self.base,
                   "--out", candidate])
        identity = json.loads(candidate.read_bytes())
        self.assertEqual((identity["repository"], identity["base_commit"], identity["commit"], identity["tree"]),
                         (str(self.repo), self.base, head, tree))
        self.assertIs(identity["dirty"], False)
        self.assertEqual(identity["untracked_sha256"], sha(b"[]"))
        patch = inputs / "change.diff"
        patch.write_bytes(self.call(["git", "-C", self.repo, "diff", "--no-ext-diff", "--no-textconv",
                                     "--binary", self.base, head, "--"]))
        self.assertEqual(sha(patch.read_bytes()), identity["diff_sha256"])
        config = inputs / "review.yml"
        config.write_text("schema: 1\n")
        fixture = save(inputs / "response.json", {"summary": "Checked addition.", "comments": []})
        review = self.root / "review-output"
        review.mkdir()
        output = Path(self.observation_log).parent
        original, empty = files(inputs), files(output)
        self.assertEqual(set(original), {".", "spec.json", "plan.json", "candidate.json", "change.diff",
                                         "review.yml", "response.json"})

        def verify(*cmd):
            p = subprocess.run(cmd, cwd=self.repo, env=self.env, capture_output=True, timeout=60)
            self.assertEqual(p.returncode, 0, (cmd, p.stdout, p.stderr))
            self.assertEqual(self.source(), frozen)
            self.assertEqual(files(inputs), original)
            self.assertEqual(set(self.root.iterdir()), {self.repo, inputs, review, output})
            return p.stdout

        self.assertEqual(self.source(), frozen)
        self.assertEqual(set(empty), {"."})
        verify(tools / "review-sensei", "--diff", patch, "--base-sha", self.base, "--head-sha", head,
               "--config", config, "--provider", "fixture", "--model", "fixture-v1", "--fixture-response", fixture,
               "--format", "json", "--exit-semantics", "review", "--no-learning-proposals",
               "--output", review / "result.json", "--outcome", review / "outcome.json")
        self.assertEqual(files(output), empty)
        reviewed = files(review)
        self.assertEqual(set(reviewed), {".", "result.json", "outcome.json"})
        outcome = json.loads((review / "outcome.json").read_bytes())
        self.assertEqual((outcome["status"], outcome["base_sha"], outcome["head_sha"]), ("reviewed", self.base, head))
        self.assertEqual(outcome["provider_calls"], 1)  # One local fixture response.
        result = json.loads((review / "result.json").read_bytes())
        self.assertEqual((result["provider"], result["comments"]), ("fixture", []))
        self.assertEqual(result["coverage"]["enumerated_paths"], ["arithmetic.py"])
        self.assertIs(result["coverage"]["fully_reviewed"], True)

        bundle = output / "bundle"
        verify(tools / "qa-sensei", "run", "--plan", qa["plan"], "--plan-sha256", qa["plan_sha256"],
               "--out", bundle)
        self.assertEqual(files(review), reviewed)
        receipt = json.loads((bundle / "receipt.json").read_bytes())
        self.assertEqual(receipt["verdict"], "passed")
        self.assertEqual(receipt["plan_sha256"], qa["plan_sha256"])
        self.assertIs(receipt["candidate_unchanged"], True)
        self.assertEqual((receipt["candidate"]["commit"], receipt["candidate"]["tree"]), (head, tree))
        check, = receipt["checks"]
        self.assertEqual(check["observed"], {"sum": 5})
        self.assertEqual(Path(self.observation_log).read_bytes(), b"5\n")
        logs = {f"bundle/evidence/{check[stream]['sha256']}.{stream}.log" for stream in ("stdout", "stderr")}
        produced = files(output)
        self.assertEqual(set(produced), {".", "sum", "bundle", "bundle/COMPLETE", "bundle/plan.json",
                                         "bundle/receipt.json", "bundle/manifest.json", "bundle/evidence"} | logs)
        gate = json.loads(verify(tools / "qa-sensei", "gate", "--bundle", bundle))
        self.assertEqual(gate["verdict"], "passed")
        self.assertEqual(files(review), reviewed)
        self.assertEqual(files(output), produced)

    def test_frozen_inputs_and_peer_state_survive_both_verifiers(self):
        self.prepare()
        frozen = self.dispatch("implement", self.settings)["data"]
        self.assertEqual(self.task(frozen, "implement")["next_action"], "awaiting_independent_review")
        baseline = Path(self.task(frozen, "qualify")["receipt"]["component_run_ref"])
        self.assertTrue((baseline / "COMPLETE").is_file())
        source, code = self.source(), files(self.state)
        self.assertEqual(source[0], self.candidate["commit"])
        self.assertTrue(any(digest for _, digest in code.values()))
        inputs = [Path(self.review["fixture_response"]), Path(self.review["config"]),
                  Path(self.qa["plan"]), self.path, self.provider_calls]
        original = [path.read_bytes() for path in inputs]
        for task, settings in (("review", self.review), ("qa", self.qa)):
            owners = {root: files(root) for root in self.runs.iterdir()}
            self.assertIn(baseline.parent, owners)
            report = self.dispatch(task, settings)["data"]
            self.assertEqual(self.task(report, task)["state"], "passed")
            self.assertEqual(self.source(), source)
            self.assertEqual(files(self.state), code)
            self.assertEqual([path.read_bytes() for path in inputs], original)
            self.assertEqual({root: files(root) for root in owners}, owners)
            created = set(self.runs.iterdir()) - owners.keys()
            self.assertEqual(len(created), 1)
            folder = created.pop()
            self.assertEqual(folder.resolve().parent, self.runs)
            self.assertTrue((folder / ("typed.json" if task == "review" else "bundle/COMPLETE")).is_file())

        # Only Code's own settlement may now advance its run.
        self.cli("resume")
        self.dispatch("continuity", {})
        self.assertEqual(self.cli("gate", "--require-current")["data"]["current_candidate"]["status"], "verified")
        self.assertEqual(self.source(), source)
        self.assertEqual(Path(self.observation_log).read_text(), "5\n")
        self.assertEqual(self.provider_calls.read_text().splitlines(), [self.settings["admission"]["request_digest"]])
        # A test double that leaves a new file must invalidate a current claim.
        (self.repo / "verifier-output").write_text("unexpected output\n")
        self.assertNotEqual(self.source(), source)
        held = self.cli("gate", "--require-current", expected=3)["data"]
        self.assertEqual(held["current_candidate"]["reason"], "qa_candidate_refused")
        self.assertTrue(self.cli("gate")["data"]["complete"])

    def test_no_verifier_writes_or_second_code_writer(self):
        plan = pilot(str(self.root), "1" * 40)
        self.call([*self.manager, "validate", "--plan", save(self.root / "valid", plan)])
        for owner in ("review", "qa", "other-code"):
            with self.subTest(owner=owner):
                proposal = copy.deepcopy(plan)
                # Exercise structural validation independently of stale approval detection.
                proposal["approvals"] = {"behavior": None, "implementation": None}
                tasks = proposal["tasks"]
                if owner == "other-code":
                    tasks.append(dict(tasks[1], task_id=owner))
                else:
                    task = next(t for t in tasks if t["task_id"] == owner)
                    task["write_paths"] = ["arithmetic.py"]
                    task["permitted_effects"].append("workspace_write")
                denied = json.loads(self.call([*self.manager, "validate", "--plan",
                                               save(self.root / "invalid", proposal)], expected=3))
                self.assertEqual(denied["error"]["code"], "conflicting_writer")
        self.assertFalse(self.db.exists())

    def test_redirected_run_directory_is_refused_before_qa(self):
        self.make_product()
        self.init(pilot(str(self.repo), self.base))
        settings = self.freeze_qa("baseline")
        initial = self.cli("status")["data"]
        outside = self.root / "other-owner"
        outside.mkdir()
        self.runs.symlink_to(outside, target_is_directory=True)
        denied = self.dispatch("qualify", settings, expected=3)
        self.assertEqual(denied["error"]["code"], "native_evidence")
        self.assertIn("private local run directory", denied["error"]["message"])
        self.assertEqual(self.cli("status")["data"], initial)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(Path(self.observation_log).exists())
