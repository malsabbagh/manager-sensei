"""Unit tests for tools/run_parallel_unittest.py."""
from __future__ import annotations

import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_parallel_unittest as runner


class RunParallelUnittestTests(unittest.TestCase):
    def _write_fixture(self, root: Path) -> None:
        (root / "test_alpha.py").write_text(
            "import unittest\n"
            "class Alpha(unittest.TestCase):\n"
            "    def test_one(self):\n        self.assertEqual(1, 1)\n"
            "    def test_two(self):\n        self.assertEqual(2, 2)\n",
            encoding="utf-8",
        )
        (root / "test_beta.py").write_text(
            "import unittest\n"
            "class Beta(unittest.TestCase):\n"
            "    def test_only(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )

    def test_runs_modules_and_split_methods_with_required_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_fixture(root)
            with contextlib.redirect_stdout(io.StringIO()):
                summary = runner.run_suites(
                    [(root, "test_*.py", 3)],
                    split_methods={"test_alpha"},
                    required_tests={"test_alpha.Alpha.test_one", "test_beta.Beta.test_only"},
                    workers=2,
                )
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["tasks"], 3)
            self.assertEqual(summary["tests_run"], 3)

    def test_excludes_module_and_checks_minimum_and_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_fixture(root)
            with contextlib.redirect_stdout(io.StringIO()):
                summary = runner.run_suites(
                    [(root, "test_*.py", 1)],
                    excluded_modules={"test_alpha"},
                    workers=2,
                )
            self.assertTrue(summary["ok"])
            self.assertTrue(summary["ids_verified"])
            self.assertEqual(summary["tests_run"], 1)
            self.assertEqual(summary["suites"][0]["pre_exclusion"], 3)
            self.assertEqual(summary["suites"][0]["discovered"], 1)
            # Post-exclusion minimum fails when remaining tests < minimum
            with self.assertRaisesRegex(ValueError, "post-exclusion"):
                runner.run_suites([(root, "test_*.py", 2)], excluded_modules={"test_alpha"}, workers=2)
            # Unmatched --exclude or --split-methods fails closed
            with self.assertRaisesRegex(ValueError, "Excluded modules matched no"):
                runner.run_suites([(root, "test_*.py", 1)], excluded_modules={"test_nonexistent"}, workers=2)
            with self.assertRaisesRegex(ValueError, "Split modules matched no"):
                runner.run_suites([(root, "test_*.py", 1)], split_methods={"test_nonexistent"}, workers=2)
            # Requiring a test from an excluded module fails closed
            with self.assertRaisesRegex(ValueError, "Missing required tests"):
                runner.run_suites(
                    [(root, "test_*.py", 1)],
                    excluded_modules={"test_alpha"},
                    required_tests={"test_alpha.Alpha.test_one"},
                    workers=2,
                )
            with self.assertRaisesRegex(ValueError, "Missing required tests"):
                runner.run_suites([(root, "test_*.py", 1)], required_tests={"test_alpha.Alpha.missing"}, workers=2)

    def test_forbid_skips_and_failure_propagation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_skip.py").write_text(
                "import unittest\n"
                "class SkipCase(unittest.TestCase):\n"
                "    @unittest.skip('skip me')\n"
                "    def test_s(self):\n        pass\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                skipped = runner.run_suites([(root, "test_*.py", 1)], forbid_skips=True, workers=2)
            self.assertFalse(skipped["ok"])
            self.assertEqual(skipped["skipped"], 1)
            (root / "test_fail.py").write_text(
                "import unittest\n"
                "class FailCase(unittest.TestCase):\n"
                "    def test_f(self):\n        self.fail('boom')\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                failed = runner.run_suites([(root, "test_*.py", 2)], workers=2)
            self.assertFalse(failed["ok"])
            self.assertEqual(len(failed["failures"]), 1)


if __name__ == "__main__":
    unittest.main()
