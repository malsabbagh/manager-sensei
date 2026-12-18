"""Only the installed settlement reader can report its own requirements."""

from argparse import Namespace
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.native import executable


class KeyedPolicy(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.manager = os.environ["MANAGER_CLI"]
        self.env = {"HOME": str(self.folder), "PATH": os.environ["PATH"],
                    "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}

    def cli(self, *flags, status=0):
        p = subprocess.run([self.manager, "capabilities", "--json", *flags],
                           env=self.env, cwd=self.folder, timeout=35, capture_output=True)
        self.assertEqual((p.returncode, p.stderr), (status, b""))
        result = json.loads(p.stdout)
        self.assertNotIn(str(self.folder), p.stdout.decode())
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(result["ok"], status == 0)
        return result

    def test_policy_matches_the_installed_code_owner_without_state_or_home_files(self):
        from manager_sensei import cli, keyed_policy, qa_install
        plain = self.cli()["data"]
        self.assertEqual(cli.execute(Namespace(command="capabilities")), (plain, 0))
        self.assertEqual(plain["schema"], "sensei.manager.capabilities/1.0")
        policy = self.cli("--keyed")["data"]
        self.assertEqual(policy, self.cli("--keyed")["data"])
        self.assertEqual(policy, keyed_policy.inspect_pair())
        self.assertEqual(policy["installations"]["qa"], qa_install.qualified_build()
                         | {"launcher_sha256": executable("qa-sensei")["sha256"]})
        self.assertEqual(policy["schema"], "sensei.manager.keyed-policy/1.0")
        self.assertEqual(policy["scope"], "installed_readers_only")
        self.assertIs(policy["dispatch_authorized"], False)
        self.assertIs(policy["live_supported"], False)
        self.assertIsNone(policy["cost"])
        self.assertIsNone(policy["candidate"])
        self.assertEqual(policy["model_submissions"], 0)
        self.assertEqual(policy["profiles"], {"code": "cli:code-sensei:keyed-typed:fixture",
                                              "review": "cli:review-sensei:typed-v1:fixture",
                                              "qa": "cli:qa-sensei"})
        owner = subprocess.run(["code-sensei", "manager-handoff-policy", "--json"], cwd=self.folder,
                               env=self.env, capture_output=True, check=True, timeout=15)
        expected = json.loads(owner.stdout)["data"]
        self.assertEqual(canonical(policy["reader"]), canonical(expected))
        self.assertEqual(policy["reader_sha256"], sha(expected))
        self.assertEqual(expected["review"]["provider"], "fixture")
        self.assertEqual(expected["code"]["requested_model"], "synthetic-model")
        self.assertEqual(expected["review"]["wheel_sha256"], plain["typed_fixture_wheel"]["wheel_sha256"])
        for name in ("code", "qa", "review"):
            build = policy["installations"][name]
            self.assertEqual(build["launcher_sha256"], executable(name + "-sensei")["sha256"])
            self.assertRegex(build["wheel_sha256"], r"^[0-9a-f]{64}$")
            self.assertRegex(build["payload_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(self.cli()["data"], plain)

    def test_live_requires_an_eligible_pair(self):
        plain = self.cli()
        failure = self.cli("--keyed", "--require-live", status=3)
        self.assertEqual(failure["error"]["code"], "keyed_live_unsupported")
        self.assertEqual(self.cli("--require-live", status=2)["error"]["code"], "invalid_cli")
        self.assertEqual(self.cli(), plain)

    def test_a_replacement_is_rejected_before_the_owner_is_called(self):
        for tool in ("code", "qa", "review"):
            with self.subTest(tool=tool), TemporaryDirectory() as tmp:
                exe = Path(tmp) / (tool + "-sensei")
                exe.write_text('#!/bin/sh\ntouch "$0.called"\nexit 1\n')
                exe.chmod(0o700)
                with patch.dict(self.env, PATH=tmp + os.pathsep + self.env["PATH"]):
                    refused = self.cli("--keyed", status=3)
                self.assertEqual(refused["error"]["code"], "unqualified_" + tool + "_cli")
                self.assertFalse(exe.with_name(exe.name + ".called").exists())

    def test_changed_reader_never_authorizes_a_route(self):
        from manager_sensei import keyed_policy
        response = subprocess.run(["code-sensei", "manager-handoff-policy", "--json"], cwd=self.folder,
                                  env=self.env, timeout=15, check=True, capture_output=True)
        original = json.loads(response.stdout)
        with (patch.object(keyed_policy, "invoke", return_value=(0, canonical(original))) as once):
            self.assertIs(keyed_policy.inspect_pair()["dispatch_authorized"], False)
            once.assert_called_once()
        cases = [
            ("operation_key", "job"), ("run_id", "run"), ("run_revision", 1),
            ("data.live_supported", True), ("data.dispatch_authorized", True),
            ("data.version", "other"), ("data.manager_schema", "unknown"),
            ("data.code.requested_model", "other"), ("data.code.controller_submissions", True),
            ("data.code.provider", "other"), ("data.review.provider", "local-ollama"),
            ("data.review.fixture_responses", 2), ("data.review.wheel_sha256", "0" * 64),
            ("data.review.payload_sha256", "0" * 64), ("data.review.config_sha256", "0" * 64),
            ("data.review.policy_sha256", "0" * 64), ("data.review.stage", "different"),
            ("data.review.retries", 1), ("data.review.structural_retries", False),
            ("data.review.extra", "not qualified"),
        ]
        for field, replacement in cases:
            edited = deepcopy(original)
            node = edited
            *parents, name = field.split(".")
            for key in parents:
                node = node[key]
            node[name] = replacement
            with (self.subTest(field=field),
                  patch.object(keyed_policy, "invoke", return_value=(0, canonical(edited))) as invoke,
                  self.assertRaises(Refusal) as caught):
                keyed_policy.inspect_pair(require_live=True)
            self.assertEqual(caught.exception.code, "keyed_reader_mismatch")
            invoke.assert_called_once()

    def test_only_one_owner_read_and_no_inherited_runtime_or_drift(self):
        from manager_sensei import keyed_policy
        installed = keyed_policy._installed
        original = keyed_policy.invoke
        calls = []

        def read(tool, args, cwd, *, env, **limits):
            self.assertEqual(Path(tool["path"]).name, "code-sensei")
            self.assertEqual(args, ["manager-handoff-policy", "--json"])
            self.assertEqual(env["HOME"], cwd)
            self.assertNotIn("PILOT_DROP_ME", env)
            self.assertNotIn("PYTHONPATH", env)
            calls.append(tool)
            return original(tool, args, cwd, env=env, **limits)

        before = installed()
        after = deepcopy(before)
        after[1]["review"]["launcher_sha256"] = "a" * 64
        with (patch.dict(os.environ, PILOT_DROP_ME="test"),
              patch.object(keyed_policy, "_installed", side_effect=[before, after]),
              patch.object(keyed_policy, "invoke", side_effect=read),
              self.assertRaises(Refusal) as caught):
            keyed_policy.inspect_pair()
        self.assertEqual(caught.exception.code, "keyed_installation_changed")
        self.assertEqual(len(calls), 1)

    def test_selected_code_bytes_change_before_invocation(self):
        from manager_sensei import keyed_policy, native
        invoke = keyed_policy.invoke

        def drift(*args, **kwargs):
            with patch.object(native, "file_digest", return_value="0" * 64):
                return invoke(*args, **kwargs)

        with (patch.object(keyed_policy, "invoke", side_effect=drift) as selected,
              patch.object(native, "_read_process") as process, self.assertRaises(Refusal) as error):
            keyed_policy.inspect_pair()
        selected.assert_called_once()
        process.assert_not_called()
        self.assertEqual(error.exception.code, "native_evidence")
        self.assertIn("executable changed", str(error.exception))

    def test_post_read_requalifies_the_selected_code_launcher(self):
        from manager_sensei import keyed_policy
        invoke = keyed_policy.invoke
        with TemporaryDirectory() as other, patch.dict(os.environ):
            exe = Path(other) / "code-sensei"
            exe.write_text("#!/bin/sh\nexit 77\n")
            exe.chmod(0o700)

            def change_path(*args, **kwargs):
                code, raw = invoke(*args, **kwargs)
                self.assertEqual(code, 0)
                os.environ["PATH"] = other + os.pathsep + os.environ["PATH"]
                return code, raw

            with (patch.object(keyed_policy, "invoke", side_effect=change_path) as called,
                  self.assertRaises(Refusal) as caught):
                keyed_policy.inspect_pair()
            called.assert_called_once()
            self.assertEqual(caught.exception.code, "unqualified_code_cli")
