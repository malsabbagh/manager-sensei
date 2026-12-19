"""Refuse an older published Review before reserving the frozen fixture handoff."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from qualify_ownership import files
from qualify_transfer import TransferFixture
from test_native import save, sha


# Repeat the installed command with a passive count of its child processes.
# The direct invocation below remains the source of the CLI result.
OBSERVE = """
import json, os, resource, runpy, sys
# CPython -c gives ["-c", <absolute console path>, *arguments].
_, script, *arguments = sys.argv
sys.argv = [script, *arguments]
seen = {"entry": [], "children": [], "other": []}
def record(event, args):
    if event == "exec" and args[0].co_filename == script:
        seen["entry"].append(sys.argv.copy())
    elif event == "subprocess.Popen":
        executable, _argv, _cwd, _env = args
        seen["children"].append(os.path.basename(os.fsdecode(executable)))
    elif event in {"os.exec", "os.spawn", "os.posix_spawn", "os.fork", "os.forkpty", "os.system"}:
        seen["other"].append(event)
sys.addaudithook(record)
# POSIX also accounts for children Manager waited for, independently of Python events.
before = resource.getrusage(resource.RUSAGE_CHILDREN)
try:
    runpy.run_path(script, run_name="__main__")
finally:
    seen["child_usage_changed"] = resource.getrusage(resource.RUSAGE_CHILDREN) != before
    print(json.dumps(seen), file=sys.stderr)
"""


class InstalledReviewVersion(TransferFixture):
    def instrument(self):
        # Keep the stock console scripts for both installations.
        self.assertEqual(self.manager, [shutil.which("manager-sensei")])

    def invoke(self, tools, *args, expected=0):
        env = {"PATH": str(tools) + os.pathsep + os.defpath, "HOME": self.scratch,
               "TMPDIR": self.scratch, "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        p = subprocess.run([tools / args[0], *args[1:]], cwd=self.root, env=env,
                           capture_output=True, timeout=60)
        self.assertEqual(p.returncode, expected, (args, p.stdout, p.stderr))
        return p

    def manager_result(self, tools, *args, expected, children, unchanged=None):
        direct = self.invoke(tools, "manager-sensei", *args, expected=expected)
        if unchanged is not None:
            self.assertEqual(files(self.root), unchanged)
        observed = self.invoke(tools, "python", "-I", "-B", "-c", OBSERVE,
                               tools / "manager-sensei", *args, expected=expected)
        self.assertEqual((observed.returncode, observed.stdout), (direct.returncode, direct.stdout))
        seen = json.loads(observed.stderr)
        # The actual script execution must reach the hook once, even on refusal.
        self.assertEqual(seen["entry"], [list(map(os.fsdecode, direct.args))])
        self.assertEqual(seen["children"], children)
        self.assertEqual(seen["other"], [])
        self.assertIs(seen["child_usage_changed"], bool(children))
        return json.loads(direct.stdout)

    def test_review_094_cannot_consume_a_pending_review(self):
        self.scratch = self.enterContext(TemporaryDirectory())
        current = Path(sys.executable).parent
        prior = Path(os.environ["MANAGER_COMPARISON_BIN"]).resolve()
        versions = self.invoke(prior, "python", "-I", "-B", "-c",
                               "from importlib.metadata import distributions\n"
                               "for dist in distributions(name='review-sensei'): print(dist.version)")
        self.assertEqual(versions.stdout.splitlines(), [b"0.9.4"])
        self.assertEqual(self.invoke(prior, "review-sensei", "--version").stdout.strip(), b"0.9.4")
        policy = ("capabilities", "--keyed", "--json")
        # A successful policy read must observe the installed Code child.
        supported = self.manager_result(current, *policy, expected=0, children=["code-sensei"])
        self.assertEqual(supported["data"]["installations"]["review"]["version"], "0.9.5")
        self.assertEqual(supported["data"]["model_submissions"], 0)

        self.prepare()
        frozen = self.dispatch("implement", self.settings)["data"]
        review = self.task(frozen, "review")
        self.assertEqual((review["state"], review["attempts"], review["receipt"]), ("ready", 0, None))
        patch = self.root / "frozen.diff"
        self.cli("export-artifact", "--sha256", self.candidate["diff_sha256"], "--output", patch)
        self.assertEqual(sha(patch.read_bytes()), self.candidate["diff_sha256"])
        # Both versions can inventory this exact patch. The old one still cannot review it.
        inventory = ("review-sensei", "plan", "--diff", patch, "--diff-inventory-only", "--json")
        original = json.loads(self.invoke(current, *inventory).stdout)
        self.assertEqual(original["diff_sha256"], self.candidate["diff_sha256"])
        self.assertEqual(original["paths"], ["arithmetic.py"])
        self.assertEqual(json.loads(self.invoke(prior, *inventory).stdout), original)

        settings = save(self.root / "review-settings.json", self.review)
        common = ("--task-id", "review", "--db", self.db, "--input", settings,
                  "--expected-revision", str(frozen["revision"]))
        events = self.cli("events")
        before = files(self.root)
        for command in (policy, ("dispatch", "--operation-id", "op-review", *common),
                        ("submit", "--task-revision", "1", "--handoff-operation-id", "op-review",
                         "--command-id", "submit-review", *common)):
            with self.subTest(command=command[0]):
                result = self.manager_result(prior, *command, expected=3, children=[], unchanged=before)
                self.assertIs(result["ok"], False)
                self.assertNotIn("data", result)
                self.assertEqual(result["command"], command[0])
                self.assertEqual(result["error"]["code"], "unqualified_review_cli")
                self.assertIn("0.9.5", result["error"]["message"])
                self.assertEqual(files(self.root), before)
                self.assertEqual(self.cli("events"), events)
                self.assertEqual(self.cli("report")["data"], frozen)
                self.assertIs(self.cli("gate", "--decision", expected=3)["data"]["delivery_authorized"], False)
