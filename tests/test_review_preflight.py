"""Bounded executable qualification without starting review work."""
from pathlib import Path
import sys
from unittest.mock import patch

from manager_sensei import review_adapter
from manager_sensei.core import Refusal
from manager_sensei.native import file_digest, invoke
from test_native import CLI


class ReviewPreflightTests(CLI):
    def reviewer(self, source):
        path = self.root / "review-sensei"
        path.write_text("#!" + sys.executable + "\n" + source)
        path.chmod(0o700)
        return {"path": str(path), "sha256": file_digest(path)}

    def test_exact_version_passes_and_later_executable_drift_is_still_refused(self):
        tool = self.reviewer("import sys\nassert sys.argv[1:] == ['--version']\n"
                             f"print({review_adapter.VERSION!r})\n")
        review_adapter.preflight(tool, self.root)
        Path(tool["path"]).write_text("#!" + sys.executable + "\nraise SystemExit(0)\n")
        with self.assertRaisesRegex(Refusal, "reserved CLI executable changed"):
            invoke(tool, ["--outcome", "review-outcome.json"], self.root)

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
            with self.subTest(case=case), self.assertRaises(Refusal) as refused:
                review_adapter.preflight(self.reviewer(script), self.root)
            self.assertEqual(refused.exception.code, "unqualified_review_cli")

    def test_version_probe_times_out_as_a_refusal_not_an_uncertain_review(self):
        tool = self.reviewer("import time\ntime.sleep(2)\n")
        with patch.object(review_adapter, "VERSION_TIMEOUT_SECONDS", 0.05):
            with self.assertRaises(Refusal) as refused:
                review_adapter.preflight(tool, self.root)
        self.assertEqual(refused.exception.code, "unqualified_review_cli")
        self.assertIn("No review was started", refused.exception.message)
