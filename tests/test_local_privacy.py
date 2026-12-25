"""Synthetic model-source projection without changing local source identity."""

import copy
import json
import unittest
from pathlib import Path

from manager_sensei.initiative_plan import DeterministicProposalSource, build_initiative_plan
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES, validate_initiative_plan
from manager_sensei.local_sanitizer import LocalSanitizer


class _CapturingSource:
    def __init__(self) -> None:
        self.seen = None

    def propose(self, request, *, trusted_profiles=None):
        self.seen = copy.deepcopy(request)
        return DeterministicProposalSource().propose(request, trusted_profiles=trusted_profiles)


class LocalPrivacyTests(unittest.TestCase):
    def test_custom_source_receives_only_sanitized_projection(self) -> None:
        request = json.loads(
            (Path(__file__).resolve().parents[1] / "examples/initiative/small-fix-request.json").read_text()
        )
        original = "avery.person@example.invalid"
        request["examples"] = [f"Contact {original} about this sample."]
        source = _CapturingSource()
        plan = build_initiative_plan(
            request,
            source=source,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            sanitizer=LocalSanitizer(),
        )
        self.assertNotIn(original, json.dumps(source.seen))
        self.assertNotIn(original, json.dumps(plan))
        self.assertIn(original, json.dumps(request))
        result = validate_initiative_plan(
            plan,
            trusted_profiles=KNOWN_INITIATIVE_PROFILES,
            for_admission=True,
            return_diagnostics=True,
        )
        self.assertTrue(result["valid"], result["diagnostics"])


if __name__ == "__main__":
    unittest.main()
