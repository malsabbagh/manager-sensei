from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import contextlib
import errno
import io
import json
import os

from core_snapshot_fixtures import commit, documents, encode, fact, git, local_repo, repin
from manager_sensei.cli import main
from manager_sensei.core_snapshot import SOURCE_READ_BUDGET_SECONDS, verify_snapshot


class CoreSnapshotTests(TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.roots = {
            "orchard": local_repo(temp.name, "orchard", {"src/branch.py": b"def pick():\n    return 1\n"}),
            "press": local_repo(temp.name, "press", {"press.py": b"def crush():\n    return 2\n"}),
        }
        cls.snapshot, cls.grant = documents(cls.roots, [
            fact(cls.roots["orchard"], "orchard", "src/branch.py", "pick", end=2),
            fact(cls.roots["press"], "press", "press.py", "crush", kind="rule", end=2),
        ])

    def verify(self, snapshot=None, grant=None, raw=None):
        return verify_snapshot(raw if raw is not None else encode(snapshot or self.snapshot),
                               grant=grant if grant is not None else self.grant, roots=self.roots)

    def test_two_repositories_and_dirty_checkout(self):
        source = Path(self.roots["orchard"]) / "src/branch.py"
        original = source.read_bytes()
        try:
            source.write_bytes(b"local and deliberately different\n")
            before = git(self.roots["orchard"], "status", "--porcelain")
            verdict = self.verify()
            self.assertEqual(verdict, {
                "status": "verified", "coverage": "complete", "omissions": 0,
                "snapshot_digest": self.snapshot["digest"], "fact_count": 2, "repository_count": 2,
            })
            self.assertEqual(source.read_bytes(), b"local and deliberately different\n")
            self.assertEqual(git(self.roots["orchard"], "status", "--porcelain"), before)
        finally:
            source.write_bytes(original)

    def test_tampering_grants_and_versions_refuse_before_git(self):
        def altered(key, value):
            snapshot = deepcopy(self.snapshot)
            snapshot[key] = value
            repin(snapshot)
            return snapshot

        vector = deepcopy(self.snapshot["repositories"])
        vector[0]["tree"] = "f" * 40
        narrow = deepcopy(self.grant)
        narrow["paths"]["press"] = []
        cases = [
            (altered("producer", "forged-producer"), self.grant, "denied", "producer_mismatch"),
            (altered("policy_digest", "d" * 64), self.grant, "denied", "scope_or_policy_mismatch"),
            (altered("repositories", vector), self.grant, "stale", "repository_vector_mismatch"),
            (altered("schema", "sensei.knowledge/99"), self.grant, "incompatible", "unsupported_protocol"),
            (altered("required_features", ["hidden_feature"]), self.grant, "incompatible",
             "unsupported_protocol"),
            (self.snapshot, narrow, "denied", "outside_grant"),
            (self.snapshot | {"digest": "0" * 64}, self.grant, "invalid", "snapshot_digest_mismatch"),
        ]
        for snapshot, grant, status, reason in cases:
            with self.subTest(reason=reason), patch("manager_sensei.core_snapshot.git") as git_read:
                self.assertEqual(self.verify(snapshot, grant), {"status": status, "reason": reason})
                git_read.assert_not_called()

    def test_duplicate_repository_id_refused_in_each_vector_before_git(self):
        first, second = self.snapshot["repositories"]
        for placement, vector in (("adjacent", [first, first, second]),
                                  ("repeated after another ID", [first, second, first])):
            for source in ("snapshot", "grant"):
                with self.subTest(placement=placement, source=source):
                    snapshot, grant = deepcopy(self.snapshot), deepcopy(self.grant)
                    if source == "snapshot":
                        snapshot["repositories"] = deepcopy(vector)
                        repin(snapshot)
                        grant["snapshot_digest"] = snapshot["digest"]
                    else:
                        grant["repositories"] = deepcopy(vector)
                    with patch("manager_sensei.core_snapshot.git") as git_read:
                        self.assertEqual(self.verify(snapshot, grant),
                                         {"status": "invalid", "reason": "unordered_repository_vector"})
                        git_read.assert_not_called()

    def test_source_time_budget_holds_without_starting_more_git_commands(self):
        expired = SOURCE_READ_BUDGET_SECONDS
        for ticks, calls in (((0, expired), 0), ((0, 0, expired), 1)):
            with self.subTest(expiry_after_start=bool(calls)), patch(
                "manager_sensei.core_snapshot.monotonic", side_effect=ticks,
            ), patch("manager_sensei.core_snapshot.git") as git_read:
                self.assertEqual(self.verify(), {"status": "incomplete", "reason": "source_time_budget"})
                self.assertEqual(git_read.call_count, calls)

    def test_independent_source_proof_catches_resealed_false_claims(self):
        for field, value, reason in [
            ("blob", "1" * 40, "source_entry_mismatch"),
            ("evidence_digest", "1" * 64, "source_evidence_mismatch"),
            ("end", 3, "source_evidence_mismatch"),
        ]:
            with self.subTest(field=field):
                snapshot = deepcopy(self.snapshot)
                snapshot["facts"][0][field] = value
                repin(snapshot)
                grant = self.grant | {"snapshot_digest": snapshot["digest"]}
                self.assertEqual(self.verify(snapshot, grant), {"status": "stale", "reason": reason})
        snapshot = deepcopy(self.snapshot)
        snapshot["repositories"][0]["tree"] = "a" * 40
        repin(snapshot)
        grant = self.grant | {"snapshot_digest": snapshot["digest"], "repositories": snapshot["repositories"]}
        self.assertEqual(self.verify(snapshot, grant),
                         {"status": "stale", "reason": "repository_tree_mismatch"})

    def test_pinned_symlink_is_not_regular_evidence(self):
        with TemporaryDirectory() as temp:
            root = local_repo(temp, "press", {"press.py": b"press = 2\n"})
            (Path(root) / "alias.py").symlink_to("press.py")
            commit(root)
            roots = {"press": root}
            snapshot, grant = documents(roots, [fact(root, "press", "alias.py", "press")])
            self.assertEqual(verify_snapshot(encode(snapshot), grant=grant, roots=roots),
                             {"status": "stale", "reason": "source_entry_mismatch"})

    def test_missing_source_is_distinct_from_stale_and_incompatible(self):
        self.assertEqual(verify_snapshot(encode(self.snapshot), grant=self.grant, roots={}),
                         {"status": "incomplete", "reason": "missing_repository_root"})
        snapshot = deepcopy(self.snapshot)
        snapshot.update(coverage="incomplete", omissions=1)
        repin(snapshot)
        result = self.verify(snapshot, self.grant | {"snapshot_digest": snapshot["digest"]})
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["omissions"], 1)

    def test_strict_json_and_unrecognized_fact_kind(self):
        raw = encode(self.snapshot)
        for malformed in (b"\xef\xbb\xbf" + raw, b'{"facts":[{"id":1,"id":2}]}',
                          raw.replace(b'"omissions":0', b'"omissions":0.0'), b'{"x":NaN}',
                          b'[' * 1200 + b']' * 1200):
            self.assertEqual(self.verify(raw=malformed)["status"], "invalid")
        snapshot = deepcopy(self.snapshot)
        snapshot["facts"][0]["kind"] = "required_edge"
        repin(snapshot)
        self.assertEqual(self.verify(snapshot, self.grant | {"snapshot_digest": snapshot["digest"]}),
                         {"status": "incompatible", "reason": "unsupported_fact_kind"})

    def test_snapshot_preview_closes_descriptor_when_fdopen_fails(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "input.json"
            path.write_bytes(b"{}")
            argv = ["snapshot-preview", "--snapshot", str(path), "--grant", str(path), "--roots", str(path)]
            output = io.StringIO()
            with contextlib.redirect_stdout(output), patch(
                "manager_sensei.core_snapshot.os.fdopen", side_effect=IsADirectoryError(errno.EISDIR, "fixture"),
            ) as fdopen:
                exit_code = main(argv)
            fdopen.assert_called_once()
            fd = fdopen.call_args.args[0]
            try:
                os.fstat(fd)
            except OSError as exc:
                self.assertEqual(exc.errno, errno.EBADF)
            else:
                os.close(fd)
                self.fail("The snapshot reader left the descriptor open after fdopen failed.")
            self.assertEqual(exit_code, 3)
            self.assertEqual(json.loads(output.getvalue())["data"],
                             {"status": "incomplete", "reason": "local_input_unavailable"})
            self.assertNotIn(temp, output.getvalue())

    def test_cli_is_explicit_read_only_and_redacted(self):
        with TemporaryDirectory() as temp:
            paths = {}
            for key, value in (("snapshot", self.snapshot), ("grant", self.grant), ("roots", self.roots)):
                path = Path(temp) / (key + ".json")
                path.write_bytes(encode(value))
                paths[key] = path
            argv = ["snapshot-preview"]
            for key, path in paths.items():
                argv.extend(("--" + key, str(path)))
            for grant, status, exit_code in [
                (self.grant, "verified", 0),
                (self.grant | {"paths": {"orchard": [], "press": []}}, "denied", 3),
                (None, "incomplete", 3),
            ]:
                with self.subTest(status=status):
                    if grant is None:
                        paths["grant"].unlink()
                    else:
                        paths["grant"].write_bytes(encode(grant))
                    files_before = {p: p.read_bytes() for p in Path(temp).iterdir()}
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        self.assertEqual(main(argv), exit_code)
                    self.assertEqual(json.loads(output.getvalue())["data"]["status"], status)
                    for secret in ("orchard", "press", temp, "crush"):
                        self.assertNotIn(secret, output.getvalue())
                    self.assertEqual({p: p.read_bytes() for p in Path(temp).iterdir()}, files_before)
