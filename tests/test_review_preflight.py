"""Bounded executable qualification without starting review work."""
from pathlib import Path
import sys
from unittest.mock import patch

from manager_sensei import review_adapter, review_install
from manager_sensei.core import Refusal, canonical
from manager_sensei.native import file_digest, invoke
from test_native import CLI


class ReviewPreflightTests(CLI):
    def reviewer(self, source):
        path = self.root / "review-sensei"
        path.write_text("#!" + sys.executable + "\n" + source)
        path.chmod(0o700)
        return {"path": str(path), "sha256": file_digest(path)}

    def test_typed_and_ordinary_share_the_published_identity(self):
        ordinary = review_install.provenance()
        typed = review_install.provenance(typed=True)
        self.assertEqual(typed, ordinary | {"qualification": "typed-v1-offline"})
        self.assertEqual(typed["lock_sha256"], review_install.LOCK_SHA256)
        self.assertEqual(typed["payload_sha256"], review_install.PAYLOAD_SHA256)
        self.assertEqual(typed["wheel_sha256"], review_install.WHEEL_SHA256)
        self.assertEqual(set(review_install.TYPED_MODULES), {
            "review_sensei/typed_review.py", "review_sensei/cli/review_evidence.py",
        })

    def test_exact_version_passes_and_later_executable_drift_is_still_refused(self):
        tool = self.reviewer("import sys\nassert sys.argv[1:] == ['--version']\n"
                             f"print({review_adapter.VERSION!r})\n")
        with patch.object(review_adapter, "qualify_installation"):
            review_adapter.preflight(tool, self.root)
        Path(tool["path"]).write_text("#!" + sys.executable + "\nraise SystemExit(0)\n")
        with self.assertRaisesRegex(Refusal, "reserved CLI executable changed"):
            invoke(tool, ["--outcome", "review-outcome.json"], self.root)

    def test_install_inventory_refusal_is_preserved_before_version_probe(self):
        tool = self.reviewer("raise AssertionError('version probe must not run')\n")
        failure = Refusal("review_inventory_unavailable", "Inventory is unavailable.", 3)
        with (patch.object(review_adapter, "qualify_installation", side_effect=failure),
              patch.object(review_adapter, "isolated_call") as invoke,
              self.assertRaises(Refusal) as refused):
            review_adapter.preflight(tool, self.root)
        self.assertIs(refused.exception, failure)
        invoke.assert_not_called()

    def test_unknown_too_large_or_changed_version_refuses(self):
        cases = {
            "unknown version": "print('unknown')\n",
            "nonzero exit": f"print({review_adapter.VERSION!r})\nraise SystemExit(2)\n",
            "output limit": "print('x' * 800)\n",
            "rewrite during probe": ("from pathlib import Path\n"
                                     "with Path(__file__).open('a') as stream: stream.write('# changed\\n')\n"
                                     f"print({review_adapter.VERSION!r})\n"),
        }
        for case, script in cases.items():
            with (self.subTest(case=case), patch.object(review_adapter, "qualify_installation"),
                  self.assertRaises(Refusal) as refused):
                review_adapter.preflight(self.reviewer(script), self.root)
            self.assertEqual(refused.exception.code, "unqualified_review_cli")

    def test_version_probe_times_out_as_a_refusal_not_an_uncertain_review(self):
        tool = self.reviewer("import time\ntime.sleep(2)\n")
        with (patch.object(review_adapter, "qualify_installation"),
              patch.object(review_adapter, "VERSION_TIMEOUT_SECONDS", 0.05)):
            with self.assertRaises(Refusal) as refused:
                review_adapter.preflight(tool, self.root)
        self.assertEqual(refused.exception.code, "unqualified_review_cli")
        self.assertIn("No review was started", refused.exception.message)

    def test_inventory_must_match_exact_bytes_and_order(self):
        diff = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"
        observed = {"schema_version": "1.0", "diff_sha256": review_adapter.digest(diff),
                    "paths": ["a.py"], "hunks": [{"path": "a.py", "index": 1}]}
        self.assertEqual(review_adapter.validate_inventory(canonical(observed), diff), observed)
        for changed in (observed | {"diff_sha256": "0" * 64}, observed | {"paths": ["b.py"]},
                        observed | {"hunks": [{"path": "a.py", "index": True}]},
                        observed | {"hunks": observed["hunks"] * 2}):
            with self.subTest(changed=changed), self.assertRaisesRegex(Refusal, "inventory differs"):
                review_adapter.validate_inventory(canonical(changed), diff)

    def test_policy_preflight_binds_route_model_scope_and_effects(self):
        c = {"base_commit": "a" * 40, "commit": "b" * 40}
        provider = {"provider": "ollama", "profile": review_adapter.CLOUD_PROFILE,
                    "model": review_adapter.CLOUD_MODEL, "base_url": "https://ollama.com/api",
                    "qualification_status": "qualified", "execution_location": "local",
                    "inference_location": "remote", "decision": {"enabled": False}}
        plan = {"schema_version": "v1", "status": "ready",
                "identity": {"base_sha": c["base_commit"], "head_sha": c["commit"],
                             "repository": None, "pull_request": None},
                "diff": {"status": "ready", "supplied": True, "files": 1},
                "verification": {"coverage_mode": "full", "changed_paths": ["a.py"], "reviewed_paths": ["a.py"]},
                "operations": {"approval": False, "publication": False, "github_writes": 0, "provider_calls": 0},
                "provider_configuration": provider}
        route = review_adapter.CLOUD_PROFILE
        policy = review_adapter.validate_policy(canonical(plan), route, c, ["a.py"])
        self.assertEqual(policy, {k: provider[k] for k in ("provider", "model", "profile", "inference_location")})
        for changed in (
            plan | {"identity": plan["identity"] | {"head_sha": "c" * 40}},
            plan | {"verification": plan["verification"] | {"reviewed_paths": []}},
            plan | {"operations": plan["operations"] | {"provider_calls": 1}},
            *(plan | {"provider_configuration": provider | change} for change in (
                {"model": "different"}, {"model": 1}, {"decision": {"enabled": True}},
                {"qualification_status": "unknown"}, {"profile": None},
                {"base_url": "https://example.invalid/api"})),
        ):
            with self.subTest(changed=changed), self.assertRaises(Refusal):
                review_adapter.validate_policy(canonical(changed), route, c, ["a.py"])
