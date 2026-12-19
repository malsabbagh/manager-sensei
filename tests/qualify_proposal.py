"""One configured fixture proposal across independent Manager processes."""
import json
import os
import signal
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from manager_sensei.core import Journal, Refusal
from manager_sensei import proposal, proposal_admission

import qualify_transfer
from qualify_proposal_admission import ProposalFixture
from test_native import save, sha


class InstalledProposal(ProposalFixture):
    allow_proposal = True

    def instrument(self):
        super().instrument()
        # Keep the actual Code and QA launchers. Log and interrupt only
        # the test's Manager process around the real CLI invocation.
        different = self.root / "other"
        different.mkdir()
        alternate = different / "code-sensei"
        alternate.write_text("#!/bin/sh\nexit 73\n")
        alternate.chmod(0o700)
        self.alternative = str(different) + os.pathsep + self.env["PATH"]
        hook = self.root / "manager_control.py"
        code = (
            "from manager_sensei import proposal_admission as admission\n"
            "invoke_code = admission.invoke\n"
            "def observe_code(tool, args, cwd, **bounds):\n"
            f"    with open({str(self.calls)!r}, 'a') as stream:\n"
            "        stream.write(json.dumps(['code-sensei', list(map(str, args))]) + '\\n')\n"
            "    run = 'run' in args and '--key' in args\n"
            "    if run and os.environ.get('PILOT_STOP_CODE') == 'before':\n"
            "        return 4, b''\n"
            "    result = invoke_code(tool, args, cwd, **bounds)\n"
            "    if ('provider-operation' in args and '--key' in args and result[0] == 0\n"
            "            and os.environ.get('PILOT_LOSE_ACK') == 'provider-operation'):\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n"
            "    if run and os.environ.get('PILOT_LOSE_ACK') == 'code-sensei':\n"
            "        os.kill(os.getpid(), signal.SIGKILL)\n"
            "    return result\n"
            "admission.invoke = observe_code\n"
        )
        hook.write_text(hook.read_text().replace("raise SystemExit(main())", code + "raise SystemExit(main())"))

    def invoke_proposal(self, *, command="propose-addition", handoff="op-implement", revision=None, expected=0):
        return self.call([*self.manager, "propose", "--db", self.db, "--task-id", "implement",
                          "--task-revision", "1", "--command-id", command, "--handoff-operation-id", handoff,
                          "--expected-revision", str(self.revision if revision is None else revision),
                          "--input", self.payload], expected=expected)

    def run_owner(self, admission, req):
        self.bind(admission, req)
        preflight = json.loads(self.inspect_proposal())["data"]
        self.assertFalse(self.provider_calls.exists())
        self.env["PILOT_LOSE_ACK"] = "code-sensei"
        self.invoke_proposal(expected=-signal.SIGKILL)
        self.env.pop("PILOT_LOSE_ACK")
        pending = self.cli("status")["data"]
        self.assertEqual(self.task(pending, "implement")["next_action"], "read_existing_proposal")
        self.assertEqual(pending["handoffs_used"], 2)
        ack = json.loads(self.invoke_proposal(revision=0))["data"]
        self.assertEqual(ack["acknowledgement"], "reserved")
        self.assertEqual(ack["handoff_digest"], preflight["handoff_digest"])
        self.assertEqual(ack["identity_sha256"], preflight["identity_sha256"])
        self.inspect_proposal(revision=pending["revision"], expected=3)
        self.assertEqual(ack["request_sha256"], sha(Path(self.payload).read_bytes()))
        self.assertEqual(self.cli("status")["data"], pending)
        recovered = self.cli("resume")["data"]
        task = self.task(recovered, "implement")
        self.assertEqual(task["state"], "running")
        self.assertEqual(task["next_action"], "awaiting_candidate_freeze")
        self.assertEqual(task["attempts"], 1)
        self.assertFalse(recovered["complete"])
        self.assertEqual(self.task(recovered, "review")["state"], "blocked")
        self.assertEqual(self.task(recovered, "qa")["state"], "blocked")
        calls = self.calls.read_bytes()
        self.assertEqual(self.cli("resume")["data"], recovered)
        self.assertEqual(json.loads(self.invoke_proposal())["data"], ack)
        self.assertEqual(calls, self.calls.read_bytes())
        self.assertEqual(self.provider_calls.read_text().splitlines(), [admission["request_digest"]])
        return self.code("provider-operation", "--provider", "codex", "--request", req,
                         "--key", admission["command_id"], "--expected-plan-digest", admission["request_digest"],
                         "--expected-configuration-digest", admission["configuration_digest"],
                         "--handoff-digest", ack["handoff_digest"])["data"]

    def test_lost_acknowledgement_observes_the_same_proposal_then_freezes_once(self):
        self.prepare()
        self.assertEqual(self.cli("gate", expected=3)["data"]["handoffs_used"], 2)
        before = self.cli("status")
        self.dispatch("implement", self.settings | {"run_id": "different"}, expected=3)
        self.assertEqual(self.cli("status"), before)
        frozen = self.dispatch("implement", self.settings)["data"]
        self.assertEqual(frozen["handoffs_used"], 2)
        self.assertEqual(self.task(frozen, "implement")["next_action"], "awaiting_independent_review")
        self.dispatch("review", self.review)
        self.cli("resume")
        self.dispatch("qa", self.qa)
        self.dispatch("continuity", {})
        final = self.cli("gate", "--require-current")["data"]
        self.assertTrue(final["native_evidence_complete"])
        self.assertEqual(final["proof_scope"], "deterministic_fixture")
        self.assertEqual(final["handoffs_used"], 5)
        self.assertTrue(final["complete"])
        self.assertEqual(self.cli("resume")["data"], self.cli("gate")["data"])
        calls = [json.loads(s) for s in self.calls.read_text().splitlines()]
        self.assertEqual(sum(name == "code-sensei" and "run" in args and "--key" in args for name, args in calls), 1)
        self.assertEqual(sum(name == "review-sensei" and "--outcome" in args for name, args in calls), 1)
        self.assertEqual(sum(name == "qa-sensei" and args[0] == "run" for name, args in calls), 2)
        self.assertEqual(self.provider_calls.read_text().splitlines(), [self.settings["admission"]["request_digest"]])

    def test_submit_freezes_the_observed_run_and_replays_both_receipts_after_settlement(self):
        self.prepare()
        original = self.invoke_proposal(revision=0)
        settings = save(self.root / "freeze.json", self.settings)
        current = self.cli("status")["data"]

        def submit(revision, command="freeze-addition", expected=0):
            return self.cli("submit", "--task-id", "implement", "--task-revision", 1,
                            "--handoff-operation-id", "op-implement", "--command-id", command,
                            "--expected-revision", revision, "--input", settings, expected=expected)

        submit(current["revision"], "propose-addition", expected=3)
        self.assertEqual(self.cli("status")["data"], current)
        ack = submit(current["revision"])
        frozen = self.cli("status")["data"]
        self.assertEqual(frozen["handoffs_used"], 2)
        self.assertEqual(self.task(frozen, "implement")["next_action"], "awaiting_independent_review")
        self.assertEqual(submit(0), ack)
        self.assertEqual(self.cli("status")["data"], frozen)
        self.dispatch("review", self.review)
        self.cli("resume")
        self.dispatch("qa", self.qa)
        self.dispatch("continuity", {})
        complete = self.cli("gate", "--require-current")["data"]
        self.assertTrue(complete["native_evidence_complete"])
        self.assertEqual(complete["handoffs_used"], 5)
        self.assertEqual(complete["proof_scope"], "deterministic_fixture")
        calls, events = self.calls.read_bytes(), self.cli("events")
        self.assertEqual(submit(0), ack)
        self.assertEqual(self.invoke_proposal(revision=0), original)
        self.assertEqual(self.calls.read_bytes(), calls)
        self.assertEqual(self.cli("events"), events)
        self.assertEqual(self.provider_calls.read_text().splitlines(), [self.settings["admission"]["request_digest"]])

    def test_preflight_drift_never_reserves_or_starts_a_provider(self):
        self.capture_baseline()
        original = self.settings_before
        before = self.cli("events")
        request = original["request"]
        with patch.object(self, "state", self.root / "other-state"):
            other = self.code("configure-provider", "codex", "--config", self.root / "profile")["data"]
            self.assertEqual(other["configuration_digest"], original["admission"]["configuration_digest"])
        for changed in ({"admission": original["admission"] | {"command_id": "new-key"}},
                        {"request": request | {"task": "Different task."}},
                        {"request": request | {"writable_paths": ["check.py"]}},
                        {"request": request | {"base_commit": "a" * 40}},
                        {"profile": original["profile"] | {"provider": "other"}},
                        {"state_dir": str(self.root / "other-state")}):
            with self.subTest(field=next(iter(changed))):
                save(Path(self.payload), original | changed)
                self.invoke_proposal(expected=3)
                self.assertEqual(self.cli("events"), before)
                self.assertFalse(self.provider_calls.exists())
        save(Path(self.payload), original)
        self.invoke_proposal(revision=0, expected=3)
        self.invoke_proposal(command="op-implement", expected=3)
        self.invoke_proposal(command="different", expected=3)
        self.invoke_proposal(handoff="different", expected=3)
        self.env["PATH"] = self.alternative
        self.invoke_proposal(expected=3)
        self.assertEqual(self.cli("events"), before)
        self.assertFalse(self.provider_calls.exists())

    def test_before_send_loss_never_turns_into_a_launch_on_recovery(self):
        self.env['PILOT_STOP_CODE'] = 'before'
        self.capture_baseline()
        original = self.invoke_proposal()
        first = self.cli("status")["data"]
        self.assertEqual(self.task(first, "implement")["next_action"], "read_existing_proposal")
        for _ in range(2):
            self.assertEqual(self.cli("resume")["data"], first)
            self.assertEqual(self.invoke_proposal(), original)
        with closing(Journal(self.db)) as journal:
            before = journal.events()
        self.invoke_proposal(command="new-command", expected=3)
        self.invoke_proposal(handoff="other-handoff", expected=3)
        self.invoke_proposal(command="new-command", handoff="other-handoff", expected=3)
        with closing(Journal(self.db)) as journal, patch.object(proposal_admission, "call") as call:
            # Only the exact, still-reserved ID is unavailable to another
            # command. An unrelated ID reaches the normal route check.
            for op, reason in (("op-implement", "handoff_conflict"), ("unrelated", "route_mismatch")):
                with self.subTest(op=op), self.assertRaises(Refusal) as refusal:
                    journal.claim("implement", op, first["revision"])
                self.assertEqual(refusal.exception.code, reason)
            proposal.recover(journal, "other-handoff")
            call.assert_not_called()
            self.assertEqual(journal.events(), before)
            self.assertEqual(proposal.reservation(journal), json.loads(original)["data"])
        self.dispatch("implement", {}, expected=3)
        self.assertEqual(self.cli("gate", expected=3)["data"], first)
        self.assertEqual(first["handoffs_used"], 2)
        self.assertIsNone(first["unresolved_operations"][0]["component_run_ref"])
        launches = [args for name, args in map(json.loads, self.calls.read_text().splitlines())
                    if name == "code-sensei" and "run" in args and "--key" in args]
        self.assertEqual(len(launches), 1)
        self.assertFalse(self.provider_calls.exists())

    def test_lost_successful_lookup_recovers_one_original_observation(self):
        self.capture_baseline()
        self.env["PILOT_LOSE_ACK"] = "provider-operation"
        self.invoke_proposal(expected=-signal.SIGKILL)
        self.env.pop("PILOT_LOSE_ACK")
        self.assertEqual(self.provider_calls.read_text().splitlines(), [self.settings_before["admission"]["request_digest"]])
        pending = self.cli("status")["data"]
        self.assertEqual(self.task(pending, "implement")["next_action"], "read_existing_proposal")
        ack = json.loads(self.invoke_proposal())["data"]
        with closing(Journal(self.db)) as journal:
            self.assertIsNone(proposal.observed(journal, ack))
            before = journal.events()
            original = proposal_admission.call
            reads = []

            def disagree(*args, **kwargs):
                self.assertFalse(journal.db.in_transaction)
                self.assertEqual(args[2], "provider-operation")
                self.assertEqual(kwargs["handoff"], ack["handoff_digest"])
                status, raw = original(*args, **kwargs)
                self.assertEqual(status, 0)
                msg = json.loads(raw)
                reads.append(bool(msg["extensions"]))
                if msg["extensions"]:
                    self.replace_native_run(msg, replace_paths=True)
                return status, json.dumps(msg).encode()

            with (patch.dict(os.environ, self.env), patch.object(proposal_admission, "call", side_effect=disagree),
                  self.assertRaises(Refusal)):
                proposal.recover(journal, "op-implement")
            self.assertEqual(reads, [True, False])
            self.assertEqual(journal.events(), before)
            self.assertIsNone(proposal.observed(journal, ack))
        recovered = self.cli("resume")["data"]
        self.assertEqual(self.task(recovered, "implement")["next_action"], "awaiting_candidate_freeze")
        self.assertEqual(recovered["revision"], pending["revision"] + 1)
        self.assertEqual(self.cli("resume")["data"], recovered)
        with closing(Journal(self.db)) as journal:
            self.assertEqual(proposal.observed(journal, ack)["revision"], recovered["revision"])
            self.assertEqual(sum(event["kind"] == proposal.OBSERVE for event in journal.events()), 1)
        self.assertEqual(self.provider_calls.read_text().splitlines(), [self.settings_before["admission"]["request_digest"]])

    def test_two_starters_and_concurrent_resume_share_one_immutable_operation(self):
        self.capture_baseline()
        with ThreadPoolExecutor(2) as peers:
            a, b = list(peers.map(lambda _: self.invoke_proposal(), range(2)))
        self.assertEqual(a, b)
        ack = json.loads(a)["data"]
        self.assertEqual(ack["workflow_id"], "addition-pilot")
        self.assertNotIn(str(self.root), json.dumps(ack))
        self.assertEqual(self.invoke_proposal(revision=0), a)
        status = self.cli("status")["data"]
        self.assertEqual(self.task(status, "implement")["next_action"], "awaiting_candidate_freeze")
        self.assertEqual(status["handoffs_used"], 2)
        with ThreadPoolExecutor(2) as peers:
            self.assertEqual(list(peers.map(lambda _: self.cli("resume")["data"], range(2))), [status, status])
        self.assertEqual(self.provider_calls.read_text().splitlines(), [self.settings_before["admission"]["request_digest"]])
        path = Path(self.payload)
        path.write_bytes(path.read_bytes() + b" ")
        self.invoke_proposal(expected=3)
        self.assertEqual(self.cli("status")["data"], status)

    def test_same_command_wins_during_key_inspection(self):
        self.capture_baseline()
        original = proposal_admission.admit
        replies = []

        def late(*args):
            # A peer wins the same command and completes before this lookup.
            replies.append(json.loads(self.invoke_proposal())["data"])
            return original(*args)

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            self.assertEqual(journal.db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            with patch.object(proposal_admission, "admit", side_effect=late):
                response = proposal.propose(journal, "implement", "op-implement", "propose-addition", 1,
                                            self.revision, Path(self.payload).read_bytes())
        self.assertEqual(replies, [response])
        self.assertEqual(json.loads(self.invoke_proposal())["data"], response)
        self.assertEqual(self.provider_calls.read_text().splitlines(), [self.settings_before["admission"]["request_digest"]])

    def test_provider_inspections_do_not_hold_the_only_journal_write_slot(self):
        import sqlite3

        self.capture_baseline()
        original = proposal_admission.admit
        calls = []

        def read(*args):
            self.assertFalse(journal.db.in_transaction)
            # A stalled CLI probe must not monopolize BEGIN IMMEDIATE.
            with closing(sqlite3.connect(self.db, isolation_level=None, timeout=0)) as peer:
                peer.execute("BEGIN IMMEDIATE")
                peer.execute("ROLLBACK")
            calls.append("observed")
            return original(*args)

        with (closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env),
              patch.object(proposal_admission, "admit", side_effect=read)):
            response = proposal.propose(journal, "implement", "op-implement", "propose-addition", 1,
                                        self.revision, Path(self.payload).read_bytes())
        self.assertEqual(response["acknowledgement"], "reserved")
        self.assertEqual(calls, ["observed", "observed"])
        self.assertEqual(len(self.provider_calls.read_text().splitlines()), 1)
        self.assertEqual(self.task(self.cli("status")["data"], "implement")["next_action"],
                         "awaiting_candidate_freeze")

    def test_authority_drift_after_reservation_preserves_charge_and_never_retries(self):
        self.capture_baseline()
        original = proposal_admission.admit
        probes = []

        def drift(*args):
            probes.append("probe")
            binding, identity = original(*args)
            if len(probes) == 2:
                binding["approval_sha256"] = "0" * 64
            return binding, identity

        with (closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env),
              patch.object(proposal_admission, "admit", side_effect=drift)):
            with self.assertRaises(Refusal):
                proposal.propose(journal, "implement", "op-implement", "propose-addition", 1,
                                 self.revision, Path(self.payload).read_bytes())
        self.assertEqual(probes, ["probe", "probe"])
        self.assertEqual(json.loads(self.invoke_proposal())["data"]["acknowledgement"], "reserved")
        held = self.cli("resume")["data"]
        self.assertEqual(held["handoffs_used"], 2)
        self.assertEqual(self.task(held, "implement")["next_action"], "read_existing_proposal")
        self.assertFalse(self.provider_calls.exists())

    def test_manual_plan_never_authorizes_a_manager_provider_launch(self):
        self.allow_proposal = False
        self.capture_baseline()
        before = self.cli("events")
        self.invoke_proposal(expected=3)
        self.assertEqual(self.cli("events"), before)
        self.assertFalse(self.provider_calls.exists())

    def test_preexisting_provider_key_has_no_new_manager_claim(self):
        self.capture_baseline()
        pin = self.settings_before["admission"]
        self.code("run", "--provider", "codex", "--key", pin["command_id"], "--request", self.root / "request")
        self.assertEqual(self.provider_calls.read_text().splitlines(), [pin["request_digest"]])
        before = self.cli("events")
        self.invoke_proposal(expected=3)
        self.assertEqual(self.cli("events"), before)
        self.assertEqual(self.provider_calls.read_text().splitlines(), [pin["request_digest"]])

    def replace_native_run(self, msg, *, replace_paths):
        from manager_sensei.core import sha as document_sha
        from uuid import uuid4

        record = msg["extensions"]["code-sensei:reservation-v1"]
        old, other = record["run_id"], str(uuid4())
        self.assertNotEqual(old, other)
        run = msg["data"]
        if replace_paths:
            for name in ("output", "control_root", "proposal_path"):
                run[name] = run[name].replace(old, other)
        msg["run_id"] = run["run_id"] = record["run_id"] = other
        for doc in (record, run["proposal"], run):
            doc["digest"] = document_sha({k: v for k, v in doc.items() if k != "digest"})

    def test_rehashed_reply_must_still_match_the_exact_approval_and_native_event(self):
        from copy import deepcopy
        from manager_sensei.core import canonical, parse, sha as document_sha

        self.capture_baseline()
        self.invoke_proposal()
        with closing(Journal(self.db)) as journal:
            ack = proposal.reservation(journal)
            observed = proposal.observed(journal, ack)
            raw = journal.artifact(observed["response_sha256"])
            message = parse(raw)
        settings = self.settings_before
        self.assertEqual(proposal._observation(ack, settings, raw)["run_id"], observed["run_id"])
        pin = settings["admission"]
        # Ask the owner again by the admitted key, without supplying any run ID.
        lookup = ("provider-operation", "--provider", "codex", "--request", self.root / "request",
                  "--key", pin["command_id"], "--expected-plan-digest", pin["request_digest"],
                  "--expected-configuration-digest", pin["configuration_digest"], "--include-reservation",
                  "--handoff-digest")
        self.assertEqual(self.code(*lookup, ack["handoff_digest"]), message)
        refused = self.code(*lookup, "0" * 64, expected=4)
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["errors"][0]["code"], "provider_handoff_mismatch")
        self.assertFalse(refused["extensions"])
        for key in ("command_id", "handoff_operation_id", "identity_sha256", "executable_sha256"):
            with self.subTest(manager=key), self.assertRaises(Refusal):
                proposal._observation(ack | {key: "b" * 64}, settings, raw)
        variants = [("operation_key", "elsewhere"), ("run_revision", False), ("warnings", ["ambiguous"]),
                    ("data.run_id", "other"), ("data.controller_submissions", True),
                    ("data.limits.max_controller_submissions", 2), ("data.configuration_digest", "d" * 64),
                    ("data.observation.requested_model", "other"), ("data.observation.requested_effort", "low"),
                    ("data.observation.reported_model", "other"), ("data.observation.effective_effort", "low"),
                    ("data.observation.backend", "other"), ("data.process.timed_out", True),
                    ("data.process.root_exit_code", False), ("data.process.process_stream_complete", False),
                    ("data.capture.byte_closure", False), ("data.capture.metadata_limited", True),
                    ("data.process.cancelled", True), ("data.process.output_limited", True),
                    ("data.process.failure_code", "failed"), ("data.process.protocol_error", "invalid"),
                    ("data.process.root_exit_observed", False), ("data.process.root_exit_code", 1),
                    ("data.capture.status", "incomplete"), ("data.capture.output_limited", True),
                    ("data.process.receipt.executable_sha256", "0" * 64), ("unexpected", True),
                    ("data.observation.protocol_errors", ["missing"]), ("data.observation.terminal_status", "failed"),
                    ("data.proposal.patch_sha256", "invalid"), ("data.proposal.patch_bytes", False),
                    ("data.proposal.intent_digest", "a" * 64), ("data.proposal.base_commit", "f" * 40),
                    ("data.proposal.artifact_format", "other"), ("data.proposal.human_review_required", False),
                    ("data.proposal.acceptance_allowed", True), ("data.proposal.files.0.after.sha256", "1" * 64)]
        variants.extend([("run_id", "not-a-native-code-run"),
                         ("run_id", "cfec899b-e058-4bad-b437-b903f6d0a28c"),
                         ("extensions", {}), ("extensions", None)])
        for field, replacement in variants:
            altered = deepcopy(message)
            node = altered
            *parents, key = field.split(".")
            for token in parents:
                node = node[int(token)] if isinstance(node, list) else node[token]
            node[key] = replacement
            if field == "run_id":
                altered["data"]["run_id"] = replacement
            for doc in (altered["data"]["proposal"], altered["data"]):
                doc["digest"] = document_sha({k: v for k, v in doc.items() if k != "digest"})
            with self.subTest(field=field), self.assertRaises(Refusal):
                proposal._observation(ack, settings, canonical(altered))
        record = message["extensions"]["code-sensei:reservation-v1"]
        self.assertEqual(record["digest"], observed["owner_reservation_sha256"])
        changed_ids = deepcopy(message)
        self.replace_native_run(changed_ids, replace_paths=False)
        with self.assertRaises(Refusal):
            proposal._observation(ack, settings, canonical(changed_ids))
        # Changing all three IDs and resealing the two records must still
        # disagree with the native output reported under the approved State.
        for field in ("output", "control_root", "proposal_path"):
            altered = deepcopy(message)
            other = "cfec899b-e058-4bad-b437-b903f6d0a28c"
            self.assertNotEqual(other, record["run_id"])
            altered["run_id"] = other
            native = altered["data"]
            for path in ("output", "control_root", "proposal_path"):
                if path != field:
                    native[path] = native[path].replace(record["run_id"], other)
            for doc in (altered["extensions"]["code-sensei:reservation-v1"], native):
                doc["run_id"] = other
                doc["digest"] = document_sha({k: v for k, v in doc.items() if k != "digest"})
            with self.subTest(original_path=field), self.assertRaises(Refusal):
                proposal._observation(ack, settings, canonical(altered))
        self.assertEqual(record["handoff_digest"], ack["handoff_digest"])
        self.assertEqual(record["operation_key"], settings["admission"]["command_id"])
        for key, value in (("operation_key", "other"), ("payload_digest", "b" * 64),
                           ("run_id", "cfec899b-e058-4bad-b437-b903f6d0a28c"), ("plan_digest", "0" * 64),
                           ("configuration_digest", "c" * 64), ("deadline_ms", True), ("deadline_ms", 0),
                           ("handoff_digest", "d" * 64), ("unexpected", True), ("digest", "f" * 64)):
            changed = record | {key: value}
            if key != "digest":
                changed["digest"] = document_sha({k: v for k, v in changed.items() if k != "digest"})
            reply = message | {"extensions": {"code-sensei:reservation-v1": changed}}
            with self.subTest(reservation=key), self.assertRaises(Refusal):
                proposal._observation(ack, settings, canonical(reply))
        self.assertEqual(self.provider_calls.read_text().splitlines(), [settings["admission"]["request_digest"]])

    def test_direct_run_helper_requires_the_reserved_authority(self):
        self.capture_baseline()
        settings = self.settings_before
        identity = proposal_admission.identity(settings["state_dir"], settings["request"]["repository"])
        with patch.object(proposal_admission, "_invoke", return_value=(4, b"")) as invoke:
            with self.assertRaises(Refusal):
                proposal_admission.call(identity, settings, "run", handoff="c" * 64)
            invoke.assert_not_called()
        self.assertFalse(self.provider_calls.exists())

    def test_public_freeze_reader_requires_the_original_proposal_history(self):
        from manager_sensei.review_exchange import read_handoff_v1

        self.prepare()
        frozen = self.dispatch("implement", self.settings)["data"]
        self.assertEqual(self.task(frozen, "implement")["next_action"], "awaiting_independent_review")
        calls = self.calls.read_bytes()
        good = read_handoff_v1(self.db, "op-implement")
        self.assertEqual(good["settings"]["run_id"], self.run)
        with closing(Journal(self.db)) as journal:
            ack = proposal.reservation(journal)
            observation = proposal.observed(journal, ack)
            original = journal.operation("op-implement", kind="dispatch.v1")
            from manager_sensei.core import parse, sha as document_sha
            from manager_sensei.review_exchange import bind
            receipt = self.task(frozen, "implement")["receipt"]
            freeze, = [a for a in receipt["artifacts"] if a["kind"] == "code_freeze"]
            implementation = parse(journal.artifact(freeze["sha256"]))["data"]["implementation"]
            event = parse(journal.artifact(observation["response_sha256"]))["data"]
            self.assertEqual(implementation["native_event_sha256"], document_sha(event))
            self.assertEqual(bind(journal, original, implementation=implementation), good["binding"])
            self.assertEqual(implementation["reservation_sha256"], observation["owner_reservation_sha256"])
            for invalid in (None, [], "not-a-pin"):
                native = original["native"]
                malformed = native | {"settings": native["settings"] | {"admission": invalid}}
                with self.subTest(admission=invalid), self.assertRaises(Refusal):
                    proposal.check_history(journal, original | {"native": malformed}, good["binding"], 0, implementation)
            with self.assertRaises(Refusal):
                proposal.check_history(journal, original, good["binding"] | {"extra": True}, 0, implementation)
            for field in ("reservation_sha256", "native_event_sha256", "proposal_digest", "patch_sha256"):
                with self.subTest(field=field), self.assertRaises(Refusal):
                    bind(journal, original, implementation=implementation | {field: "b" * 64})
        self.assertLess(ack["revision"], observation["revision"])
        self.assertLess(observation["revision"], original["revision"])
        for missing in ("reservation", "observed"):
            with self.subTest(missing=missing), patch.object(proposal, missing, return_value=None):
                with self.assertRaises(Refusal):
                    read_handoff_v1(self.db, "op-implement")
        for field, changed in (("run_id", "other"), ("revision", original["revision"])):
            with (self.subTest(field=field),
                  patch.object(proposal, "observed", return_value=observation | {field: changed}),
                  self.assertRaises(Refusal)):
                read_handoff_v1(self.db, "op-implement")
        self.assertEqual(read_handoff_v1(self.db, "op-implement"), good)
        self.assertEqual(self.calls.read_bytes(), calls)


