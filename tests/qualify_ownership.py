"""Independent checks on the installed, synthetic transfer. No provider access."""
import copy
import json
import shutil
import stat
import sys
from pathlib import Path

from qualify_transfer import TransferFixture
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
