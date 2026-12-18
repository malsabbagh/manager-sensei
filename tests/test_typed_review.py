"""Independent negative controls: a claimed clean document is not an acceptance."""

import json
import subprocess
from copy import deepcopy
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from manager_sensei.core import (
    MAX_BYTES,
    TYPED_REVIEW_PROFILE,
    Refusal,
    canonical,
    require_typed_capture_fields,
    sha,
)
from manager_sensei.native import Evidence, digest, dispatch, invoke
from manager_sensei.review_adapter import observe
from manager_sensei.review_install import provenance
from manager_sensei.typed_review import (
    _document,
    admission,
    admit,
    launch_args,
    matches,
    snapshot,
    wire,
)


class TypedReviewTests(TestCase):
    def setUp(self):
        self.patch = b"diff --git a/a.py b/a.py\nindex 1234567..2345678 100644\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
        self.stage = {"summary": "Checked", "candidates": []}
        self.inv = {
            "schema_version": "1.0",
            "paths": ["a.py"],
            "hunks": [{"index": 1, "path": "a.py"}],
            "diff_sha256": digest(self.patch),
        }
        self.coverage = {
            "schema_version": "1.0",
            "enumeration_complete": True,
            "fully_reviewed": True,
            "enumerated_paths": ["a.py"],
            "files": [{"path": "a.py", "outcome": "reviewed"}],
            "hunks": [{"index": 1, "path": "a.py", "outcome": "reviewed"}],
        }
        cfg = digest(b"schema: 1\n")
        self.fixture = json.dumps(self.stage).encode()
        policy = {"provider": "fixture", "model": "fixture-v1", "profile": None, "inference_location": "local"}
        qualification = {
            **provenance(typed=True),
            "launcher_sha256": "2" * 64,
            "policy": policy,
            "diff_sha256": digest(self.patch),
            "inventory_sha256": digest(wire(self.inv) + b"\n"),
        }
        settings = {
            "config": "config.yml",
            "config_sha256": cfg,
            "fixture_response": "fixture.json",
            "fixture_sha256": digest(self.fixture),
        }
        typed = {
            "stage_output_sha256": digest(wire(self.stage)),
            "fixture_bytes": len(self.fixture),
            "snapshot_sha256": digest(wire({"a.py": "new\n"})),
        }
        source = {"base_commit": "b" * 40, "repository": "/fixture"}
        candidate = {
            **source,
            "schema": "sensei.candidate/1.0",
            "commit": "a" * 40,
            "tree": "c" * 40,
            "diff_sha256": digest(self.patch),
            "dirty": False,
            "untracked_sha256": sha([]),
            "fixture_sha256": "4" * 64,
            "environment_sha256": "5" * 64,
        }
        self.h = {
            "workflow_id": "fixture",
            "operation_id": "op",
            "attempt_id": "review.1",
            "task_id": "review",
            "profile_ref": TYPED_REVIEW_PROFILE,
            "source": source,
            "task": {"acceptance": ["sum"]},
            "candidate": candidate,
            "behavior_digest": "1" * 64,
            "native": {
                "provider": "fixture",
                "component": "review-sensei",
                "created_at": "fixture",
                "root": "/proof",
                "run_ref": "/proof",
                "settings": settings,
                "typed": typed,
                "tool": {"path": "/bin/review-sensei", "sha256": "2" * 64},
                "review_qualification": qualification,
            },
        }
        self.outcome = {
            "schema_version": "1.0",
            "status": "reviewed",
            "base_sha": "b" * 40,
            "head_sha": "a" * 40,
            "repository": None,
            "pull_request_number": None,
            "diagnostic": None,
            "stage_summary": {"typed-correctness-v1": "complete"},
            "provider_calls": 1,
            "retry_attempts": 0,
            "structural_retries": 0,
            "prompt_bytes": 314,
            "response_bytes": len(self.fixture),
            "elapsed_ms": 1,
        }
        common = {
            "summary": "Checked",
            "comments": [],
            "provider": "fixture",
            "model": "fixture-v1",
            "learning_proposals": [],
            "review_status": "complete",
        }
        self.result = {
            **common,
            "evidence_policy": "legacy",
            "coverage": deepcopy(self.coverage),
            "continuation_scope_digest": "c" * 64,
        }
        policy_sha = "2020dafacc81c79e02f134fc66d5b0f2c64a5e9c53cff1e5e66d364d3d7b3e9f"
        verdict = {
            "schema_version": "1.0",
            "policy_digest": policy_sha,
            "unselected_blocking_defect": False,
            "unselected_human_decision": False,
            "selected_comments_sha256": digest(b"[]"),
            "selected_admission": "",
        }
        derived = {**common, "evidence_policy": "confirmed", "review_verdict": verdict}
        self.record = {
            "schema": "review-sensei.evidence/1",
            "stage": "typed-correctness-v1",
            "admission": admission(self.h),
            "inventory": self.inv,
            "coverage": self.coverage,
            "stage_output": self.stage,
            "stage_output_sha256": digest(wire(self.stage)),
            "response_sha256": digest(self.fixture),
            "exit_code": 0,
            "verification": {"decisions": [], "result": derived, "unpublished": 0, "policy_sha256": policy_sha},
        }

    def observe(self, *, record=None, result=None, outcome=None, h=None, exit_code=0, missing=()):
        result_bytes, outcome_bytes = canonical(result or self.result), canonical(outcome or self.outcome)
        record = record or self.record
        raw = wire({"result_sha256": digest(result_bytes), "outcome_sha256": digest(outcome_bytes), **record})
        docs = {"typed": raw, "result": result_bytes, "outcome": outcome_bytes}
        blobs = {digest(b): b for b in (self.patch, *docs.values())}
        journal = Mock()
        journal.artifact.side_effect = blobs.__getitem__
        capture = {"revision": 4, "exit_code": exit_code, **{k: digest(v) for k, v in docs.items()}}
        journal.operation.return_value = {k: v for k, v in capture.items() if k not in missing}
        h = h or self.h
        receipt = observe(h, journal, Evidence(h))
        journal.operation.assert_called_once_with("capture." + sha(h["operation_id"]), kind="native_capture.v2")
        return receipt

    def test_no_partial_capture_and_no_new_hold_on_replay(self):
        observation = {"exit_code": 0, "result": "a" * 64, "outcome": "b" * 64, "typed": "c" * 64}
        require_typed_capture_fields(observation, persisted=False)
        require_typed_capture_fields(observation | {"revision": 5}, persisted=True)
        with self.assertRaises(Refusal):
            require_typed_capture_fields(observation | {"revision": 5}, persisted=False)
        with self.assertRaises(Refusal) as absent:
            require_typed_capture_fields(None, persisted=True)
        self.assertEqual(
            absent.exception.message,
            "typed Review terminal capture requires exactly: exit_code, result, outcome, typed, revision.",
        )
        for count in range(len(observation)):
            for keys in combinations(observation, count):
                with self.subTest(keys=keys), self.assertRaises(Refusal) as invalid:
                    require_typed_capture_fields({k: observation[k] for k in keys}, persisted=False)
                self.assertEqual(invalid.exception.message, absent.exception.message)

    def test_codec_errors_and_unavailable_checkpoints_are_holds(self):
        for raw in (b"[", b"null", b"[]", b'{"id":1,"id":2}', b'{"n":1e9999}', b"[" * 2000 + b"]" * 2000):
            with self.subTest(size=len(raw)), self.assertRaises(Refusal):
                _document(raw)
        # A JSON parser cannot produce tuple keys. Even a broken internal
        # codec must not turn this boundary into a traceback.
        with patch("manager_sensei.typed_review.parse", return_value={("not", "json"): 1}), self.assertRaises(Refusal):
            _document(b"{}")
        for error in (Refusal("native_evidence", "unavailable", 3), OSError("unavailable")):
            journal = Mock()
            journal.operation.side_effect = error
            with self.subTest(error=type(error).__name__):
                self.assertFalse(matches(self.h, journal, {}))

    def test_typed_dispatch_refuses_an_unqualified_adapter(self):
        journal = Mock()
        journal.dispatch_intent.side_effect = lambda *args: args[-1](self.h | {"task": {"role": "review"}})
        with (
            patch("manager_sensei.native.adapter", return_value=Mock(spec=["COMPONENT"])),
            patch("manager_sensei.native.executable"),
            self.assertRaisesRegex(Refusal, "preflight"),
        ):
            dispatch(journal, "review", "op", 0, {})
        journal.operation.assert_not_called()

    def test_only_the_explicit_empty_witness_passes(self):
        receipt = self.observe()
        self.assertEqual(receipt["state"], "passed")
        self.assertCountEqual(
            [a["kind"] for a in receipt["artifacts"]], ["typed_evidence", "native_receipt", "assessment"]
        )
        for key in ("result", "outcome", "typed", "exit_code"):
            with self.subTest(key=key), self.assertRaises(Refusal):
                self.observe(missing=(key,))
        for code in (True, False, 1, 2, None):
            with self.subTest(code=code), self.assertRaises(Refusal):
                self.observe(exit_code=code)

    def test_cannot_substitute_admission_result_coverage_or_verifier(self):
        for path, value in (
            (("admission", "invocation_id"), "0" * 64),
            (("admission", "head_sha"), "d" * 40),
            (("admission", "snapshot_sha256"), "e" * 64),
            (("admission", "provider"), "ollama"),
            (("inventory", "hunks"), []),
            (("coverage", "fully_reviewed"), 1),
            (("coverage", "hunks"), []),
            (("verification", "decisions"), None),
            (("verification", "unpublished"), False),
            (("verification", "result", "comments"), [{"severity": "high"}]),
            (("verification", "result", "review_verdict", "unselected_human_decision"), True),
            (("stage_output", "candidates"), None),
            (("stage_output",), {"summary": "Checked"}),
            (("stage_output", "candidates"), [{}]),
            (("stage_output_sha256",), "0" * 64),
            (("response_sha256",), "1" * 64),
            (("stage",), "other"),
            (("exit_code",), False),
            (("result_sha256",), "2" * 64),
            (("outcome_sha256",), "3" * 64),
            (("schema",), "unsupported"),
        ):
            r = deepcopy(self.record)
            node = r
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(Refusal):
                self.observe(record=r)
        for delta in (
            {"retry_attempts": 1},
            {"provider_calls": True},
            {"structural_retries": 1},
            {"stage_summary": {"wrong": "complete"}},
            {"status": "partial"},
            {"head_sha": "e" * 40},
        ):
            with self.subTest(delta=delta), self.assertRaises(Refusal):
                self.observe(outcome=self.outcome | delta)
        for delta in (
            {"comments": [{}]},
            {"learning_proposals": [{}]},
            {"review_status": "partial"},
            {"coverage": {"fully_reviewed": True}},
            {"evidence_policy": "confirmed"},
        ):
            with self.subTest(delta=delta), self.assertRaises(Refusal):
                self.observe(result=self.result | delta)

    def test_rebinding_the_same_documents_to_another_frozen_operation_fails(self):
        for delta in (
            {"workflow_id": "other"},
            {"operation_id": "other"},
            {"behavior_digest": "1a" * 32},
            {"candidate": self.h["candidate"] | {"tree": "d" * 40}},
            {"native": self.h["native"] | {"review_qualification": provenance()}},
        ):
            with self.subTest(delta=delta), self.assertRaises(Refusal):
                self.observe(h=self.h | delta)

    def test_new_manager_request_cannot_fall_back_to_a_legacy_invocation(self):
        cases = (("missing dispatch", None, None), ("missing authority", "not_performed", None),
                 ("already committed", "intent_committed", {"schema": "sensei.manager.review-authority/1.0"}),
                 ("empty decision", "not_performed", {}))
        for name, phase, authority in cases:
            with self.subTest(case=name), TemporaryDirectory() as tmp:
                root = Path(tmp)
                h = deepcopy(self.h)
                h["native"].update(root=tmp, run_ref=tmp)
                if phase is not None:
                    h["dispatch"] = phase
                if authority is not None:
                    h["native"]["review_authority"] = authority
                (root / "fixture.json").write_bytes(self.fixture)
                (root / "input.diff").write_bytes(self.patch)
                with patch("manager_sensei.typed_review.snapshot", return_value={"a.py": "new\n"}) as snapshot:
                    with self.assertRaisesRegex(Refusal, "authority"):
                        admit(h, Mock())
                    snapshot.assert_not_called()
                    self.assertFalse((root / "request.json").exists())

    @patch("manager_sensei.review_authority.decision")
    def test_snapshot_and_frozen_request_must_match_before_launch(self, current):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            h = deepcopy(self.h)
            h["dispatch"] = "not_performed"
            decision = {"schema": "sensei.manager.review-authority/1.0", "candidate_sha256": sha(h["candidate"]),
                        "task_sha256": sha(h["task"]), "fixture_sha256": digest(self.fixture)}
            current.return_value = decision
            h["native"].update(root=tmp, run_ref=tmp, review_authority=decision)
            (root / "fixture.json").write_bytes(self.fixture)
            (root / "input.diff").write_bytes(self.patch)
            for field in decision:
                different = h["native"] | {"review_authority": decision | {field: "0" * 64}}
                with self.subTest(changed=field), self.assertRaisesRegex(Refusal, "authority"):
                    admit(h | {"native": different}, Mock())
                self.assertFalse((root / "request.json").exists())
            with patch("manager_sensei.typed_review.snapshot", return_value={"a.py": "new\n"}):
                h["native"]["typed"] = admit(h, Mock())
                dest = root / "request.json"
                original = dest.read_bytes()
                with self.assertRaises(Refusal) as conflict:
                    admit(h, Mock())
                self.assertEqual(conflict.exception.code, "handoff_mismatch")
                self.assertEqual(dest.read_bytes(), original)
            self.assertEqual(launch_args(h), ["--evidence-request", dest, "--review-evidence", root / "typed.json"])
            request = json.loads(dest.read_bytes())
            for raw in (
                wire(request | {"snapshot": {"a.py": "swap"}}),
                wire(request | {"schema": "other"}),
                wire(request | {"invocation_id": "1" * 64}),
                b"[" * 2000 + b"]" * 2000,
                b"null",
            ):
                with self.subTest(size=len(raw)), self.assertRaises(Refusal):
                    dest.write_bytes(raw)
                    launch_args(h)

    def test_unknown_private_admission_fields_and_mismatched_policy_hold(self):
        native = self.h["native"]
        for delta in (
            {"typed": native["typed"] | {"unknown": True}},
            {"provider": "ollama"},
            {"run_ref": "different"},
            {"settings": native["settings"] | {"config_sha256": "d" * 64}},
            {"review_qualification": native["review_qualification"] | {"inventory_sha256": "e" * 64}},
            {"review_qualification": native["review_qualification"] | {"lock_sha256": "f" * 64}},
            {"review_qualification": native["review_qualification"] | {"launcher_sha256": "f" * 64}},
            {"review_qualification": native["review_qualification"] | {"wheel_sha256":
                "22cdce4c28e4ba2a0b8bf092cd08908b5a39a935cda9b68972005a254df9d377"}},
        ):
            with self.subTest(field=list(delta)), self.assertRaises(Refusal):
                self.observe(h=self.h | {"native": native | delta})

    def test_snapshot_reads_only_the_admitted_commit_and_compares_the_original_diff(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "candidate"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(
                    [
                        "git",
                        "-c",
                        "core.autocrlf=false",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "-c",
                        "commit.gpgsign=false",
                        "-c",
                        "user.name=Fixture",
                        "-c",
                        "user.email=fixture@example.invalid",
                        *args,
                    ],
                    cwd=repo,
                )

            git("init", "--quiet")
            path = repo / "a.py"
            path.write_bytes(b"old\n")
            git("add", "a.py")
            git("commit", "-qm", "baseline")
            base = git("rev-parse", "HEAD").decode().strip()
            path.write_bytes(b"committed\n")
            git("commit", "-qam", "candidate")
            head = git("rev-parse", "HEAD").decode().strip()
            tree = git("rev-parse", "HEAD^{tree}").decode().strip()
            patch_bytes = git("diff", "--binary", base, head, "--")
            source = {"repository": str(repo), "base_commit": base}
            c = self.h["candidate"] | source | {"commit": head, "tree": tree, "diff_sha256": digest(patch_bytes)}
            h = self.h | {"source": source, "candidate": c}
            path.write_bytes(b"do not read me\n")
            self.assertEqual(snapshot(h, root, patch_bytes), {"a.py": "committed\n"})
            path.unlink()
            self.assertEqual(snapshot(h, root, patch_bytes), {"a.py": "committed\n"})
            changed = patch_bytes.replace(b"committed", b"changing")
            with self.assertRaises(Refusal):
                snapshot(h | {"candidate": c | {"diff_sha256": digest(changed)}}, root, changed)
            with self.assertRaises(Refusal):
                snapshot(h | {"candidate": c | {"tree": "e" * 40}}, root, patch_bytes)

            for fault in ((1, b""), (0, b"bad\0file"), (0, b"\xff"), (0, b"x" * (MAX_BYTES + 1))):

                def fail_postimage(tool, args, *rest, fault=fault, **kwargs):
                    if "cat-file" in args:
                        return fault
                    return invoke(tool, args, *rest, **kwargs)

                with (
                    self.subTest(status=fault[0], size=len(fault[1])),
                    patch("manager_sensei.typed_review.invoke", side_effect=fail_postimage),
                    self.assertRaisesRegex(Refusal, "postimage 1"),
                ):
                    snapshot(h, root, patch_bytes)

            diffs = []

            def changed_diff(tool, args, *rest, **kwargs):
                if "diff" in args:
                    diffs.append(args)
                    if len(diffs) == 2:
                        return 0, changed
                return invoke(tool, args, *rest, **kwargs)

            with patch("manager_sensei.typed_review.invoke", side_effect=changed_diff), self.assertRaises(Refusal):
                snapshot(h, root, patch_bytes)
