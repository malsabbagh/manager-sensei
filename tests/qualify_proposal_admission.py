"""Observe the installed proposal owner without creating a claim."""
import json
import os
from pathlib import Path
from unittest.mock import patch

from qualify_transfer import TransferFixture
from test_native import save, sha


class ProposalFixture(TransferFixture):
    allow_proposal = True

    def approve_owner(self, admission):
        if not self.allow_proposal:
            return admission
        record = json.loads(self.call([*self.manager, "proposal-owner", "--state-dir", self.state,
                                       "--repository", self.repo, "--command-id", "propose-addition",
                                       "--handoff-operation-id", "op-implement"]))["data"]
        self.assertNotIn(str(self.root), json.dumps(record))
        return admission | {"proposal_owner": record}

    def inspect_proposal(self, *, command="propose-addition", handoff="op-implement", revision=None, expected=0):
        return self.call([*self.manager, "qualify-proposal", "--db", self.db, "--task-id", "implement",
                          "--task-revision", "1", "--command-id", command, "--handoff-operation-id", handoff,
                          "--expected-revision", str(self.revision if revision is None else revision),
                          "--input", self.payload], expected=expected)

    def bind(self, admission, req):
        before = self.cli("status")["data"]
        self.revision = before["revision"]
        settings = {"admission": admission, "request": json.loads(Path(req).read_bytes()),
                    "profile": json.loads((self.root / "profile").read_bytes()), "state_dir": str(self.state)}
        self.payload = save(self.root / "propose.json", settings)
        self.settings_before = settings

    def capture_baseline(self):
        class Prepared(Exception):
            pass

        def stop(admission, req):
            self.bind(admission, req)
            raise Prepared

        with patch.object(self, "run_owner", side_effect=stop), self.assertRaises(Prepared):
            self.prepare()


