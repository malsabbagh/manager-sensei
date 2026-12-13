"""Keep experimental proposal provenance separate from product acceptance."""
import copy
from pathlib import Path, PurePosixPath
import tempfile
import unittest

from manager_sensei.core import MUSE_CODE_CRITERION, MUSE_CODE_PROFILE, Refusal, build_plan, validate_native_plan
from manager_sensei.muse_adapter import admitted_checkout, bound_result, scoped_paths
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
