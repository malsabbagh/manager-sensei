"""Keep experimental proposal provenance separate from product acceptance."""
from contextlib import closing
import copy
from pathlib import Path, PurePosixPath
import tempfile
import shutil
import subprocess
import unittest
from unittest.mock import Mock, patch

from manager_sensei.core import MUSE_CODE_CRITERION, MUSE_CODE_PROFILE, Journal, Refusal, build_plan, canonical, validate_native_plan
from manager_sensei.native import Evidence, digest, executable
from manager_sensei.muse_adapter import GIT_BINDING, admitted_checkout, bound_result, git_binding, observe_git, receipt_identity, scoped_paths, state_identity, verify_code_receipt
from test_native import pilot


class MuseAdapterTests(unittest.TestCase):
    def test_native_plan_uses_a_separate_provenance_criterion(self):
        original = pilot("/tmp/proposal-pilot", "a" * 40)
        original["routes"]["code"]["profile_ref"] = MUSE_CODE_PROFILE
        original["behavior"]["acceptance"][MUSE_CODE_CRITERION] = "Verify exact proposal provenance."
        request = {k: original[k] for k in ("workflow_id", "behavior", "source", "routes", "limits")}
        request.update(schema="sensei.manager.request/1.0", write_paths=["arithmetic.py"])
        plan = build_plan(request, native=True)
        tasks = {t["task_id"]: t for t in plan["tasks"]}
        self.assertEqual(tasks["implement"]["acceptance"], [MUSE_CODE_CRITERION])
        self.assertEqual(tasks["review"]["acceptance"], ["sum"])
        self.assertEqual(tasks["qa"]["acceptance"], ["sum"])
        self.assertNotIn("developer_tests", tasks["implement"]["required_evidence"])
        tasks["implement"]["acceptance"] = ["sum"]
        with self.assertRaises(Refusal):
            validate_native_plan(plan)

    def test_muse_binding_cannot_impersonate_approval_or_another_candidate(self):
        candidate = {"commit": "a" * 40}
        expected = {"data": {"candidate": candidate, "state": "candidate_observed", "run_id": "one",
                    "reason_codes": [], "independently_accepted": False, "native_app_approval": "not_observed",
                    "implementation": {"run_id": "one", "provider": "muse", "qualification": "experimental_proposal",
                        "binding": "base_snapshot_and_exact_postimages", "controller_submissions": 1,
                        **dict.fromkeys(("request_digest", "proposal_digest", "patch_sha256"), "b" * 64)}}}
        self.assertTrue(bound_result(expected, "one", candidate))
        self.assertFalse(bound_result(expected, "two", candidate))
        self.assertFalse(bound_result(expected, "one", {"commit": "b" * 40}))
        for field, value in (("independently_accepted", True), ("native_app_approval", "approved"),
                             ("reason_codes", ["blocked"])):
            different = copy.deepcopy(expected)
            different["data"][field] = value
            self.assertFalse(bound_result(different, "one", candidate))


    def test_source_path_and_base_must_match_the_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            repo, other, alias = (root / name for name in ("repo", "other", "alias"))
            repo.mkdir()
            other.mkdir()
            alias.symlink_to(repo, target_is_directory=True)
            source = {"repository": str(repo), "base_commit": "a" * 40}
            self.assertEqual(admitted_checkout(source, source), repo)
            with self.assertRaisesRegex(Refusal, "admitted canonical checkout"):
                admitted_checkout(source, source | {"repository": str(other)})
            with self.assertRaisesRegex(Refusal, "admitted canonical checkout"):
                admitted_checkout(source, source | {"base_commit": "b" * 40})
            with self.assertRaisesRegex(Refusal, "admitted canonical checkout"):
                admitted_checkout(source | {"repository": str(alias)}, source | {"repository": str(alias)})

    def test_invalid_encoded_or_out_of_scope_diff_paths_refuse(self):
        scopes = [PurePosixPath("allowed.py")]
        scoped_paths(b"allowed.py\0", scopes)
        with self.assertRaisesRegex(Refusal, "non-UTF-8"):
            scoped_paths(b"not-utf8-\xff.py\0", scopes)
        with self.assertRaisesRegex(Refusal, "outside the approved scope"):
            scoped_paths(b"other.py\0", scopes)


    def test_replay_binds_both_git_bytes_and_original_manifest(self):
        patch = b"candidate git diff"
        source = {"repository": "/example", "base_commit": "f" * 40}
        candidate = {"schema": "sensei.candidate/1.0", **source, "commit": "a" * 40, "tree": "b" * 40,
                     "dirty": False, "diff_sha256": digest(patch),
                     **dict.fromkeys(("untracked_sha256", "fixture_sha256", "environment_sha256"), "c" * 64)}
        manifest = canonical(candidate)
        data = {"candidate": candidate, "state": "candidate_observed", "run_id": "one",
                "reason_codes": [], "independently_accepted": False, "native_app_approval": "not_observed",
                "implementation": {"run_id": "one", "provider": "muse", "qualification": "experimental_proposal",
                    "binding": "base_snapshot_and_exact_postimages", "controller_submissions": 1,
                    **dict.fromkeys(("request_digest", "proposal_digest", "patch_sha256"), "b" * 64)}}
        message = canonical({"kind": "command_result", "schema_version": "1.0", "ok": True,
                             "command": "candidate-receipt", "errors": [], "data": data})
        j = Mock()
        j.operation.return_value = {"profile_ref": MUSE_CODE_PROFILE, "source": source,
                                     "native": {"run_ref": "one", "settings": {"candidate_sha256": digest(manifest)}}}
        blobs = {digest(b): b for b in (patch, manifest, message)}
        j.artifact.side_effect = blobs.__getitem__
        receipt = {"candidate": candidate, "handoff_operation_id": "op", "component_run_ref": "one",
            "artifacts": [{"kind": k, "sha256": digest(b)} for k,b in
                        (("patch",patch),("candidate_manifest",manifest),("native_receipt",message))]}
        self.assertIsNone(Journal._code_qualification(j, receipt))
        self.assertEqual(Journal._code_qualification(j, receipt, historical=True), "historical_muse")
        for i in (0, 1):
            amended = copy.deepcopy(receipt)
            amended["artifacts"][i]["sha256"] = digest(b"replacement")
            self.assertIsNone(Journal._code_qualification(j, amended))
        n = j.operation.return_value["native"]
        n.update(git_binding_contract=GIT_BINDING, repository=source["repository"], git={"sha256": "d" * 64})
        self.assertIsNone(Journal._code_qualification(j, receipt))
        binding = git_binding("one", source["repository"], source["base_commit"], candidate["commit"],
                              candidate["tree"], digest(patch), digest(manifest), digest(message), n["git"]["sha256"])
        original = canonical(binding)
        blobs[digest(original)] = original
        receipt["artifacts"].append({"kind": "muse_git_binding", "sha256": digest(original)})
        self.assertIsNone(Journal._code_qualification(j, receipt))
        self.assertEqual(Journal._code_qualification(j, receipt, historical=True), "historical_muse")
        n["verified_code_receipt_sha256"] = receipt_identity(message)
        self.assertEqual(Journal._code_qualification(j, receipt), "experimental_proposal")
        n["verified_code_receipt_sha256"] = "1" * 64
        self.assertIsNone(Journal._code_qualification(j, receipt))
        n["verified_code_receipt_sha256"] = receipt_identity(message)
        for field, bad in (("repository", "/elsewhere"), ("merge_base", "0" * 40), ("tree", "1" * 40),
                           ("diff_sha256", "2" * 64), ("code_receipt_sha256", "3" * 64)):
            forged = canonical(binding | {field: bad})
            blobs[digest(forged)] = forged
            amended = copy.deepcopy(receipt)
            amended["artifacts"][-1]["sha256"] = digest(forged)
            self.assertIsNone(Journal._code_qualification(j, amended), field)


    def test_obsolete_reservation_cannot_settle_or_advance(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            original = pilot(str(root / "disconnected"), "a" * 40)
            original["routes"]["code"]["profile_ref"] = MUSE_CODE_PROFILE
            original["behavior"]["acceptance"][MUSE_CODE_CRITERION] = "Verify exact proposal provenance."
            request = {k: original[k] for k in ("workflow_id", "behavior", "source", "routes", "limits")}
            request.update(schema="sensei.manager.request/1.0", write_paths=["arithmetic.py"])
            plan = build_plan(request, native=True)
            candidate = {"schema": "sensei.candidate/1.0", **plan["source"], "commit": "b" * 40,
                         "tree": "c" * 40, "dirty": False,
                         **dict.fromkeys(("diff_sha256", "untracked_sha256", "fixture_sha256", "environment_sha256"), "d" * 64)}
            with closing(Journal(root / "journal.db", create=True)) as journal:
                journal.init(plan, "init", native=True)
                with patch.object(journal, "_blockers", return_value=[]):
                    h, _ = journal.dispatch_intent("implement", "old", 1, {},
                                                   lambda _: {"component": "code-sensei", "run_ref": "run-one",
                                                              "tool": {"sha256": "e" * 64}, "settings": {}})
                evidence = Evidence(h)
                receipt = evidence.receipt("passed", "Old proof", candidate=candidate,
                                           criteria={MUSE_CODE_CRITERION: "passed"})
                with self.assertRaises(Refusal) as caught:
                    journal.record(receipt, "obsolete", 2, native_blobs={})
                self.assertEqual(caught.exception.code, "obsolete_muse_reservation")
                with self.assertRaises(Refusal) as caught:
                    journal.record(receipt, "external", 2, external_observation=True)
                self.assertEqual(caught.exception.code, "observation_not_acceptance")
                with self.assertRaises(Refusal) as caught:
                    journal.record(receipt, "no-blobs", 2)
                self.assertEqual(caught.exception.code, "native_receipt_required")
                self.assertIsNone(journal.operation("external"))
                self.assertIsNone(journal.operation("no-blobs"))
                self.assertIsNone(journal.operation("obsolete"))
                self.assertEqual(journal._rows()["implement"]["state"], "running")
                self.assertIsNone(journal._rows()["implement"]["receipt"])

    def test_pre_contract_journal_remains_readable_without_qualifying_candidate(self):
        from manager_sensei.current_gate import current_gate

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            original = pilot(str(root / "archived-checkout"), "a" * 40)
            original["routes"]["code"]["profile_ref"] = MUSE_CODE_PROFILE
            original["behavior"]["acceptance"][MUSE_CODE_CRITERION] = "Verify exact proposal provenance."
            request = {k: original[k] for k in ("workflow_id", "behavior", "source", "routes", "limits")}
            request.update(schema="sensei.manager.request/1.0", write_paths=["arithmetic.py"])
            plan = build_plan(request, native=True)
            old_diff = b"archived candidate diff"
            candidate = {"schema": "sensei.candidate/1.0", **plan["source"], "commit": "b" * 40,
                         "tree": "c" * 40, "dirty": False, "diff_sha256": digest(old_diff),
                         **dict.fromkeys(("untracked_sha256", "fixture_sha256", "environment_sha256"), "d" * 64)}
            manifest = canonical(candidate)
            data = {"candidate": candidate, "state": "candidate_observed", "run_id": "run-one",
                    "reason_codes": [], "independently_accepted": False, "native_app_approval": "not_observed",
                    "implementation": {"run_id": "run-one", "provider": "muse",
                        "qualification": "experimental_proposal", "binding": "base_snapshot_and_exact_postimages",
                        "controller_submissions": 1,
                        **dict.fromkeys(("request_digest", "proposal_digest", "patch_sha256"), "e" * 64)}}
            message = canonical({"kind": "command_result", "schema_version": "1.0", "ok": True,
                                 "command": "candidate-receipt", "errors": [], "data": data})
            db = root / "legacy.db"
            with closing(Journal(db, create=True)) as journal:
                journal.init(plan, "init", native=True)
                with patch.object(journal, "_blockers", return_value=[]):
                    h, _ = journal.dispatch_intent("implement", "old", 1, {}, lambda _: {
                        "component": "code-sensei", "run_ref": "run-one", "tool": {"sha256": "f" * 64},
                        "settings": {"candidate_sha256": digest(manifest)},
                        "verified_code_receipt_sha256": receipt_identity(message), "created_at": "2026-01-01T00:00:00Z"})
                evidence = Evidence(h)
                for kind, blob in (("patch", old_diff), ("candidate_manifest", manifest),
                                   ("native_receipt", message)):
                    evidence.add(kind, blob, root / kind)
                receipt = evidence.receipt("passed", "Archived Muse observation", candidate=candidate,
                                           criteria={MUSE_CODE_CRITERION: "passed"})
                # Restore the settlement format written by the earlier version.
                # Current Journal.record must not write this historical format.
                def legacy_settlement():
                    for key, blob in evidence.blobs.items():
                        journal._store_blob(key, blob)
                    journal.db.execute("UPDATE task SET state=?, receipt=? WHERE id=?",
                                       ("passed", canonical(receipt).decode(), "implement"))
                    return {"receipt_digest": digest(canonical(receipt))}
                key = "receipt." + digest(canonical(receipt))
                command = {"kind": "native_receipt.v1", "receipt": receipt}
                acknowledged = journal._mutate(key, command, 2, legacy_settlement)
            retained = db.read_bytes()
            with closing(Journal(db)) as recovered:
                self.assertEqual(recovered.operation(key, kind="native_receipt.v1"), acknowledged)
                report = recovered.report()
                self.assertEqual(report["candidate"], candidate)
                self.assertEqual(report["proof_scope"], "experimental_muse_historical")
                self.assertFalse(report["native_evidence_complete"])
                code = next(t for t in report["tasks"] if t["role"] == "code")
                self.assertEqual(code["state"], "blocked")
                self.assertIn("historical_muse_evidence", code["blockers"])
                gated, status = current_gate(recovered)
                self.assertEqual((status, gated["current_candidate"]["reason"]), (3, "historical_muse_evidence"))
            self.assertEqual(db.read_bytes(), retained)

    def test_directory_replacement_changes_pinned_state_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            state = root / "state"
            state.mkdir()
            original = state_identity(state)
            state.rename(root / "prior")
            state.mkdir()
            self.assertNotEqual(state_identity(state), original)


    def test_normal_route_does_not_lose_a_product_criterion_named_provenance(self):
        original = pilot("/tmp/proposal-pilot", "a" * 40)
        original["behavior"]["acceptance"][MUSE_CODE_CRITERION] = "A product criterion, not a Muse handoff."
        request = {k: original[k] for k in ("workflow_id", "behavior", "source", "routes", "limits")}
        request.update(schema="sensei.manager.request/1.0", write_paths=["arithmetic.py"])
        plan = build_plan(request, native=True)
        for task in plan["tasks"][:-1]:
            self.assertIn(MUSE_CODE_CRITERION, task["acceptance"])
        omitted = copy.deepcopy(plan)
        for task in omitted["tasks"]:
            if task["role"] in {"qa", "review"}:
                task["acceptance"] = [k for k in task["acceptance"] if k != MUSE_CODE_CRITERION]
        with self.assertRaisesRegex(Refusal, "preserve all declared product criteria"):
            validate_native_plan(omitted)


    def test_settlement_reopens_original_run_and_compares_all_proposal_digests(self):
        candidate = {"commit": "a" * 40}
        manifest = canonical(candidate)
        h = {"native": {"settings": {"candidate_sha256": digest(manifest)}}}
        names = ("request_digest", "proposal_digest", "patch_sha256")
        envelope = {"kind": "command_result", "schema_version": "1.0", "ok": True,
                    "command": "candidate-receipt", "errors": [],
                    "data": {"implementation": dict.fromkeys(names, "b" * 64)}}
        h["native"]["verified_code_receipt_sha256"] = receipt_identity(canonical(envelope))
        def reread(reserved, frozen, path):
            self.assertIs(reserved, h)
            self.assertEqual(frozen, candidate)
            self.assertEqual(path.read_bytes(), manifest)
            return canonical(envelope)
        with patch("manager_sensei.muse_adapter.read_code_receipt", side_effect=reread) as native:
            verify_code_receipt(h, candidate, manifest, canonical(envelope))
            for name in names:
                retained = copy.deepcopy(envelope)
                retained["data"]["implementation"][name] = "c" * 64
                with self.subTest(name=name), self.assertRaisesRegex(Refusal, "differs from the original"):
                    verify_code_receipt(h, candidate, manifest, canonical(retained))
            with self.assertRaisesRegex(Refusal, "reserved digest"):
                verify_code_receipt(h, candidate, b"other", canonical(envelope))
            self.assertEqual(native.call_count, 1)
        with patch("manager_sensei.muse_adapter.read_code_receipt", return_value=canonical(retained)):
            with self.assertRaisesRegex(Refusal, "differs from the original"):
                verify_code_receipt(h, candidate, manifest, canonical(envelope))

    @unittest.skipUnless(shutil.which("git"), "requires Git")
    def test_git_observation_matches_frozen_commit_not_provider_patch(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp).resolve()
            def git(*args):
                return subprocess.check_output(["git", "-C", repo, *args], stderr=subprocess.PIPE)
            git("init", "-q")
            git("config", "user.email", "fixture@example.invalid")
            git("config", "user.name", "Fixture")
            git("config", "commit.gpgsign", "false")
            (repo / "a.py").write_text("print(1)\n")
            git("add", "a.py")
            git("commit", "-qm", "Baseline")
            base = git("rev-parse", "HEAD").decode().strip()
            (repo / "a.py").write_text("print(2)\n")
            git("commit", "-qam", "Candidate")
            head = git("rev-parse", "HEAD").decode().strip()
            tree = git("rev-parse", "HEAD^{tree}").decode().strip()
            binary_diff = git("diff", "--no-ext-diff", "--no-textconv", "--binary", base, head, "--")
            provider_patch = b"*** Update File: a.py\n-print(1)\n+print(2)\n"
            source = {"repository": str(repo), "base_commit": base}
            handoff = {"source": source, "native": {"git": executable("git")},
                       "task": {"write_paths": ["a.py"]}}
            candidate = {**source, "commit": head, "tree": tree, "diff_sha256": digest(binary_diff)}
            observed, identity = observe_git(handoff, candidate, repo)
            self.assertEqual(observed, binary_diff)
            self.assertEqual(identity, {"repository": str(repo), "base": base, "head": head, "tree": tree})
            invalid_pin = copy.deepcopy(handoff)
            invalid_pin["native"]["git"]["sha256"] = "0" * 64
            with self.assertRaisesRegex(Refusal, "reserved CLI executable changed"):
                observe_git(invalid_pin, candidate, repo)
            with self.assertRaisesRegex(Refusal, "differs from the frozen"):
                observe_git(handoff, candidate | {"diff_sha256": digest(provider_patch)}, repo)
            with self.assertRaisesRegex(Refusal, "tree differs"):
                observe_git(handoff, candidate | {"tree": "0" * 40}, repo)
            alt = repo / ".git" / "objects" / "info" / "alternates"
            # Even an alternate that was unnecessary for this diff is outside
            # the supported single-store contract.
            alt.write_text(str(repo / ".git" / "objects") + "\n")
            with self.assertRaisesRegex(Refusal, "alternate, grafted, or shallow"):
                observe_git(handoff, candidate, repo)
            alt.unlink()
            git("config", "remote.origin.promisor", "true")
            with self.assertRaisesRegex(Refusal, "complete local Git object store"):
                observe_git(handoff, candidate, repo)
            git("config", "--unset", "remote.origin.promisor")
            self.assertEqual(observe_git(handoff, candidate, repo), (binary_diff, identity))

    def test_current_gate_checks_full_observed_binding(self):
        from manager_sensei.current_gate import verify_current_muse
        observed = {"repository": "/admitted", "base": "a" * 40, "head": "b" * 40, "tree": "c" * 40}
        h = {"native": {"run_ref": "one", "git": {"sha256": "d" * 64}}}
        candidate = {"commit": observed["head"]}
        binary_diff, manifest, receipt = b"admitted diff", b"manifest", b"receipt"
        binding = git_binding("one", observed["repository"], observed["base"], observed["head"], observed["tree"],
                              digest(binary_diff), digest(manifest), digest(receipt), "d" * 64)
        proof = (h, binary_diff, manifest, receipt, canonical(binding))
        with (patch("manager_sensei.muse_adapter.verify_code_receipt") as code,
              patch("manager_sensei.muse_adapter.observe_git", return_value=(binary_diff, observed)) as git):
            verify_current_muse(proof, candidate)
            code.assert_called_once_with(h, candidate, manifest, receipt)
            self.assertEqual(git.call_args.args[:2], (h, candidate))
            for field in ("repository", "merge_base", "head", "tree", "manifest_sha256", "code_receipt_sha256"):
                changed = binding | {field: "different"}
                with self.subTest(field=field), self.assertRaisesRegex(Refusal, "Git identity or retained Code"):
                    verify_current_muse(proof[:-1] + (canonical(changed),), candidate)
            git.return_value = (b"different diff", observed)
            with self.assertRaisesRegex(Refusal, "differs from the stored"):
                verify_current_muse(proof, candidate)

    def test_historical_or_mismatched_muse_candidate_cannot_reach_current_gate(self):
        from manager_sensei.current_gate import current_gate, retained_muse_git_proof

        journal = Mock()
        journal.report.return_value = {"proof_scope": "experimental_muse_historical",
                                       "native_evidence_complete": True, "candidate": {"commit": "a" * 40}}
        report, status = current_gate(journal)
        self.assertEqual(status, 3)
        self.assertEqual(report["current_candidate"]["reason"], "historical_muse_evidence")
        journal.operation.assert_not_called()
        mismatch = {"proof_scope": "experimental_muse_candidate", "candidate": {"commit": "a" * 40},
                    "tasks": [{"role": "code", "state": "passed",
                               "receipt": {"candidate": {"commit": "b" * 40}}}]}
        with self.assertRaisesRegex(Refusal, "different candidate"):
            retained_muse_git_proof(journal, mismatch)
        journal.operation.assert_not_called()
