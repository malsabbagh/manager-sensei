"""Independently freeze a Git diff. These checks grant no Code write permissions."""
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.native import digest
from manager_sensei.review_adapter import inventory, validate_inventory
from manager_sensei.typed_review import snapshot


class ReviewInventory(unittest.TestCase):
    def make_change(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "core.autocrlf=false", "-c", "core.hooksPath=/dev/null",
                 "-c", "commit.gpgsign=false", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 *args], cwd=repo, timeout=10)

        git("init", "-q")
        git("config", "core.quotePath", "true")
        (repo / "gone.txt").write_bytes(b"retired\n")
        (repo / "release notes.txt").write_bytes(b"first\n" + b"middle\n" * 12 + b"last\n")
        git("add", ".")
        git("commit", "-qm", "before")
        base = git("rev-parse", "HEAD").decode().strip()
        (repo / "gone.txt").unlink()
        self.files = {"release notes.txt": "one\u2028line\r\n" + "middle\n" * 12 + "end\n",
                      "追加.txt": "added without a final newline"}
        for name, text in self.files.items():
            (repo / name).write_bytes(text.encode())
        git("add", "-A")
        git("commit", "-qm", "after")
        head = git("rev-parse", "HEAD").decode().strip()
        self.diff = git("diff", "--binary", base, head, "--")
        source = {"repository": str(repo), "base_commit": base}
        candidate = source | {"schema": "sensei.candidate/1.0", "commit": head,
                              "tree": git("rev-parse", "HEAD^{tree}").decode().strip(),
                              "diff_sha256": digest(self.diff), "dirty": False, "untracked_sha256": sha([]),
                              "fixture_sha256": sha({}), "environment_sha256": sha({})}
        self.subject = {"source": source, "candidate": candidate}
        paths = ["gone.txt", "release notes.txt", "追加.txt"]
        self.expected = {"schema_version": "1.0", "diff_sha256": digest(self.diff), "paths": paths,
                         "hunks": [{"index": i, "path": paths[n]} for i, n in enumerate((0, 1, 1, 2), 1)]}

    def test_deleted_file_keeps_coverage_without_a_postimage(self):
        self.make_change()
        after = {}
        paths, hunks = inventory(self.diff, postimage=after)
        self.assertEqual(paths, self.expected["paths"])
        self.assertEqual(len(hunks), 4)
        self.assertEqual(set(after), set(self.files))
        with self.assertRaisesRegex(Refusal, "ordinary modifications"):
            inventory(self.diff, ordinary=True)
        self.assertEqual(validate_inventory(canonical(self.expected), self.diff), self.expected)
        self.assertEqual(snapshot(self.subject, self.root, self.diff), self.files)
        for key in ("paths", "hunks"):
            values = self.expected[key]
            for changed in (values[1:], values[::-1], values + values[:1]):
                with self.subTest(key=key, changed=changed), self.assertRaises(Refusal):
                    validate_inventory(canonical(self.expected | {key: changed}), self.diff)

    @unittest.skipUnless(shutil.which("review-sensei"), "requires installed review-sensei")
    def test_installed_inventory_matches_every_ordered_hunk(self):
        self.make_change()
        path = self.root / "candidate.patch"
        path.write_bytes(self.diff)
        raw = subprocess.check_output(["review-sensei", "plan", "--diff", path, "--json", "--diff-inventory-only"],
                                      cwd=self.root, timeout=15)
        self.assertEqual(validate_inventory(raw, self.diff), self.expected)
        self.assertEqual(path.read_bytes(), self.diff)

    def test_refuse_ambiguous_or_incomplete_headers_and_hunks(self):
        self.make_change()
        for old, new in (
            (b"--- a/gone.txt", b"--- a/else.txt"), (b"+++ /dev/null", b"+++ b/gone.txt"),
            (b"deleted file mode 100644", b"old mode 100644"), (b"new file mode 100644", b"new file mode 120000"),
            (b"new file mode", b"copy from a\nnew file mode"), (b"deleted file mode", b"rename from x\ndeleted file mode"),
            (b"-retired", b"Binary files differ"), (b"-retired", b"-retired\n-extra"),
            (b"@@ -1 +0,0 @@", b"@@ -1,2 +0,0 @@"), (b"gone.txt", b"../gone.txt"),
            (b"release notes.txt", b"release\rnotes.txt"), (rb"\350", rb"\377"),
        ):
            changed = self.diff.replace(old, new)
            with self.subTest(old=old, new=new):
                self.assertNotEqual(changed, self.diff)
                with self.assertRaises(Refusal):
                    inventory(changed)
        with self.assertRaises(Refusal):
            inventory(self.diff + self.diff)
