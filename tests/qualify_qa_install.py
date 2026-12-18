"""Prove the pinned QA interface on the keyed pilot's actual installation."""
from contextlib import closing
import json
import os
import shutil
import sys
from unittest.mock import patch

from manager_sensei import qa_adapter
from manager_sensei.core import (
    KEYED_CODE_PROFILE, TYPED_REVIEW_PROFILE, Journal, Refusal, behavior_digest, sha,
)
from manager_sensei.native import dispatch, executable, invoke
from test_native import CLI, pilot


class InstalledQA(CLI):
    def setUp(self):
        super().setUp()
        self.make_product()
        plan = pilot(str(self.repo), self.base)
        plan["routes"]["code"]["profile_ref"] = KEYED_CODE_PROFILE
        plan["routes"]["review"]["profile_ref"] = TYPED_REVIEW_PROFILE
        plan["tasks"][1]["inputs"].append("code-admission:" + sha("unused"))
        for decision in plan["approvals"].values():
            decision["digest"] = behavior_digest(plan)
        self.init(plan)
        self.settings = self.freeze_qa("baseline")

    def test_one_matching_wheel_and_public_record(self):
        self.dispatch("qualify", self.settings)
        with closing(Journal(self.db)) as journal:
            native = journal.operation("op-qualify")["native"]
        proof = native["qa_admission"]["installation"]
        self.assertEqual(proof["wheel_sha256"], "e8d7156748a7abdbc224933de78f3ae9ca98c2551817730ef65f4885f5081976")
        self.assertEqual(proof["payload_sha256"], "d3b72f40b752e3449cec1dfeae6f308b5cf4ae71c2a9297785ede6b1f3f1a86d")
        self.assertEqual(proof["version"], "0.1.0a2")
        self.assertEqual(set(proof), {"version", "wheel_sha256", "payload_sha256"})
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")

    def test_different_launcher_refuses_before_even_a_probe(self):
        before = self.cli("status")
        path = self.root / "different"
        path.mkdir()
        marker = path / "calls"
        program = path / "qa-sensei"
        # The alternate launcher simply forwards to the real CLI. The metadata
        # and the three public documents alone cannot distinguish it.
        real = shutil.which("qa-sensei")
        program.write_text("#!" + sys.executable + "\nimport os, sys\n"
                           f"with open({str(marker)!r}, 'a') as f: f.write(sys.argv[1]+'\\n')\n"
                           f"os.execv({real!r}, [{real!r}, *sys.argv[1:]])\n")
        program.chmod(0o700)
        self.env["PATH"] = str(path) + os.pathsep + self.env["PATH"]
        refused = self.dispatch("qualify", self.settings, expected=3)
        self.assertEqual(refused["error"]["code"], "unqualified_qa_cli")
        self.assertFalse(marker.exists())
        self.assertEqual(before, self.cli("status"))
        self.assertFalse((self.repo / ".qa-observations").exists())

    def test_changed_member_or_archive_in_the_same_version_cannot_start_a_probe(self):
        from manager_sensei import qa_install

        before = self.cli("events")
        original = qa_install.read
        for target in ("direct_url.json", "qasensei.py", "candidate.schema.json", "RECORD", "METADATA"):
            visited = []

            def changed(path):
                raw = original(path)
                if path.name != target:
                    return raw
                visited.append(target)
                if target == "direct_url.json":
                    origin = json.loads(raw)
                    other = "0" * 64
                    origin["archive_info"] = {"hash": "sha256=" + other, "hashes": {"sha256": other}}
                    return json.dumps(origin).encode()
                if target == "RECORD":
                    return b""
                return raw + b"\n"

            with self.subTest(member=target), closing(Journal(self.db)) as journal:
                with patch.object(qa_install, "read", side_effect=changed), patch.object(qa_adapter, "invoke") as probe:
                    with self.assertRaises(Refusal) as held:
                        dispatch(journal, "qualify", "original", 1, self.settings)
                    self.assertEqual(held.exception.code, "unqualified_qa_cli")
                    self.assertEqual(visited, [target])
                    probe.assert_not_called()
                self.assertEqual(self.cli("events"), before)
                self.assertFalse((self.repo / ".qa-observations").exists())

    def test_changed_build_after_selection_preserves_the_one_reservation(self):
        from manager_sensei import qa_install

        original = qa_install.read
        calls = []

        def changed(path):
            raw = original(path)
            return raw + b"\n" if path.name == "qasensei.py" and "candidate" in calls else raw

        def observe(tool, args, cwd, **options):
            calls.append(args[0])
            return invoke(tool, args, cwd, **options)

        with closing(Journal(self.db)) as journal, patch.object(qa_install, "read", side_effect=changed):
            with patch.object(qa_adapter, "invoke", side_effect=observe):
                report = dispatch(journal, "qualify", "original", 1, self.settings)
                self.assertEqual(report, dispatch(journal, "qualify", "original", 1, self.settings))
        self.assertEqual(report["handoffs_used"], 1)
        self.assertEqual([op["operation_id"] for op in report["unresolved_operations"]], ["original"])
        self.assertEqual(calls.count("candidate"), 1)
        self.assertNotIn("run", calls)
        self.assertFalse((self.repo / ".qa-observations").exists())

    def test_current_probe_holds_installation_drift_before_candidate_call(self):
        from manager_sensei import current_gate, qa_install

        tool = executable("qa-sensei")
        proof = current_gate.QAProof(tool, b"unused", qa_install.qualify_installation(tool))
        original = qa_install.read
        calls = []

        def change(path):
            raw = original(path)
            return raw + b"\n" if path.name == "qasensei.py" and calls else raw

        def observe(tool, args, cwd, **options):
            calls.append(args[0])
            return invoke(tool, args, cwd, **options)

        with patch.object(qa_install, "read", side_effect=change), patch.object(current_gate, "invoke", side_effect=observe):
            with self.assertRaises(Refusal) as held:
                current_gate.observe_candidate(proof, {"repository": str(self.repo), "base_commit": self.base})
        self.assertEqual(held.exception.code, "unqualified_qa_cli")
        self.assertEqual(calls, ["capabilities"])

    def test_drift_after_export_holds_until_original_installation_returns(self):
        from manager_sensei import qa_install

        original = qa_install.read
        calls = []

        def change(path):
            raw = original(path)
            return raw + b"\n" if path.name == "qasensei.py" and "export" in calls else raw

        def observe(tool, args, cwd, **options):
            calls.append(args[0])
            return invoke(tool, args, cwd, **options)

        with closing(Journal(self.db)) as journal, patch.object(qa_install, "read", side_effect=change):
            with patch.object(qa_adapter, "invoke", side_effect=observe):
                held = dispatch(journal, "qualify", "op-qualify", 1, self.settings)
        self.assertEqual(calls.count("run"), 1)
        self.assertEqual(calls.count("export"), 1)
        self.assertNotIn("verify-export", calls)
        self.assertNotIn("gate", calls)
        self.assertEqual([op["operation_id"] for op in held["unresolved_operations"]], ["op-qualify"])
        recovered = self.cli("resume")["data"]
        self.assertEqual(recovered["handoffs_used"], 1)
        self.assertEqual(recovered["unresolved_operations"], [])
        self.assertEqual(self.task(recovered, "qualify")["state"], "passed")
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")
        self.assertEqual(self.cli("resume")["data"], recovered)