class InstalledQualification(ProposalFixture):
    def test_read_only_preflight_requires_new_work_and_never_uses_a_controller(self):
        self.capture_baseline()
        before = self.cli("status")
        events = self.cli("events")
        # Use the same final public lookup on both sides. An SQLite reader
        # may leave a new empty WAL and shared-memory index.
        pin = self.settings_before["admission"]

        def contents():
            reply = self.code("provider-operation", "--provider", "codex", "--key", pin["command_id"],
                              "--request", self.root / "request", expected=4)
            self.assertEqual(reply["errors"][0]["code"], "provider_operation_unobserved")
            return {p.relative_to(self.state): sha(p.read_bytes()) for p in self.state.rglob("*") if p.is_file()}

        def rows():
            import sqlite3
            from contextlib import closing

            with closing(sqlite3.connect(self.db)) as db:
                return [db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                        for table in ("task", "operation", "event", "artifact", "native_workflow")]

        retained = rows()
        original = contents()
        raw = self.inspect_proposal()
        report = json.loads(raw)["data"]
        self.assertEqual(report["scope"], "configured_synthetic_fixture")
        self.assertFalse(report["dispatch_authorized"])
        self.assertFalse(report["live_supported"])
        self.assertEqual(report["controller_submissions"], 0)
        self.assertIsNone(report["cost"])
        self.assertEqual(report["request_sha256"], sha(Path(self.payload).read_bytes()))
        self.assertEqual(report["reader_policy_sha256"],
                         self.settings_before["admission"]["proposal_owner"]["reader_policy_sha256"])
        self.assertEqual(report["limits"]["max_controller_submissions"], 1)
        self.assertEqual(report["capabilities"]["production_dispatch"], "unsupported")
        self.assertNotIn(str(self.root), json.dumps(report))
        self.assertEqual(self.inspect_proposal(), raw)
        self.assertEqual(contents(), original)
        self.assertEqual(rows(), retained)
        self.assertFalse(self.provider_calls.exists())
        self.assertEqual(self.cli("status"), before)
        self.assertEqual(self.cli("events"), events)

    def test_preflight_cannot_initialize_an_empty_selected_state(self):
        # Model an operator selecting a fresh location after preparing the request.
        original = self.approve_owner

        def select(admission):
            self.state = self.root / "uninitialized"
            self.state.mkdir(mode=0o700)
            return original(admission)

        with patch.object(self, "approve_owner", side_effect=select):
            self.capture_baseline()
        before = self.cli("events")
        self.inspect_proposal(expected=3)
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertEqual(self.cli("events"), before)
        self.assertFalse(self.provider_calls.exists())

    def test_preflight_drift_never_reserves_or_starts_a_provider(self):
        self.capture_baseline()
        original = self.settings_before
        before = self.cli("events")
        request = original["request"]
        with patch.object(self, "state", self.root / "other-state"):
            other = self.code("configure-provider", "codex", "--config", self.root / "profile")["data"]
            self.assertEqual(other["configuration_digest"], original["admission"]["configuration_digest"])
        owner = original["admission"]["proposal_owner"]
        for field, value in (("handoff_operation_id", "op-other"), ("identity_sha256", "a" * 64),
                             ("reader_policy_sha256", "a" * 64), ("destination", "different"),
                             ("max_controller_submissions", True)):
            with self.subTest(owner=field):
                admission = original["admission"] | {"proposal_owner": owner | {field: value}}
                save(Path(self.payload), original | {"admission": admission})
                self.inspect_proposal(expected=3)
        for changed in ({"admission": original["admission"] | {"command_id": "new-key"}},
                        {"request": request | {"repository": str(self.root)}},
                        {"request": request | {"task": "Different task."}},
                        {"request": request | {"writable_paths": ["check.py"]}},
                        {"request": request | {"base_commit": "a" * 40}},
                        {"profile": original["profile"] | {"provider": "other"}},
                        {"state_dir": str(self.root / "other-state")}):
            with self.subTest(field=next(iter(changed))):
                save(Path(self.payload), original | changed)
                self.inspect_proposal(expected=3)
                self.assertEqual(self.cli("events"), before)
                self.assertFalse(self.provider_calls.exists())
        save(Path(self.payload), original)
        self.inspect_proposal(revision=0, expected=3)
        self.inspect_proposal(command="op-implement", expected=3)
        self.inspect_proposal(command="different", expected=3)
        self.inspect_proposal(handoff="different", expected=3)
        other = self.root / "another"
        other.mkdir()
        launcher = other / "code-sensei"
        launcher.write_text("#!/bin/sh\nexit 73\n")
        launcher.chmod(0o700)
        self.env["PATH"] = str(other) + os.pathsep + self.env["PATH"]
        self.inspect_proposal(expected=3)
        self.assertEqual(self.cli("events"), before)
        self.assertFalse(self.provider_calls.exists())

    def test_the_same_fixture_bytes_without_execute_permission_are_unavailable(self):
        self.capture_baseline()
        before = self.cli("events")
        status = self.cli("status")
        descriptor = self.settings_before["profile"]["adapter_configuration"]["executable"]
        actual = Path(descriptor["path"])
        actual.chmod(0o600)
        self.assertEqual(sha(actual.read_bytes()), descriptor["sha256"])
        self.assertFalse(os.access(actual, os.X_OK))
        self.inspect_proposal(expected=3)
        self.assertEqual(self.cli("events"), before)
        self.assertEqual(self.cli("status"), status)
        self.assertFalse(self.provider_calls.exists())
        actual.chmod(0o700)
        self.assertTrue(json.loads(self.inspect_proposal())["ok"])
        self.assertFalse(self.provider_calls.exists())

    def test_conflicting_readback_cannot_establish_a_fresh_proposal(self):
        from contextlib import closing
        from manager_sensei import proposal_admission as reader
        from manager_sensei.core import Journal, Refusal

        self.capture_baseline()
        before = self.cli("events")
        raw = Path(self.payload).read_bytes()
        original = reader.call

        def conflict(bound, settings, command, **kwargs):
            code, out = original(bound, settings, command, **kwargs)
            if command == "provider-operation":
                self.assertEqual(code, 4)
                data = json.loads(out)
                self.assertEqual(data["errors"][0]["code"], "provider_operation_unobserved")
                data["data"] = {"run_id": "another"}
                data["disposition"] = "observed"
                data["state"] = "proposal_ready"
                out = json.dumps(data).encode()
            return code, out

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            with patch.object(reader, "call", side_effect=conflict), self.assertRaisesRegex(Refusal, "existing"):
                reader.inspect_proposal(journal, "implement", "op-implement", "propose-addition", 1, self.revision, raw)
        self.assertEqual(self.cli("events"), before)
        self.assertFalse(self.provider_calls.exists())

    def test_configuration_and_plan_reads_must_be_observations_without_a_run(self):
        from contextlib import closing
        from manager_sensei import proposal_admission as reader
        from manager_sensei.core import Journal, Refusal

        self.capture_baseline()
        before = self.cli("events")
        raw = Path(self.payload).read_bytes()
        original = reader.call

        def changed(bound, settings, command, **kwargs):
            code, out = original(bound, settings, command, **kwargs)
            if command == target:
                self.assertEqual(code, 0)
                msg = json.loads(out)
                self.assertIsNone(msg["run_id"])
                self.assertEqual(msg["disposition"], "observed")
                out = json.dumps(msg | update).encode()
            return code, out

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            for target, update in (("providers", {"disposition": "rejected"}),
                                   ("prepare-provider-task", {"run_id": "existing"})):
                with (self.subTest(command=target), patch.object(reader, "call", side_effect=changed),
                      self.assertRaisesRegex(Refusal, "observation")):
                    reader.inspect_proposal(journal, "implement", "op-implement",
                                            "propose-addition", 1, self.revision, raw)
        self.assertEqual(self.cli("events"), before)
        self.assertFalse(self.provider_calls.exists())

    def test_peer_can_commit_during_a_probe_and_stale_preflight_refuses(self):
        from contextlib import closing
        from manager_sensei import proposal_admission as reader
        from manager_sensei.core import Journal, Refusal

        def baseline(task, settings):
            self.assertEqual(task, "qualify")
            self.cli("submit", "--task-id", task, "--task-revision", 1, "--command-id", "baseline",
                     "--handoff-operation-id", "op-qualify", "--expected-revision", 1,
                     "--input", save(self.root / "submit.json", settings))
            return self.cli("status")

        with patch.object(self, "dispatch", side_effect=baseline):
            self.capture_baseline()
        original = reader.call
        changes = []

        def racing(bound, settings, command, **kwargs):
            result = original(bound, settings, command, **kwargs)
            if command == "providers":
                change = self.cli("handoff", "--action", "observe", "--command-id", "observe-baseline",
                                  "--submission-id", "baseline", "--handoff-operation-id", "op-qualify",
                                  "--expected-revision", self.revision)
                changes.append(change["data"]["revision"])
            return result

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            self.assertEqual(journal.db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            with patch.object(reader, "call", side_effect=racing), self.assertRaisesRegex(Refusal, "revision"):
                reader.inspect_proposal(journal, "implement", "op-implement", "propose-addition",
                                        1, self.revision, Path(self.payload).read_bytes())
        self.assertEqual(changes, [self.revision + 1])
        self.assertTrue(json.loads(self.inspect_proposal(revision=changes[0]))["ok"])
        self.assertFalse(self.provider_calls.exists())

    def test_manual_plan_never_authorizes_a_manager_provider_launch(self):
        self.allow_proposal = False
        self.capture_baseline()
        before = self.cli("events")
        self.inspect_proposal(expected=3)
        self.assertEqual(self.cli("events"), before)
        self.assertFalse(self.provider_calls.exists())

    def test_preexisting_provider_key_has_no_new_manager_claim(self):
        self.capture_baseline()
        pin = self.settings_before["admission"]
        self.code("run", "--provider", "codex", "--key", pin["command_id"], "--request", self.root / "request")
        self.assertEqual(self.provider_calls.read_text().splitlines(), [pin["request_digest"]])
        before = self.cli("events")
        self.inspect_proposal(expected=3)
        self.assertEqual(self.cli("events"), before)
        self.assertEqual(self.provider_calls.read_text().splitlines(), [pin["request_digest"]])
