"""Exercise the opt-in transfer through all four installed entry points, no network."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from manager_sensei.core import Journal, Refusal, TYPED_REVIEW_PROFILE, behavior_digest, sha as hash_json
from manager_sensei.review_install import WHEEL_SHA256
from test_native import CLI, pilot, save, sha
import test_pilot
import test_review_inventory


AFTER = "def add(a, b):\n    return a + b\n"
FAKE = r"""
import json,sys
from pathlib import Path
packet = json.loads(sys.stdin.buffer.read().splitlines()[-1])
with Path(sys.argv[1]).open("a") as ledger:
    ledger.write(packet["bundle_digest"]+"\n")
result = Path(sys.argv[sys.argv.index("--output-last-message")+1])
output = "def add(a, b):\n    return a + b\n"
if packet["request"]["task"] == "Exercise the developer-only example.":
    output = "def add(a, b):\n    return b + 1\n"
result.write_text(json.dumps({"bundle_digest": packet["bundle_digest"],
                              "changes": {"arithmetic.py": output}}))
result.chmod(0o600)
print('{"type":"thread.started","thread_id":"addition-fixture"}')
print('{"type":"turn.completed","usage":{"input_tokens":3}}')
"""


class TransferFixture(CLI):
    read_qa_export = test_pilot.InstalledPilot.read_qa_export

    def instrument(self):
        test_pilot.InstalledPilot.instrument(self, keyed=True)

    def code(self, *args, expected=0):
        return json.loads(self.call(["code-sensei", "--state-dir", self.state, "--json", *args],
                                    expected=expected))

    def prepare(self, *, finding=False):
        self.start()
        self.propose(finding=finding)

    def approve_owner(self, admission):
        return admission

    def run_owner(self, admission, req):
        # A bounded correction shares the ledger with its failed predecessor.
        prior = self.provider_calls.read_bytes() if self.provider_calls.exists() else b""
        # Discard the entire launch reply. Only readback may recover this run.
        flags = ("--provider", "codex", "--request", req, "--key", admission["command_id"],
                 "--expected-plan-digest", admission["request_digest"],
                 "--expected-configuration-digest", admission["configuration_digest"])
        subprocess.run(["code-sensei", "--state-dir", self.state, "--json", "run", *flags],
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=self.env, cwd=self.root,
                       check=True, timeout=60)
        observed = self.code("provider-operation", *flags)
        self.assertEqual(observed["operation_key"], admission["command_id"])
        self.assertEqual(observed["run_id"], observed["data"]["run_id"])
        self.assertEqual(observed["disposition"], "observed")
        self.assertEqual(observed["data"]["configuration_digest"], admission["configuration_digest"])
        self.assertEqual(observed["data"]["controller_submissions"], 1)
        self.assertEqual(observed, self.code("provider-operation", *flags))
        replay = self.code("run", *flags)
        self.assertEqual(replay, self.code("run", *flags))
        self.assertEqual(replay["data"], observed["data"])
        self.assertEqual(self.provider_calls.read_bytes(), prior + admission["request_digest"].encode() + b"\n")
        return observed["data"]

    def start(self):
        self.make_product()
        # Match the mode Code observes in Git even under a restrictive umask.
        (self.repo / "arithmetic.py").chmod(0o644)
        self.state = self.root / "state"
        self.assertEqual(Path(shutil.which("code-sensei")).parent, Path(sys.executable).parent)
        self.assertEqual(Path(shutil.which("manager-sensei")).parent, Path(sys.executable).parent)
        self.instrument()
        self.provider_calls = self.root / "provider-calls"
        exe = self.root / "fake-codex"
        invocation = shlex.join([sys.executable, "-I", "-S", "-c", FAKE, str(self.provider_calls)])
        exe.write_text(f'#!/bin/sh\nexec {invocation} "$@"\n')
        exe.chmod(0o700)
        config = {"format": "configured-provider-profile/1", "provider": "codex",
                  "adapter_configuration": {"format": "codex-local/1",
                        "executable": {"path": str(exe), "version": "synthetic", "sha256": sha(exe.read_bytes())},
                        "model": "synthetic-model", "effort": "high", "context": "include",
                        "runtime_closure": {"kind": "native"}},
                  "limits": {"attempt_seconds": 60, "max_output_bytes": 4194304, "max_protocol_records": 8192,
                             "max_record_bytes": 1048576, "max_proposal_bytes": 65536,
                             "max_controller_submissions": 1}}
        cfg = self.code("configure-provider", "codex", "--config", save(self.root / "profile", config))["data"]
        self.configuration_digest = cfg["configuration_digest"]

    def propose(self, *, finding=False, task="Implement addition.", postimage=AFTER,
                command_id="addition-proposal", workflow_id="addition-pilot", baseline="-1",
                authority="fixture:owner",
                patch_sha="66fef5cb76f2e5716f987a40c43216d2960d115d3be6635faa72b701f89ba0e8"):
        request = {"repository": str(self.repo), "base_commit": self.base, "writable_paths": ["arithmetic.py"],
                   "artifact_format": "file-replacements/1", "task": task}
        req = save(self.root / "request", request)
        native = self.code("prepare-provider-task", "codex", "--request", req)["data"]
        config_file = self.root / "review.yml"
        config_file.write_bytes(b"schema: 1\n")
        fixture = self.root / "fixture.json"
        candidates = []
        if finding:
            candidates.append({"schema_version": "1.0", "claim": "This changes the arithmetic contract.",
                               "triggering_conditions": "A caller requires subtraction.",
                               "impacted_path": "arithmetic.py", "severity": "high",
                               "severity_rationale": "The previous behavior is no longer available.",
                               "remedy": "Retain a named subtraction function.",
                               "evidence": [{"path": "arithmetic.py", "line": 2, "excerpt": "    return a + b",
                                             "snapshot_sha256": hash_json({"arithmetic.py": AFTER})}]})
        save(fixture, {"summary": "Checked the arithmetic correction.", "candidates": candidates})
        self.review = {"config": str(config_file), "config_sha256": sha(config_file.read_bytes()),
                       "fixture_response": str(fixture), "fixture_sha256": sha(fixture.read_bytes())}
        admission = {"command_id": command_id, "request_digest": native["digest"],
                     "configuration_digest": self.configuration_digest, "fixture_sha256": self.review["fixture_sha256"],
                     "expectations": [{"criterion": "sum", "path": "arithmetic.py", "sha256": sha(postimage.encode())}]}
        admission = self.approve_owner(admission)
        plan = pilot(str(self.repo), self.base)
        plan["workflow_id"] = workflow_id
        plan["routes"]["code"]["profile_ref"] = "cli:code-sensei:keyed-typed:fixture"
        plan["routes"]["review"]["profile_ref"] = TYPED_REVIEW_PROFILE
        request = {k: plan[k] for k in ("workflow_id", "source", "behavior", "routes", "limits")}
        request.update(schema="sensei.manager.request/1.0", write_paths=["arithmetic.py"],
                       code_admission_sha256=hash_json(admission))
        plan = json.loads(self.call([*self.manager, "plan", "--native", "--input",
                                     save(self.root / "plan-input.json", request),
                                     "--behavior-authority-ref", authority,
                                     "--implementation-authority-ref", authority]))["data"]
        self.assertEqual(plan["approvals"]["implementation"]["digest"], behavior_digest(plan))
        self.init(plan)
        self.baseline = self.freeze_qa("baseline", workflow_id=workflow_id)
        baseline_file = self.root / "baseline-candidate.json"
        self.call(["qa-sensei", "candidate", "--plan", self.baseline["plan"], "--base-commit", self.base,
                   "--out", baseline_file])
        self.original = json.loads(baseline_file.read_bytes())
        first = self.dispatch("qualify", self.baseline)["data"]
        self.assertEqual(self.task(first, "qualify")["state"], "passed")
        self.red = self.read_qa_export(first, "qualify", baseline_file)
        self.assertEqual((self.repo / self.observation_log).read_text(), baseline + "\n")
        (self.repo / self.observation_log).rename(self.root / "baseline-observations")
        run = self.run_owner(admission, req)
        self.assertEqual(run["state"], "proposal_ready")
        self.assertFalse(run["acceptance_allowed"])
        self.run = run["run_id"]
        self.assertEqual(run["request_digest"], native["digest"])
        patch = Path(run["proposal_path"])
        self.assertEqual(sha(patch.read_bytes()), patch_sha)
        self.git("apply", "--index", str(patch))
        (self.repo / "arithmetic.py").chmod(0o644)
        self.git("commit", "-qm", "Manually inspected fixture")
        self.call([sys.executable, "-B", self.repo / "check.py"])
        self.qa = self.freeze_qa("candidate", workflow_id=workflow_id)
        self.path = self.root / "candidate.json"
        self.call(["qa-sensei", "candidate", "--plan", self.qa["plan"], "--base-commit", self.base, "--out", self.path])
        self.candidate = json.loads(self.path.read_bytes())
        self.settings = {"state_dir": str(self.state), "run_id": self.run,
                         "candidate": self.candidate, "admission": admission}
        self.handle = ("--journal", self.db, "--operation-id", "op-implement", "--run-id", self.run)


class InstalledTransfer(TransferFixture):
    def test_original_review_settles_only_the_original_run(self):
        self.prepare()
        initial = self.cli("status")["data"]
        # A manual dispatch must reserve its own attempt, even before prepare.
        class Probe(Exception):
            pass

        prepare = Mock(side_effect=Probe)
        with (closing(Journal(self.db)) as journal,
              patch("manager_sensei.proposal.freeze", side_effect=AssertionError("unexpected lookup")),
              self.assertRaises(Probe)):
            journal.dispatch_intent("implement", "op-implement", initial["revision"], self.settings, prepare)
        prepare.assert_called_once()
        manual = self.settings["admission"]
        unapproved = self.settings | {"admission": manual | {"proposal_owner": {}}}
        with (closing(Journal(self.db)) as journal,
              patch("manager_sensei.proposal.freeze", side_effect=AssertionError("unapproved lookup")),
              self.assertRaises(Refusal)):
            journal.dispatch_intent("implement", "op-implement", initial["revision"], unapproved, prepare)
        prepare.assert_called_once()
        self.assertEqual(self.cli("status")["data"], initial)
        for fault in ("wheel", "payload", "inventory"):
            self.env["PILOT_REVIEW_FAULT"] = fault
            with self.subTest(fault=fault):
                self.dispatch("implement", self.settings, expected=3)
                self.assertEqual(self.cli("status")["data"], initial)
        self.env.pop("PILOT_REVIEW_FAULT")
        self.dispatch("implement", self.settings | {"admission": self.settings["admission"] |
                      {"command_id": "unadmitted"}}, expected=3)
        frozen = self.dispatch("implement", self.settings)["data"]
        # A manual handoff has no Manager-owned proposal to replay.
        from manager_sensei.review_exchange import read_handoff_v1
        with patch("manager_sensei.proposal.check_history", side_effect=AssertionError("managed-only reader")):
            original = read_handoff_v1(self.db, "op-implement")
        self.assertEqual(original["settings"]["run_id"], self.run)
        self.assertNotIn("proposal_owner", original["settings"]["admission"])
        code = self.task(frozen, "implement")
        self.assertEqual(code["next_action"], "awaiting_independent_review", code)
        self.assertNotEqual(code["state"], "passed")
        self.assertEqual(self.task(frozen, "review")["state"], "ready")
        self.assertEqual(self.cli("resume")["data"], frozen)
        self.assertEqual(self.dispatch("implement", self.settings)["data"], frozen)
        # Replaying the exact operation reads the old reservation. A new
        # operation cannot reserve that same implementation a second time.
        duplicate = self.cli("dispatch", "--task-id", "implement", "--operation-id", "other-implement",
                             "--expected-revision", frozen["revision"],
                             "--input", save(self.root / "second.json", self.settings), expected=3)
        self.assertEqual(duplicate["error"]["code"], "task_not_claimable")
        self.assertEqual(self.cli("status")["data"], frozen)
        self.assertEqual(self.task(frozen, "qa")["state"], "ready")
        self.assertEqual(frozen["candidate"], self.candidate)
        read = ("manager-handoff", "read", "--run-id", self.run)
        observation = self.code(*read)["data"]
        self.assertEqual(observation["state"], "candidate_observed")
        self.assertFalse(observation["independently_accepted"])
        self.code("manager-handoff", "settle", *self.handle, expected=3)
        self.assertEqual(self.code(*read)["data"], observation)
        self.dispatch("review", self.review | {"fixture_sha256": "f" * 64}, expected=3)
        reviewed = self.dispatch("review", self.review)["data"]
        self.assertEqual(self.task(reviewed, "review")["state"], "passed", self.task(reviewed, "review"))
        self.assertFalse(reviewed["complete"])
        self.assertNotEqual(self.task(reviewed, "implement")["state"], "passed")
        self.assertEqual(self.cli("gate", expected=3)["data"], reviewed)
        # Simulate loss after Code commits but before Manager records the response.
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TRIGGER lose_ack BEFORE INSERT ON event WHEN NEW.kind='native_receipt.v1' "
                       "BEGIN SELECT RAISE(ABORT, 'simulated loss'); END")
        try:
            self.cli("resume", expected=4)
        finally:
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("DROP TRIGGER lose_ack")
        accepted = self.code(*read)["data"]
        self.assertEqual(accepted["state"], "accepted", accepted)
        self.assertTrue(accepted["independently_accepted"])
        self.assertEqual(accepted["qualification"], "synthetic")
        self.assertIsNone(accepted["publication"])
        self.assertEqual(accepted["run_id"], self.run)
        self.assertEqual(accepted["frozen_sha256"], hash_json(observation))
        self.assertEqual(accepted["review"]["wheel_sha256"], WHEEL_SHA256)
        self.assertEqual(self.code("manager-handoff", "settle", *self.handle)["data"], accepted)
        self.assertEqual(self.code("manager-handoff", "freeze", *self.handle)["data"], observation)
        recovered = self.cli("resume")["data"]
        self.assertEqual(self.task(recovered, "implement")["state"], "passed", self.task(recovered, "implement"))
        self.assertEqual(self.task(recovered, "implement")["attempts"], 1)
        self.assertEqual(self.cli("gate", expected=3)["data"], recovered)
        self.assertEqual(self.task(recovered, "qa")["state"], "ready")
        self.assertEqual(self.task(recovered, "continuity")["state"], "blocked")
        qa = self.dispatch("qa", self.qa)["data"]
        self.assertEqual(self.task(qa, "qa")["state"], "passed", self.task(qa, "qa"))
        green = self.read_qa_export(qa, "qa", self.path)
        self.dispatch("continuity", {})
        final = self.cli("gate")["data"]
        self.assertEqual(final["proof_scope"], "deterministic_fixture")
        self.assertEqual(final["handoffs_used"], 5)
        self.assertEqual(final["candidate"], self.candidate)
        self.assertTrue(final["native_evidence_complete"])
        self.assertTrue(self.cli("gate", "--require-current")["data"]["complete"])
        before = self.calls.read_bytes()
        self.assertEqual(self.cli("resume")["data"], final)
        self.assertEqual(before, self.calls.read_bytes())
        calls = [json.loads(s) for s in self.calls.read_text().splitlines()]
        self.assertEqual(sum(name == "review-sensei" and "--outcome" in args for name, args in calls), 1)
        self.assertEqual(sum(name == "qa-sensei" and args[0] == "run" for name, args in calls), 2)
        self.assertEqual(self.provider_calls.read_text().splitlines(), [self.settings["admission"]["request_digest"]])
        self.assertEqual((self.repo / self.observation_log).read_text(), "5\n")
        self.repo.rename(self.root / "source-offline")
        (self.root / "state").rename(self.root / "state-offline")
        self.db.with_name(self.db.name + ".runs").rename(self.root / "runs-offline")
        self.assertEqual(self.cli("gate")["data"], final)
        self.assertEqual(self.cli("resume")["data"], final)
        self.assertEqual(before, self.calls.read_bytes())
        self.assert_journal_qa("qualify", self.baseline, self.original, self.red, entry_count=4)
        self.assert_journal_qa("qa", self.qa, self.candidate, green, entry_count=4)
        if os.environ.get("MANAGER_PILOT_OUT"):
            # Only the closed journal leaves this test's temporary directory.
            retain_keyed(self.db, Path(os.environ["MANAGER_PILOT_OUT"]))

    def assert_once(self):
        calls = [json.loads(s) for s in self.calls.read_text().splitlines()]
        self.assertEqual(sum(name == "review-sensei" and "--outcome" in args for name, args in calls), 1)
        self.assertEqual(self.provider_calls.read_text().splitlines(), [self.settings["admission"]["request_digest"]])

    def test_required_finding_never_accepts_or_redispatches(self):
        self.prepare(finding=True)
        self.dispatch("implement", self.settings)
        frozen = self.code("manager-handoff", "read", "--run-id", self.run)["data"]
        blocked = self.dispatch("review", self.review)["data"]
        self.assertEqual(self.task(blocked, "review")["state"], "blocked")
        with closing(Journal(self.db)) as journal:
            capture = journal.operation("capture." + hash_json("op-review"), kind="native_capture.v2")
            self.assertEqual(capture["exit_code"], 1)
            self.assertEqual(json.loads(journal.artifact(capture["typed"]))["stage_output"]["candidates"][0]["severity"], "high")
        self.code("manager-handoff", "settle", *self.handle, expected=3)
        self.assertEqual(self.cli("resume")["data"], blocked)
        self.assertEqual(self.cli("gate", expected=3)["data"], blocked)
        self.assertEqual(self.code("manager-handoff", "read", "--run-id", self.run)["data"], frozen)
        self.assert_once()

    def test_missing_one_shot_document_is_held_even_with_passing_candidate_qa(self):
        self.prepare()
        self.dispatch("implement", self.settings)
        self.env["PILOT_REVIEW_FAULT"] = "missing-typed"
        blocked = self.dispatch("review", self.review)["data"]
        self.env.pop("PILOT_REVIEW_FAULT")
        self.assertEqual(self.task(blocked, "review")["state"], "blocked")
        with closing(Journal(self.db)) as journal:
            self.assertIsNone(journal.operation("capture." + hash_json("op-review")))
        self.code("manager-handoff", "settle", *self.handle, expected=3)
        after = self.dispatch("qa", self.qa)["data"]
        self.assertEqual(self.task(after, "qa")["state"], "passed")
        self.assertEqual(self.task(after, "implement")["state"], "blocked")
        self.assertEqual(self.task(after, "continuity")["state"], "blocked")
        self.assertFalse(self.cli("resume")["data"]["complete"])
        self.assertFalse(self.cli("resume")["data"]["complete"])
        self.assertEqual((self.repo / self.observation_log).read_text(), "5\n")
        self.assert_once()

    def test_substitution_stale_source_and_racing_recovery(self):
        self.prepare()
        self.dispatch("implement", self.settings)
        self.assertEqual(self.task(self.dispatch("qa", self.qa)["data"], "qa")["state"], "passed")
        reviewed = self.dispatch("review", self.review)["data"]
        self.assertEqual(self.task(reviewed, "implement")["next_action"], "settle_original_code")
        self.assertIn("code_settlement_required", self.task(reviewed, "continuity")["blockers"])
        other = self.root / "other.db"
        shutil.copyfile(self.db, other)
        for index, value in ((1, other), (3, "op-review"), (5, "00000000-0000-4000-8000-000000000000")):
            argv = list(self.handle)
            argv[index] = value
            self.code("manager-handoff", "settle", *argv, expected=3)
        with closing(sqlite3.connect(self.db)) as db:
            key = "capture." + hash_json("op-review")
            raw = db.execute("SELECT result FROM operation WHERE id=?", (key,)).fetchone()[0]
            capture = json.loads(raw)
            with db:
                db.execute("UPDATE operation SET result=? WHERE id=?",
                           (json.dumps(capture | {"exit_code": 1}, sort_keys=True, separators=(",", ":")), key))
            self.code("manager-handoff", "settle", *self.handle, expected=3)
            with db:
                db.execute("UPDATE operation SET result=? WHERE id=?", (raw, key))
            target = capture["typed"]
            original = db.execute("SELECT content FROM artifact WHERE sha256=?", (target,)).fetchone()[0]
            with db:
                db.execute("UPDATE artifact SET content=? WHERE sha256=?", (original + b"\n", target))
            self.code("manager-handoff", "settle", *self.handle, expected=3)
            with db:
                db.execute("UPDATE artifact SET content=? WHERE sha256=?", (original, target))
        product = self.repo / "arithmetic.py"
        product.write_text(AFTER.replace("a + b", "b + a"))
        self.cli("resume", expected=3)
        self.assertEqual(self.cli("gate", expected=3)["data"], reviewed)
        self.assertEqual(self.code("manager-handoff", "read", "--run-id", self.run)["data"]["state"], "candidate_observed")
        product.write_text(AFTER)

        # Two consumers can race the same reconciliation. The loser may see
        # the run-specific guard, never a new Review, run or extra settlement.
        def resume(_):
            return subprocess.run([*self.manager, "resume", "--db", self.db], cwd=self.root, env=self.env,
                                  timeout=60, capture_output=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(resume, range(2)))
        self.assertIn(0, [r.returncode for r in responses], responses)
        for r in responses:
            self.assertIn(r.returncode, (0, 3), (r.stdout, r.stderr))
            if r.returncode == 3:
                self.assertEqual(json.loads(r.stdout)["error"]["code"], "code_settlement_held")
        accepted = self.cli("resume")["data"]
        self.assertEqual(self.task(accepted, "implement")["state"], "passed")
        self.assertEqual(accepted["revision"], reviewed["revision"] + 1)
        self.assertEqual(accepted["handoffs_used"], 4)
        self.assertEqual(self.task(accepted, "continuity")["state"], "ready")
        self.assertFalse(accepted["complete"])
        self.assert_once()


class InstalledInventory(unittest.TestCase):
    """Exercise the real typed CLI on an external Git fixture, without a Code claim."""

    def test_review_covers_deleted_hunks_without_opening_deleted_files(self):
        from manager_sensei import review_adapter, typed_review
        from manager_sensei.core import Refusal, ReviewWithheld
        from manager_sensei.native import Evidence, digest, executable

        change = test_review_inventory.make_change(Path(self.enterContext(TemporaryDirectory())).resolve())
        root = change.root / "review"
        root.mkdir()
        (root / "input.diff").write_bytes(change.diff)
        config = b"schema: 1\n"
        fixture = b'{"summary":"Checked","candidates":[]}\n'
        (root / "config.yml").write_bytes(config)
        (root / "fixture.json").write_bytes(fixture)
        tool = executable("review-sensei")
        native = {"root": str(root), "run_ref": str(root), "component": "review-sensei",
                  "tool": tool, "provider": "fixture", "created_at": "fixture",
                  "settings": {"config_sha256": digest(config), "fixture_sha256": digest(fixture)}}
        native.update(review_adapter.qualify(tool, root=root, provider="fixture",
                                             candidate=change.subject["candidate"], typed=True))
        h = change.subject | {"workflow_id": "external", "task_id": "review", "attempt_id": "review.1",
                            "operation_id": "op", "profile_ref": TYPED_REVIEW_PROFILE, "behavior_digest": "1" * 64,
                            "task": {"acceptance": ["text"]}, "native": native}
        # The standalone reviewer gets a CLI request built directly from
        # the external inventory. No Manager dispatch or approved task exists.
        with self.assertRaises(Refusal):
            typed_review.admit(h, Mock())
        self.assertFalse((root / "request.json").exists())
        files = typed_review.snapshot(h, root, change.diff)
        self.assertEqual(files, change.files)
        native["typed"] = {"snapshot_sha256": digest(typed_review.wire(files)), "fixture_bytes": len(fixture),
                           "stage_output_sha256": digest(typed_review.wire(json.loads(fixture)))}
        request = typed_review.admission(h) | {"snapshot": files}
        (root / "request.json").write_bytes(typed_review.wire(request))
        self.assertEqual(json.loads((root / "request.json").read_bytes())["snapshot"], change.files)
        # This stand-alone fixture has no Manager claim or authority.
        # Calling the adapter directly must refuse before invoking analysis.
        blobs = {digest(change.diff): change.diff}
        journal = Mock()
        journal.artifact.side_effect = blobs.__getitem__
        with self.assertRaises(ReviewWithheld):
            review_adapter.launch(h, journal)
        journal._capture_review.assert_not_called()
        self.assertFalse((root / "result.json").exists())

        # Exercise the separate public Review CLI on the external Git diff.
        candidate = h["candidate"]
        args = ["--diff", root / "input.diff", "--config", root / "config.yml",
                "--base-sha", candidate["base_commit"], "--head-sha", candidate["commit"],
                "--format", "json", "--exit-semantics", "review", "--no-learning-proposals",
                "--output", root / "result.json", "--outcome", root / "outcome.json",
                "--provider", "fixture", "--model", "fixture-v1", "--fixture-response", root / "fixture.json",
                *typed_review.launch_args(h)]
        code, _ = review_adapter.isolated_call(tool, args, root)
        self.assertEqual(code, 0)
        capture = {"exit_code": code}
        for name in ("result", "outcome", "typed"):
            raw = (root / (name + ".json")).read_bytes()
            capture[name] = digest(raw)
            blobs[capture[name]] = raw
        record = json.loads(blobs[capture["typed"]])
        self.assertEqual(record["inventory"], change.expected)
        self.assertTrue(record["coverage"]["fully_reviewed"])
        journal.operation.return_value = capture | {"revision": 4}
        root.rename(change.root / "offline")
        receipt = review_adapter.observe(h, journal, Evidence(h))
        self.assertEqual(receipt["state"], "passed")
        self.assertTrue(typed_review.matches(h, journal, receipt))
        # A complete-looking replay that drops a deletion is not the original proof.
        record["inventory"]["paths"].remove("gone.txt")
        changed = typed_review.wire(record)
        blobs[digest(changed)] = changed
        journal.operation.return_value = capture | {"revision": 4, "typed": digest(changed)}
        self.assertFalse(typed_review.matches(h, journal, receipt))
        journal._capture_review.assert_not_called()


def retain_keyed(source, base):
    """Called only after all producers and journal readers have exited."""
    if not base.is_absolute() or not base.name or not base.parent.is_dir():
        raise ValueError("MANAGER_PILOT_OUT needs an absolute path under an existing directory")
    if not source.is_file() or not source.stat().st_size or any(
        Path(str(source) + suffix).exists() for suffix in ("-wal", "-journal", "-shm")
    ):
        raise ValueError("Expected a closed, nonempty keyed journal without SQLite side files")
    retained = base.with_name(base.name + "-keyed")
    try:
        retained.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise FileExistsError("Keyed output exists; choose a new MANAGER_PILOT_OUT") from exc
    shutil.copyfile(source, retained / "journal.db")


class RetainedJournal(unittest.TestCase):
    def test_only_a_closed_journal_in_a_new_private_directory(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "source.db"
            target = root / "run-keyed"
            with self.assertRaises(ValueError):
                retain_keyed(source, root / "run")
            with closing(sqlite3.connect(source)) as db:
                db.execute("CREATE TABLE sample (id INTEGER)")
                db.commit()
            for invalid in (Path("relative"), root / "absent" / "run"):
                with self.subTest(path=invalid), self.assertRaises(ValueError):
                    retain_keyed(source, invalid)
            for suffix in ("-wal", "-journal", "-shm"):
                side = Path(str(source) + suffix)
                side.touch()
                with self.subTest(side=suffix), self.assertRaises(ValueError):
                    retain_keyed(source, root / "run")
                side.unlink()
                self.assertFalse(target.exists())
            retain_keyed(source, root / "run")
            self.assertEqual(target.stat().st_mode & 0o777, 0o700)
            original = source.read_bytes()
            source.write_bytes(b"changed")
            with self.assertRaisesRegex(FileExistsError, "new MANAGER_PILOT_OUT"):
                retain_keyed(source, root / "run")
            self.assertEqual((target / "journal.db").read_bytes(), original)
