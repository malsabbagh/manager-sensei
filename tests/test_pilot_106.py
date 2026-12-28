"""Tests for ManagerSensei #106 multi-story notes edit-and-restart pilot harness."""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from manager_sensei.hosted_rehearsal import ReviewInvocation
from manager_sensei.planner_contracts import PlannerBudget, validate_effective_route

REPO_ROOT = Path(__file__).resolve().parents[1]
PILOT_DIR = REPO_ROOT / "examples" / "pilot-106"


def _load_pilot_module():
    saved_path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location("run_pilot_106", PILOT_DIR / "run_pilot_106.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path[:] = saved_path


def _test_review_binding(model: str):
    route = validate_effective_route(
        "primary", {"provider": "cloud-ollama", "model": model}, {},
        budget=PlannerBudget(max_total_seconds=300, stage_timeout_seconds=300), env={},
        require_credentials=False,
    )
    return ReviewInvocation(route, "synthetic-review")


def _write_service_fixture(mod, repo: Path, app: str) -> None:
    for path, contents in {
        "src/__init__.py": "",
        "src/storage/__init__.py": "",
        "src/storage/server.py": mod.BASELINE_SERVER_PY,
        "src/storage/store.py": mod.TARGET_STORE_PY,
        "src/browser/__init__.py": "",
        "src/browser/ui.py": mod.TARGET_UI_PY,
        "src/service/__init__.py": "",
        "src/service/app.py": app,
    }.items():
        mod._write_repo_file(repo, path, contents)


def _map_upstream_400_to_503(mod) -> str:
    relay = 'return _http_json(f"{self.datastore_url}/notes/{quoted}", method="POST", payload=payload)'
    mutant = ('status, body = _http_json(f"{self.datastore_url}/notes/{quoted}", method="POST", payload=payload)\n'
              '            return (503 if status == 400 else status), body')
    assert mod.TARGET_APP_PY.count(relay) == 1
    return mod.TARGET_APP_PY.replace(relay, mutant)


class TestPilot106(unittest.TestCase):
    def test_s1_dev_check_rejects_ordinary_default_path_and_signature_drift(self) -> None:
        mod = _load_pilot_module()
        base = mod.TARGET_STORE_PY
        path_before = "self.data_dir = Path(data_dir) if data_dir else None"
        text_before = "def create_note(self, *, title: object = \"\", text: object, note_id: object = None)"
        self.assertEqual(base.count(path_before), 1)
        self.assertEqual(base.count(text_before), 1)
        candidates = (
            ("empty_path", base.replace(path_before, "self.data_dir = Path(data_dir) if data_dir is not None else None")),
            ("required_text", base.replace(text_before, text_before.replace("text: object,", "text: object = None,"))),
        )
        with TemporaryDirectory() as td:
            repo = Path(td)
            mod._write_repo_file(repo, "src/storage/store.py", base)
            correct, evidence = mod._run_dev_check_s1(repo)
            self.assertTrue(correct, evidence)
            for name, mutant in candidates:
                with self.subTest(name=name):
                    mod._write_repo_file(repo, "src/storage/store.py", mutant)
                    passed, evidence = mod._run_dev_check_s1(repo)
                    self.assertFalse(passed, evidence)
                    self.assertIn("S1_STORAGE_COMPATIBILITY:" + name, evidence)

    def test_s2_dev_check_rejects_masking_a_real_upstream_validation_status(self) -> None:
        mod = _load_pilot_module()
        with TemporaryDirectory() as td:
            repo = Path(td)
            _write_service_fixture(mod, repo, mod.TARGET_APP_PY)
            correct, evidence = mod._run_dev_check_s2(repo)
            self.assertTrue(correct, evidence)
            mod._write_repo_file(repo, "src/service/app.py", _map_upstream_400_to_503(mod))
            masked, evidence = mod._run_dev_check_s2(repo)
            self.assertFalse(masked, evidence)
            self.assertIn('upstream_400', evidence)

    def test_loopback_relay_does_not_need_reverse_hostname_resolution(self) -> None:
        mod = _load_pilot_module()
        with TemporaryDirectory() as td:
            repo = Path(td)
            no_reverse_lookup = (
                "\nimport socket\n"
                "def no_reverse_lookup(*args):\n"
                "    raise RuntimeError('test resolver unavailable')\n"
                "socket.getfqdn = no_reverse_lookup\n"
            )
            _write_service_fixture(mod, repo, mod.TARGET_APP_PY + no_reverse_lookup)
            observation = mod._run_s2_upstream_status_check(repo)
            self.assertTrue(observation["passed"], observation)

    def test_relay_rejects_replacing_the_datastore_body_without_changing_status(self) -> None:
        mod = _load_pilot_module()
        real = 'return _http_json(f"{self.datastore_url}/notes/{quoted}", method="POST", payload=payload)'
        discard = ('status, _body = _http_json(f"{self.datastore_url}/notes/{quoted}", method="POST", payload=payload)\n'
                   '            return status, {}')
        self.assertEqual(mod.TARGET_APP_PY.count(real), 1)
        with TemporaryDirectory() as td:
            repo = Path(td)
            _write_service_fixture(mod, repo, mod.TARGET_APP_PY.replace(real, discard))
            observed = mod._run_s2_upstream_status_check(repo)
            self.assertFalse(observed["passed"])
            row = observed["cases"]["upstream_400"]
            self.assertEqual(row["expected_http_status"], row["observed_http_status"])
            self.assertTrue(row["one_expected_post"])
            self.assertFalse(row["response_body_forwarded"])

    def test_relay_driver_timeouts_and_bad_results_fail_closed_with_a_reason(self) -> None:
        import subprocess
        from types import SimpleNamespace
        mod = _load_pilot_module()
        with TemporaryDirectory() as td:
            repo = Path(td)
            with patch.object(mod, "_run_cmd", side_effect=subprocess.TimeoutExpired(["fixture"], 30)):
                timeout = mod._run_s2_upstream_status_check(repo)
            with patch.object(mod, "_run_cmd", return_value=SimpleNamespace(
                returncode=1, stdout="", stderr="candidate-controlled diagnostic",
            )):
                failed = mod._run_s2_upstream_status_check(repo)
            with patch.object(mod, "_run_cmd", return_value=SimpleNamespace(
                returncode=0, stdout='{}', stderr="",
            )):
                malformed = mod._run_s2_upstream_status_check(repo)
            for outcome, reason in ((timeout, "driver_timeout"), (failed, "driver_exit"), (malformed, "invalid_driver_output")):
                self.assertFalse(outcome["passed"])
                self.assertEqual(outcome["driver_error"], reason)
                self.assertNotIn("candidate-controlled diagnostic", json.dumps(outcome))

    def test_live_service_review_gets_exact_candidate_evidence_but_can_still_block(self) -> None:
        from types import SimpleNamespace
        from test_native_receipt_adapters import _review_outcome, _review_result

        mod = _load_pilot_module()
        with TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            mod._git(repo, "init", "-b", "main")
            mod._git(repo, "config", "user.email", "t@example.invalid")
            mod._git(repo, "config", "user.name", "Test")
            _write_service_fixture(mod, repo, mod.BASELINE_APP_PY)
            mod._git(repo, "add", ".")
            mod._git(repo, "commit", "-m", "base")
            base = mod._git(repo, "rev-parse", "HEAD")
            mod._write_repo_file(repo, "src/service/app.py", mod.TARGET_APP_PY)
            mod._git(repo, "add", "src/service/app.py")
            mod._git(repo, "commit", "-m", "correct candidate")
            candidate = mod._git(repo, "rev-parse", "HEAD")
            tree = mod._git(repo, "rev-parse", "HEAD^{tree}")
            diff = mod._git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", base, candidate, "--", binary=True)
            digest = mod._sha256_bytes(diff)
            # A working-tree mutant must never contribute to this receipt.
            mod._write_repo_file(repo, "src/service/app.py", _map_upstream_400_to_503(mod))
            live_commands = []
            run_actual = mod._run_cmd

            def fake_cli(cmd, **kwargs):
                if cmd[0] != "review-sensei":
                    return run_actual(cmd, **kwargs)
                if "plan" in cmd:
                    return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({
                        "inventory": {"diff_sha256": digest, "paths": ["src/service/app.py"],
                                      "hunks": [{"path": "src/service/app.py", "index": 0}]},
                    }))
                if "envelope" not in cmd:
                    live_commands.append(cmd)
                    path = "src/service/app.py"
                    result = _review_result(comments=[{
                        "path": path, "line": 111, "severity": "high", "blocking": True,
                        "fingerprint": "f" * 64, "body": "Independent reviewer reports a blocker.",
                    }])
                    result["summary"] = "Review still blocks"
                    result["coverage"]["enumerated_paths"] = [path]
                    for kind in ("files", "hunks"):
                        result["coverage"][kind][0]["path"] = path
                    outcome = _review_outcome(base_sha=base, head_sha=candidate)
                    Path(cmd[cmd.index("--output") + 1]).write_text(json.dumps(result))
                    Path(cmd[cmd.index("--outcome") + 1]).write_text(json.dumps(outcome))
                return SimpleNamespace(returncode=0, stderr="", stdout="{}")

            work = root / "reviews"
            budget = mod.ProviderBudget()
            with patch.object(mod, "_run_cmd", side_effect=fake_cli):
                result = mod._run_review(
                    review_bin="review-sensei", repo=repo, base_sha=base, head_sha=candidate,
                    diff_sha256=digest, policy_sha256="a" * 64, work_dir=work,
                    review_id="R-test", live_llm=True, review=_test_review_binding("fixture"), budget=budget,
                )
            self.assertEqual(budget.review_history[0]["reasons"], [])
            self.assertEqual(budget.review_history[0]["verdict"], "changes_requested")
            evidence = json.loads((work / "R-test-s2-upstream-status.json").read_text())
            request = json.loads((work / "R-test-request.json").read_text())
            self.assertEqual((evidence["candidate_commit"], evidence["candidate_tree"]), (candidate, tree))
            self.assertEqual(evidence["candidate_service_sha256"], mod._sha256_bytes(mod.TARGET_APP_PY.encode()))
            self.assertTrue(evidence["passed"])
            self.assertEqual(
                {key: case["observed_http_status"] for key, case in evidence["cases"].items()},
                {"upstream_200": 200, "upstream_400": 400, "upstream_404": 404},
            )
            self.assertEqual(request["task_context_sha256"], mod._canonical_sha256(evidence))
            self.assertEqual(result["result_envelope"]["request_sha256"], mod._canonical_sha256(request))
            cmd, = live_commands
            self.assertIn(json.dumps(evidence, sort_keys=True), cmd[cmd.index("--instructions") + 1])
            self.assertEqual(result["s2_upstream_status"], evidence)
            self.assertEqual(result["verdict"], "changes_requested")
            self.assertEqual(result["unresolved_blocking"], 1)

            # After committing the same mutant, the independent exact gate
            # must fail before any live review budget is consumed.
            mod._git(repo, "add", "src/service/app.py")
            mod._git(repo, "commit", "-m", "invalid candidate")
            candidate = mod._git(repo, "rev-parse", "HEAD")
            diff = mod._git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", base, candidate, "--", binary=True)
            digest = mod._sha256_bytes(diff)
            budget = mod.ProviderBudget()
            with patch.object(mod, "_run_cmd", side_effect=fake_cli):
                with self.assertRaisesRegex(RuntimeError, "Candidate S2 datastore relay check failed"):
                    mod._run_review(
                        review_bin="review-sensei", repo=repo, base_sha=base, head_sha=candidate,
                        diff_sha256=digest, policy_sha256="a" * 64, work_dir=work, review_id="R-red",
                        live_llm=True, review=_test_review_binding("fixture"), budget=budget,
                    )
            rejected = json.loads((work / "R-red-s2-upstream-status.json").read_text())
            self.assertEqual(rejected["candidate_commit"], candidate)
            self.assertFalse(rejected["passed"])
            self.assertEqual(rejected["cases"]["upstream_400"]["observed_http_status"], 503)
            self.assertEqual(budget.used, 0)
            self.assertEqual(len(live_commands), 1)

    def test_offline_dry_run_passes_full_journal_ledger_and_negative_controls(self) -> None:
        mod = _load_pilot_module()
        with TemporaryDirectory() as td:
            rep, rc = mod.run_pilot(
                live=False,
                work_dir=Path(td) / "work",
                max_provider_calls=64,
                manager_cmd=[sys.executable, "-m", "manager_sensei"],
            )
        self.assertEqual(rc, 0, json.dumps(rep, indent=2))
        self.assertEqual(rep["pilot_status"], "passed")
        self.assertEqual(rep["mode"], "offline_dry_run")
        self.assertIs(rep["delivery_authorized"], False)
        self.assertEqual(rep["fabricated_passes"], 0)
        self.assertEqual(rep["metrics"]["provider_calls"], 0)
        self.assertTrue(rep["metrics"]["qa_ok"])
        self.assertTrue(rep["metrics"]["all_reviews_approved"])
        self.assertTrue(rep["metrics"]["all_stories_verified"])
        self.assertTrue(rep["metrics"]["manager_gate_passed"])
        self.assertTrue(rep["metrics"]["all_negative_controls_blocked"])
        self.assertTrue(rep["manager_gate"]["resume_identical_ledger"])
        self.assertTrue(rep["offline_readback_ok"])
        self.assertTrue(rep["cleanup"]["disposable_repo_deleted"])
        self.assertEqual(rep["qa_matrix"]["O"]["verdict"], "failed")
        self.assertEqual(rep["qa_matrix"]["B"]["verdict"], "passed")
        self.assertEqual(rep["qa_matrix"]["B_bad"]["verdict"], "failed")
        self.assertEqual(rep["qa_matrix"]["B_landed"]["verdict"], "passed")
        self.assertEqual(rep["manager_gate"]["delivery_ledger_schema"], "sensei.manager.delivery-ledger/1.0")
        for key in ("missing_qa", "swapped_commit", "self_claim_for_qa", "unapproved_review"):
            self.assertTrue(rep["manager_gate"]["negative_controls"][key]["blocked"], key)
        swapped = rep["manager_gate"]["negative_controls"]["swapped_commit"]
        self.assertEqual(swapped["decision"], "blocked")
        self.assertIn("ledger_cross_receipt_commit_mismatch:S2|pre-release", swapped["blockers"])
        self.assertTrue(any("OB-S1-integrated" in b for b in rep["manager_gate"]["negative_controls"]["missing_qa"]["blockers"]))
        self.assertTrue(any("Receipt role 'code' != handoff role 'qa'" in b for b in rep["manager_gate"]["negative_controls"]["self_claim_for_qa"]["blockers"]))
        self.assertTrue(any("OB-S1-review" in b for b in rep["manager_gate"]["negative_controls"]["unapproved_review"]["blockers"]))

    def test_live_mode_fails_closed_when_prerequisites_missing(self) -> None:
        mod = _load_pilot_module()
        with patch.object(mod.shutil, "which", return_value=None):
            rep, rc = mod.run_pilot(live=True, work_dir=None, max_provider_calls=64)
        self.assertEqual(rc, 3)
        self.assertEqual(rep["pilot_status"], "held_missing_external_prerequisites")
        self.assertIs(rep["delivery_authorized"], False)
        self.assertEqual(rep["fabricated_passes"], 0)
        self.assertIn("missing_cli:qa-sensei", rep["missing_prerequisites"])

    def test_fault_and_baseline_substitutions_differ_from_target(self) -> None:
        import types
        mod = _load_pilot_module()
        self.assertNotEqual(mod.FAULT_BAD_APP_PY, mod.TARGET_APP_PY)
        self.assertNotEqual(mod.BASELINE_APP_PY, mod.TARGET_APP_PY)
        self.assertIn("omits datastore update", mod.FAULT_BAD_APP_PY)
        self.assertIn("without forwarding to datastore", mod.BASELINE_APP_PY)
        for src in (mod.TARGET_APP_PY, mod.FAULT_BAD_APP_PY, mod.BASELINE_APP_PY):
            self.assertNotIn("__PILOT106_UPDATE_NOTE_BODY__", src)
        self.assertIn('self._memory[note_id] = updated', mod.FAULT_BAD_APP_PY)
        # Verify fault-control NotesService.update_note caches edits in memory without POSTing to datastore.
        ns: dict = {"__name__": "src.service.app", "__package__": "src.service"}
        fake_ui = types.ModuleType("src.browser.ui")
        fake_ui.render_index = lambda *a, **kw: b""
        fake_ui.render_note_detail = lambda *a, **kw: b""
        pkg = types.ModuleType("src")
        browser_pkg = types.ModuleType("src.browser")
        svc_pkg = types.ModuleType("src.service")
        with patch.dict(sys.modules, {"src": pkg, "src.browser": browser_pkg, "src.browser.ui": fake_ui, "src.service": svc_pkg}):
            exec(compile(mod.FAULT_BAD_APP_PY, "fault_app.py", "exec"), ns)
        called_post = []
        orig_http = ns["_http_json"]
        def spy_http(url, *, method="GET", payload=None, timeout=5.0):
            if method == "POST":
                called_post.append(url)
                raise AssertionError("B_bad must not POST edits to datastore")
            return 200, {"id": "n1", "title": "t", "text": "orig", "created_at": "2026-01-01T00:00:00+00:00", "updated_at": "2026-01-01T00:00:00+00:00"}
        ns["_http_json"] = spy_http
        svc = ns["NotesService"](datastore_url="http://ds.invalid:8081", mode="durable")
        st, updated = svc.update_note("n1", text="edited")
        self.assertEqual(st, 200)
        self.assertEqual(updated["text"], "edited")
        self.assertEqual(called_post, [])
        self.assertIn("n1", svc._memory)
        self.assertIsNotNone(orig_http)

    def test_review_envelope_offline_digests_match_payload_bytes(self) -> None:
        import subprocess
        mod = _load_pilot_module()
        with TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True)
            base_sha = mod._git(repo, "rev-parse", "HEAD")
            (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "head"], check=True, capture_output=True)
            head_sha = mod._git(repo, "rev-parse", "HEAD")
            diff_bytes = mod._git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", base_sha, head_sha, "--", binary=True)
            rev = mod._run_review(
                review_bin=None, repo=repo, base_sha=base_sha, head_sha=head_sha,
                diff_sha256=mod._sha256_bytes(diff_bytes), policy_sha256="a" * 64,
                work_dir=root / "reviews", review_id="R-test", live_llm=False,
                review=None, budget=mod.ProviderBudget(),
            )
            env = rev["result_envelope"]
            self.assertEqual(env["request_sha256"], rev["request_sha256"])
            self.assertEqual(env["result_sha256"], mod._sha256_bytes(rev["result_bytes"]))
            self.assertEqual(env["outcome_sha256"], mod._sha256_bytes(rev["outcome_bytes"]))

    def test_review_missing_cli_output_fails_closed_incomplete(self) -> None:
        import subprocess
        from types import SimpleNamespace
        mod = _load_pilot_module()
        with TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True)
            base_sha = mod._git(repo, "rev-parse", "HEAD")
            (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "head"], check=True, capture_output=True)
            head_sha = mod._git(repo, "rev-parse", "HEAD")
            diff_bytes = mod._git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", base_sha, head_sha, "--", binary=True)
            diff_sha = mod._sha256_bytes(diff_bytes)

            def fake_run(cmd, **_kw):
                if "plan" in cmd:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({"inventory": {"diff_sha256": diff_sha, "paths": ["a.py"], "hunks": [{"path": "a.py", "index": 0}]}}),
                        stderr="",
                    )
                # Simulate review CLI exiting 0 WITHOUT writing --output JSON file.
                return SimpleNamespace(returncode=0, stdout="", stderr="missing output")

            with patch.object(mod, "_run_cmd", side_effect=fake_run):
                rev = mod._run_review(
                    review_bin="review-sensei", repo=repo, base_sha=base_sha, head_sha=head_sha,
                    diff_sha256=diff_sha, policy_sha256="a" * 64,
                    work_dir=root / "reviews", review_id="R-missing", live_llm=True,
                    review=_test_review_binding("m"), budget=mod.ProviderBudget(),
                )
            self.assertEqual(rev["verdict"], "incomplete")
            self.assertFalse(rev["result_envelope"]["coverage_complete"])

    def test_review_live_passes_symbol_context_and_instructions(self) -> None:
        import subprocess
        from types import SimpleNamespace
        mod = _load_pilot_module()
        with TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True)
            base_sha = mod._git(repo, "rev-parse", "HEAD")
            (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "head"], check=True, capture_output=True)
            head_sha = mod._git(repo, "rev-parse", "HEAD")
            diff_bytes = mod._git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", base_sha, head_sha, "--", binary=True)
            diff_sha = mod._sha256_bytes(diff_bytes)

            captured_cmds: list[list[str]] = []

            def fake_run(cmd, **_kw):
                captured_cmds.append(list(cmd))
                if "plan" in cmd:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({"inventory": {"diff_sha256": diff_sha, "paths": ["a.py"], "hunks": [{"path": "a.py", "index": 0}]}}),
                        stderr="",
                    )
                if "envelope" in cmd:
                    return SimpleNamespace(returncode=0, stdout="{}", stderr="")
                out_idx = cmd.index("--output") + 1
                Path(cmd[out_idx]).write_text(
                    json.dumps({
                        "summary": "ok",
                        "comments": [],
                        "review_status": "complete",
                        "coverage": {
                            "schema_version": "1.0",
                            "enumeration_complete": True,
                            "fully_reviewed": True,
                            "enumerated_paths": ["a.py"],
                            "files": [{"path": "a.py", "outcome": "reviewed"}],
                            "hunks": [{"index": 0, "path": "a.py", "outcome": "reviewed"}],
                        },
                    }),
                    encoding="utf-8",
                )
                oc_idx = cmd.index("--outcome") + 1
                Path(cmd[oc_idx]).write_text(
                    json.dumps({
                        "schema_version": "1.0",
                        "status": "reviewed",
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                    }),
                    encoding="utf-8",
                )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch.object(mod, "_run_cmd", side_effect=fake_run):
                rev = mod._run_review(
                    review_bin="review-sensei", repo=repo, base_sha=base_sha, head_sha=head_sha,
                    diff_sha256=diff_sha, policy_sha256="a" * 64,
                    work_dir=root / "reviews", review_id="R-ctx", live_llm=True,
                    review=_test_review_binding("m"), budget=mod.ProviderBudget(),
                )
            self.assertEqual(rev["verdict"], "approved")
            self.assertTrue(rev["result_envelope"]["coverage_complete"])
            live_cmd = next(c for c in captured_cmds if "--provider" in c)
            self.assertIn("--outcome", live_cmd)
            self.assertIn("--context-root", live_cmd)
            self.assertEqual(live_cmd[live_cmd.index("--context-root") + 1], str(repo))
            self.assertIn("--enable-symbol-context", live_cmd)
            self.assertIn("--symbol-context-allowed-path", live_cmd)
            self.assertEqual(live_cmd[live_cmd.index("--symbol-context-allowed-path") + 1], "src/**")
            self.assertIn("--instructions", live_cmd)
            instr = live_cmd[live_cmd.index("--instructions") + 1]
            self.assertIn("KeyError -> 404", instr)
            self.assertIn("_http_json", instr)

    def test_review_live_missing_coverage_or_outcome_fails_closed(self) -> None:
        import subprocess
        from types import SimpleNamespace
        mod = _load_pilot_module()
        with TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True)
            base_sha = mod._git(repo, "rev-parse", "HEAD")
            (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "head"], check=True, capture_output=True)
            head_sha = mod._git(repo, "rev-parse", "HEAD")
            diff_bytes = mod._git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", base_sha, head_sha, "--", binary=True)
            diff_sha = mod._sha256_bytes(diff_bytes)

            def fake_no_cov_no_outcome(cmd, **_kw):
                if "plan" in cmd:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({"inventory": {"diff_sha256": diff_sha, "paths": ["a.py"], "hunks": [{"path": "a.py", "index": 0}]}}),
                        stderr="",
                    )
                if "envelope" in cmd:
                    return SimpleNamespace(returncode=0, stdout="{}", stderr="")
                out_idx = cmd.index("--output") + 1
                Path(cmd[out_idx]).write_text(json.dumps({"summary": "looks good", "comments": []}), encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch.object(mod, "_run_cmd", side_effect=fake_no_cov_no_outcome):
                rev = mod._run_review(
                    review_bin="review-sensei", repo=repo, base_sha=base_sha, head_sha=head_sha,
                    diff_sha256=diff_sha, policy_sha256="a" * 64,
                    work_dir=root / "reviews", review_id="R-nocov", live_llm=True,
                    review=_test_review_binding("m"), budget=mod.ProviderBudget(),
                )
            self.assertEqual(rev["verdict"], "incomplete")
            self.assertFalse(rev["result_envelope"]["coverage_complete"])
            self.assertEqual(rev["covered_paths"], [])
            self.assertEqual(rev["covered_hunks"], 0)


if __name__ == "__main__":
    unittest.main()
