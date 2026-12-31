"""The installed transports and child boundary are exercised without live calls."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from manager_sensei.core import Refusal
from manager_sensei.planner_contracts import resolve_stage_routes
from manager_sensei.planner_transport import HttpStageTransport
from manager_sensei.rehearsal_routing import RehearsalCoder, resolve_rehearsal_routes, review_cli_route_args

ROOT = Path(__file__).resolve().parents[1]


def _module(relative: str):
    spec = importlib.util.spec_from_file_location(Path(relative).stem, ROOT / relative)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # Rehearsal scripts add their checkout to sys.path. Keep that local to
    # the import so installed qualification still sees only the tested wheel.
    with patch.object(sys, "path", sys.path.copy()):
        spec.loader.exec_module(module)
    return module


def _offline_rehearsal(stack, module):
    from types import SimpleNamespace

    route = SimpleNamespace(provider="fixture", model="fixture", stage="stage2-coder",
                            run_max_calls=None, max_calls=None, max_retries=None)
    run = SimpleNamespace(plan=SimpleNamespace(routes=SimpleNamespace(coder=route, review=route)),
                          coder=SimpleNamespace(attempts=[]), review=None, redact=lambda x: x, receipt=dict)
    stack.enter_context(patch.object(module, "LiveRehearsal", return_value=run))
    stack.enter_context(patch.object(module.shutil, "which", return_value="fixture"))
    blocked = stack.enter_context(patch("subprocess.run", side_effect=AssertionError("unexpected child")))
    send = stack.enter_context(patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected send")))
    return blocked, send


class RehearsalRoutingTests(unittest.TestCase):
    def test_fresh_graph_budget_holds_both_reports_before_any_dispatch(self):
        from contextlib import ExitStack

        for script, field in (("examples/notes-rehearsal/stage2_driver.py", "stage2_status"),
                              ("examples/pilot-106/run_pilot_106.py", "pilot_status")):
            with self.subTest(script=script), ExitStack() as stack:
                module = _module(script)
                blocked, send = _offline_rehearsal(stack, module)
                if field == "pilot_status":
                    stack.enter_context(patch.object(module, "_check_live_prerequisites", return_value=(True, [], {})))
                    entry, options = module.run_pilot, {"live": True}
                else:
                    entry, options = module.run_stage_2_live, {"live_llm": True, "manager_cmd": ["fixture"]}
                report, code = entry(work_dir=None, max_provider_calls=4, **options)
                self.assertEqual((report[field], code), ("held", 3), report.get("error"))
                self.assertEqual(report["error_code"], "budget_exceeded")
                self.assertIn("5 required", report["error"])
                self.assertEqual(report["metrics"]["provider_calls"], 0)
                self.assertEqual(report["metrics"]["child_launches"], 0)
                self.assertFalse(report["delivery_authorized"])
                self.assertNotIn("children_with_unknown_usage", report)
                prior = module.ProviderBudget(max_calls=4)
                prior.consume("review", "R1")
                prior.record_child(None)
                with patch.object(module, "ProviderBudget", return_value=prior):
                    held, code = entry(work_dir=None, max_provider_calls=4, **options)
                self.assertEqual((held[field], code, held["children_with_unknown_usage"]), ("held", 3, 1))
                self.assertEqual(held["metrics"]["child_upstream_calls"], [None])
                self.assertIsNone(held["metrics"]["upstream_calls"])
                blocked.assert_not_called()
                send.assert_not_called()

    def test_round_limits_and_reconciliation_hold_preserve_review_evidence(self):
        from manager_sensei.rehearsal_limits import ProviderBudget, read_review
        from test_native_receipt_adapters import _review_outcome, _review_result

        routes = resolve_rehearsal_routes("pilot-106-coder", ROOT, env={
            "OLLAMA_API_KEY": "symbolic", "SENSEI_MANAGER_MAX_CALLS": "10",
            "SENSEI_MANAGER_PILOT_106_CODER_MAX_RETRIES": "0", "SENSEI_REVIEW_PRIMARY_MAX_CALLS": "3",
        })
        budget = ProviderBudget(max_calls=16)
        budget.configure(routes.coder, routes.review, story_rounds=2, integrated_reworks=1)
        budget.reserve_story(later_stories=1)
        self.assertEqual(budget.max_calls, 10)
        self.assertEqual(budget.review_budget(routes.review)["max_calls"], 1)
        graph = budget.metrics([])["rehearsal_graph"]
        self.assertEqual((graph["story_rounds"], graph["integrated_reworks"], graph["coder_attempts_per_round"]),
                         (2, 1, 1))
        self.assertEqual(graph["max_dispatches_before_limits"], 14)
        budget.consume("review", "review-1")
        outcome = _review_outcome() | {"provider_calls": 11}
        with tempfile.TemporaryDirectory() as td:
            result_path = Path(td) / "result"
            outcome_path = Path(td) / "outcome"
            result_path.write_text(json.dumps(_review_result()))
            outcome_path.write_text(json.dumps(outcome))
            request = {
                "request_id": "review-1",
                "candidate": {"base_sha": outcome["base_sha"], "head_sha": outcome["head_sha"], "diff_sha256": "c" * 64},
                "inventory": {"paths": ["src/app.py"], "hunks": [{"path": "src/app.py", "index": 0}]},
            }
            with self.assertRaisesRegex(Refusal, "exceeded") as caught:
                read_review(request, result=result_path, outcome=outcome_path, exit_code=0, budget=budget, redact=str)
            broken = ProviderBudget()
            broken.consume("review", "review-1")
            refusal = Refusal("internal_budget_state", "ledger mismatch", 3)
            with patch.object(broken, "check_settled_usage", side_effect=refusal), self.assertRaises(Refusal) as bad:
                read_review(request, result=result_path, outcome=outcome_path, exit_code=0, budget=broken, redact=str)
            self.assertEqual(bad.exception.code, "internal_budget_state")
            self.assertEqual(bad.exception.review_evidence, broken.review_history[0])
            self.assertEqual(bad.exception.review_evidence["usage_status"], "reported")
        self.assertEqual(budget.review_history[0]["upstream_calls"], 11)
        self.assertEqual(caught.exception.code, "budget_exceeded")
        self.assertEqual(caught.exception.review_evidence, budget.metrics([])["review_history"][0])
        self.assertEqual(caught.exception.review_evidence["allowance"], 1)
        self.assertEqual(caught.exception.review_evidence["usage_status"], "exceeded")
        self.assertIn("reasons", caught.exception.review_evidence)
        self.assertEqual(budget.remaining, 0)

    def test_exact_story_boundary_keeps_next_story_and_combined_review(self):
        from manager_sensei.rehearsal_limits import ProviderBudget

        budget = ProviderBudget(max_calls=5)
        # A rework that cannot fit must leave all five slots available.
        budget.reserve_story(later_stories=1, later_coders=1)
        with self.assertRaisesRegex(Refusal, "Insufficient"):
            budget.require_coder_capacity(2)
        self.assertEqual((budget.used, budget.remaining), (0, 5))
        for index, later in enumerate((1, 0), start=1):
            budget.reserve_story(later_stories=later)
            budget.consume("code", f"S{index}")
            self.assertEqual(budget.review_budget(None)["max_calls"], 1)
            budget.consume("review", f"R{index}", review_allowance=1)
            budget.record_child({"provider_calls": 1})
            budget.check_settled_usage()
            self.assertEqual((budget.future_code, budget.future_review), (later, later + 1))
            self.assertEqual(budget.remaining, later * 2 + 1)
            with self.assertRaisesRegex(Refusal, "Insufficient"):
                budget.require_coder_capacity(1)
        budget.consume("review", "combined")
        budget.record_child({"provider_calls": 1})
        budget.check_settled_usage()
        self.assertEqual((budget.used, budget.remaining), (5, 0))

    def test_review_accounting_rejects_missing_duplicate_and_misaligned_launches(self):
        from manager_sensei.rehearsal_limits import ProviderBudget

        budget = ProviderBudget()
        with self.assertRaises(Refusal) as missing:
            budget.record_child({"provider_calls": 1})
        self.assertEqual(missing.exception.code, "internal_budget_state")
        budget.consume("review", "R1")
        with self.assertRaises(Refusal) as overlap:
            budget.consume("review", "R2")
        self.assertEqual(overlap.exception.code, "internal_budget_state")
        self.assertEqual(budget.used, 1)
        budget.record_child({})
        with self.assertRaises(Refusal) as duplicate:
            budget.record_child({"provider_calls": 1})
        self.assertEqual(duplicate.exception.code, "internal_budget_state")
        self.assertEqual(budget.child_usage, [None])
        self.assertEqual(budget.hold_details(), {"children_with_unknown_usage": 1})
        budget.child_allowances.clear()
        with self.assertRaises(Refusal) as misaligned:
            budget.check_settled_usage()
        self.assertEqual(misaligned.exception.code, "internal_budget_state")

    def test_child_overrun_holds_even_when_manager_and_role_have_spare_capacity(self):
        from manager_sensei.rehearsal_limits import ProviderBudget

        budget = ProviderBudget(max_calls=10)
        budget.role_limits["review"] = 3
        budget.reserve_story(later_stories=1)
        self.assertEqual(budget.review_budget(None)["max_calls"], 1)
        budget.consume("review", "R1")
        budget.record_child({"provider_calls": 2})
        self.assertEqual(budget.remaining, 8)
        with self.assertRaisesRegex(Refusal, "exceeded"):
            budget.check_settled_usage()
        self.assertEqual(budget.metrics([])["child_allowances"], [1])

        # A within-limit multi-call report still consumes the role's share.
        budget = ProviderBudget(max_calls=10)
        budget.role_limits["review"] = 3
        budget.consume("review", "R1")
        budget.record_child({"provider_calls": 2})
        budget.check_settled_usage()
        self.assertEqual(budget.review_budget(None)["max_calls"], 1)
        budget.consume("review", "R2")
        budget.record_child({"provider_calls": 1})
        budget.check_settled_usage()
        with self.assertRaisesRegex(Refusal, "Insufficient"):
            budget.consume("review", "R3")
        self.assertEqual(budget.metrics([])["child_launches"], 2)

    def test_timeout_holds_and_reconciles_review_artifacts_in_both_drivers(self):
        import hashlib
        import subprocess
        from types import SimpleNamespace
        from test_native_receipt_adapters import _review_outcome, _review_result
        from test_pilot_106 import _test_review_binding

        diff = b"deterministic patch"
        digest = hashlib.sha256(diff).hexdigest()
        inventory = {"diff_sha256": digest, "paths": ["src/app.py"], "hunks": [{"path": "src/app.py", "index": 0}]}
        candidate = _review_outcome() | {"provider_calls": 2}
        outcome = json.dumps(candidate).encode()
        comment = {"path": "src/app.py", "line": 4, "severity": "high", "body": "inspect synthetic-review now"}
        complete = json.dumps(_review_result(comments=[comment, comment])).encode()
        for script, entry in (("examples/notes-rehearsal/stage2_driver.py", "_build_and_validate_review"),
                              ("examples/pilot-106/run_pilot_106.py", "_run_review")):
            module = _module(script)
            for raw, status in ((b'{"summary":"incomplete data', "invalid_json"),
                                (json.dumps(_review_result(comments=[])).encode(), "parsed"), (complete, "parsed")):
                with self.subTest(script=script, status=status), tempfile.TemporaryDirectory() as td:
                    budget = module.ProviderBudget()

                    def child(cmd, **kwargs):
                        if "--output" in cmd:
                            Path(cmd[cmd.index("--output") + 1]).write_bytes(raw)
                            Path(cmd[cmd.index("--outcome") + 1]).write_bytes(outcome)
                            raise subprocess.TimeoutExpired(cmd, 1)
                        return SimpleNamespace(returncode=0, stdout=json.dumps({"inventory": inventory}), stderr="")

                    with patch.object(module, "_git", return_value=diff), patch.object(module, "_run_cmd", side_effect=child):
                        with self.assertRaises(Refusal) as caught:
                            getattr(module, entry)(
                                review_bin="review-sensei", repo=Path(td), base_sha=candidate["base_sha"],
                                head_sha=candidate["head_sha"], diff_sha256=digest, policy_sha256="a" * 64,
                                work_dir=Path(td), review_id="R-S1", live_llm=True,
                                review=_test_review_binding("m"), budget=budget,
                            )
                    self.assertEqual(caught.exception.code, "review_timeout")
                    self.assertEqual(budget.metrics([])["child_upstream_calls"], [2])
                    [row] = budget.review_history
                    self.assertEqual(caught.exception.review_evidence, row)
                    self.assertEqual(row["verdict"], "incomplete")
                    self.assertFalse(row["coverage_complete"])
                    self.assertTrue(row["timed_out"])
                    self.assertIsNone(row["exit_code"])
                    self.assertEqual(row["result_artifact"]["status"], status)
                    self.assertEqual(row["result_sha256"], hashlib.sha256(raw).hexdigest())
                    self.assertEqual(row["outcome_sha256"], hashlib.sha256(outcome).hexdigest())
                    self.assertNotIn("incomplete data", json.dumps(row))
                    self.assertNotIn("synthetic-review", json.dumps(row))
                    count = 2 if raw == complete else 0
                    self.assertEqual(len(row["blocking_feedback"]), count)
                    self.assertEqual(row["feedback_coverage"]["total"], count)
                    self.assertEqual(len(set(row["feedback_coverage"]["ids"])), count)
                    if count:
                        self.assertIn("src/app.py:4 [high] inspect", row["blocking_feedback"][0])
                        self.assertIn("now", row["blocking_feedback"][0])

    def test_each_review_launch_requires_its_own_result_and_outcome(self):
        from types import SimpleNamespace
        from test_native_receipt_adapters import _review_outcome, _review_result
        from test_pilot_106 import _test_review_binding

        for script, entry in (("examples/notes-rehearsal/stage2_driver.py", "_build_and_validate_review"),
                              ("examples/pilot-106/run_pilot_106.py", "_run_review")):
            with self.subTest(script=script), tempfile.TemporaryDirectory() as td:
                module = _module(script)
                diff = b"deterministic patch"
                digest = module._sha256_bytes(diff)
                inventory = {"diff_sha256": digest, "paths": ["src/app.py"], "hunks": [{"path": "src/app.py", "index": 0}]}
                candidate = _review_outcome() | {"provider_calls": 1}
                launches = []

                def child(cmd, **kwargs):
                    if "--output" in cmd:
                        result, outcome = (Path(cmd[cmd.index(flag) + 1]) for flag in ("--output", "--outcome"))
                        launches.append((result, outcome))
                        if len(launches) in (1, 2):
                            result.write_text(json.dumps(_review_result(comments=[])))
                        if len(launches) in (1, 3):
                            outcome.write_text(json.dumps(candidate))
                        if len(launches) in (5, 6):
                            field = "head_sha" if len(launches) == 5 else "base_sha"
                            result.write_text(json.dumps(_review_result(comments=[])))
                            outcome.write_text(json.dumps(candidate | {field: "e" * 40}))
                    return SimpleNamespace(returncode=0, stdout=json.dumps({"inventory": inventory}), stderr="")

                budget = module.ProviderBudget()
                with patch.object(module, "_git", return_value=diff), patch.object(module, "_run_cmd", side_effect=child):
                    for verdict in ("approved", "incomplete", "incomplete", "incomplete", "incomplete", "incomplete"):
                        review = getattr(module, entry)(
                            review_bin="review-sensei", repo=Path(td), base_sha=candidate["base_sha"],
                            head_sha=candidate["head_sha"], diff_sha256=digest, policy_sha256="a" * 64,
                            work_dir=Path(td), review_id="R-S1", live_llm=True,
                            review=_test_review_binding("m"), budget=budget,
                        )
                        self.assertEqual(review["verdict"], verdict)
                self.assertEqual(len({p for pair in launches for p in pair}), 12)
                self.assertEqual(budget.metrics([])["child_upstream_calls"], [1, None, 1, None, 1, 1])
                self.assertIn("subject_mismatch_candidate_commit", budget.review_history[-2]["reasons"])
                self.assertIn("subject_mismatch_base_commit", budget.review_history[-1]["reasons"])

    def test_review_history_distinguishes_missing_partial_and_complete_file_bytes(self):
        import hashlib
        from manager_sensei.rehearsal_limits import ProviderBudget, read_review, review_output_paths
        from test_native_receipt_adapters import _review_outcome, _review_result

        candidate = _review_outcome()
        budget = ProviderBudget()
        request = {
            "request_id": "R1",
            "candidate": {"base_sha": candidate["base_sha"], "head_sha": candidate["head_sha"],
                          "diff_sha256": "c" * 64},
            "inventory": {"paths": ["src/app.py"], "hunks": [{"path": "src/app.py", "index": 0}]},
        }
        good = json.dumps(_review_result(comments=[]), indent=2).encode()
        outcome = json.dumps(candidate, indent=2).encode()
        with tempfile.TemporaryDirectory() as td:
            for raw, status in ((None, "missing"), (b'{"value":"private-fragment', "invalid_json"),
                                (b"[]", "not_object"), (good, "parsed")):
                result_path, outcome_path = review_output_paths(Path(td), "R1")
                if raw is not None:
                    result_path.write_bytes(raw)
                outcome_path.write_bytes(outcome)
                budget.consume("review", "R1")
                receipt, *_ = read_review(request, result=result_path, outcome=outcome_path,
                                          exit_code=0, budget=budget, redact=str)
                history = budget.review_history[-1]
                self.assertEqual(history["result_artifact"]["status"], status)
                self.assertEqual(history["result_artifact"]["name"], result_path.name)
                self.assertEqual(history["outcome_artifact"]["name"], outcome_path.name)
                self.assertEqual(history["outcome_artifact"]["status"], "parsed")
                self.assertEqual(history["outcome_sha256"], hashlib.sha256(outcome).hexdigest())
                self.assertEqual(history["result_sha256"], hashlib.sha256(raw).hexdigest() if raw is not None else None)
                self.assertNotIn("private-fragment", json.dumps(history))
                self.assertEqual(receipt["verdict"], "approved" if status == "parsed" else "incomplete")

    def test_review_files_have_independent_parse_limits_and_full_byte_identity(self):
        import hashlib
        from manager_sensei.core import MAX_BYTES
        from manager_sensei.rehearsal_limits import ProviderBudget, read_review, review_output_paths
        from test_native_receipt_adapters import _review_outcome, _review_result

        candidate = _review_outcome() | {"provider_calls": 2}
        request = {
            "request_id": "R1",
            "candidate": {"base_sha": candidate["base_sha"], "head_sha": candidate["head_sha"],
                          "diff_sha256": "c" * 64},
            "inventory": {"paths": ["src/app.py"], "hunks": [{"path": "src/app.py", "index": 0}]},
        }
        with tempfile.TemporaryDirectory() as td, patch(
            "manager_sensei.rehearsal_limits.MAX_REVIEW_HASH_BYTES", MAX_BYTES + 1,
        ):
            for oversized, excess in ((None, 0), ("result", 1), ("outcome", 1), ("result", 2), ("outcome", 2)):
                with self.subTest(oversized=oversized, excess=excess):
                    budget = ProviderBudget()
                    budget.consume("review", "R1")
                    paths = review_output_paths(Path(td), "R1")
                    files = {}
                    for label, path, doc in zip(("result", "outcome"), paths,
                                                (_review_result(comments=[]), candidate)):
                        # Even the prefix is a complete, valid JSON document.
                        raw = json.dumps(doc).encode().ljust(MAX_BYTES + (excess if label == oversized else 0), b" ")
                        files[label] = raw
                        path.write_bytes(raw)
                    with patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded read")):
                        receipt, *_ = read_review(request, result=paths[0], outcome=paths[1], exit_code=0,
                                                  budget=budget, redact=str)
                    history = budget.review_history[-1]
                    for label, raw in files.items():
                        item = history[label + "_artifact"]
                        self.assertEqual(item["status"], "oversized" if label == oversized else "parsed")
                        self.assertEqual(item["parse_limit_bytes"], MAX_BYTES)
                        if len(raw) > MAX_BYTES + 1:
                            self.assertIsNone(item["sha256"])
                            self.assertIsNone(item["bytes"])
                            self.assertIsNone(history[label + "_sha256"])
                            self.assertEqual(item["hash_limit_bytes"], MAX_BYTES + 1)
                            self.assertEqual(item["bytes_at_least"], MAX_BYTES + 2)
                        else:
                            self.assertEqual(item["bytes"], len(raw))
                            self.assertEqual(item["sha256"], hashlib.sha256(raw).hexdigest())
                    self.assertEqual(history["upstream_calls"], None if oversized == "outcome" else 2)
                    self.assertEqual(history["usage_status"], "unknown" if oversized == "outcome" else "reported")
                    self.assertEqual(receipt["verdict"], "incomplete" if oversized else "approved")
                    self.assertEqual(receipt["coverage_complete"], not oversized)

    def test_review_hashing_bounds_known_size_and_growth_after_open(self):
        from types import SimpleNamespace
        from manager_sensei import rehearsal_limits as limits

        with tempfile.TemporaryDirectory() as td, patch.object(limits, "MAX_REVIEW_HASH_BYTES", 73):
            path = Path(td) / "child-result.json"
            path.write_bytes(b"{}".ljust(1024))
            for advertised, expected_read in ((1024, 0), (12, 74)):
                with (
                    self.subTest(advertised=advertised),
                    path.open("rb", buffering=0) as stream,
                    patch.object(Path, "open", return_value=stream),
                    patch("os.fstat", return_value=SimpleNamespace(st_size=advertised)),
                    patch.object(stream, "read", wraps=stream.read) as read,
                ):
                    doc, artifact = limits._read_object(path)
                    self.assertIsNone(doc)
                    self.assertEqual(artifact["status"], "oversized")
                    self.assertIsNone(artifact["sha256"])
                    self.assertEqual(sum(call.args[0] for call in read.call_args_list), expected_read)

    def test_child_usage_is_not_inferred_from_launch_counts(self):
        for script in ("examples/notes-rehearsal/stage2_driver.py", "examples/pilot-106/run_pilot_106.py"):
            with self.subTest(script=script):
                budget = _module(script).ProviderBudget(max_calls=8)
                budget.consume("code", "direct")
                budget.consume("review", "review-1")
                budget.record_child({"provider_calls": 3})
                self.assertEqual(budget.remaining, 4)
                self.assertEqual(budget.review_budget(None)["max_calls"], 4)
                budget.consume("review", "review-2")
                budget.record_child({})
                metrics = budget.metrics([{"response_bytes": 47}])
                self.assertEqual(metrics["provider_calls"], 3)
                self.assertEqual(metrics["direct_attempts"], 1)
                self.assertEqual(metrics["child_launches"], 2)
                self.assertEqual(metrics["known_upstream_calls"], 4)
                self.assertEqual(metrics["children_with_unknown_usage"], 1)
                self.assertIsNone(metrics["upstream_calls"])
                with self.assertRaisesRegex(Refusal, "Insufficient"):
                    budget.reserve_story(later_stories=1)
                self.assertEqual(budget.used, 3)

    def test_stage2_requires_real_coverage_and_allows_explicit_zero_findings(self):
        from types import SimpleNamespace
        from test_native_receipt_adapters import _review_outcome, _review_result
        from test_pilot_106 import _test_review_binding

        stage = _module("examples/notes-rehearsal/stage2_driver.py")
        diff = b"deterministic patch"
        digest = stage._sha256_bytes(diff)
        inventory = {"diff_sha256": digest, "paths": ["src/app.py"], "hunks": [{"path": "src/app.py", "index": 0}]}
        candidate = _review_outcome()
        body = "a" * 800 + " final condition"
        blockers = [{"path": "src/app.py", "line": i, "severity": "high", "body": body} for i in range(12)]
        for document, verdict in (
            (_review_result(comments=[]), "approved"),
            (_review_result(comments=blockers), "changes_requested"),
            (_review_result(include_coverage=False), "incomplete"),
            (_review_result(fully_reviewed=False), "incomplete"),
            (_review_result() | {"comments": None}, "incomplete"),
            (None, "incomplete"),
        ):
            with self.subTest(verdict=verdict), tempfile.TemporaryDirectory() as td:
                def child(cmd, **kwargs):
                    if "--output" in cmd:
                        if document is not None:
                            Path(cmd[cmd.index("--output") + 1]).write_text(json.dumps(document))
                        Path(cmd[cmd.index("--outcome") + 1]).write_text(json.dumps(candidate | {"provider_calls": 2}))
                    return SimpleNamespace(returncode=0, stdout=json.dumps({"inventory": inventory}), stderr="")

                budget = stage.ProviderBudget()
                with patch.object(stage, "_git", return_value=diff), patch.object(stage, "_run_cmd", side_effect=child):
                    review = stage._build_and_validate_review(
                        review_bin="review-sensei", repo=Path(td), base_sha=candidate["base_sha"],
                        head_sha=candidate["head_sha"], diff_sha256=digest, policy_sha256="a" * 64,
                        work_dir=Path(td), review_id="R-S1", live_llm=True,
                        review=_test_review_binding("m"), budget=budget,
                    )
                self.assertEqual(review["verdict"], verdict)
                self.assertEqual(budget.metrics([])["upstream_calls"], 2)
                if verdict == "changes_requested":
                    self.assertEqual(review["feedback_coverage"]["total"], 12)
                    self.assertIn("final condition", review["blocking_feedback"][-1])

    def test_stage2_exhausted_story_holds_before_combined_review_or_delivery_qa(self):
        from contextlib import ExitStack
        from types import SimpleNamespace

        stage = _module("examples/notes-rehearsal/stage2_driver.py")
        child = SimpleNamespace(returncode=0, stdout='{"data":{"observed_postimages":[]}}')
        with ExitStack() as stack:
            blocked, send = _offline_rehearsal(stack, stage)
            stack.enter_context(patch.object(stage, "_git", side_effect=lambda *a, **kw:
                                             b"diff" if kw.get("binary") else "rev"))
            stack.enter_context(patch.object(stage, "_run_cmd", return_value=child))
            stack.enter_context(patch.object(stage, "_find_notes_service_fixtures", return_value=ROOT))
            stack.enter_context(patch.object(stage, "_build_oci_archives", return_value=("app", "a", "ds", "b")))
            qa = stack.enter_context(patch.object(stage, "_run_real_docker_playwright_case",
                                                  return_value={"verdict": "failed", "cleanup_status": "clean"}))
            stack.enter_context(patch.object(stage, "_implement_story_files", return_value=({}, "fixture", [])))
            stack.enter_context(patch.object(stage, "_run_dev_check_s1", return_value=(True, "fixture")))
            review = stack.enter_context(patch.object(stage, "_build_and_validate_review", return_value={
                "review_id": "R-S1", "verdict": "changes_requested", "blocking_feedback": ["fix storage"],
                "exit_code": 0,
            }))
            report, code = stage.run_stage_2_live(work_dir=None, manager_cmd=["fixture"],
                                                  max_story_rounds=1, live_llm=True)
        self.assertEqual((code, report["stage2_status"], report.get("error_code")),
                         (3, "held", "unsettled_review"), report.get("error"))
        self.assertFalse(report["delivery_authorized"])
        self.assertEqual(report["unsettled_candidate"], {
            "story_id": "S1", "round": 1, "commit": "rev", "verdict": "changes_requested",
            "settled_state": "unsettled_review_not_approved",
        })
        review.assert_called_once()
        self.assertEqual(review.call_args.kwargs["review_id"], "R-S1")
        qa.assert_called_once()
        self.assertEqual(qa.call_args.kwargs["stage"], "baseline")
        blocked.assert_not_called()
        send.assert_not_called()

    def test_stage2_repair_includes_failed_candidate_and_full_check_diagnostic(self):
        from test_planner_orchestrator import ScriptedTransport

        stage = _module("examples/notes-rehearsal/stage2_driver.py")
        routes = resolve_rehearsal_routes("stage2-coder", ROOT, env={"OLLAMA_API_KEY": "symbolic"})
        target = "src/storage/sqlite_store.py"
        tx = ScriptedTransport([{target: "failed_candidate = 1"}, {target: "fixed = 1"}])
        coder = RehearsalCoder(routes.coder, tx)
        budget = stage.ProviderBudget(max_calls=6)
        budget.configure(routes.coder, routes.review)
        budget.reserve_story(later_stories=1)
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src/storage").mkdir(parents=True)
            (repo / "src/storage/store.py").write_text("class NoteStore: pass")
            diagnostic = "analysis " * 240 + " REQUIRED_TAIL"
            with patch.object(stage, "_run_dev_check_s1", side_effect=[(False, diagnostic), (True, "")]):
                files, _, attempts = stage._implement_story_files(
                    story_id="S1", repo=repo, allowed_paths=[target], live_llm=True,
                    coder=coder, budget=budget, notes_app=None,
                )
            self.assertEqual((repo / target).read_text(), files[target])
        prompt = tx.calls[-1]["messages"][1]["content"]
        self.assertIn("REQUIRED_TAIL", prompt)
        self.assertIn("failed_candidate", prompt)
        self.assertEqual(attempts[0]["candidate_sha256"], attempts[1]["previous_candidate_sha256"])
        self.assertEqual([a["ok"] for a in attempts], [False, True])
        self.assertEqual(budget.remaining, 4)

    def test_coder_holds_on_length_even_if_json_parses_and_reports_wire_usage(self):
        env = {"SENSEI_MANAGER_PROVIDER": "cloud-ollama", "SENSEI_MANAGER_MODEL": "code-fixture",
               "OLLAMA_API_KEY": "symbolic-ollama"}
        routes = resolve_rehearsal_routes("stage2-coder", ROOT, env=env)
        coder = RehearsalCoder(routes.coder, HttpStageTransport(env=env))
        reply = b'{"message":{"content":"{}"},"done_reason":"length","eval_count":50}'
        with patch("urllib.request.OpenerDirector.open", return_value=io.BytesIO(reply)) as send, self.assertRaises(Refusal):
            coder.call(system_prompt="Return files", user_prompt="Fix", before_send=lambda: None, label="one")
        send.assert_called_once()
        attempt, = coder.attempts
        self.assertEqual(attempt["finish_reason"], "length")
        self.assertEqual(attempt["response_bytes"], len(reply))
        self.assertEqual(attempt["usage"]["completion_tokens"], 50)
        self.assertEqual(attempt["status"], "failed")

    def test_final_presend_deadline_refunds_only_the_unsent_coder_charge(self):
        from manager_sensei import planner_transport
        from manager_sensei.rehearsal_limits import ProviderBudget
        from test_sensei_core_3 import OfflinePrivacy

        env = {"SENSEI_MANAGER_PROVIDER": "cloud-ollama", "SENSEI_MANAGER_MODEL": "code-fixture",
               "OLLAMA_API_KEY": "symbolic-ollama"}
        route = resolve_rehearsal_routes("stage2-coder", ROOT, env=env).coder
        check_wire = planner_transport.check_wire

        for expires_before_send in (True, False):
            with self.subTest(expires_before_send=expires_before_send):
                now = 0.0
                budget = ProviderBudget()
                budget.consume("code", "earlier-coder")
                opener = Mock()
                opener.open.side_effect = TimeoutError("synthetic uncertain write")

                def verify_wire(*args, **kwargs):
                    nonlocal now
                    self.assertEqual(budget.used, 2)
                    check_wire(*args, **kwargs)
                    if expires_before_send:
                        now = route.timeout_seconds + 1

                with (OfflinePrivacy().scope(),
                      patch("time.monotonic", side_effect=lambda: now),
                      patch.object(planner_transport, "check_wire", side_effect=verify_wire) as check,
                      patch.object(planner_transport.urllib.request, "build_opener", return_value=opener)):
                    coder = RehearsalCoder(route, HttpStageTransport(env=env))
                    original_session = coder.sanitizer
                    with self.assertRaises(Refusal) as held:
                        coder.generate_files(
                            label="deadline-fixture", feedback=["Synthetic finding"], budget=budget,
                            default_retries=1, render=lambda *_: ("Plan a patch.", "Synthetic input."),
                            decode=json.loads,
                        )
                check.assert_called_once()
                if expires_before_send:
                    self.assertIs(type(held.exception), planner_transport._DeadlineBeforeSend)
                    opener.open.assert_not_called()
                    self.assertEqual((budget.used, budget.hold["dispatches"], coder.attempts), (1, 0, []))
                    self.assertIs(coder.sanitizer, original_session)
                else:
                    self.assertEqual(held.exception.code, "provider_transport_error")
                    opener.open.assert_called_once()
                    self.assertEqual((budget.used, budget.hold["dispatches"]), (2, 1))
                    attempt, = coder.attempts
                    self.assertEqual((attempt["status"], attempt["error_code"]),
                                     ("failed", "provider_transport_error"))

    def test_coder_sizing_only_commits_the_exact_dispatched_packet(self):
        from manager_sensei.core import canonical, sha
        from manager_sensei.planner_transport import _build_request_body
        from manager_sensei.rehearsal_limits import ProviderBudget
        from test_planner_orchestrator import ScriptedTransport

        class StatefulSession:
            def __init__(self):
                self.count = 0

            def sanitize_outbound_packet(self, *, system_prompt, envelope, **kwargs):
                self.count += 1
                prompt = f"pass-{self.count} " + envelope["user_prompt"]
                return {"system_prompt": system_prompt, "envelope": {"user_prompt": prompt}}, {"pass": self.count}

        route = resolve_rehearsal_routes("stage2-coder", ROOT, env={"OLLAMA_API_KEY": "symbolic"}).coder
        tx = ScriptedTransport([{"f": "first"}, {"f": "second"}])
        coder = RehearsalCoder(route, tx)
        coder.sanitizer = StatefulSession()
        render = Mock(side_effect=lambda items, prev: ("Files", " ".join(items)))
        options = dict(label="story", feedback=["A" * 900, "B" * 900], render=render,
                       decode=json.loads, default_retries=1)
        blocked = ProviderBudget(max_calls=1, max_request_bytes=1400, allow_feedback_batches=True)
        with self.assertRaises(Refusal):
            coder.generate_files(budget=blocked, **options)
        self.assertEqual((blocked.used, coder.sanitizer.count, tx.calls), (0, 0, []))
        budget = ProviderBudget(max_calls=2, max_request_bytes=1400, allow_feedback_batches=True)
        _, attempts = coder.generate_files(budget=budget, **options)
        self.assertEqual((budget.used, coder.sanitizer.count), (2, 2))
        for index, (attempt, call) in enumerate(zip(attempts, tx.calls, strict=True), start=1):
            self.assertEqual(attempt["sanitization"], {"pass": index})
            self.assertTrue(call["messages"][1]["content"].startswith(f"pass-{index} "))
            body = _build_request_body(route, call["messages"])
            self.assertEqual((attempt["request_sha256"], attempt["request_bytes"]), (sha(body), len(canonical(body))))
        # A single fitting request is rendered and measured only once.
        render.reset_mock()
        coder = RehearsalCoder(route, ScriptedTransport([{"f": "done"}]))
        coder.generate_files(budget=ProviderBudget(max_calls=1, max_request_bytes=4096), **options)
        render.assert_called_once()

    def test_programming_error_in_decoder_does_not_fund_another_send(self):
        from manager_sensei.rehearsal_limits import ProviderBudget
        from test_planner_orchestrator import ScriptedTransport

        route = resolve_rehearsal_routes("stage2-coder", ROOT, env={"OLLAMA_API_KEY": "symbolic"}).coder
        tx = ScriptedTransport([{"f": "source"}])
        budget = ProviderBudget(max_calls=3)
        with self.assertRaisesRegex(TypeError, "adapter error"):
            RehearsalCoder(route, tx).generate_files(
                label="story", feedback=[], budget=budget, default_retries=2,
                render=lambda items, prior: ("Files", "Replace"), decode=Mock(side_effect=TypeError("adapter error")),
            )
        self.assertEqual((len(tx.calls), budget.used), (1, 1))

    def test_coder_only_repairs_invalid_file_maps_within_existing_attempts(self):
        from manager_sensei.rehearsal_limits import ProviderBudget
        from test_planner_orchestrator import ScriptedTransport

        route = resolve_rehearsal_routes("stage2-coder", ROOT, env={"OLLAMA_API_KEY": "symbolic"}).coder
        for invalid in ([], {}, {"f": 2}):
            with self.subTest(invalid=invalid):
                tx = ScriptedTransport([invalid, {"f": "fixed"}])
                verify = Mock(return_value=(True, ""))
                files, attempts = RehearsalCoder(route, tx).generate_files(
                    label="story", feedback=["whole comment"], budget=ProviderBudget(max_calls=2),
                    default_retries=1, render=lambda items, prior: ("Files", " ".join(items)),
                    decode=json.loads, verify=verify,
                )
                self.assertEqual(files, {"f": "fixed"})
                verify.assert_called_once_with(files)
                self.assertEqual([a["ok"] for a in attempts], [False, True])
                self.assertEqual(attempts[0]["coverage"]["ids"], attempts[1]["coverage"]["ids"])
                self.assertEqual(len(tx.calls), 2)

    def test_whole_finding_batches_bind_prior_files_ids_coverage_and_continuation(self):
        from manager_sensei.rehearsal_limits import ProviderBudget
        from test_planner_orchestrator import ScriptedTransport

        routes = resolve_rehearsal_routes("stage2-coder", ROOT, env={"OLLAMA_API_KEY": "symbolic"})
        feedback = ["α" * 500 + " FIRST_END", "β" * 500 + " SECOND_END"]

        def render(items, previous):
            return "Return complete files", "Replace " + json.dumps(previous) + "\n" + "\n".join(items)

        tx = ScriptedTransport([{"f": "first-file"}, {"f": "second-file"}])
        coder = RehearsalCoder(routes.coder, tx)
        for capacity, allowed, slots, reason in (
            (1500, False, 3, "feedback_continuation_required"),
            (500, True, 3, "feedback_item_too_large"),
            (1500, True, 1, "budget_exceeded"),
        ):
            with self.subTest(reason=reason):
                budget = ProviderBudget(max_calls=slots, max_request_bytes=capacity, allow_feedback_batches=allowed)
                with self.assertRaises(Refusal) as caught:
                    coder.generate_files(label="story", feedback=feedback, budget=budget, default_retries=2,
                                         render=render, decode=json.loads)
                self.assertEqual(caught.exception.code, reason)
                self.assertEqual((budget.used, len(tx.calls)), (0, 0))
                self.assertEqual(budget.hold["continuation"], 0)
                self.assertEqual(budget.hold["total"], 2)
                self.assertEqual(len(budget.hold["pending_ids"]), 2)
                self.assertEqual(budget.hold["dispatches"], 0)

        # A combined review, both story reviews and the later coder must
        # still fit after every batch, even when retries would allow more.
        reserved = ProviderBudget(max_calls=5, max_request_bytes=1500, allow_feedback_batches=True)
        reserved.reserve_story(later_stories=1)
        with self.assertRaises(Refusal) as held:
            coder.generate_files(label="story", feedback=feedback, budget=reserved, default_retries=2,
                                 render=render, decode=json.loads)
        self.assertEqual(held.exception.code, "budget_exceeded")
        self.assertEqual((reserved.remaining, len(tx.calls)), (5, 0))

        # The first candidate changes the available space for the second
        # packet. Only the second finding should still need a candidate.
        growing = ScriptedTransport([{"f": "x" * 1500}])
        partial = ProviderBudget(max_calls=2, max_request_bytes=1500, allow_feedback_batches=True)
        partial_coder = RehearsalCoder(routes.coder, growing)
        with self.assertRaises(Refusal) as held:
            partial_coder.generate_files(label="story", feedback=feedback, budget=partial,
                                         default_retries=2, render=render, decode=json.loads)
        self.assertEqual(held.exception.code, "feedback_item_too_large")
        self.assertEqual((partial.hold["continuation"], partial.hold["dispatches"]), (1, 1))
        self.assertEqual(len(partial.hold["pending_ids"]), 1)
        self.assertEqual(partial.hold["ids"], partial_coder.attempts[0]["coverage"]["ids"])
        self.assertEqual(len(growing.calls), 1)

        budget = ProviderBudget(max_calls=2, max_request_bytes=1500, allow_feedback_batches=True)
        files, attempts = coder.generate_files(label="story", feedback=feedback, budget=budget, default_retries=2,
                                               render=render, decode=json.loads)
        self.assertEqual(files, {"f": "second-file"})
        self.assertEqual(budget.used, 2)
        self.assertIsNone(budget.hold)
        one, two = [c["messages"][1]["content"] for c in tx.calls]
        self.assertIn("FIRST_END", one)
        self.assertNotIn("SECOND_END", one)
        self.assertIn("SECOND_END", two)
        self.assertIn("first-file", two)
        a, b = attempts
        self.assertEqual(a["coverage"]["continuation"], 1)
        self.assertIsNone(b["coverage"]["continuation"])
        self.assertEqual(a["coverage"]["feedback_sha256"], b["coverage"]["feedback_sha256"])
        self.assertNotEqual(a["coverage"]["ids"], b["coverage"]["ids"])
        self.assertEqual(a["candidate_sha256"], b["previous_candidate_sha256"])
        self.assertTrue(all(r["request_bytes"] <= 1500 and r["attempt_sha256"] for r in attempts))

    def test_unsent_refusals_refund_only_the_pending_feedback_batch(self):
        from manager_sensei.outbound_privacy import UnsentPrivacyRefusal
        from manager_sensei.planner_provider import UnsentProviderRefusal
        from manager_sensei.rehearsal_limits import ProviderBudget, feedback_coverage
        from test_planner_orchestrator import ScriptedTransport

        route = resolve_rehearsal_routes("stage2-coder", ROOT, env={"OLLAMA_API_KEY": "symbolic"}).coder
        feedback = ["α" * 500 + " FIRST_END", "β" * 500 + " SECOND_END"]
        coverage = feedback_coverage(feedback)
        accepted_id, pending_id = coverage["ids"]

        def render(items, previous):
            return "Return complete files", "Replace " + json.dumps(previous) + "\n" + "\n".join(items)

        for refusal in (UnsentPrivacyRefusal, UnsentProviderRefusal):
            with self.subTest(refusal=refusal.__name__):
                budget = ProviderBudget(max_calls=4, max_request_bytes=1500, allow_feedback_batches=True)
                budget.consume("code", "earlier round")
                transport = ScriptedTransport([{"f": "first-file"}])
                coder = RehearsalCoder(route, transport)
                send = transport.call

                def refuse_second_batch(*args, **kwargs):
                    if transport.calls:
                        self.assertEqual(budget.by_role, {"code": 3})
                        self.assertEqual(budget.hold["dispatches"], 2)
                        raise refusal()
                    return send(*args, **kwargs)

                with (
                    patch.object(transport, "call", side_effect=refuse_second_batch) as attempt_send,
                    patch.object(budget, "cancel_unsent_coder", wraps=budget.cancel_unsent_coder) as cancel,
                    self.assertRaises(refusal),
                ):
                    coder.generate_files(label="story", feedback=feedback, budget=budget,
                                         default_retries=2, render=render, decode=json.loads)

                self.assertEqual(attempt_send.call_count, 2)
                cancel.assert_called_once_with()
                self.assertEqual((budget.by_role, budget.used, budget.remaining), ({"code": 2}, 2, 2))
                self.assertEqual(budget.hold, coverage | {
                    "ids": [accepted_id], "end": 1, "continuation": 1, "pending_ids": [pending_id], "dispatches": 1,
                })
                self.assertEqual(len(transport.calls), 1)
                retained, = coder.attempts
                self.assertEqual(retained["coverage"]["ids"], [accepted_id])

    def test_example_import_does_not_expose_checkout_to_installed_tests(self):
        isolated = [p for p in sys.path if p != str(ROOT)]
        with patch.object(sys, "path", isolated.copy()):
            _module("examples/notes-rehearsal/stage2_driver.py")
            _module("examples/pilot-106/run_pilot_106.py")
            self.assertEqual(sys.path, isolated)

    def test_economical_defaults_live_only_in_repository_config(self):
        for stage, model in (
            ("stage2-coder", "deepseek-v4.1-flash:1214"),
            ("pilot-106-coder", "deepseek-v4.1-flash:1214"),
        ):
            with self.subTest(stage=stage):
                routes = resolve_rehearsal_routes(stage, ROOT, env={"OLLAMA_API_KEY": "symbolic-fixture"})
                self.assertEqual((routes.coder.provider, routes.coder.model), ("cloud-ollama", model))
                self.assertEqual(dict(routes.coder.route_sources)["model"], ".sensei.yml:llm.tools.manager.default")
                self.assertEqual(routes.review.stage, "primary")
                self.assertEqual(routes.review.model, "deepseek-v4.1-flash:cloud")
                self.assertEqual(dict(routes.review.route_sources)["model"], ".reviewsensei.yml:inference")

    def test_review_timeout_is_validated_before_whole_second_check(self):
        from manager_sensei.rehearsal_routing import plan_rehearsal_routes

        for raw, code in (("not-a-number", "invalid_llm_config"), ("nan", "invalid_llm_config"),
                          ("inf", "invalid_llm_config"), ("1.5", "invalid_route_option")):
            with self.subTest(raw=raw), self.assertRaises(Refusal) as error:
                plan_rehearsal_routes("stage2-coder", ROOT, env={"SENSEI_REVIEW_PRIMARY_TIMEOUT_SECONDS": raw})
            self.assertEqual(error.exception.code, code)

    def test_shared_file_beats_review_native_but_coder_env_does_not_leak(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".reviewsensei.yml").write_text(
                "schema: 1\ninference: {backend: cloud-ollama, model: native-review}\n", encoding="utf-8"
            )
            (root / ".sensei.yml").write_text("""schema: 1
