"""Admission and launch boundaries on the installed typed fixture route."""

from contextlib import closing
import json
import os
from unittest.mock import patch

from manager_sensei import keyed_adapter, native, review_adapter, review_authority, typed_review
from manager_sensei.core import Journal, Refusal, ReviewWithheld, behavior_digest, sha
from manager_sensei.native import dispatch
from qualify_transfer import TransferFixture
from test_native import save


class ReviewAuthority(TransferFixture):
    effects = ("read_source", "local_test")

    def init(self, plan):
        task, = (item for item in plan["tasks"] if item["role"] == "review")
        task["permitted_effects"] = list(self.effects)
        for approval in plan["approvals"].values():
            approval["digest"] = behavior_digest(plan)
        self.approved = plan
        super().init(plan)

    def ready(self):
        self.prepare()
        status = self.dispatch("implement", self.settings)["data"]
        self.assertEqual(self.task(status, "review")["state"], "ready")
        self.assertEqual(status["handoffs_used"], 2)
        return status

    def refused(self):
        status = self.ready()
        before, trace = self.cli("events"), self.calls.read_bytes()
        args = ["--task-id", "review", "--expected-revision", status["revision"],
                "--input", save(self.root / "review-input", self.review)]
        for action in (["dispatch", "--operation-id", "review-op"],
                       ["submit", "--command-id", "request-review", "--task-revision", 1,
                        "--handoff-operation-id", "review-op"]):
            with self.subTest(entry=action[0]):
                result = self.cli(*action, *args, expected=3)
                self.assertEqual(result["error"]["code"], "review_scope")
                self.assertEqual(self.calls.read_bytes(), trace)
                self.assertEqual(self.cli("events"), before)
                self.assertEqual(self.cli("status")["data"], status)

    def test_no_source_permission_prevents_all_reviewer_calls(self):
        self.effects = ("local_test",)
        self.refused()

    def test_excess_write_authority_prevents_all_reviewer_calls(self):
        self.effects = ("read_source", "workspace_write")
        self.refused()

    def test_read_only_scope_keeps_one_redacted_decision_and_observation(self):
        self.effects = ("read_source",)
        self.ready()
        result = self.dispatch("review", self.review)["data"]
        self.assertEqual(self.task(result, "review")["state"], "passed")
        with closing(Journal(self.db)) as journal:
            handoff = journal.operation("op-review", kind="dispatch.v1")
            capture = journal.operation("capture." + sha("op-review"), kind="native_capture.v2")
            typed = json.loads(journal.artifact(capture["typed"]))
        decision = handoff["native"]["review_authority"]
        self.assertEqual(decision["schema"], "sensei.manager.review-authority/1.0")
        self.assertEqual(decision["authority_sha256"], sha(self.approved["approvals"]))
        self.assertEqual(decision["profile_sha256"], sha(self.approved["routes"]["review"]))
        self.assertEqual(decision["candidate_sha256"], sha(self.candidate))
        self.assertEqual(decision["config_sha256"], self.review["config_sha256"])
        self.assertEqual(decision["fixture_sha256"], self.review["fixture_sha256"])
        self.assertEqual(decision["policy_sha256"], typed_review.POLICY_SHA)
        self.assertEqual(decision["handoffs"], self.approved["limits"])
        self.assertEqual(decision["task_sha256"], sha(handoff["task"]))
        self.assertEqual(decision["launcher_sha256"], handoff["native"]["tool"]["sha256"])
        self.assertEqual(decision["destination"], "local_fixture")
        self.assertEqual(decision["max_model_submissions"], 0)
        self.assertEqual(decision["max_fixture_responses"], 1)
        self.assertEqual(decision["max_cli_reviews"], 1)
        self.assertIsNone(decision["cost"])
        self.assertNotIn(str(self.root), json.dumps(decision))
        self.assertNotIn("fixture:owner", json.dumps(decision))
        self.assertEqual(typed["admission"], typed_review.admission(handoff))
        changed = decision | {"authority_sha256": "0" * 64}
        other = handoff | {"native": handoff["native"] | {"review_authority": changed}}
        self.assertNotEqual(typed["admission"]["invocation_id"], typed_review.admission(other)["invocation_id"])
        self.assertEqual(self.dispatch("review", self.review)["data"], result)
        self.assertEqual(self.task(self.cli("resume")["data"], "implement")["state"], "passed")
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(sum(name == "review-sensei" and "--outcome" in args for name, args in calls), 1)
        self.assertEqual(len(self.provider_calls.read_text().splitlines()), 1)

    def test_revoked_authority_after_reservation_cannot_launch_or_be_retried(self):
        status = self.ready()
        original = review_adapter.launch
        isolation = review_adapter.isolated_call
        observations = []

        def watch(tool, args, cwd, **kw):
            observations.append(tuple(args))
            return isolation(tool, args, cwd, **kw)

        def revoke(handoff, journal):
            plan, revision = journal._workflow()
            plan["approvals"]["implementation"] = None
            # The keyed freeze also rejects revoked approvals. Require
            # the fresh authority decision itself to stop the launch first.
            with (patch.object(journal, "_workflow", return_value=(plan, revision)),
                  patch.object(review_authority, "decision", wraps=review_authority.decision) as decide,
                  patch.object(keyed_adapter, "review_freeze", wraps=keyed_adapter.review_freeze) as freeze):
                with self.assertRaises(ReviewWithheld) as withheld:
                    original(handoff, journal)
                decide.assert_called_once_with(handoff, journal, handoff["native"]["tool"],
                                               handoff["native"]["settings"])
                freeze.assert_not_called()
                raise withheld.exception

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            with (patch.object(review_adapter, "launch", side_effect=revoke) as submit,
                  patch.object(review_adapter, "isolated_call", side_effect=watch)):
                held = dispatch(journal, "review", "op-review", status["revision"], self.review)
                submit.assert_called_once()
                self.assertTrue(any(args[0] == "plan" for args in observations))
                self.assertFalse(any("--outcome" in args for args in observations))
                self.assertIsNone(journal.operation("capture." + sha("op-review")))
                self.assertEqual(held["handoffs_used"], 3)
                review = self.task(held, "review")
                self.assertEqual(review["state"], "blocked")
                self.assertEqual(review["receipt"]["effects"], "not_sent")
                self.assertIn("before analysis", review["receipt"]["reason"])
                self.assertEqual(review["attempts"], 1)
                self.assertFalse(held["complete"])
        trace = self.calls.read_bytes()
        self.assertEqual(self.cli("resume")["data"], held)
        self.assertEqual(self.dispatch("review", self.review)["data"], held)
        self.assertEqual(self.calls.read_bytes(), trace)

    def test_missing_authority_during_the_first_launch_is_not_sent(self):
        status = self.ready()
        original = native.collect

        def drop(journal, handoff, *, launch):
            self.assertTrue(launch)
            intent = dict(handoff["native"])
            del intent["review_authority"]
            return original(journal, handoff | {"native": intent}, launch=launch)

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            with patch.object(native, "collect", side_effect=drop) as collect:
                held = dispatch(journal, "review", "op-review", status["revision"], self.review)
            collect.assert_called_once()
            self.assertIsNone(journal.operation("capture." + sha("op-review")))
            self.assertEqual(held["handoffs_used"], 3)
            review = self.task(held, "review")
            self.assertEqual(review["state"], "blocked")
            self.assertEqual(review["attempts"], 1)
            self.assertEqual(review["receipt"]["effects"], "not_sent")
        trace = self.calls.read_bytes()
        self.assertEqual(self.cli("resume")["data"], held)
        self.assertEqual(self.dispatch("review", self.review)["data"], held)
        self.assertEqual(self.calls.read_bytes(), trace)

    def test_losing_a_real_response_stays_unknown_and_never_starts_another_review(self):
        status = self.ready()
        isolation = review_adapter.isolated_call
        exits = []

        def lose_reply(tool, args, cwd, **kw):
            result = isolation(tool, args, cwd, **kw)
            if "--outcome" in args:
                exits.append(result[0])
                raise Refusal("lost_reply", "Test process lost the Review reply.", 3)
            return result

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            with patch.object(review_adapter, "isolated_call", side_effect=lose_reply):
                held = dispatch(journal, "review", "op-review", status["revision"], self.review)
                self.assertEqual(exits, [0])
                self.assertIsNone(journal.operation("capture." + sha("op-review")))
                self.assertEqual(self.task(held, "review")["receipt"]["effects"], "unknown")
        trace = self.calls.read_bytes()
        recovered = self.cli("resume")["data"]
        review = self.task(recovered, "review")
        self.assertEqual(review["receipt"]["effects"], "unknown")
        self.assertEqual(review["next_action"], "reconcile_existing_component")
        self.assertEqual(review["attempts"], 1)
        self.assertEqual(recovered["handoffs_used"], 3)
        self.assertEqual(self.cli("resume")["data"], recovered)
        self.assertEqual(self.dispatch("review", self.review)["data"], recovered)
        self.assertEqual(self.calls.read_bytes(), trace)

    def test_every_authority_field_checked_before_reading_or_writing_the_request(self):
        status = self.ready()
        original = typed_review.admit

        def changed(h, transaction):
            n = h["native"]
            decision = n["review_authority"]
            self.assertTrue({"profile_sha256", "authority_sha256", "policy_sha256", "wheel_sha256",
                             "launcher_sha256", "config_sha256", "max_model_submissions"} <= decision.keys())
            variants = [(field, decision | {field: "changed"}) for field in decision]
            variants += [("extra", decision | {"other": True}),
                         ("missing", {k: v for k, v in decision.items() if k != "max_cli_reviews"}),
                         ("type", decision | {"max_model_submissions": False})]
            with patch.object(typed_review, "read", side_effect=AssertionError("read before full admission")):
                for field, variant in variants:
                    other = h | {"native": n | {"review_authority": variant}}
                    with self.subTest(field=field), self.assertRaisesRegex(Refusal, "authority"):
                        original(other, transaction)
            self.assertFalse(os.path.exists(os.path.join(n["root"], "request.json")))
            return original(h, transaction)

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            with patch.object(typed_review, "admit", side_effect=changed) as admit:
                final = dispatch(journal, "review", "op-review", status["revision"], self.review)
                admit.assert_called_once()
                self.assertEqual(self.task(final, "review")["state"], "passed")

    def test_input_failure_before_analysis_is_not_sent(self):
        status = self.ready()
        isolation = review_adapter.isolated_call
        reviews = []

        def watch(tool, args, cwd, **kw):
            if "--outcome" in args:
                reviews.append(tuple(args))
            return isolation(tool, args, cwd, **kw)

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            with (patch.object(typed_review, "launch_args", side_effect=OSError("local path detail")) as read,
                  patch.object(review_adapter, "isolated_call", side_effect=watch)):
                held = dispatch(journal, "review", "op-review", status["revision"], self.review)
            read.assert_called_once()
            self.assertEqual(reviews, [])
            self.assertIsNone(journal.operation("capture." + sha("op-review")))
            review = self.task(held, "review")
            self.assertEqual(review["state"], "blocked")
            self.assertEqual(review["receipt"]["effects"], "not_sent")
            self.assertNotIn("local path detail", json.dumps(held))
        trace = self.calls.read_bytes()
        self.assertEqual(self.cli("resume")["data"], held)
        self.assertEqual(self.calls.read_bytes(), trace)

    def test_real_reservation_checks_share_a_write_then_a_fresh_launch_read(self):
        status = self.ready()
        transitions = []
        snapshots = []
        original = review_authority.decision
        freeze = keyed_adapter.review_freeze
        observed_freezes = []

        def check_freeze(journal, tool, fixture):
            self.assertTrue(journal.db.in_transaction)
            before = journal.db.total_changes, tuple(transitions)
            result = freeze(journal, tool, fixture)
            self.assertEqual((journal.db.total_changes, tuple(transitions)), before)
            observed_freezes.append((tuple(transitions), result))
            return result

        def boundary(statement):
            first = statement.split(maxsplit=1)[0]
            if first in {"BEGIN", "COMMIT", "ROLLBACK"}:
                transitions.append(statement)

        def observe(h, journal, tool, settings):
            current = original(h, journal, tool, settings)
            snapshots.append((h["dispatch"], tuple(transitions), current))
            return current

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            journal.db.set_trace_callback(boundary)
            with (patch.object(review_authority, "decision", side_effect=observe),
                  patch.object(keyed_adapter, "review_freeze", side_effect=check_freeze)):
                final = dispatch(journal, "review", "op-review", status["revision"], self.review)
            self.assertEqual(self.task(final, "review")["state"], "passed")
            h = journal.operation("op-review", kind="dispatch.v1")
            n = h["native"]
            self.assertFalse(journal.db.in_transaction)
            with self.assertRaisesRegex(Refusal, "snapshot"):
                original(h, journal, n["tool"], n["settings"])
        first, second, launch = snapshots
        self.assertEqual(first, second)
        self.assertEqual(first[0], "not_performed")
        self.assertEqual(first[1][-1], "BEGIN IMMEDIATE")
        self.assertEqual(launch[0], "intent_committed")
        self.assertEqual(launch[1][:len(first[1]) + 1], (*first[1], "COMMIT"))
        self.assertEqual(launch[1][-1], "BEGIN")
        self.assertEqual(launch[2], n["review_authority"])
        self.assertEqual(launch[2], first[2])
        self.assertEqual(observed_freezes, [(first[1], n["code_freeze_sha256"]),
                                            (launch[1], n["code_freeze_sha256"])])

    def test_changed_keyed_freeze_after_authority_check_prevents_analysis(self):
        status = self.ready()
        original = review_adapter.launch
        freeze = keyed_adapter.review_freeze

        def swap(handoff, journal):
            def other(*args):
                actual = freeze(*args)
                self.assertEqual(actual, handoff["native"]["code_freeze_sha256"])
                return sha(["different", actual])

            with (patch.object(keyed_adapter, "review_freeze", side_effect=other) as read,
                  patch.object(review_adapter, "isolated_call") as invoke):
                with self.assertRaisesRegex(ReviewWithheld, "Code freeze") as withheld:
                    original(handoff, journal)
                read.assert_called_once()
                invoke.assert_not_called()
            raise withheld.exception

        with closing(Journal(self.db)) as journal, patch.dict(os.environ, self.env):
            with patch.object(review_adapter, "launch", side_effect=swap) as launch:
                held = dispatch(journal, "review", "op-review", status["revision"], self.review)
            launch.assert_called_once()
            review = self.task(held, "review")
            self.assertEqual(review["receipt"]["effects"], "not_sent")
            self.assertEqual(review["state"], "blocked")
            self.assertIsNone(journal.operation("capture." + sha("op-review")))
        before = self.calls.read_bytes()
        self.assertEqual(self.cli("resume")["data"], held)
        self.assertEqual(self.calls.read_bytes(), before)
