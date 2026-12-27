"""Qualify each wheel in a separate, disposable installation with no Sensei peers."""
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
import uuid
import venv
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

MODULES = {
    "manager-sensei": ("manager_sensei",),
    "code-sensei": ("code_sensei",),
    "review-sensei": ("review_sensei",),
    "qa-sensei": ("qasensei", "qasensei_contracts"),
}
PACKAGES = {module: name for name, modules in MODULES.items() for module in modules}


def peer_imports(owner, member, raw):
    """Report ordinary imports and literal dynamic imports outside the public surface."""
    for node in ast.walk(ast.parse(raw, filename=member)):
        modules = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            if (owner == "code-sensei" and member == "code_sensei/manager_handoff.py"
                    and node.module == "manager_sensei.review_exchange"
                    and [a.name for a in node.names] == ["read_handoff_v1"]):
                continue
            modules = [node.module]
        elif (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
              and ((isinstance(node.func, ast.Name) and node.func.id in {"__import__", "import_module"})
                   or (isinstance(node.func, ast.Attribute) and node.func.attr == "import_module"))):
            modules = [node.args[0].value]
        for module in modules:
            if isinstance(module, str) and PACKAGES.get(module.partition(".")[0], owner) != owner:
                yield member, node.lineno, module


def directory(key):
    value = os.environ.get(key)
    if not value:
        raise AssertionError(f"Set {key} to the pinned input directory.")
    root = Path(value).resolve()
    if not root.is_dir():
        raise AssertionError(f"Missing {key} directory: {root}")
    return root


def inventory(root):
    return {path.relative_to(root): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file()}


