"""Exercise the user-facing routing boundary without a live model or peer."""
from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from manager_sensei.cli import main

ROOT = Path(__file__).resolve().parents[1]


def example(script):
    spec = importlib.util.spec_from_file_location(Path(script).stem, ROOT / "examples" / script)
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", sys.path.copy()):
        spec.loader.exec_module(module)
    return module


class ExplicitRouteCLI(unittest.TestCase):
    def invoke(self, *args, env=None):
        with patch.dict(os.environ, env or {}, clear=True), patch.object(
            sys, "argv", ["manager-sensei", "initiative", *args, "--json"]
        ), patch("sys.stdout", new_callable=io.StringIO) as out, patch("urllib.request.OpenerDirector.open") as send:
            rc = main()
            send.assert_not_called()
            return rc, json.loads(out.getvalue())

    def test_invalid_native_config_is_not_omission(self):
        request = ROOT / "examples/initiative/small-fix-request.json"
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "planner.json"
            falsy = (None, False, [], 0, "")
            for value in (
                *falsy,
                *({"stages": raw} for raw in falsy),
                {"stages": {"product": None}},
                {"planner": {"stages": {"product": None}}},
                {"limits": None},
                {"schema": "unknown"},
                {"planner": {"schema": "unknown"}},
            ):
                path.write_text(json.dumps(value), encoding="utf-8")
                for args in (["plan-explain"], ["plan", "--input", str(request), "--proposal-source", "model"]):
                    with self.subTest(value=value, args=args):
                        rc, result = self.invoke(*args, "--planner-config", str(path),
                                                 env={"SENSEI_PROVIDER": "openai", "SENSEI_MODEL": "gpt-6.2-sol"})
                        self.assertEqual(rc, 2)
                        self.assertEqual(result["error"]["code"], "invalid_planner_config")

    def test_unbound_intent_is_checked_against_selected_route(self):
        for config in ({}, {"schema": 1, "llm": {"default": {"provider": "cloud-ollama", "model": "old"}}}):
            with self.subTest(config=config), patch("manager_sensei.planner_contracts.load_repository_config",
                                                   return_value=config):
                env = {"SENSEI_REASONING": "medium", "SENSEI_MANAGER_PROVIDER": "openai",
                       "SENSEI_MANAGER_MODEL": "gpt-6.2-sol"}
                rc, result = self.invoke("plan-explain", env=env)
                self.assertEqual(rc, 0)
                data = result["data"]
                self.assertEqual(data["calls_made"], 0)
                self.assertEqual(data["route_options"]["product"]["request_fields"], {"reasoning_effort": "medium"})
                self.assertEqual(data["route_sources"]["product"]["reasoning"], "env:SENSEI_REASONING")
                rc, result = self.invoke("plan-explain", env={**env, "SENSEI_REASONING": "unsupported"})
                self.assertEqual(rc, 3)
                self.assertEqual(result["error"]["code"], "unsupported_route_option")

    def test_qualification_harness_has_no_implicit_models(self):
        import qualify_live_planner as harness

        base = ["qualify_live_planner.py", "--run-live", "--cli-bin", "unused", "--out-dir", "unused"]
        for flags, default, stages in (
            ([], {}, {}),
            (["--default-provider", "chosen", "--default-model", "base", "--architect-model", "other"],
             {"provider": "chosen", "model": "base"}, {"architect": {"model": "other"}}),
        ):
            with self.subTest(flags=flags), patch.object(sys, "argv", base + flags), \
                    patch("sys.stdout", io.StringIO()), patch.object(
                        harness, "run_live_qualification", return_value={"cases": {"example": {"valid": False}}}
                    ) as run:
                self.assertEqual(harness.main(), 1)
                cfg = run.call_args.kwargs["planner_config"]
                self.assertEqual(cfg["default"], default)
                self.assertEqual(cfg["stages"], stages)
        with patch.object(sys, "argv", base + ["--cases", ","]), patch("sys.stderr", io.StringIO()), \
                patch.object(harness, "run_live_qualification") as run:
            with self.assertRaises(SystemExit) as refusal:
                harness.main()
            self.assertEqual(refusal.exception.code, 2)
            run.assert_not_called()

    def test_live_modes_require_an_explicit_choice(self):
        for script, func, args, live, offline, flag in (
            ("notes-rehearsal/run_rehearsal.py", "run_stage_2", ["--stage", "2"], "--live-llm", "--no-live-llm", "live_llm"),
            ("pilot-106/run_pilot_106.py", "run_pilot", [], "--live", "--offline-dry-run", "live"),
        ):
            module = example(script)
            with patch.object(module, func, return_value=({}, 0)) as run, patch("sys.stdout", io.StringIO()), \
                    patch("sys.stderr", io.StringIO()):
                for choice in ([], [live, offline]):
                    with self.subTest(script=script, choice=choice), patch.object(sys, "argv", [script, *args, *choice]):
                        with self.assertRaises(SystemExit) as refusal:
                            module.main()
                        self.assertEqual(refusal.exception.code, 2)
                        run.assert_not_called()
                        run.reset_mock()
                for choice in (offline, live):
                    with self.subTest(script=script, choice=choice), patch.object(sys, "argv", [script, *args, choice]):
                        self.assertEqual(module.main(), 0)
                        self.assertIs(run.call_args.kwargs[flag], choice == live)
