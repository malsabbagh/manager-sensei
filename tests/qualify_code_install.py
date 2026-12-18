"""Verify the native Code owner before claiming, freezing or settling a keyed handoff."""

from contextlib import closing
import json
import os
import shutil
import sys
from unittest.mock import patch

from manager_sensei import keyed_adapter
from manager_sensei.core import Journal, Refusal
from manager_sensei.native import Evidence, collect, dispatch, resume
from qualify_transfer import TransferFixture
from test_native import save


class InstalledCode(TransferFixture):
    def setUp(self):
        super().setUp()
        self.prepare()

    def test_a_forwarding_cli_is_rejected_before_inventory_or_claim(self):
        status = self.cli("status")["data"]
        before, trace = self.cli("events"), self.calls.read_bytes()
        folder = self.root / "different"
        folder.mkdir()
        marker, exe = folder / "called", folder / "code-sensei"
        real = shutil.which("code-sensei")
        exe.write_text("#!" + sys.executable + "\nimport os,sys\n"
                       f"open({str(marker)!r}, 'x').close()\n"
                       f"os.execv({real!r}, [{real!r}, *sys.argv[1:]])\n")
        exe.chmod(0o700)
        self.env["PATH"] = str(folder) + os.pathsep + self.env["PATH"]
        args = ["--task-id", "implement", "--expected-revision", status["revision"],
                "--input", save(self.root / "freeze", self.settings)]
        for command in (["dispatch", "--operation-id", "op-implement"],
                        ["submit", "--command-id", "freeze-code", "--task-revision", 1,
                         "--handoff-operation-id", "op-implement"]):
            with self.subTest(command=command[0]):
                response = self.cli(*command, *args, expected=3)
                self.assertEqual(response["error"]["code"], "unqualified_code_cli")
                self.assertFalse(marker.exists())
                self.assertEqual(self.cli("events"), before)
                self.assertEqual(self.cli("status")["data"], status)
                self.assertEqual(self.calls.read_bytes(), trace)

    def test_changed_payload_origin_or_launcher_refuses_before_inventory(self):
        from manager_sensei import code_install

        before = self.cli("events")
        status = self.cli("status")["data"]
        original = code_install.read
        for member in ("local_provider_runtime.py", "manager_handoff.py", "direct_url.json", "RECORD", "code-sensei"):
            visited = []

            def changed(path):
                raw = original(path)
                if path.name != member:
                    return raw
                visited.append(member)
                if member == "direct_url.json":
                    record = json.loads(raw)
                    record["archive_info"]["hashes"]["sha256"] = "0" * 64
                    return json.dumps(record).encode()
                if member == "RECORD":
                    return b""
                return raw + b"\n"

            with self.subTest(member=member), closing(Journal(self.db)) as journal:
                with (patch.object(code_install, "read", side_effect=changed), patch.dict(os.environ, self.env),
                      patch.object(keyed_adapter.review_adapter, "isolated_call") as inventory,
                      patch.object(keyed_adapter, "invoke") as owner):
                    with self.assertRaises(Refusal) as error:
                        dispatch(journal, "implement", "op-implement", status["revision"], self.settings)
                    self.assertEqual(error.exception.code, "unqualified_code_cli")
                    self.assertEqual(visited, [member])
                    inventory.assert_not_called()
                    owner.assert_not_called()
                self.assertEqual(self.cli("events"), before)
                self.assertEqual(self.cli("status")["data"], status)

    def test_drift_during_inventory_rolls_back_the_new_handoff(self):
        from manager_sensei import code_install

        status = self.cli("status")["data"]
        before = self.cli("events")
        original = code_install.read
        reads = []

        def changed(path):
            raw = original(path)
            if path.name == "manager_handoff.py":
                reads.append(path.name)
                if len(reads) > 1:
                    return raw + b"\n"
            return raw

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            with (patch.object(code_install, "read", side_effect=changed),
                  patch.object(keyed_adapter, "invoke") as owner):
                with self.assertRaises(Refusal) as exc:
                    dispatch(journal, "implement", "op-implement", status["revision"], self.settings)
                self.assertEqual(exc.exception.code, "unqualified_code_cli")
                owner.assert_not_called()
            self.assertEqual(len(reads), 2)
            self.assertIsNone(journal.operation("op-implement"))
            self.assertEqual(self.cli("events"), before)
            self.assertEqual(self.cli("status")["data"], status)

    def test_drift_after_reservation_holds_the_original_charge_until_readback(self):
        from manager_sensei import code_install, native

        status = self.cli("status")["data"]
        original = code_install.read

        def changed(path):
            raw = original(path)
            return raw + b"\n" if path.name == "manager_handoff.py" else raw

        def drift(journal, handoff, *, launch):
            with patch.object(code_install, "read", side_effect=changed):
                collect(journal, handoff, launch=launch)

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            with patch.object(native, "collect", side_effect=drift), patch.object(keyed_adapter, "invoke") as owner:
                held = dispatch(journal, "implement", "op-implement", status["revision"], self.settings)
                owner.assert_not_called()
            row = self.task(held, "implement")
            self.assertEqual(row["state"], "blocked")
            self.assertEqual(row["attempts"], 1)
            self.assertEqual(held["handoffs_used"], 2)
            self.assertNotEqual(self.task(held, "review")["state"], "ready")
            intent = journal.operation("op-implement", kind="dispatch.v1")
            self.assertEqual(intent["native"]["code_installation"], {
                "version": "0.1.0a1",
                "wheel_sha256": "29d4263a2110044430a5e716336e92e1cb76f026e1b14307ce240210f786bfcd",
                "payload_sha256": "c5428e4e22d15a318f164bac71f1eb16b23c6fe11b8972ad0f62cc77a18001ab",
            })
            # No backfilling an earlier pending handoff with today's wheel.
            legacy = intent | {"native": dict(intent["native"])}
            del legacy["native"]["code_installation"]
            with patch.object(keyed_adapter, "invoke") as owner:
                with self.assertRaisesRegex(Refusal, "original qualified Code"):
                    keyed_adapter.observe(legacy, journal, Evidence(legacy))
                owner.assert_not_called()
        observed = self.cli("resume")["data"]
        self.assertEqual(self.task(observed, "review")["state"], "ready")
        self.assertEqual(observed["handoffs_used"], 2)
        self.assertEqual(self.task(observed, "implement")["attempts"], 1)
        self.assertEqual(self.cli("resume")["data"], observed)
        self.assertEqual(len(self.provider_calls.read_text().splitlines()), 1)

    def test_drift_across_settlement_preserves_freeze_and_recovers_the_same_review(self):
        from manager_sensei import code_install

        self.dispatch("implement", self.settings)
        pending = self.dispatch("review", self.review)["data"]
        frozen = self.code("manager-handoff", "read", "--run-id", self.run)["data"]
        self.assertEqual(frozen["state"], "candidate_observed")
        original, invoke = code_install.read, keyed_adapter.invoke
        settled = []

        def changed(path):
            raw = original(path)
            return raw + b"\n" if settled and path.name == "manager_handoff.py" else raw

        def observe(tool, args, cwd, **bounds):
            result = invoke(tool, args, cwd, **bounds)
            if "settle" in args:
                self.assertEqual(result[0], 0)
                settled.append(json.loads(result[1])["data"])
            return result

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            with (patch.object(code_install, "read", side_effect=changed),
                  patch.object(keyed_adapter, "invoke", side_effect=observe)):
                with self.assertRaises(Refusal) as held:
                    resume(journal)
                self.assertEqual(held.exception.code, "code_settlement_held")
            self.assertEqual(journal.report(), pending)
        self.assertEqual(len(settled), 1)
        self.assertEqual(settled[0]["state"], "accepted")
        observed = self.cli("resume")["data"]
        self.assertEqual(self.task(observed, "implement")["state"], "passed")
        self.assertEqual(self.task(observed, "implement")["attempts"], 1)
        self.assertEqual(observed["handoffs_used"], 3)
        self.assertEqual(self.code("manager-handoff", "read", "--run-id", self.run)["data"], settled[0])
        self.assertEqual(self.cli("resume")["data"], observed)
        self.assertEqual(len(self.provider_calls.read_text().splitlines()), 1)
        calls = [json.loads(s) for s in self.calls.read_text().splitlines()]
        self.assertEqual(sum(name == "review-sensei" and "--outcome" in args for name, args in calls), 1)