class IndependentProducts(unittest.TestCase):
    def test_import_policy_catches_a_private_peer(self):
        owner, member = "code-sensei", "code_sensei/manager_handoff.py"
        allowed = "from manager_sensei.review_exchange import read_handoff_v1"
        self.assertEqual(list(peer_imports(owner, member, allowed)), [])
        for path, code in (
            (member, "from manager_sensei.core import Journal"),
            (member, "import qasensei as qa"),
            (member, "importlib.import_module('review_sensei.engine')"),
            (member, allowed + ", _private"),
            (member, "from manager_sensei.review_exchange import _private"),
            (member, "from manager_sensei.review_exchange._private import read_handoff_v1"),
            ("code_sensei/other.py", allowed),
        ):
            with self.subTest(path=path, code=code):
                self.assertEqual(len(list(peer_imports(owner, path, code))), 1)

    def test_installed_products_in_isolation(self):
        self.assertEqual(set(MODULES), {"manager-sensei", "code-sensei", "review-sensei", "qa-sensei"})
        wheels = directory("SENSEI_QUALIFICATION_WHEELS")
        # The host pip installs into clean environments without bundling a
        # second installer or adding it to a product's dependency set.
        subprocess.run([sys.executable, "-I", "-m", "pip", "--version"], check=True, timeout=30)
        for name, modules in MODULES.items():
            with self.subTest(name=name), TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                candidates = sorted(wheels.glob(name.replace("-", "_") + "-*.whl"))
                self.assertEqual(len(candidates), 1,
                                 f"Expected one wheel for {name} in {wheels}, found {candidates}")
                wheel = candidates[0]
                self.assertTrue(wheel.is_file() and not wheel.is_symlink(), wheel)
                with zipfile.ZipFile(wheel) as archive:
                    members = [p for p in archive.namelist() if p.endswith(".py")]
                    self.assertTrue(members)
                    violations = [item for path in members for item in peer_imports(name, path, archive.read(path))]
                    self.assertEqual(violations, [])

                prefix, work = root / "env", root / "work"
                work.mkdir()
                # A copied portable macOS interpreter can lose its relative libpython path.
                venv.EnvBuilder(with_pip=False, symlinks=True).create(prefix)
                python = prefix / "bin/python"
                pip = [sys.executable, "-I", "-m", "pip", "--python", python]
                subprocess.run([*pip, "install", "--disable-pip-version-check", "--quiet", wheel],
                               cwd=work, check=True, timeout=120)
                subprocess.run([*pip, "check"], cwd=work, check=True, timeout=30)
                # Inspect actual module resolution in the clean interpreter.
                probe = ("import importlib.util as u,json,sys; "
                         "print(json.dumps({m:s.origin for m in sys.argv[1:] if (s:=u.find_spec(m))}))")
                found = json.loads(subprocess.check_output([python, "-I", "-c", probe, *PACKAGES],
                                                           cwd=work, timeout=10))
                self.assertEqual(set(found), set(modules))
                self.assertTrue(all(Path(path).resolve().is_relative_to(prefix) for path in found.values()))

                cli = self.command(prefix, name, work)
                if name == "manager-sensei":
                    self.assert_manager_discovery(cli, python, work)
                getattr(self, name.split("-")[0])(cli, work)

    def command(self, prefix, name, work):
        def cli(*args, expected=0, plain=False, route_env=None):
            env = {"PATH": str(prefix / "bin") + os.pathsep + os.defpath, "HOME": str(work), "TMPDIR": str(work),
                   "PYTHONNOUSERSITE": "1", "PYTHONSAFEPATH": "1", "GIT_CONFIG_NOSYSTEM": "1",
                   **(route_env or {})}
            result = subprocess.run([prefix / "bin" / name, *args], cwd=work, env=env, check=False,
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, expected, (name, result.stderr[:300], result.stdout[:300]))
            if plain:
                return result.stdout.decode("utf-8")
            return json.loads(result.stdout) if result.stdout.strip() else None

        return cli

    def assert_manager_discovery(self, cli, python, work):
        # Read metadata with the isolated wheel's interpreter, outside the checkout.
        probe = "from importlib.metadata import version; print(version('manager-sensei'))"
        installed = subprocess.check_output([python, "-I", "-c", probe], cwd=work, text=True, timeout=10).strip()
        self.assertTrue(installed)
        self.assertEqual(cli("--version", plain=True).strip(), installed)
        help_text = cli("--help", plain=True)
        for token in ("manager-sensei", "--help", "--version", "--json", "capabilities"):
            self.assertIn(token, help_text)

        reply = cli("capabilities")
        self.assertEqual(cli("capabilities", "--json"), reply)
        self.assertEqual(reply["schema"], "sensei.manager.command/1.0")
        self.assertEqual(reply["command"], "capabilities")
        self.assertIs(reply["ok"], True)
        self.assertEqual(reply["data"]["schema"], "sensei.manager.capabilities/1.0")
        self.assertEqual(reply["data"]["version"], installed)
        guide = Path(__file__).resolve().parents[1] / "docs/independence.md"
        self.assert_adapter_table(reply["data"]["fixed_adapters"], guide.read_text(encoding="utf-8"))

        missing = cli(expected=2)
        self.assertEqual(missing["schema"], reply["schema"])
        self.assertIs(missing["ok"], False)
        self.assertEqual(missing["error"]["code"], "invalid_cli")

        route_file = work / ".sensei.yml"
        route_file.write_text(
            "schema: 1\nllm:\n  default: {provider: local-ollama, model: wheel-default}\n",
            encoding="utf-8",
        )
        try:
            cfg = cli("initiative", "plan-explain")["data"]
            self.assertIs(cfg["credentials_checked"], False)
            self.assertEqual(cfg["calls_made"], 0)
            self.assertEqual(cfg["routes"]["product"]["model"], "wheel-default")
            env = cli("initiative", "plan-explain", route_env={
                "SENSEI_MODEL": "wheel-env-global", "SENSEI_MANAGER_ARCHITECT_MODEL": "wheel-env-stage",
            })["data"]
            self.assertEqual(env["routes"]["product"]["model"], "wheel-env-global")
            self.assertEqual(env["routes"]["architect"]["model"], "wheel-env-stage")
            self.assertEqual(env["route_sources"]["architect"]["model"], "env:SENSEI_MANAGER_ARCHITECT_MODEL")
            self.assertEqual(env["calls_made"], 0)
            explicit = cli("initiative", "plan-explain", "--llm-model", "explicit-argv",
                           route_env={"SENSEI_MANAGER_ARCHITECT_MODEL": "stage-env"})["data"]
            self.assertEqual(explicit["routes"]["architect"]["model"], "explicit-argv")
            self.assertEqual(explicit["route_sources"]["architect"]["model"], "invocation")
        finally:
            route_file.unlink()

    def assert_adapter_table(self, advertised, guide):
        """Every adapter occurs once on each side. Row order has no meaning."""
        section = guide.partition("## Public adapter interfaces\n")[2].partition("\n## ")[0]
        tables = [block for block in section.strip().split("\n\n") if block.startswith("| Fixed adapter |")]
        self.assertEqual(len(tables), 1, "Expected one fixed adapter table in docs/independence.md")
        rows = tables[0].splitlines()
        self.assertGreater(len(rows), 2, "Missing fixed adapter rows in docs/independence.md")
        self.assertRegex(rows[1], r"^\|(?:\s*:?-{3,}:?\s*\|){3}$")
        documented = []
        for row in rows[2:]:
            match = re.fullmatch(r"\|\s*`(cli:[^`\s|]+)`\s*\|([^|]+)\|([^|]+)\|", row.strip())
            self.assertIsNotNone(match, f"Malformed adapter row {row!r}")
            self.assertTrue(match[2].strip() and match[3].strip(), f"Malformed adapter row {row!r}")
            documented.append(match[1])
        self.assertEqual(len(documented), len(set(documented)), "Duplicate adapter in docs/independence.md")
        self.assertIsInstance(advertised, list)
        self.assertCountEqual(advertised, documented)

    def test_adapter_table_checks_every_row(self):
        guide = ("## Public adapter interfaces\n\n| Fixed adapter | CLI | Schema |\n| --- | --- | --- |\n"
                 "| `cli:a` | first | v1 |\n| `cli:b` | second | v1 |\n")
        self.assert_adapter_table(["cli:b", "cli:a"], guide)
        with self.assertRaisesRegex(AssertionError, "Malformed adapter row"):
            self.assert_adapter_table(["cli:a", "cli:b"], guide + "| cli:extra | other | v1 |\n")
        with self.assertRaises(AssertionError):
            self.assert_adapter_table(["cli:a", "cli:b", "cli:b"], guide)

    def manager(self, cli, work):
        request = Path(__file__).resolve().parents[1] / "examples/g34-request.json"
        result = cli("plan", "--input", request)
        self.assertTrue(result["ok"])
        plan = work / "plan.json"
        plan.write_text(json.dumps(result["data"]))
        self.assertTrue(cli("validate", "--plan", plan)["data"]["valid"])
        interview = cli("interview", "--plan", plan)["data"]
        self.assertCountEqual(interview["unavailable_routes"], ["code", "qa", "review"])
        self.assertCountEqual([item["field"] for item in interview["unresolved"]], [
            "approvals.behavior", "approvals.implementation", "limits.max_handoffs",
            "limits.repair_limit", "implement.write_paths",
        ])

        db = ("--db", work / "private.db")
        cli("init", *db, "--plan", plan, "--operation-id", "init")
        plan.unlink()
        before = cli("status", *db)["data"]
        self.assertEqual(before["schema"], "sensei.manager.report/1.0")
        self.assertEqual(before["behavior_digest"], interview["behavior_digest"])
        self.assertEqual((before["revision"], before["handoffs_used"]), (1, 0))
        self.assertEqual(before["unresolved_operations"], [])
        self.assertFalse(before["complete"])
        baseline = [task for task in before["tasks"] if task["task_id"] == "qualify"]
        self.assertEqual(len(baseline), 1)
        self.assertEqual((baseline[0]["state"], baseline[0]["attempts"]), ("blocked", 0))
        blockers = baseline[0]["blockers"]
        self.assertCountEqual(blockers, [
            "unresolved_limits", "route_unavailable:qa", "required_capability_unavailable",
        ])

        # A refused claim and a readable but incomplete gate both exit 3.
        refused = cli("claim", *db, "--task-id", "qualify", "--operation-id", "try-qa",
                      "--expected-revision", "1", expected=3)
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["error"]["code"], "task_blocked")
        for blocker in blockers:
            self.assertIn(blocker, refused["error"]["message"])
        for command, code in (("status", 0), ("resume", 0), ("report", 0), ("gate", 3)):
            reply = cli(command, *db, expected=code)
            self.assertTrue(reply["ok"], command)
            self.assertEqual(reply["data"], before, command)
        events = cli("events", *db)["data"]["events"]
        self.assertEqual([(e["seq"], e["kind"]) for e in events], [(1, "init")])
        self.assertEqual(cli("events", *db, "--after-seq", "1")["data"]["events"], [])

    def code(self, cli, work):
        args = ["--state-dir", work / "state", "--json"]
        for command in ("guide", "providers"):
            reply = cli(*args, command)
            self.assertEqual((reply["kind"], reply["schema_version"], reply["command"]),
                             ("command_result", "1.0", command))
            self.assertIs(reply["ok"], True)
        # Manager is optional. Requesting the absent capability must stop here.
        source = work / "never-created.db"
        result = cli(*args, "manager-handoff", "freeze", "--run-id", str(uuid.uuid4()),
                     "--journal", source, "--operation-id", "trial", expected=3)
        self.assertEqual((result["kind"], result["schema_version"], result["command"]),
                         ("command_result", "1.0", "manager-handoff"))
        self.assertIs(result["ok"], False)
        self.assertEqual(result["errors"][0]["code"], "manager_exchange_unavailable")
        self.assertEqual(result["errors"][0]["effect_outcome"], "not_sent")
        self.assertFalse(source.exists())

    def review(self, cli, work):
        # Two separated edits in one file and a third in another exercise
        # both path order and global hunk numbering in the completed review.
        patch = (b"diff --git a/item b/item\nindex 3f8b3dc..f1996ae 100644\n--- a/item\n+++ b/item\n"
                 b"@@ -1 +1 @@\n-a\n+b\n@@ -12 +12 @@ line11\n-c\n+d\n"
                 b"diff --git a/notes b/notes\nindex 3367afd..3e75765 100644\n--- a/notes\n+++ b/notes\n"
                 b"@@ -1 +1 @@\n-old\n+new\n")
        (work / "change.diff").write_bytes(patch)
        (work / "config.yml").write_bytes(b"schema: 1\n")
        (work / "fixture.json").write_bytes(b'{"summary":"Checked change","comments":[]}\n')
        data = cli("plan", "--diff", "change.diff", "--json", "--diff-inventory-only")
        expected = {
            "schema_version": "1.0", "diff_sha256": hashlib.sha256(patch).hexdigest(),
            "paths": ["item", "notes"],
            "hunks": [{"index": 1, "path": "item"}, {"index": 2, "path": "item"}, {"index": 3, "path": "notes"}],
        }
        # JSON distinguishes hunk index 1 from true and keeps list order.
        self.assertEqual(json.dumps(data, sort_keys=True), json.dumps(expected, sort_keys=True))
        base, head = "a" * 40, "b" * 40
        args = ["--diff", "change.diff", "--config", "config.yml", "--provider", "fixture", "--model", "fixture-v1",
                "--base-sha", base, "--head-sha", head]
        plan = cli("plan", "--json", *args)
        self.assertEqual((plan["schema_version"], plan["status"]), ("v1", "ready"))
        self.assertEqual((plan["identity"]["base_sha"], plan["identity"]["head_sha"]), (base, head))
        for field in ("changed_paths", "reviewed_paths"):
            self.assertCountEqual(plan["verification"][field], data["paths"])
        route = plan["provider_configuration"]
        self.assertEqual((route["provider"], route["inference_location"], route["model"]),
                         ("fixture", "local", "fixture-v1"))
        self.assertFalse(route["decision"]["enabled"])
        self.assertEqual(plan["operations"]["provider_calls"], 0)
        cli(*args, "--fixture-response", "fixture.json", "--format", "json",
            "--exit-semantics", "review", "--no-learning-proposals",
            "--output", "result.json", "--outcome", "outcome.json")
        self.assertEqual((work / "change.diff").read_bytes(), patch)
        outcome = json.loads((work / "outcome.json").read_bytes())
        self.assertEqual((outcome["schema_version"], outcome["base_sha"], outcome["head_sha"]), ("1.0", base, head))
        # Review counts one local fixture response. No model is contacted.
        self.assertEqual((outcome["status"], outcome["provider_calls"]), ("reviewed", 1))
        result = json.loads((work / "result.json").read_bytes())
        self.assertEqual((result["review_status"], result["comments"]), ("complete", []))
        coverage = result["coverage"]
        self.assertEqual(coverage["schema_version"], "1.0")
        self.assertIs(coverage["enumeration_complete"], True)
        self.assertIs(coverage["fully_reviewed"], True)
        # The inventory pins global hunk numbers. The standalone result
        # may report them in any order, with each occurrence covered once.
        self.assertCountEqual(coverage["enumerated_paths"], data["paths"])
        self.assertCountEqual(coverage["files"], [{"path": path, "outcome": "reviewed"} for path in data["paths"]])
        reviewed = [hunk | {"outcome": "reviewed"} for hunk in data["hunks"]]
        for hunk in coverage["hunks"]:
            self.assertIs(type(hunk["index"]), int)
        self.assertCountEqual(coverage["hunks"], reviewed)
        (work / "invalid.diff").write_bytes(b"unsupported diff\n")
        self.assertIsNone(cli("plan", "--diff", "invalid.diff", "--json", "--diff-inventory-only", expected=2))

    def qa(self, cli, work):
        source = directory("QA_SENSEI_FIXTURE_SOURCE")
        for child in ("fixtures", "manager-m1", "v1"):
            source = source / child
            self.assertTrue(source.is_dir() and not source.is_symlink(), source)
        vectors = source / "vectors.json"
        self.assertTrue(vectors.is_file() and not vectors.is_symlink(), vectors)
        raw = vectors.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         "54a18bac36941877a3fdb22d589640827ea2bef7bd31d48a5ba9b75da7ff92d5")
        cases = json.loads(raw)["cases"]
        for name, gate in (("baseline", 1), ("candidate", 0)):
            root = work / name
            origin = source / name
            self.assertTrue(origin.is_dir() and not origin.is_symlink(), origin)
            for entry in origin.rglob("*"):
                self.assertTrue(not entry.is_symlink() and (entry.is_file() or entry.is_dir()), entry)
            shutil.copytree(origin, root)
            before = inventory(root)
            pin = cases[name]["sha256"]
            result = cli("verify-export", "--bundle", root / "bundle", "--candidate", root / "candidate.json",
                         "--export", root / "export.json", "--plan-sha256", pin["bundle/plan.json"],
                         "--export-sha256", pin["export.json"], "--task-id", "qa", "--suite", "invoice-total")
            self.assertEqual((result["schema"], result["candidate"]["schema"]),
                             ("sensei.qa/1.0", "sensei.candidate/1.0"))
            self.assertEqual(result["candidate"], json.loads((root / "candidate.json").read_bytes()))
            self.assertEqual(result["verdict"], cases[name]["verdict"])
            self.assertEqual(cli("gate", "--bundle", root / "bundle", expected=gate)["verdict"], result["verdict"])
            self.assertEqual(inventory(root), before)
            marker = root / "bundle/COMPLETE"
            marker.rename(work / "withheld-marker")
            try:
                refused = cli("gate", "--bundle", root / "bundle", expected=2)
                self.assertEqual((refused["status"], refused["verdict"]), ("blocked", "blocked"))
            finally:
                (work / "withheld-marker").rename(marker)
            self.assertEqual(inventory(root), before)


if __name__ == "__main__":
    suite = unittest.TestLoader().loadTestsFromTestCase(IndependentProducts)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.testsRun < 3 or result.skipped or not result.wasSuccessful():
        raise SystemExit("Standalone checks must run without skips.")