class FixtureFidelity(ProposalFixture):
    """Two separately preapproved outputs, never an unknown implementation."""

    def instrument(self):
        # Keep the installed console. This test needs no interruption hooks.
        self.assertEqual(self.manager, [str(Path(sys.executable).with_name("manager-sensei"))])

    def run_owner(self, admission, req):
        self.bind(admission, req)
        self.assertFalse(self.provider_calls.exists())
        ack = self.cli("propose", "--task-id", "implement", "--task-revision", 1,
                       "--command-id", "propose-addition", "--handoff-operation-id", "op-implement",
                       "--expected-revision", self.revision, "--input", self.payload)["data"]
        self.assertEqual(ack["acknowledgement"], "reserved")
        return self.code("provider-operation", "--provider", "codex", "--request", req,
                         "--key", admission["command_id"], "--expected-plan-digest", admission["request_digest"],
                         "--expected-configuration-digest", admission["configuration_digest"],
                         "--handoff-digest", ack["handoff_digest"], "--include-reservation")["data"]

    def candidate_for(self, source, *, expected=0):
        return self.code("candidate-receipt", "--repository", source.repo, "--candidate", source.path,
                         "--run-id", self.run, expected=expected)

    def review_sum(self, expression, proposal_sha):
        # Reproduce the same baseline commit in two independent checkouts.
        stamp = "2001-02-03T04:05:06Z"
        self.env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
        # Select the inert response before configuring the owner or approving the plan.
        response = qualify_transfer.FAKE.replace("return a + b", f"return {expression}")
        with patch.object(qualify_transfer, "FAKE", response):
            self.start()
        postimage = f"def add(a, b):\n    return {expression}\n"
        self.propose(postimage=postimage, patch_sha=proposal_sha)
        self.assertEqual(self.settings_before["request"]["writable_paths"], ["arithmetic.py"])
        self.assertEqual((self.repo / "arithmetic.py").read_bytes(), postimage.encode())
        red = json.loads(self.red)
        baseline, = red["checks"]
        self.assertEqual((red["verdict"], baseline["observed"]), ("failed", {"sum": -1}))
        self.dispatch("implement", self.settings)
        self.read = ("manager-handoff", "read", "--run-id", self.run)
        self.frozen = self.code(*self.read)["data"]
        self.assertEqual(self.frozen["state"], "candidate_observed")
        self.assertFalse(self.frozen["independently_accepted"])
        self.assertEqual(self.frozen["candidate"], self.candidate)
        self.assertEqual(self.frozen["developer_checks"]["passed"], [
            {"criterion": "sum", "path": "arithmetic.py", "sha256": sha(postimage.encode())}])
        self.assertEqual(self.candidate_for(self)["data"]["candidate"], self.candidate)

        checked = self.dispatch("qa", self.qa)["data"]
        export = json.loads(self.read_qa_export(checked, "qa", self.path))
        self.assertEqual((export["candidate"], export["verdict"]), (self.candidate, "passed"))
        check, = export["checks"]
        self.assertEqual((check["id"], check["observed"]), ("sum", {"sum": 5}))
        self.assertEqual(self.task(checked, "qa")["state"], "passed")
        self.oracle = check["check_spec_sha256"]
        self.assertEqual(self.oracle, baseline["check_spec_sha256"])
        self.reviewed = self.dispatch("review", self.review)["data"]
        self.assertEqual(self.task(self.reviewed, "implement")["next_action"], "settle_original_code")
        self.review_receipt = self.task(self.reviewed, "review")["receipt"]
        self.assertEqual(self.review_receipt["candidate"], self.candidate)
        self.assertEqual(self.review_receipt["state"], "passed")
        self.assertEqual(self.code(*self.read)["data"], self.frozen)
        self.events = self.cli("events")

    def test_paired_fixture_fidelity_keeps_two_passing_sums_separate(self):
        from manager_sensei.core import sha as document_sha

        other = FixtureFidelity()
        self.addCleanup(lambda: self.assertTrue(other.doCleanups()))
        other.setUp()
        self.review_sum("a + b", "66fef5cb76f2e5716f987a40c43216d2960d115d3be6635faa72b701f89ba0e8")
        other.review_sum("sum((a, b))", "ff7230a2c79095fd733127174236778c8ef5cf6ffc93bd583142baaa7037e2fa")
        self.assertEqual(self.oracle, other.oracle)
        for key in ("base_commit", "fixture_sha256", "environment_sha256"):
            self.assertEqual(self.candidate[key], other.candidate[key])
        for key in ("commit", "tree", "diff_sha256"):
            self.assertNotEqual(self.candidate[key], other.candidate[key])
        self.assertNotEqual(self.run, other.run)
        self.assertNotEqual(self.review_receipt, other.review_receipt)

        # Both reviews have passed. Try the other run's unedited candidate
        # and journal in both directions before either run settles.
        for owner, peer in ((self, other), (other, self)):
            wrong = owner.candidate_for(peer, expected=3)
            self.assertEqual(wrong["errors"][0]["code"], "candidate_base_mismatch")
            for phase in ("freeze", "settle"):
                refused = owner.code("manager-handoff", phase, "--journal", peer.db,
                                     "--operation-id", "op-implement", "--run-id", owner.run, expected=3)
                self.assertEqual(refused["errors"][0]["code"], "manager_handoff_mismatch")
                self.assertEqual(owner.code(*owner.read)["data"], owner.frozen)

        for owner in (self, other):
            self.assertEqual(owner.cli("events"), owner.events)
            self.assertEqual(owner.cli("status")["data"], owner.reviewed)
            settled = owner.cli("resume")["data"]
            accepted = owner.code(*owner.read)["data"]
            self.assertEqual((accepted["state"], accepted["run_id"]), ("accepted", owner.run))
            self.assertIs(accepted["independently_accepted"], True)
            self.assertEqual(accepted["binding"], owner.frozen["binding"])
            self.assertEqual(accepted["frozen_sha256"], document_sha(owner.frozen))
            self.assertEqual(accepted["review"]["receipt_sha256"], document_sha(owner.review_receipt))
            self.assertEqual(owner.code("manager-handoff", "freeze", *owner.handle)["data"], owner.frozen)
            self.assertEqual(owner.task(settled, "implement")["state"], "passed")
            self.assertEqual(owner.task(settled, "qa"), owner.task(owner.reviewed, "qa"))
            owner.dispatch("continuity", {})
            decision = owner.cli("gate", "--require-current", "--decision")["data"]
            self.assertEqual(decision["decision"], "passed")
            self.assertIs(decision["delivery_authorized"], False)
            events = owner.cli("events")["data"]["events"]
            capture, = [e for e in events if e["kind"] == "native_capture.v2"]
            original = capture["payload"]["result"] | {"revision": capture["seq"]}
            self.assertEqual(accepted["review"]["capture"], original)
            request = owner.settings["admission"]["request_digest"]
            self.assertEqual(owner.provider_calls.read_text().splitlines(), [request])
            self.assertEqual((owner.repo / owner.observation_log).read_text(), "5\n")
