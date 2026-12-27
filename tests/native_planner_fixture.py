"""Isolate synthetic native-planner fixtures from checkout routing presets."""
from __future__ import annotations

import os
from pathlib import Path
import unittest
from unittest.mock import patch

from manager_sensei import planner_contracts

REPO_ROOT = Path(__file__).resolve().parents[1]


def source_cli_env(*, installed: bool = False) -> dict[str, str]:
    """Run the real CLI from a disposable checkout without the author's routes."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("SENSEI_") and k != "PYTHONPATH"}
    if not installed:
        env["PYTHONPATH"] = str(REPO_ROOT)
    return env


class NativePlannerFixtureCase(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        original_loader = planner_contracts.load_repository_config

        def not_the_author_checkout(start: Path | None = None) -> dict:
            # Tests explicitly validating another checkout still read its real
            # files. Only this author checkout's runtime presets are excluded.
            return {} if (start or Path.cwd()).resolve() == REPO_ROOT else original_loader(start)

        self.enterContext(patch.object(planner_contracts, "load_repository_config", not_the_author_checkout))
        self.enterContext(patch.dict("os.environ", {k: v for k, v in os.environ.items()
                                                  if not k.startswith("SENSEI_")}, clear=True))
