"""Independently freeze a Git diff. These checks grant no Code write permissions."""
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import NamedTuple
import unittest

from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.native import digest
from manager_sensei.review_adapter import inventory, validate_inventory
from manager_sensei.typed_review import snapshot


class ExternalChange(NamedTuple):
    root: Path
    diff: bytes
    files: dict
    subject: dict
    expected: dict


def make_change(root):
    """Build one external change in an empty, caller-owned directory."""
    repo = root / "repo"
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
    files = {"release notes.txt": "one\u2028line\r\n" + "middle\n" * 12 + "end\n",
             "追加.txt": "added without a final newline"}
    for name, text in files.items():
        (repo / name).write_bytes(text.encode())
    git("add", "-A")
    git("commit", "-qm", "after")
    head = git("rev-parse", "HEAD").decode().strip()
    diff = git("diff", "--binary", base, head, "--")
    source = {"repository": str(repo), "base_commit": base}
    candidate = source | {"schema": "sensei.candidate/1.0", "commit": head,
                          "tree": git("rev-parse", "HEAD^{tree}").decode().strip(),
                          "diff_sha256": digest(diff), "dirty": False, "untracked_sha256": sha([]),
                          "fixture_sha256": sha({}), "environment_sha256": sha({})}
    subject = {"source": source, "candidate": candidate}
    paths = ["gone.txt", "release notes.txt", "追加.txt"]
    expected = {"schema_version": "1.0", "diff_sha256": digest(diff), "paths": paths,
                "hunks": [{"index": i, "path": paths[n]} for i, n in enumerate((0, 1, 1, 2), 1)]}
    return ExternalChange(root, diff, files, subject, expected)


class ReviewInventory(unittest.TestCase):
    def setUp(self):
        self.change = make_change(Path(self.enterContext(TemporaryDirectory())).resolve())

    def test_deleted_file_keeps_coverage_without_a_postimage(self):
        after = {}
        paths, hunks = inventory(self.change.diff, postimage=after)
        self.assertEqual(paths, self.change.expected["paths"])
        self.assertEqual(len(hunks), 4)
        self.assertEqual(set(after), set(self.change.files))
        with self.assertRaisesRegex(Refusal, "ordinary modifications"):
            inventory(self.change.diff, ordinary=True)
        self.assertEqual(validate_inventory(canonical(self.change.expected), self.change.diff), self.change.expected)
        with self.assertRaisesRegex(Refusal, "cannot accept deletions"):
            validate_inventory(canonical(self.change.expected), self.change.diff, require_postimages=True)
        self.assertEqual(snapshot(self.change.subject, self.change.root, self.change.diff), self.change.files)
        for key in ("paths", "hunks"):
            values = self.change.expected[key]
            for changed in (values[1:], values[::-1], values + values[:1]):
                with self.subTest(key=key, changed=changed), self.assertRaises(Refusal):
                    validate_inventory(canonical(self.change.expected | {key: changed}), self.change.diff)

    @unittest.skipUnless(shutil.which("review-sensei"), "requires installed review-sensei")
    def test_installed_inventory_matches_every_ordered_hunk(self):
        path = self.change.root / "candidate.patch"
        path.write_bytes(self.change.diff)
        raw = subprocess.check_output(["review-sensei", "plan", "--diff", path, "--json", "--diff-inventory-only"],
                                      cwd=self.change.root, timeout=15)
        self.assertEqual(validate_inventory(raw, self.change.diff), self.change.expected)
        self.assertEqual(path.read_bytes(), self.change.diff)

    def test_single_line_defaults_and_empty_ranges_in_modifications(self):
        header = b"diff --git a/item b/item\n--- a/item\n+++ b/item\n"
        for hunk in (
            b"@@ -1 +1 @@\n-old\n+new\n",
            b"@@ -3 +2,0 @@\n-remove\n",
            b"@@ -3,0 +4 @@\n+diff --git a/example b/example\n",
        ):
            with self.subTest(hunk=hunk):
                self.assertEqual(inventory(header + hunk, ordinary=True), (["item"], [(1, "item")]))
        for name in (rb"\101.txt", rb"\t.txt", rb"\n.txt", rb"quote\".txt", rb"slash\\.txt"):
            left, right = b'"a/' + name + b'"', b'"b/' + name + b'"'
            patch = b"diff --git %s %s\n--- %s\n+++ %s\n@@ -1 +1 @@\n-a\n+b\n" % (left, right, left, right)
            with self.subTest(name=name), self.assertRaisesRegex(Refusal, "Unsupported Git path quoting"):
                inventory(patch)

    def test_refuse_ambiguous_or_incomplete_headers_and_hunks(self):
        for patch in (
            b"diff --git a/item b/item\nold mode 100644\nnew mode 100755\n",
            b"diff --git a/item b/item\n@@ -1 +1 @@\n-old\n+new\n",
            b"diff --git a/item b/item\ndeleted file mode 100644\n--- a/item\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n",
            b"diff --git a/item b/item\nnew file mode 100644\nindex 0000000..abcdeff 100644\n"
            b"--- /dev/null\n+++ b/item\n@@ -0,0 +1 @@\n+x\n",
        ):
            with self.subTest(patch=patch), self.assertRaises(Refusal):
                inventory(patch)
        for old, new in (
            (b"--- a/gone.txt", b"--- a/else.txt"), (b"+++ /dev/null", b"+++ b/gone.txt"),
            (b"deleted file mode 100644", b"old mode 100644"), (b"new file mode 100644", b"new file mode 120000"),
            (b"new file mode", b"copy from a\nnew file mode"), (b"deleted file mode", b"rename from x\ndeleted file mode"),
            (b"-retired", b"Binary files differ"), (b"-retired", b"-retired\n-extra"),
            (b"@@ -1 +0,0 @@", b"@@ -1 +4,0 @@"), (b"@@ -0,0 +1 @@", b"@@ -3,0 +1 @@"),
            (b"@@ -1 +0,0 @@", b"@@ -1,2 +0,0 @@"), (b"gone.txt", b"../gone.txt"),
            (b"release notes.txt", b"release\rnotes.txt"), (rb"\350", rb"\377"), (rb"\350", rb"\101"),
        ):
            changed = self.change.diff.replace(old, new)
            with self.subTest(old=old, new=new):
                self.assertNotEqual(changed, self.change.diff)
                with self.assertRaises(Refusal):
                    inventory(changed)
        with self.assertRaises(Refusal):
            inventory(self.change.diff + self.change.diff)
