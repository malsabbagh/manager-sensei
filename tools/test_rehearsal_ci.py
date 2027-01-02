"""Offline regression checks for the actual Manager workflow event split."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

import yaml

from verify_rehearsal import live_evidence, requested_head, verify_head, verify_routes

GITHUB = Path(__file__).resolve().parents[1] / ".github"
HEAD = "a" * 40
OLD = "b" * 40
REPO = "owner/manager-sensei"


def workflow(name):
    return yaml.load((GITHUB / "workflows" / f"{name}.yml").read_text(), Loader=yaml.BaseLoader)


class RehearsalCI(unittest.TestCase):
    def test_automatic_jobs_are_offline_and_cannot_supply_live_checks(self):
        automatic = workflow("ci")
        self.assertEqual(set(automatic["on"]), {"pull_request", "push"})
        self.assertEqual(set(automatic["jobs"]), {"test", "native-pilot-shard", "native-pilot", "stage2-offline", "m2-live-lock"})
        self.assertEqual(automatic["jobs"]["test"]["strategy"]["matrix"]["python-version"], ["3.11", "3.14"])
        offline = automatic["jobs"]["stage2-offline"]
        self.assertEqual(offline["name"], "stage2-offline")
        self.assertIn({"uses": "./.github/actions/stage2-offline"}, offline["steps"])
        action = (GITHUB / "actions/stage2-offline/action.yml").read_text()
        self.assertIn("--no-live-llm", action)
        self.assertIn('rep["metrics"]["provider_calls"] == 0', action)
        for text in (str(automatic), action):
            for forbidden in ("secrets.", "--live", "stage2-rehearsal", "pilot-106"):
                self.assertNotIn(forbidden, text)

    def test_no_live_rehearsal_entrypoint_even_on_manual_dispatch(self):
        paths = list((GITHUB / "workflows").glob("*.y*ml"))
        paths.extend((GITHUB / "actions").rglob("action.y*ml"))
        for path in paths:
            with self.subTest(path=path.relative_to(GITHUB)):
                document = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
                jobs = document.get("jobs", {})
                for name in ("stage2-rehearsal", "pilot-106"):
                    self.assertNotEqual(path.stem, name)
                    self.assertNotIn(name, jobs)
                steps = [step for job in jobs.values() for step in job.get("steps", [])]
                steps.extend(document.get("runs", {}).get("steps", []))
                for step in steps:
                    command = step.get("run", "")
                    self.assertNotIn("--live-llm", command)
                    if "run_pilot_106.py" in command:
                        self.assertNotRegex(command, r"(?<![\w-])--live(?![\w-])")
                    if step.get("uses", "").startswith("actions/upload-artifact@"):
                        self.assertNotIn(step["with"].get("name"),
                                         ("stage2-rehearsal-report", "pilot-106-report"))

    def test_offline_settlement_and_report_remain_mandatory_in_ci(self):
        job = workflow("ci")["jobs"]["stage2-offline"]
        for item in (job, *job["steps"]):
            self.assertNotIn("continue-on-error", item)
        self.assertNotIn("if", job)
        settlement, = (s for s in job["steps"] if s.get("uses") == "./.github/actions/stage2-offline")
        self.assertNotIn("if", settlement)
        upload, = (s for s in job["steps"] if s.get("uses", "").startswith("actions/upload-artifact@"))
        self.assertEqual(upload["with"]["name"], "stage2-offline-report")
        self.assertEqual(upload["with"]["path"], "${{ runner.temp }}/stage2-offline-report.json")
        self.assertEqual(upload["with"]["if-no-files-found"], "error")

    def test_mixed_hosted_roles_are_frozen_and_evidence_must_match(self):
        from manager_sensei.core import Refusal
        from manager_sensei.hosted_rehearsal import LiveRehearsal, plan_hosted
        from manager_sensei.rehearsal_routing import route_evidence

        class NoKeys(dict):
            def get(self, name, default=None):
                if name.endswith("_KEY"):
                    raise AssertionError("unexpected credential access")
                return super().get(name, default)

        root = GITHUB.parent
        for kind, tool in (("stage2", "MANAGER"), ("pilot106", "REVIEW")):
            env = NoKeys(GITHUB_ACTIONS="true", GITHUB_RUN_ATTEMPT="1", GITHUB_RUN_ID="27",
                         SENSEI_REHEARSAL_HEAD=HEAD, SENSEI_PROVIDER="cloud-ollama", SENSEI_MODEL="test-cloud")
            env[f"SENSEI_{tool}_PROVIDER"] = "openai-compatible"
            env[f"SENSEI_{tool}_MODEL"] = "gpt-4.1-mini"
            with self.subTest(kind=kind), patch("manager_sensei.hosted_rehearsal._checkout"), patch(
                "urllib.request.urlopen", side_effect=AssertionError("no provider")
            ):
                plan = plan_hosted(kind, root, env)
                env["SENSEI_REHEARSAL_PLAN_SHA256"] = plan.digest
                for change in ({"GITHUB_RUN_ID": "28"}, {"SENSEI_MODEL": "changed"},
                               {"SENSEI_STAGE_ROUTES": '{"review":{"unregistered":{"model":"m"}}}'},
                               {"SENSEI_STAGE_ROUTES": " " * 16385}, {"GITHUB_RUN_ATTEMPT": "2"}):
                    with self.assertRaises(Refusal):
                        LiveRehearsal(kind, root, NoKeys({**env, **change}))
                keys = {"OPENAI_API_KEY": "synthetic-first-party", "OLLAMA_API_KEY": "synthetic-cloud"}
                source = {**env, **keys}
                run = LiveRehearsal(kind, root, source)
                source.clear()
                coder, child = ("OPENAI_API_KEY", "OLLAMA_API_KEY") if tool == "MANAGER" else (
                    "OLLAMA_API_KEY", "OPENAI_API_KEY")
                self.assertEqual((plan.outputs()["coder_key"], plan.outputs()["review_key"]), (coder, child))
                self.assertEqual(run.coder.transport._env, {coder: keys[coder]})
                self.assertEqual(run.review.environment()[child], keys[child])
                self.assertNotIn(coder, run.review.environment())
                for key in keys.values():
                    self.assertNotIn(key, str(run.redact({"nested": [key]})) + repr(run.review) + str(plan.outputs()))
                code = route_evidence(plan.routes.coder, "manager")
                review = route_evidence(plan.routes.review, "review")
                report = {**run.receipt(), "coder_invocations": [{**code, "requested_model": code["model"]}],
                          "reviews": {"r": {"mode": "actual", "llm_route": review}},
                          "producer_profiles" if kind == "stage2" else "llm_routes": {"code": code, "review": review}}
                verify_routes(kind, report, plan.digest)
                report["reviews"]["r"]["llm_route"] = code
                with self.assertRaises(SystemExit):
                    verify_routes(kind, report, plan.digest)

    def test_ready_requires_same_repo_exact_label_and_fresh_head(self):
        env = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ATTEMPT": "1"}
        pr = {"number": 4, "draft": False, "head": {"repo": {"full_name": REPO}, "sha": HEAD},
              "labels": [{"name": "stage2-" + HEAD}]}
        event = {"action": "ready_for_review", "pull_request": pr}
        self.assertEqual(requested_head("stage2", env, event), ("4", HEAD))
        for update in ({"draft": True}, {"labels": []}, {"labels": [{"name": "stage2-" + OLD}]},
                       {"head": {"repo": {"full_name": "fork/repo"}, "sha": HEAD}}):
            with self.assertRaises(SystemExit):
                requested_head("stage2", env, {**event, "pull_request": {**pr, **update}})
        for action in ("opened", "reopened", "synchronize", "labeled"):
            with self.assertRaises(SystemExit):
                requested_head("stage2", env, {**event, "action": action})
        with self.assertRaises(SystemExit):
            requested_head("pilot106", env, event)
        for local, remote in ((HEAD, OLD), (OLD, HEAD), (HEAD, HEAD)):
            with patch("verify_rehearsal.subprocess.check_output",
                       side_effect=[local, f"{remote}\trefs/pull/4/head"]):
                if local == remote:
                    self.assertEqual(verify_head("stage2", env, event), ("4", HEAD))
                else:
                    with self.assertRaises(SystemExit):
                        verify_head("stage2", env, event)

    def test_dispatch_requires_pinned_branch_and_fresh_request(self):
        env = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_SHA": HEAD, "GITHUB_RUN_ATTEMPT": "1",
               "GITHUB_REF": "refs/heads/candidate"}
        event = {"inputs": {"pr_number": "4", "expected_head": HEAD}}
        for kind in ("stage2", "pilot106"):
            self.assertEqual(requested_head(kind, env, event), ("4", HEAD))
            for partial in ({"GITHUB_SHA": OLD}, {"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_EVENT_NAME": "push"},
                            {"GITHUB_REF": "refs/tags/other"}):
                with self.assertRaises(SystemExit):
                    requested_head(kind, {**env, **partial}, event)
            with self.assertRaises(SystemExit):
                requested_head(kind, env, {"inputs": {"pr_number": "0", "expected_head": HEAD}})

    def test_offline_or_missing_evidence_never_proves_live_qualification(self):
        report = {"delivery_authorized": False, "fabricated_passes": 0,
                  "metrics": {"provider_calls": 5, "max_provider_calls": 64, "provider_calls_by_role": {"review": 3}},
                  "coder_invocations": [{"status": "returned"}],
                  "producer_profiles": {"code": {"mode": "actual"}, "review": {"mode": "actual"}},
                  "reviews": {r: {"mode": "actual", "cli_calls": 1} for r in ("R-S1", "R-S2", "R-int-OB")}}
        live_evidence("stage2", report)
        for change in ({"fabricated_passes": 1}, {"reviews": {}}, {"coder_invocations": []},
                       {"metrics": {"provider_calls": 0, "max_provider_calls": 64}}):
            with self.assertRaises(SystemExit):
                live_evidence("stage2", {**report, **change})
        offline = deepcopy(report)
        offline["producer_profiles"]["code"]["mode"] = "fixture"
        with self.assertRaises(SystemExit):
            live_evidence("stage2", offline)
        with self.assertRaises(SystemExit):
            live_evidence("pilot106", {**report, "mode": "offline_dry_run"})