llm:
  default: {provider: cloud-ollama, model: project-global}
  tools:
    review:
      stages:
        primary: {provider: cloud-ollama, model: child-model}
""", encoding="utf-8")
            routes = resolve_rehearsal_routes("stage2-coder", root, env={
                "SENSEI_MANAGER_STAGE2_CODER_PROVIDER": "openai-compatible",
                "SENSEI_MANAGER_STAGE2_CODER_MODEL": "gpt-4.1-mini",
                "OPENAI_API_KEY": "symbolic-openai",
                "OLLAMA_API_KEY": "symbolic-ollama",
            })
            self.assertEqual(routes.coder.model, "gpt-4.1-mini")
            self.assertEqual(routes.coder.endpoint, "https://api.openai.com/v1/chat/completions")
            self.assertEqual(review_cli_route_args(routes.review), [
                "--provider", "cloud-ollama", "--model", "child-model", "--base-url", "https://ollama.com",
            ])

    def test_legacy_aliases_remain_owner_and_stage_scoped(self):
        for stage, name in (("stage2-coder", "REVIEWSENSEI_CLOUD_MODEL"), ("pilot-106-coder", "PILOT_106_MODEL")):
            with self.subTest(stage=stage):
                routes = resolve_rehearsal_routes(stage, ROOT, env={
                    name: "coder-legacy",
                    "REVIEWSENSEI_PROVIDER": "openai-compatible", "REVIEWSENSEI_MODEL": "review-legacy",
                    "OLLAMA_API_KEY": "symbolic-ollama", "OPENAI_API_KEY": "symbolic-openai",
                })
                self.assertEqual(routes.coder.model, "coder-legacy")
                self.assertEqual(dict(routes.coder.route_sources)["model"], "env:" + name)
                self.assertEqual(review_cli_route_args(routes.review), [
                    "--provider", "openai-compatible", "--model", "review-legacy",
                    "--base-url", "https://api.openai.com/v1",
                ])

    def test_child_native_options_cannot_be_silently_dropped(self):
        with tempfile.TemporaryDirectory() as td, patch("urllib.request.OpenerDirector.open") as send:
            root = Path(td)
            for setting in ("reasoning: medium", "provider_options: {openai: {reasoning_effort: low}}"):
                with self.subTest(setting=setting):
                    (root / ".reviewsensei.yml").write_text(
                        "schema: 1\ninference:\n  backend: openai-compatible\n  model: gpt-6.2-sol\n  "
                        + setting + "\n", encoding="utf-8",
                    )
                    with self.assertRaises(Refusal) as held:
                        resolve_rehearsal_routes("stage2-coder", root, env={
                            "SENSEI_MANAGER_PROVIDER": "cloud-ollama", "SENSEI_MANAGER_MODEL": "coder",
                        })
                    self.assertEqual(held.exception.code, "unsupported_route_option")
                    send.assert_not_called()

    def test_unqualified_review_key_is_refused_before_either_credential_lookup(self):
        class Inputs(dict):
            def get(self, name, default=None):
                if name.endswith("_KEY"):
                    raise AssertionError("credential lookup before all roles were admitted")
                return super().get(name, default)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".reviewsensei.yml").write_text(
                "schema: 1\ninference:\n  backend: openai-compatible\n  model: review-fixture\n"
                "advanced:\n  endpoint:\n    credential_env: OLLAMA_API_KEY\n",
                encoding="utf-8",
            )
            for stage in ("stage2-coder", "pilot-106-coder"):
                with self.subTest(stage=stage):
                    with self.assertRaises(Refusal) as refused:
                        resolve_rehearsal_routes(stage, root, env=Inputs(
                            SENSEI_MANAGER_PROVIDER="cloud-ollama",
                            SENSEI_MANAGER_MODEL="code-fixture",
                        ))
                    self.assertEqual(refused.exception.code, "unavailable_route")

    def test_native_review_openai_explicit_pair_uses_its_qualified_endpoint(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".reviewsensei.yml").write_text(
                "schema: 1\ninference: {backend: openai-compatible, model: gpt-4.1-mini}\n", encoding="utf-8"
            )
            routes = resolve_rehearsal_routes("pilot-106-coder", root, env={
                "SENSEI_MANAGER_PROVIDER": "cloud-ollama", "SENSEI_MANAGER_MODEL": "code-fixture-model",
                "OLLAMA_API_KEY": "symbolic-ollama", "OPENAI_API_KEY": "symbolic-openai",
            })
            self.assertEqual(routes.review.model, "gpt-4.1-mini")
            self.assertEqual(routes.review.endpoint, "https://api.openai.com/v1/chat/completions")
            self.assertEqual(dict(routes.review.route_sources)["provider"], ".reviewsensei.yml:inference")

    def test_request_and_usage_for_both_transports_and_frozen_route(self):
        for provider, model, body in (
            ("cloud-ollama", "ollama-model", {
                "model": "observed", "message": {"content": "{}"}, "prompt_eval_count": 5, "eval_count": 2,
            }),
            ("openai-compatible", "gpt-4.1-mini", {
                "model": "observed", "choices": [{"message": {"content": "{}"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            }),
        ):
            with self.subTest(provider=provider):
                env = {
                    "SENSEI_MANAGER_PROVIDER": provider, "SENSEI_MANAGER_MODEL": model,
                    "OLLAMA_API_KEY": "symbolic-ollama", "OPENAI_API_KEY": "symbolic-openai",
                }
                routes = resolve_rehearsal_routes("pilot-106-coder", ROOT, env=env)
                # A mid-run operator change cannot alter the reserved route.
                env["SENSEI_MANAGER_MODEL"] = "changed"
                coder = RehearsalCoder(routes.coder, HttpStageTransport(env=env))
                budget_charge = Mock()
                with patch("urllib.request.OpenerDirector.open", return_value=io.BytesIO(json.dumps(body).encode())) as send:
                    text, attempt = coder.call(
                        system_prompt="Return an object.", user_prompt="Produce one JSON object.",
                        before_send=budget_charge, label="fixture-attempt",
                    )
                budget_charge.assert_called_once_with()
                send.assert_called_once()
                req = send.call_args.args[0]
                self.assertEqual(req.full_url, routes.coder.endpoint)
                request_body = json.loads(req.data)
                self.assertEqual(request_body["model"], model)
                if provider == "openai-compatible":
                    self.assertNotIn("temperature", request_body)
                    self.assertNotIn("max_tokens", request_body)
                    self.assertEqual(request_body["response_format"], {"type": "json_object"})
                else:
                    self.assertEqual(request_body["options"], {"temperature": 0})
                self.assertEqual(text, "{}")
                self.assertEqual(attempt["requested_model"], model)
                self.assertEqual(attempt["observed_model"], "observed")
                self.assertEqual(attempt["stage"], "pilot-106-coder")
                self.assertEqual([attempt["prompt_tokens"], attempt["completion_tokens"], attempt["total_tokens"]], [5, 2, 7])

    def test_native_custom_openai_compatible_wire_parameters_are_unchanged(self):
        env = {"OPENAI_API_KEY": "symbolic-openai"}
        route = resolve_stage_routes({"default": {
            "provider": "openai-compatible", "model": "custom",
            "endpoint": "https://compatible.example/v1/chat/completions",
        }}, env=env, repository_config={})["product"]
        data = io.BytesIO(b'{"choices":[{"message":{"content":"{}"}}]}')
        with patch("urllib.request.OpenerDirector.open", return_value=data) as send:
            HttpStageTransport(env=env).call(route, [{"role": "user", "content": "Return JSON."}],
                                             max_response_bytes=2000)
        request_body = json.loads(send.call_args.args[0].data)
        self.assertEqual(request_body["temperature"], 0)
        self.assertEqual(request_body["response_format"], {"type": "json_object"})

    def test_non_inference_children_have_no_provider_or_routing_environment(self):
        ambient = {
            "PATH": "/usr/bin", "LANG": "C", "OPENAI_API_KEY": "synthetic-coder",
            "OLLAMA_API_KEY": "synthetic-review", "OTHER_API_KEY": "synthetic-unrelated",
            "SENSEI_MODEL": "parent", "SENSEI_STAGE_ROUTES": "{}", "GITHUB_OUTPUT": "output",
            "REVIEWSENSEI_MODEL": "child", "PYTHONPATH": "caller",
        }
        for script in ("notes-rehearsal/stage2_driver", "pilot-106/run_pilot_106"):
            module = _module(f"examples/{script}.py")
            with self.subTest(script=script), patch.dict("os.environ", ambient, clear=True), patch(
                "subprocess.run"
            ) as run:
                module._run_cmd(["review-sensei", "plan"])
                module._run_cmd(["code-sensei", "build-receipt"])
                module._run_cmd(["qa-sensei", "capabilities"])
                module._git(ROOT, "status")
                self.assertEqual(run.call_count, 4)
                for call in run.call_args_list:
                    child = call.kwargs["env"]
                    self.assertIsNotNone(child)
                    self.assertEqual(child["PATH"], "/usr/bin")
                    self.assertEqual(set(ambient).intersection(child), {"PATH", "LANG"})

    def test_stale_hosted_plan_holds_both_live_drivers_before_calls(self):
        ambient = {
            "GITHUB_ACTIONS": "true", "SENSEI_REHEARSAL_PLAN_SHA256": "0" * 64,
            "OLLAMA_API_KEY": "synthetic", "SENSEI_MANAGER_MODEL": "new",
        }
        stage = _module("examples/notes-rehearsal/stage2_driver.py")
        pilot = _module("examples/pilot-106/run_pilot_106.py")
        with patch.dict("os.environ", ambient, clear=True), patch.object(
            pilot, "_check_live_prerequisites", return_value=(True, [], {})
        ), patch("shutil.which", return_value=None), patch("urllib.request.OpenerDirector.open") as send, patch(
            "subprocess.run", side_effect=AssertionError("Unexpected process")
        ):
            for invoke in (
                lambda: stage.run_stage_2_live(work_dir=None, manager_cmd=["unused"], live_llm=True),
                lambda: pilot.run_pilot(live=True, work_dir=None, max_provider_calls=1),
            ):
                report, rc = invoke()
                self.assertEqual(rc, 3)
                self.assertEqual(report["error"]["code"], "invalid_rehearsal_plan")
                self.assertEqual(report["metrics"]["provider_calls"], 0)
            send.assert_not_called()

    def test_typed_live_failures_do_not_fallback_or_call(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stage2 = _module("examples/notes-rehearsal/stage2_driver.py")
            pilot = _module("examples/pilot-106/run_pilot_106.py")
            with patch.dict("os.environ", {}, clear=True), patch("urllib.request.OpenerDirector.open") as send, patch.object(
                stage2, "REPO_ROOT", root
            ):
                report, rc = stage2.run_stage_2_live(work_dir=None, manager_cmd=["unused"], live_llm=True)
                self.assertEqual((rc, report["error"]["code"]), (3, "unavailable_route"))
                self.assertEqual(report["metrics"]["provider_calls"], 0)
                send.assert_not_called()
            with patch("urllib.request.OpenerDirector.open") as send, patch.dict("os.environ", {}, clear=True), patch.object(
                pilot, "_check_live_prerequisites", return_value=(True, [], {})
            ):
                report, rc = pilot.run_pilot(live=True, work_dir=None, max_provider_calls=1)
                self.assertEqual((rc, report["error"]["code"]), (3, "missing_credentials"))
                self.assertEqual(report["metrics"]["provider_calls"], 0)
                send.assert_not_called()

    def test_planner_api_explicit_route_precedes_all_environment_and_config(self):
        routes = resolve_stage_routes(
            {"default": {"provider": "local-ollama", "model": "file-native"}},
            env={"SENSEI_MANAGER_PM_MODEL": "env-stage"},
            repository_config={"schema": 1, "llm": {"default": {"model": "yaml-default"}}},
            invocation_route={"provider": "openai-compatible", "model": "gpt-4.1-mini"},
            require_credentials=False,
        )
        self.assertEqual(routes["product"].model, "gpt-4.1-mini")
        self.assertEqual(dict(routes["product"].route_sources)["model"], "invocation")

    def test_unknown_named_or_hosted_advice_override_is_rejected_before_calls(self):
        base = {"default": {"provider": "local-ollama", "model": "test-model"}}
        for env in (
            {"SENSEI_MANAGER_ADVICE_UNKNOWN_MODEL": "incorrect"},
            {"SENSEI_STAGE_ROUTES": '{"manager":{"advice-unknown":{"model":"incorrect"}}}'},
        ):
            with patch("urllib.request.OpenerDirector.open") as send, self.assertRaises(Refusal) as caught:
                resolve_stage_routes(base, env=env, repository_config={})
            self.assertEqual(caught.exception.code, "invalid_route_stage")
            send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
