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
from manager_sensei.native import Evidence, dispatch, executable, invoke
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
        self.assertEqual(native["qa_admission"]["schema"], "sensei.manager.qa-admission/1.1")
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
            visited, reads = [], []

            def changed(path):
                raw = original(path)
                reads.append(path.name)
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
                    # The launcher and RECORD precede the archive and payload.
                    if target in ("RECORD", "direct_url.json"):
                        self.assertEqual(reads[-1], target)
                        self.assertNotIn("METADATA", reads)
                    if target != "RECORD":
                        self.assertLess(reads.index("RECORD"), reads.index("direct_url.json"))
                    probe.assert_not_called()
                self.assertEqual(self.cli("events"), before)
                self.assertFalse((self.repo / ".qa-observations").exists())

    def test_changed_build_after_selection_preserves_the_one_reservation(self):
        self.hold_selection(before=False)

    def test_changed_build_between_capabilities_and_selection_holds_before_candidate(self):
        self.hold_selection(before=True)

    def hold_selection(self, *, before):
        from manager_sensei import qa_install

        original = qa_install.read
        calls, mutations, refusals = [], [], []
        qualify = qa_adapter.qualify_installation

        def checked(tool):
            calls.append("installation")
            try:
                return qualify(tool)
            except Refusal as exc:
                refusals.append(exc.code)
                calls.append("refused")
                raise

        def changed(path):
            raw = original(path)
            # The first capabilities call belongs to reservation. The next
            # one belongs to admission for candidate selection.
            drift = calls.count("capabilities") == 2 if before else "candidate" in calls
            if path.name == "qasensei.py" and drift:
                mutations.append(path.name)
                return raw + b"\n"
            return raw

        def observe(tool, args, cwd, **options):
            calls.append(args[0])
            return invoke(tool, args, cwd, **options)

        with closing(Journal(self.db)) as journal, patch.object(qa_install, "read", side_effect=changed):
            with (patch.object(qa_adapter, "invoke", side_effect=observe),
                  patch.object(qa_adapter, "qualify_installation", side_effect=checked)):
                report = dispatch(journal, "qualify", "original", 1, self.settings)
                self.assertEqual(report, dispatch(journal, "qualify", "original", 1, self.settings))
        # collect() translates a post-reservation Refusal to a held receipt.
        self.assertEqual(mutations, ["qasensei.py"])
        self.assertEqual(refusals, ["unqualified_qa_cli"])
        held = self.task(report, "qualify")["receipt"]
        self.assertEqual(held["effects"], "unknown")
        self.assertIn("qualified QA", held["reason"])
        self.assertEqual(report["handoffs_used"], 1)
        self.assertEqual([op["operation_id"] for op in report["unresolved_operations"]], ["original"])
        admission = ["installation", "capabilities", "schema", "schema", "installation"]
        # Before selection the last installation check refuses. When the
        # change follows selection the very next check must stop execution.
        boundary = [] if before else ["candidate", "installation"]
        self.assertEqual(calls, admission + admission + boundary + ["refused"])
        self.assertEqual(calls.count("candidate"), 0 if before else 1)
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
        # The build must be checked again after capabilities, before candidate.
        self.assertEqual(calls, ["capabilities"])

    def test_drift_after_export_holds_until_original_installation_returns(self):
        self.hold_after("export")

    def test_drift_after_verification_does_not_gate_or_rerun(self):
        self.hold_after("verify-export")

    def test_drift_during_gate_cannot_settle_or_rerun(self):
        self.hold_after("gate")

    def hold_after(self, phase):
        from manager_sensei import qa_install

        original = qa_install.read
        calls = []

        def change(path):
            raw = original(path)
            return raw + b"\n" if path.name == "qasensei.py" and phase in calls else raw

        def observe(tool, args, cwd, **options):
            calls.append(args[0])
            return invoke(tool, args, cwd, **options)

        with closing(Journal(self.db)) as journal, patch.object(qa_install, "read", side_effect=change):
            with patch.object(qa_adapter, "invoke", side_effect=observe):
                held = dispatch(journal, "qualify", "op-qualify", 1, self.settings)
        self.assertEqual(calls.count("run"), 1)
        self.assertEqual(calls.count("export"), 1)
        self.assertEqual(calls.count("verify-export"), int(phase != "export"))
        self.assertEqual(calls.count("gate"), int(phase == "gate"))
        self.assertEqual([op["operation_id"] for op in held["unresolved_operations"]], ["op-qualify"])
        recovered = self.cli("resume")["data"]
        self.assertEqual(recovered["handoffs_used"], 1)
        self.assertEqual(recovered["unresolved_operations"], [])
        self.assertEqual(self.task(recovered, "qualify")["state"], "passed")
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")
        self.assertEqual(self.cli("resume")["data"], recovered)

    def test_old_admissions_keep_their_bytes_and_still_check_the_installed_build(self):
        from manager_sensei import qa_install

        self.dispatch("qualify", self.settings)
        original = qa_install.read

        def changed(path):
            raw = original(path)
            return raw + b"\n" if path.name == "qasensei.py" else raw

        with closing(Journal(self.db)) as journal:
            h = journal.operation("op-qualify", kind="dispatch.v1")
            n = h["native"]
            old = dict(n["qa_admission"], schema="sensei.manager.qa-admission/1.0")
            old.pop("installation")
            previous = {k: v for k, v in n.items() if k != "qa_admission"}
            for record in (previous, previous | {"qa_admission": old}):
                earlier = h | {"native": record}
                before = sha(earlier)
                with self.subTest(had_admission="qa_admission" in record):
                    with patch.object(qa_install, "read", side_effect=changed), patch.object(qa_adapter, "invoke") as probe:
                        with self.assertRaises(Refusal) as held:
                            qa_adapter.observe(earlier, journal, Evidence(earlier))
                        self.assertEqual(held.exception.code, "unqualified_qa_cli")
                        probe.assert_not_called()
                    result = qa_adapter.observe(earlier, journal, Evidence(earlier))
                    self.assertEqual(result["state"], "passed")
                    self.assertEqual(sha(earlier), before)
            for damaged, reason in (
                (None, "Damaged QA admission"),
                ([], "Damaged QA admission"),
                (old | {"installation": None}, "Damaged legacy QA admission"),
                (old | {"installation": n["qa_admission"]["installation"]}, "Damaged legacy QA admission"),
                (old | {"schema": "sensei.manager.qa-admission/1.1"}, "QA installation evidence"),
                (old | {"schema": "unknown"}, "Unsupported QA admission"),
            ):
                changed_record = h | {"native": previous | {"qa_admission": damaged}}
                with self.subTest(reason=reason), patch.object(qa_adapter, "invoke") as probe:
                    with self.assertRaises(Refusal) as held:
                        qa_adapter.observe(changed_record, journal, Evidence(changed_record))
                    self.assertIn(reason, held.exception.message)
                    probe.assert_not_called()
        self.assertEqual((self.repo / ".qa-observations").read_text(), "-1\n")

    def test_archive_hash_map_is_required_and_the_legacy_hash_must_agree(self):
        from manager_sensei import qa_install

        tool = executable("qa-sensei")
        qualified = qa_install.qualify_installation(tool)
        digest = qualified["wheel_sha256"]
        read = qa_install.read
        hashes = {"sha256": digest}
        for info, allowed in (({"hashes": hashes}, True),
                              ({"hashes": hashes, "hash": "sha256=" + digest}, True),
                              ({"hashes": hashes, "hash": "sha256=" + "f" * 64}, False),
                              ({"hash": "sha256=" + digest}, False)):
            def origin(path):
                if path.name == "direct_url.json":
                    return json.dumps({"archive_info": info}).encode()
                return read(path)

            with self.subTest(info=info), patch.object(qa_install, "read", side_effect=origin):
                if allowed:
                    self.assertEqual(qa_install.qualify_installation(tool), qualified)
                else:
                    with self.assertRaises(Refusal) as held:
                        qa_install.qualify_installation(tool)
                    self.assertEqual(held.exception.code, "unqualified_qa_cli")
