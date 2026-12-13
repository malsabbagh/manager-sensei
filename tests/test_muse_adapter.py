"""Keep experimental proposal provenance separate from product acceptance."""
import copy
import unittest

from manager_sensei.core import MUSE_CODE_CRITERION, MUSE_CODE_PROFILE, Refusal, build_plan, validate_native_plan
from manager_sensei.muse_adapter import bound_result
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
