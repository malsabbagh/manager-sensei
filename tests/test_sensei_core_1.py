from copy import deepcopy
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import contextlib
import errno
import io
import json
import os

from core_snapshot_fixtures import commit, documents, encode, fact, git, local_repo, repin
from manager_sensei.architecture import git as read_git
from manager_sensei.cli import main
from manager_sensei.core_snapshot import SOURCE_READ_BUDGET_SECONDS, verify_snapshot
from manager_sensei.outbound_privacy import outbound_privacy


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

    def test_git_subprocess_timeout_returns_redacted_source_hold(self):
        timeout = TimeoutExpired(["git", "-C", self.roots["orchard"]], 30, stderr=b"fixture diagnostic")
        with patch("manager_sensei.architecture.subprocess.run", side_effect=timeout) as run:
            self.assertEqual(self.verify(), {"status": "incomplete", "reason": "local_source_unavailable"})
        run.assert_called_once()

    def test_blob_budgets_are_checked_before_content_reads(self):
        first, second = self.snapshot["facts"]
        sizes = [(Path(self.roots[row["repo"]]) / row["path"]).stat().st_size for row in (first, second)]
        total_size = sum(sizes)
        reads = [("-s", first["blob"]), ("blob", first["blob"]),
                 ("-s", second["blob"]), ("blob", second["blob"])]
        cases = [
            ("per_blob", sizes[0] - 1, total_size, 1),
            ("aggregate", max(sizes), total_size - 1, 3),
            ("exact_limits", max(sizes), total_size, 4),
        ]
        for name, blob_limit, source_limit, cat_file_calls in cases:
            with (
                self.subTest(budget=name),
                patch("manager_sensei.core_snapshot.MAX_BLOB_BYTES", blob_limit),
                patch("manager_sensei.core_snapshot.MAX_SOURCE_BYTES", source_limit),
                patch("manager_sensei.core_snapshot.git", wraps=read_git) as git_read,
            ):
                result = self.verify()
                if name == "exact_limits":
                    self.assertEqual(result["status"], "verified")
                else:
                    self.assertEqual(result, {"status": "incomplete", "reason": "source_budget"})
                self.assertEqual(
                    [call.args[2:] for call in git_read.call_args_list if call.args[1] == "cat-file"],
                    reads[:cat_file_calls],
                )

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
        inputs = {"snapshot": encode(self.snapshot), "grant": encode(self.grant), "roots": encode(self.roots)}
        denied = encode(self.grant | {"paths": {"orchard": [], "press": []}})
        stale = deepcopy(self.snapshot)
        stale["repositories"][0]["tree"] = stale["repositories"][1]["tree"]
        repin(stale)
        stale_grant = self.grant | {"repositories": stale["repositories"], "snapshot_digest": stale["digest"]}
        incompatible = deepcopy(self.snapshot)
        incompatible["schema"] = "sensei.knowledge/99"
        repin(incompatible)
        incompatible_grant = self.grant | {"snapshot_digest": incompatible["digest"]}
        cases = [
            ("verified", {}, "verified", None, 0),
            ("denied", {"grant": denied}, "denied", "outside_grant", 3),
            ("stale tree", {"snapshot": encode(stale), "grant": encode(stale_grant)},
             "stale", "repository_tree_mismatch", 3),
            ("unsupported schema", {"snapshot": encode(incompatible), "grant": encode(incompatible_grant)},
             "incompatible", "unsupported_protocol", 3),
            ("missing grant", {"grant": None}, "incomplete", "local_input_unavailable", 3),
            ("malformed grant", {"grant": b'{"orchard":'}, "invalid", "malformed_input", 2),
            ("malformed roots", {"roots": b'{"press":'}, "invalid", "malformed_input", 2),
        ]
        for name, overrides, status, reason, exit_code in cases:
            with self.subTest(case=name), TemporaryDirectory() as temp:
                argv = ["snapshot-preview"]
                for key, content in (inputs | overrides).items():
                    path = Path(temp) / (key + ".json")
                    if content is not None:
                        path.write_bytes(content)
                    argv.extend(("--" + key, str(path)))
                files_before = {p: p.read_bytes() for p in Path(temp).iterdir()}
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(main(argv), exit_code)
                result = json.loads(output.getvalue())["data"]
                self.assertEqual(result["status"], status)
                if reason is not None:
                    self.assertEqual(result, {"status": status, "reason": reason})
                for secret in ("orchard", "press", "src/branch.py", "press.py", temp, "crush", *self.roots.values()):
                    self.assertNotIn(secret, output.getvalue())
                self.assertEqual({p: p.read_bytes() for p in Path(temp).iterdir()}, files_before)

    def test_snapshot_preview_verifies_cli_export_before_printing(self):
        with TemporaryDirectory() as temp:
            argv = ["snapshot-preview"]
            for key, value in (("snapshot", self.snapshot), ("grant", self.grant), ("roots", self.roots)):
                path = Path(temp) / (key + ".json")
                path.write_bytes(encode(value))
                argv.extend(("--" + key, str(path)))

            expected = {
                "schema": "sensei.manager.command/1.0",
                "command": "snapshot-preview",
                "ok": True,
                "data": {
                    "status": "verified", "coverage": "complete", "omissions": 0, "fact_count": 2,
                    "repository_count": 2, "snapshot_digest": self.snapshot["digest"],
                },
            }
            policy = object()
            for refused in (False, True):
                with self.subTest(refused=refused):
                    session = Mock(spec=["sanitize"])
                    verifier = Mock(return_value=None)
                    if refused:
                        verifier.side_effect = RuntimeError("fixture host refusal")
                    access = Mock(return_value=True)
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output), outbound_privacy(
                        lambda: contextlib.nullcontext(session), require_clean=verifier,
                        policy_sha256="a" * 64, policy=policy, check_access=access,
                    ):
                        self.assertEqual(main(argv), 3 if refused else 0)
                    verifier.assert_called_once_with(expected, policy=policy, native_action="continue")
                    session.sanitize.assert_not_called()
                    result = json.loads(output.getvalue())
                    if refused:
                        self.assertEqual(result, {
                            "schema": expected["schema"], "command": expected["command"], "ok": False,
                            "error": {
                                "code": "outbound_privacy_refused",
                                "message": "Required outbound privacy verification failed.",
                            },
                        })
                    else:
                        access.assert_called_once_with("manager:cli-stdout", ())
                        self.assertEqual(result, expected)
