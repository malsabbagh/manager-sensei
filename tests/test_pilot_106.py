"""Tests for ManagerSensei #106 multi-story notes edit-and-restart pilot harness."""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
PILOT_DIR = REPO_ROOT / "examples" / "pilot-106"


def _load_pilot_module():
    spec = importlib.util.spec_from_file_location("run_pilot_106", PILOT_DIR / "run_pilot_106.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestPilot106(unittest.TestCase):
    def test_offline_dry_run_passes_full_journal_ledger_and_negative_controls(self) -> None:
        mod = _load_pilot_module()
        with TemporaryDirectory() as td:
            rep, rc = mod.run_pilot(
                live=False,
                work_dir=Path(td) / "work",
                max_provider_calls=64,
                manager_cmd=[sys.executable, "-m", "manager_sensei"],
            )
        self.assertEqual(rc, 0, json.dumps(rep, indent=2))
        self.assertEqual(rep["pilot_status"], "passed")
        self.assertEqual(rep["mode"], "offline_dry_run")
        self.assertIs(rep["delivery_authorized"], False)
        self.assertEqual(rep["fabricated_passes"], 0)
        self.assertEqual(rep["metrics"]["provider_calls"], 0)
        self.assertTrue(rep["metrics"]["qa_ok"])
        self.assertTrue(rep["metrics"]["all_reviews_approved"])
        self.assertTrue(rep["metrics"]["all_stories_settled"])
        self.assertTrue(rep["metrics"]["manager_gate_passed"])
        self.assertTrue(rep["metrics"]["all_negative_controls_blocked"])
        self.assertTrue(rep["manager_gate"]["resume_identical_ledger"])
        self.assertTrue(rep["offline_readback_ok"])
        self.assertTrue(rep["cleanup"]["disposable_repo_deleted"])
        self.assertEqual(rep["qa_matrix"]["O"]["verdict"], "failed")
        self.assertEqual(rep["qa_matrix"]["B"]["verdict"], "passed")
        self.assertEqual(rep["qa_matrix"]["B_bad"]["verdict"], "failed")
        self.assertEqual(rep["qa_matrix"]["B_landed"]["verdict"], "passed")
        self.assertEqual(rep["manager_gate"]["delivery_ledger_schema"], "sensei.manager.delivery-ledger/1.0")
        for key in ("missing_qa", "swapped_commit", "self_claim_for_qa", "unapproved_review"):
            self.assertTrue(rep["manager_gate"]["negative_controls"][key]["blocked"], key)
        swapped = rep["manager_gate"]["negative_controls"]["swapped_commit"]
        self.assertEqual(swapped["decision"], "blocked")
        self.assertIn("ledger_cross_receipt_commit_mismatch:S2|pre-release", swapped["blockers"])

    def test_live_mode_fails_closed_when_prerequisites_missing(self) -> None:
        mod = _load_pilot_module()
        with patch.object(mod.shutil, "which", return_value=None), patch.dict("os.environ", {"OLLAMA_API_KEY": ""}, clear=False):
            rep, rc = mod.run_pilot(live=True, work_dir=None, max_provider_calls=64)
        self.assertEqual(rc, 3)
        self.assertEqual(rep["pilot_status"], "held_missing_external_prerequisites")
        self.assertIs(rep["delivery_authorized"], False)
        self.assertEqual(rep["fabricated_passes"], 0)
        self.assertIn("missing_env:OLLAMA_API_KEY", rep["missing_prerequisites"])
        self.assertIn("missing_cli:qa-sensei", rep["missing_prerequisites"])

    def test_fault_and_baseline_substitutions_differ_from_target(self) -> None:
        mod = _load_pilot_module()
        self.assertNotEqual(mod.FAULT_BAD_APP_PY, mod.TARGET_APP_PY)
        self.assertNotEqual(mod.BASELINE_APP_PY, mod.TARGET_APP_PY)
        self.assertIn("omits datastore update", mod.FAULT_BAD_APP_PY)
        self.assertIn('NOTES_MODE", "memory"', mod.BASELINE_APP_PY)

    def test_review_envelope_offline_digests_match_payload_bytes(self) -> None:
        import subprocess
        mod = _load_pilot_module()
        with TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True)
            base_sha = mod._git(repo, "rev-parse", "HEAD")
            (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "head"], check=True, capture_output=True)
            head_sha = mod._git(repo, "rev-parse", "HEAD")
            diff_bytes = mod._git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", base_sha, head_sha, "--", binary=True)
            rev = mod._run_review(
                review_bin=None, repo=repo, base_sha=base_sha, head_sha=head_sha,
                diff_sha256=mod._sha256_bytes(diff_bytes), policy_sha256="a" * 64,
                work_dir=root / "reviews", review_id="R-test", live_llm=False,
                model="fixture-v1", budget=mod.ProviderBudget(),
            )
            env = rev["result_envelope"]
            self.assertEqual(env["request_sha256"], rev["request_sha256"])
            self.assertEqual(env["result_sha256"], mod._sha256_bytes(rev["result_bytes"]))
            self.assertEqual(env["outcome_sha256"], mod._sha256_bytes(rev["outcome_bytes"]))


if __name__ == "__main__":
    unittest.main()
