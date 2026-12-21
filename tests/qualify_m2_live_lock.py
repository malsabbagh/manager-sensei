"""Unified four-wheel M2 live lock & cross-package qualification (#7, #9, #17, #18, #19, #21, code#74/#75/#83).

Runs with ZERO skips against the installed wheels pinned in CI job ``m2-live-lock``:
- manager-sensei (HEAD)
- code-sensei (0a18620f9b5dcffddb264bfffdb640d381318c1b)
- qa-sensei (b65715fe9338a498900d151f26ec6fb379d71a48)
- review-sensei==0.9.5 (published wheel c3c32333... in main 4-wheel env)
- review-sensei (33910cc7f89343ee42fded3c74496d59e56150ad source wheel in isolated
  venv pointed to by ``M2_REVIEW_SOURCE_BIN`` for #772/#773/#775 CLI & module checks)

Required environment variables (fail closed, zero skips):
- ``M2_QUALIFICATION_WHEELS``: directory holding the four pinned main-env wheels
- ``M2_REVIEW_SOURCE_BIN``: ``bin/`` of the isolated ``review-sensei`` ``33910cc7`` venv
- ``QA_SENSEI_SOURCE``: pinned ``qa-sensei`` ``b65715fe`` checkout
- ``REVIEW_SENSEI_SOURCE``: pinned ``review-sensei`` ``33910cc7`` checkout
"""
from __future__ import annotations

import ast
from copy import deepcopy
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
import zipfile

from manager_sensei import live_keyed_policy as lkp
from manager_sensei import review_install
from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.native import executable

BEFORE = "def add(a, b):\n    return a - b\n"
AFTER = "def add(a, b):\n    return a + b\n"
POLICY_SHA = "2" * 64
CONTEXT_SHA = "3" * 64
PRODUCER_REV = "4" * 40
PUBLISHED_REVIEW_WHEEL_SHA = "c3c32333d2b601dc58c45f4123a0400b887cf2e407b8ddca1fa9447bad907e62"

SYNTHETIC_PROVIDER = r"""
import json
from pathlib import Path
import sys

packet = json.loads(sys.stdin.buffer.read().splitlines()[-1])
with Path(sys.argv[1]).open("a") as marker:
    marker.write(packet["bundle_digest"] + "\n")
result = Path(sys.argv[sys.argv.index("--output-last-message") + 1])
result.write_text(json.dumps({
    "bundle_digest": packet["bundle_digest"],
    "changes": {"arithmetic.py": "def add(a, b):\n    return a + b\n"},
}))
result.chmod(0o600)
print('{"type":"thread.started","thread_id":"m2-live-lock"}')
print('{"type":"turn.completed","usage":{"input_tokens":3}}')
"""


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canonical_sha(value: object) -> str:
    return _sha(canonical(value))


def _git_env(home: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TMPDIR") if k in os.environ}
    env.update(
        HOME=str(home),
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ATTR_NOSYSTEM="1",
        PYTHONNOUSERSITE="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    return env


def _git(repo: Path, env: dict[str, str], *args: str, raw: bool = False):
    out = subprocess.run(
        [
            "git",
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.autocrlf=false",
            "-c", "core.precomposeunicode=true",
            "-c", "core.quotePath=true",
            "-c", "user.name=Fixture",
            "-c", "user.email=fixture@example.invalid",
            "-C", str(repo),
            *args,
        ],
        capture_output=True,
        check=True,
        env=env,
        timeout=15,
    ).stdout
    return out if raw else out.decode("utf-8").strip()


def _tree_snapshot(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): _sha(p.read_bytes())
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".git" not in p.relative_to(root).parts
    }


def _live_profile(**overrides):
    prof = {
        "schema": lkp.LIVE_PROFILE_SCHEMA,
        "qualification": lkp.LIVE_QUALIFICATION,
        "code_provider": "codex",
        "code_model": "synthetic-model",
        "review_provider": "openrouter",
        "review_model": "glm-5.3-flash",
        "review_wheel_sha256": review_install.WHEEL_SHA256,
        "review_policy_sha256": POLICY_SHA,
        "controller_submissions": 1,
    }
    prof.update(overrides)
    return prof


def _capabilities(*, version=review_install.VERSION, wheel=review_install.WHEEL_SHA256,
                  payload=review_install.PAYLOAD_SHA256, caps=None):
    return {
        "version": version,
        "wheel_sha256": wheel,
        "payload_sha256": payload,
        "capabilities": ["diff_inventory_v1"] if caps is None else list(caps),
    }


def _build_envelope_bundle(
    *,
    base_sha: str,
    head_sha: str,
    raw_diff: bytes,
    inventory: dict,
    provider: str = "openrouter",
    model: str = "glm-5.3-flash",
    mode: str = "live",
    policy_sha256: str = POLICY_SHA,
    coverage_complete: bool = True,
    covered_paths=None,
    covered_hunks=None,
    findings=None,
    exit_code: int = 0,
    ver_status: str = "verified",
    verdict: str = "approved",
    obligations=None,
    publication_status: str = "unpublished",
    effect_certainty: str = "confirmed",
    recovery_state: str = "none",
):
    paths = list(inventory["paths"])
    hunks = list(inventory["hunks"])
    cov_paths = paths if covered_paths is None else list(covered_paths)
    cov_hunks = len(hunks) if covered_hunks is None else covered_hunks
    findings_list = [] if findings is None else deepcopy(findings)
    unresolved = sum(
        1 for f in findings_list
        if f["blocking"] is True and f["status"] not in {"resolved", "overridden", "disproven"}
    )
    req_env = {
        "schema": lkp.REVIEW_REQUEST_ENVELOPE_SCHEMA,
        "request_id": "req-m2-live-lock",
        "candidate": {
            "base_sha": base_sha,
            "merge_base_sha": base_sha,
            "head_sha": head_sha,
            "diff_sha256": _sha(raw_diff),
        },
        "generation_profile": "git-diff-binary-v1",
        "inventory": deepcopy(inventory),
        "requested_categories": ["correctness"],
        "qualified_route": {
            "provider": provider,
            "model": model,
            "stage": "typed-correctness-v1",
            "mode": mode,
        },
        "policy_sha256": policy_sha256,
        "budget": {"max_calls": 1, "max_retries": 0, "timeout_seconds": 120},
        "task_context_sha256": CONTEXT_SHA,
    }
    result_doc = {
        "summary": "Checked.",
        "comments": [],
        "provider": provider,
        "model": model,
        "review_status": "complete",
        "evidence_policy": "confirmed",
        "coverage": {
            "schema_version": "1.0",
            "enumeration_complete": coverage_complete,
            "fully_reviewed": coverage_complete,
            "enumerated_paths": cov_paths,
            "files": [{"path": p, "outcome": "reviewed"} for p in cov_paths],
            "hunks": [{"index": h["index"], "path": h["path"], "outcome": "reviewed"} for h in hunks[:cov_hunks]],
        },
        "review_verdict": {
            "schema_version": "1.0",
            "policy_digest": policy_sha256,
            "selected_admission": "",
            "selected_comments_sha256": _sha(b"[]"),
            "unselected_blocking_defect": False,
            "unselected_human_decision": False,
        },
    }
    outcome_doc = {
        "schema_version": "1.0",
        "status": "reviewed",
        "base_sha": base_sha,
        "head_sha": head_sha,
        "stage_summary": {"typed-correctness-v1": "complete"},
        "diagnostic": None,
        "provider_calls": 1,
        "retry_attempts": 0,
        "structural_retries": 0,
        "prompt_bytes": 128,
        "response_bytes": 64,
        "elapsed_ms": 10,
    }
    result_bytes = canonical(result_doc)
    outcome_bytes = canonical(outcome_doc)
    res_env = {
        "schema": lkp.REVIEW_RESULT_ENVELOPE_SCHEMA,
        "request_sha256": _canonical_sha(req_env),
        "candidate": deepcopy(req_env["candidate"]),
        "policy_sha256": policy_sha256,
        "inventory_sha256": _canonical_sha(inventory),
        "result_sha256": _sha(result_bytes),
        "outcome_sha256": _sha(outcome_bytes),
        "exit_code": exit_code,
        "coverage_complete": coverage_complete,
        "covered_paths": cov_paths,
        "covered_hunks": cov_hunks,
        "findings": findings_list,
        "verification": {
            "status": ver_status,
            "decisions_sha256": _canonical_sha([]),
            "unresolved_blocking": unresolved,
        },
        "verdict": verdict,
        "obligations": [] if obligations is None else list(obligations),
        "publication_status": publication_status,
        "effect_certainty": effect_certainty,
        "recovery_state": recovery_state,
    }
    return {
        "request_envelope": req_env,
        "result_envelope": res_env,
        "result_bytes": result_bytes,
        "outcome_bytes": outcome_bytes,
    }


class M2LiveLockQualification(unittest.TestCase):
    """Installed four-wheel qualification for M2 live lock (#7, #9, #17, #18, #19, #21, code#74/#75/#83)."""

    def _require_env(self, key: str) -> Path:
        raw = os.environ.get(key)
        self.assertTrue(raw, f"Required env var {key} is not set.")
        path = Path(raw).resolve()
        self.assertTrue(path.is_dir(), f"{key} does not exist: {path}")
        return path

    def test_01_four_wheel_integrity_pip_check_and_review_source_env(self):
        wheels = self._require_env("M2_QUALIFICATION_WHEELS")
        review_source_bin = self._require_env("M2_REVIEW_SOURCE_BIN")

        # Exact published 0.9.5 wheel pin verified in main venv.
        dist = importlib.metadata.distribution("review-sensei")
        self.assertEqual(dist.version, "0.9.5")
        published = sorted(wheels.glob("review_sensei-0.9.5-*.whl"))
        self.assertEqual(len(published), 1)
        self.assertEqual(_sha(published[0].read_bytes()), PUBLISHED_REVIEW_WHEEL_SHA)
        for pkg in ("manager-sensei", "code-sensei", "qa-sensei", "review-sensei"):
            self.assertTrue(importlib.metadata.version(pkg))

        # pip check passes in main 4-wheel env.
        subprocess.run([sys.executable, "-m", "pip", "check"], check=True, capture_output=True, timeout=30)

        # Verify source wheel (#772/#773) in its own isolated check venv without clobbering 0.9.5.
        src_review = review_source_bin / "review-sensei"
        self.assertTrue(src_review.is_file() and os.access(src_review, os.X_OK))
        src_python = review_source_bin / "python"
        subprocess.run([str(src_python), "-m", "pip", "check"], check=True, capture_output=True, timeout=30)
        with tempfile.TemporaryDirectory() as tmp:
            caps_path = Path(tmp) / "caps.json"
            caps_path.write_bytes(canonical(_capabilities()))
            env_res = subprocess.run(
                [str(src_review), "envelope", "capability", "--input", str(caps_path)],
                capture_output=True, text=True, check=True, timeout=20,
            )
            payload = json.loads(env_res.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["kind"], "capability")
        # Confirm #772 module exists in the source check venv.
        mod_check = subprocess.run(
            [str(src_python), "-I", "-c", "import review_sensei.review_envelopes as m; print(m.REQUEST_SCHEMA, m.RESULT_SCHEMA)"],
            capture_output=True, text=True, check=True, timeout=20,
        )
        self.assertEqual(mod_check.stdout.strip(), "sensei.review.request/1.0 sensei.review/1.0")
        # Confirm #773 correspondence checker exists in the pinned review-sensei source tree.
        review_src = self._require_env("REVIEW_SENSEI_SOURCE")
        self.assertTrue((review_src / "tests" / "qualification" / "qualify_review_correspondence.py").is_file())

        # Confirm QA format-0 refusal bound from qa-sensei b65715fe (PR #36).
        qa_src = self._require_env("QA_SENSEI_SOURCE")
        limits_file = qa_src / "fixtures" / "manager-m1" / "v1" / "evidence-limits.json"
        limits = json.loads(limits_file.read_text(encoding="utf-8"))
        self.assertIn("operator_profile", limits)
        self.assertIn("format_0_cases", limits)
        qa_caps = json.loads(subprocess.run(
            ["qa-sensei", "capabilities", "--json"],
            capture_output=True, text=True, check=True, timeout=15,
        ).stdout)
        self.assertIn("verify-export", qa_caps.get("operations", []))

    def test_02_live_admission_matrix_and_refusals(self):
        profile = _live_profile()
        # Positive read-only policy inspection against real installed code-sensei.
        inspected = lkp.inspect_live_pair(
            profile,
            disclosure={"destination": "openrouter:qualified", "approved": True, "authority_ref": "auth:m2-lock"},
            requested_context={"sha256": CONTEXT_SHA},
            observed_context={"sha256": CONTEXT_SHA},
            budget={"max_calls": 1, "max_retries": 0, "timeout_seconds": 120},
            accounting={"provider_calls": 0, "cost_usd": None},
        )
        self.assertEqual(inspected["schema"], lkp.LIVE_POLICY_SCHEMA)
        self.assertTrue(inspected["live_supported"])
        self.assertFalse(inspected["dispatch_authorized"])
        self.assertFalse(inspected["delivery_authorized"])
        self.assertIsNone(inspected["publication"])
        self.assertEqual(inspected["model_submissions"], 0)
        self.assertEqual(inspected["reader"]["review"]["request_schema"], "sensei.review.request/1.0")
        self.assertEqual(inspected["reader"]["review"]["evidence_schema"], "sensei.review/1.0")

        # Default synthetic policy stays synthetic and refuses --require-live.
        with tempfile.TemporaryDirectory() as tmp:
            env = _git_env(Path(tmp))
            raw_default = subprocess.run(
                ["code-sensei", "manager-handoff-policy", "--json"],
                capture_output=True, text=True, check=True, env=env, cwd=tmp, timeout=15,
            )
            default_data = json.loads(raw_default.stdout)["data"]
            self.assertEqual(default_data["qualification"], "synthetic")
            self.assertFalse(default_data["live_supported"])
            raw_req = subprocess.run(
                ["code-sensei", "manager-handoff-policy", "--require-live", "--json"],
                capture_output=True, text=True, env=env, cwd=tmp, timeout=15,
            )
            self.assertEqual(raw_req.returncode, 3)

        # Refusal controls on real code-sensei & Manager pre-check.
        for label, bad_prof, expected in (
            ("muse", _live_profile(code_provider="muse"), "route_unqualified"),
            ("fixture-review", _live_profile(review_provider="fixture"), "fixture_in_production"),
            ("excluded-code", _live_profile(excluded_providers=["codex"]), "route_excluded"),
            ("excluded-review", _live_profile(excluded_providers=["openrouter"]), "route_excluded"),
            ("wrong-wheel", _live_profile(review_wheel_sha256="0" * 64), "review_artifact_mismatch"),
        ):
            with self.subTest(case=label), self.assertRaises(Refusal) as err:
                lkp.inspect_live_pair(bad_prof)
            self.assertEqual(err.exception.code, expected)

    def test_03_end_to_end_live_freeze_review_envelope_import_settle_qa_and_gate(self):
        review_source_bin = self._require_env("M2_REVIEW_SOURCE_BIN")
        src_review = review_source_bin / "review-sensei"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "product"
            repo.mkdir()
            env = _git_env(root)
            _git(repo, env, "init", "-b", "main", "--object-format=sha1")
            target = repo / "arithmetic.py"
            target.write_text(BEFORE, encoding="utf-8")
            target.chmod(0o644)
            _git(repo, env, "add", "arithmetic.py")
            _git(repo, env, "commit", "-m", "baseline")
            base_sha = _git(repo, env, "rev-parse", "HEAD")

            calls = root / "submissions"
            exe = root / "synthetic-provider"
            invocation = shlex.join([sys.executable, "-I", "-S", "-c", SYNTHETIC_PROVIDER, str(calls)])
            exe.write_text(f'#!/bin/sh\nexec {invocation} "$@"\n', encoding="utf-8")
            exe.chmod(0o700)

            state = root / "state"
            # Inline public configured-provider-profile/1 schema (no peer test-module import, RS-E46638).
            cfg = {
                "format": "configured-provider-profile/1",
                "provider": "codex",
                "adapter_configuration": {
                    "format": "codex-local/1",
                    "executable": {
                        "path": str(exe),
                        "version": "synthetic",
                        "sha256": _sha(exe.read_bytes()),
                    },
                    "model": "synthetic-model",
                    "effort": "high",
                    "context": "include",
                    "runtime_closure": {"kind": "native"},
                },
                "limits": {
                    "attempt_seconds": 720,
                    "max_output_bytes": 4 * 1024 * 1024,
                    "max_protocol_records": 8192,
                    "max_record_bytes": 1024 * 1024,
                    "max_proposal_bytes": 65536,
                    "max_controller_submissions": 1,
                },
            }
            cfg_path = root / "cfg.json"
            cfg_path.write_bytes(canonical(cfg))
            configured = json.loads(subprocess.run(
                ["code-sensei", "--state-dir", str(state), "configure-provider", "codex", "--config", str(cfg_path), "--json"],
                capture_output=True, text=True, check=True, env=env, cwd=root, timeout=20,
            ).stdout)["data"]

            request = {
                "repository": str(repo),
                "base_commit": base_sha,
                "writable_paths": ["arithmetic.py"],
                "artifact_format": "file-replacements/1",
                "task": "Implement addition.",
            }
            req_path = root / "request.json"
            req_path.write_bytes(canonical(request))
            plan = json.loads(subprocess.run(
                ["code-sensei", "--state-dir", str(state), "prepare-provider-task", "codex", "--request", str(req_path), "--json"],
                capture_output=True, text=True, check=True, env=env, cwd=root, timeout=20,
            ).stdout)["data"]

            admission = {
                "command_id": "proposal-m2-1",
                "request_digest": plan["digest"],
                "configuration_digest": configured["configuration_digest"],
                "expectations": [{"criterion": "sum", "path": "arithmetic.py", "sha256": _sha(AFTER.encode())}],
            }
            pre_binding = {
                "workflow_id": "wf-m2-live-lock",
                "task_id": "task-code",
                "attempt_id": "task-code.1",
                "operation_id": "op-m2-1",
                "behavior_digest": "1" * 64,
                "approval_sha256": "7" * 64,
                "baseline_sha256": "8" * 64,
                "journal_sha256": "5" * 64,
                "admission_sha256": sha(admission),
            }
            handoff_digest = sha({"schema": "sensei.manager.proposal/1.0", "task_revision": 1, **pre_binding})
            run_record = json.loads(subprocess.run(
                [
                    "code-sensei", "--state-dir", str(state), "run", "--provider", "codex",
                    "--request", str(req_path), "--key", "proposal-m2-1",
                    "--expected-plan-digest", plan["digest"],
                    "--expected-configuration-digest", configured["configuration_digest"],
                    "--handoff-digest", handoff_digest, "--json",
                ],
                capture_output=True, text=True, check=True, env=env, cwd=root, timeout=30,
            ).stdout)["data"]
            self.assertEqual(len(calls.read_text().splitlines()), 1)

            # Apply and freeze candidate commit.
            _git(repo, env, "apply", "--index", run_record["proposal_path"])
            target.chmod(0o644)
            _git(repo, env, "commit", "-m", "apply proposal")
            head_sha = _git(repo, env, "rev-parse", "HEAD")
            diff_bytes = _git(repo, env, "diff", "--no-ext-diff", "--no-textconv", "--binary", base_sha, head_sha, "--", raw=True)
            candidate = {
                "schema": "sensei.candidate/1.0",
                "repository": str(repo),
                "base_commit": base_sha,
                "commit": head_sha,
                "tree": _git(repo, env, "rev-parse", "HEAD^{tree}"),
                "diff_sha256": _sha(diff_bytes),
                "dirty": False,
                "untracked_sha256": sha([]),
                "fixture_sha256": sha({"criterion": "sum"}),
                "environment_sha256": sha({"os": sys.platform}),
            }
            inventory = {
                "schema_version": "1.0",
                "diff_sha256": _sha(diff_bytes),
                "paths": ["arithmetic.py"],
                "hunks": [{"index": 1, "path": "arithmetic.py"}],
            }
            binding = {**pre_binding, "dispatch_sha256": "4" * 64, "candidate_sha256": sha(candidate)}
            freeze_packet = {
                "binding": binding,
                "admission": admission,
                "candidate": candidate,
                "developer_checks": [{"path": "arithmetic.py", "sha256": _sha(AFTER.encode())}],
                "inventory": inventory,
            }
            lp = _live_profile()
            good = _build_envelope_bundle(base_sha=base_sha, head_sha=head_sha, raw_diff=diff_bytes, inventory=inventory)

            # Cross-validate the exact #772 envelopes using review-sensei 33910cc7 CLI!
            req_env_file = root / "rs-req.json"
            res_env_file = root / "rs-res.json"
            req_env_file.write_bytes(canonical(good["request_envelope"]))
            res_env_file.write_bytes(canonical(good["result_envelope"]))
            for args in (
                ["envelope", "request", "--input", str(req_env_file)],
                ["envelope", "result", "--input", str(res_env_file), "--request", str(req_env_file)],
            ):
                chk = subprocess.run([str(src_review), *args], capture_output=True, text=True, timeout=20)
                self.assertEqual(chk.returncode, 0, f"{args}: stdout={chk.stdout} stderr={chk.stderr}")
                self.assertTrue(json.loads(chk.stdout)["ok"])

            # Snapshot frozen checkout BEFORE verification (#21).
            before_snap = _tree_snapshot(repo)
            before_head = _git(repo, env, "rev-parse", "HEAD")

            projection_request = {
                "provider": "codex",
                "request": request,
                "key": "proposal-m2-1",
                "spec": {
                    "subject": {"workflow_id": "wf-m2-live-lock", "task_id": "task-code", "task_revision": 1, "role": "code"},
                    "criteria_ids": ["sum"],
                    "policy_sha256": POLICY_SHA,
                    "context_sha256": CONTEXT_SHA,
                    "producer_revision": PRODUCER_REV,
                },
                "expected_plan_digest": plan["digest"],
                "expected_configuration_digest": configured["configuration_digest"],
                "handoff_digest": handoff_digest,
            }
            caps = _capabilities()
            outcome = lkp.freeze_and_settle_live_candidate(
                state_dir=state,
                run_id=run_record["run_id"],
                live_profile=lp,
                freeze_packet=freeze_packet,
                diff_bytes=diff_bytes,
                review_request_envelope=good["request_envelope"],
                review_result_envelope=good["result_envelope"],
                review_result_bytes=good["result_bytes"],
                review_outcome_bytes=good["outcome_bytes"],
                review_wheel_sha256=review_install.WHEEL_SHA256,
                review_capabilities=caps,
                import_key="m2-imp-1",
                projection_request=projection_request,
            )
            self.assertEqual(outcome["frozen"]["state"], "candidate_observed")
            self.assertFalse(outcome["frozen"]["independently_accepted"])
            self.assertEqual(outcome["settled"]["state"], "accepted")
            self.assertTrue(outcome["settled"]["independently_accepted"])
            self.assertIsNone(outcome["publication"])
            self.assertFalse(outcome["delivery_authorized"])
            self.assertEqual(outcome["projections"]["awaiting_candidate_freeze"]["checkpoint_status"], "awaiting_candidate_freeze")
            self.assertEqual(outcome["projections"]["candidate_observed"]["checkpoint_status"], "candidate_observed")
            self.assertEqual(outcome["projections"]["accepted"]["checkpoint_status"], "accepted")

            # Lost-ack idempotent replay returns identical accepted receipt.
            replayed = lkp.read_live_handoff(state_dir=state, run_id=run_record["run_id"])
            self.assertEqual(replayed, outcome["settled"])

            # Conflicting settlement & swapped/partial/held/blocking imports are refused without overwriting.
            bad_cases = [
                ("partial", _build_envelope_bundle(base_sha=base_sha, head_sha=head_sha, raw_diff=diff_bytes, inventory=inventory, coverage_complete=False, covered_hunks=0), "review_coverage_incomplete"),
                ("blocking", _build_envelope_bundle(base_sha=base_sha, head_sha=head_sha, raw_diff=diff_bytes, inventory=inventory, findings=[{"fingerprint": "fp1", "path": "arithmetic.py", "severity": "P1", "blocking": True, "status": "open"}], verdict="changes_requested"), "review_required_fixes"),
                ("held", _build_envelope_bundle(base_sha=base_sha, head_sha=head_sha, raw_diff=diff_bytes, inventory=inventory, recovery_state="held", verdict="held", ver_status="held", obligations=["reconcile_effect"]), "review_not_complete"),
                ("swapped-head", _build_envelope_bundle(base_sha=base_sha, head_sha="f" * 40, raw_diff=diff_bytes, inventory=inventory), "review_subject_mismatch"),
            ]
            for label, bad, expected_code in bad_cases:
                with self.subTest(bad_import=label), self.assertRaises(Refusal) as err:
                    lkp.freeze_and_settle_live_candidate(
                        state_dir=state,
                        run_id=run_record["run_id"],
                        live_profile=lp,
                        freeze_packet=freeze_packet,
                        diff_bytes=diff_bytes,
                        review_request_envelope=bad["request_envelope"],
                        review_result_envelope=bad["result_envelope"],
                        review_result_bytes=bad["result_bytes"],
                        review_outcome_bytes=bad["outcome_bytes"],
                        review_wheel_sha256=review_install.WHEEL_SHA256,
                        review_capabilities=caps,
                        import_key=f"m2-bad-{label}",
                    )
                self.assertEqual(err.exception.code, expected_code)
                self.assertEqual(lkp.read_live_handoff(state_dir=state, run_id=run_record["run_id"]), outcome["settled"])

            # Conflicting payload under SAME import_key (same route/model, valid not_requested+none pair) is refused.
            conflict = _build_envelope_bundle(
                base_sha=base_sha,
                head_sha=head_sha,
                raw_diff=diff_bytes,
                inventory=inventory,
                publication_status="not_requested",
                effect_certainty="none",
            )
            with self.assertRaises(Refusal) as err:
                lkp.freeze_and_settle_live_candidate(
                    state_dir=state,
                    run_id=run_record["run_id"],
                    live_profile=lp,
                    freeze_packet=freeze_packet,
                    diff_bytes=diff_bytes,
                    review_request_envelope=conflict["request_envelope"],
                    review_result_envelope=conflict["result_envelope"],
                    review_result_bytes=conflict["result_bytes"],
                    review_outcome_bytes=conflict["outcome_bytes"],
                    review_wheel_sha256=review_install.WHEEL_SHA256,
                    review_capabilities=caps,
                    import_key="m2-imp-1",
                )
            self.assertEqual(err.exception.code, "review_import_conflict")

            # Verify valid not_requested+none pair also passes both review-sensei 33910cc7 CLI & code-sensei import
            # without overwriting the already-settled run_id.
            nr_req_file = root / "rs-nr-req.json"
            nr_res_file = root / "rs-nr-res.json"
            nr_result_bytes_file = root / "rs-nr-result-bytes.json"
            nr_outcome_bytes_file = root / "rs-nr-outcome-bytes.json"
            nr_diff_file = root / "rs-nr.diff"
            nr_caps_file = root / "rs-nr-caps.json"
            nr_cand_file = root / "rs-nr-cand.json"
            nr_route_file = root / "rs-nr-route.json"
            nr_req_file.write_bytes(canonical(conflict["request_envelope"]))
            nr_res_file.write_bytes(canonical(conflict["result_envelope"]))
            nr_result_bytes_file.write_bytes(conflict["result_bytes"])
            nr_outcome_bytes_file.write_bytes(conflict["outcome_bytes"])
            nr_diff_file.write_bytes(diff_bytes)
            nr_caps_file.write_bytes(canonical(caps))
            nr_cand_file.write_bytes(canonical(candidate))
            nr_route_file.write_bytes(canonical({
                "provider": lp["review_provider"],
                "model": lp["review_model"],
                "mode": "live",
            }))
            nr_chk = subprocess.run(
                [str(src_review), "envelope", "result", "--input", str(nr_res_file), "--request", str(nr_req_file)],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(nr_chk.returncode, 0, f"not_requested+none result: {nr_chk.stdout} {nr_chk.stderr}")
            self.assertTrue(json.loads(nr_chk.stdout)["ok"])
            nr_imp_proc = subprocess.run(
                [
                    "code-sensei", "--state-dir", str(state), "review-envelope-import",
                    "--request", str(nr_req_file),
                    "--result", str(nr_res_file),
                    "--diff", str(nr_diff_file),
                    "--result-bytes", str(nr_result_bytes_file),
                    "--outcome-bytes", str(nr_outcome_bytes_file),
                    "--wheel-sha256", review_install.WHEEL_SHA256,
                    "--capabilities", str(nr_caps_file),
                    "--expected-candidate", str(nr_cand_file),
                    "--expected-policy-sha256", lp["review_policy_sha256"],
                    "--expected-route", str(nr_route_file),
                    "--import-key", "m2-imp-not-requested",
                    "--json",
                ],
                capture_output=True, text=True, env=env, cwd=root, timeout=20,
            )
            self.assertEqual(nr_imp_proc.returncode, 0, f"not_requested+none import: {nr_imp_proc.stdout} {nr_imp_proc.stderr}")
            nr_imp = json.loads(nr_imp_proc.stdout)["data"]
            self.assertTrue(nr_imp["accepted"])
            self.assertEqual(nr_imp["publication_status"], "not_requested")
            self.assertEqual(nr_imp["effect_certainty"], "none")
            self.assertTrue(nr_imp["zero_inference"])
            self.assertEqual(nr_imp["reviews_started"], 0)
            self.assertEqual(lkp.read_live_handoff(state_dir=state, run_id=run_record["run_id"]), outcome["settled"])

            # Verify zero additional Code submissions.
            self.assertEqual(len(calls.read_text().splitlines()), 1)

            # Real QA read-only check & four-role sensei.gate/1.0 readiness (#19).
            cand_sha = sha(candidate)
            qa_pass = {
                "candidate_sha256": cand_sha,
                "verdict": "passed",
                "execution_status": "completed",
                "effects": "confirmed",
                "obligations": [],
            }
            gate_pass = lkp.evaluate_live_gate_readiness(
                workflow_id="wf-m2-live-lock",
                policy_sha256=POLICY_SHA,
                candidate_sha256=cand_sha,
                code_settled=outcome["settled"],
                review_import=outcome["review_import"],
                qa_verdict=qa_pass,
                continuity_verified=True,
            )
            self.assertEqual(gate_pass["decision"], "passed")
            self.assertFalse(gate_pass["delivery_authorized"])
            self.assertIsNone(gate_pass["publication"])

            # Exit-0 verified QA failure & stale/drift hold.
            gate_fail = lkp.evaluate_live_gate_readiness(
                workflow_id="wf-m2-live-lock",
                policy_sha256=POLICY_SHA,
                candidate_sha256=cand_sha,
                code_settled=outcome["settled"],
                review_import=outcome["review_import"],
                qa_verdict={**qa_pass, "verdict": "failed"},
                continuity_verified=True,
            )
            self.assertEqual(gate_fail["decision"], "failed")
            self.assertIn("qa.verified_failure", gate_fail["obligations"])

            gate_drift = lkp.evaluate_live_gate_readiness(
                workflow_id="wf-m2-live-lock",
                policy_sha256=POLICY_SHA,
                candidate_sha256=cand_sha,
                code_settled=outcome["settled"],
                review_import=outcome["review_import"],
                qa_verdict=qa_pass,
                continuity_verified=True,
                current_candidate_status="not_verified",
                current_candidate_reason="candidate_mismatch",
            )
            self.assertEqual(gate_drift["decision"], "blocked")
            self.assertIn("current_candidate.candidate_mismatch", gate_drift["obligations"])

            # Checkout remained completely unchanged during verification (#21).
            self.assertEqual(_git(repo, env, "rev-parse", "HEAD"), before_head)
            self.assertEqual(_tree_snapshot(repo), before_snap)

            # Verify #7 read-only QA invoice replay (baseline fails, candidate passes) with zero writes to producer fixtures.
            qa_src = self._require_env("QA_SENSEI_SOURCE")
            qa_cases = (
                ("baseline", 1, "bd714e088be5269cd43833e945d8c5e25d7b30f75f6bdc607d50dc3ac6618c59"),
                ("candidate", 0, "a5f572467ed185a4102ca7caa0dca651895097df5575819a12fddfe33e3fc603"),
            )
            for case, expected_exit, expected_export_sha in qa_cases:
                case_dir = qa_src / "fixtures" / "manager-m1" / "v1" / case
                bundle = case_dir / "bundle"
                export_file = case_dir / "export.json"
                candidate_file = case_dir / "candidate.json"
                manifest_file = bundle / "manifest.json"
                for path in (bundle, export_file, candidate_file, manifest_file):
                    self.assertTrue(path.exists(), f"Missing pinned QA fixture path: {path}")
                plan_sha = json.loads(manifest_file.read_text(encoding="utf-8"))["plan_sha256"]
                self.assertEqual(_sha(export_file.read_bytes()), expected_export_sha)
                snap_before = _tree_snapshot(case_dir)
                verify_res = subprocess.run(
                    [
                        "qa-sensei", "verify-export",
                        "--bundle", str(bundle),
                        "--candidate", str(candidate_file),
                        "--task-id", "qa",
                        "--suite", "invoice-total",
                        "--export", str(export_file),
                        "--export-sha256", expected_export_sha,
                        "--plan-sha256", plan_sha,
                    ],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(verify_res.returncode, 0, f"qa-sensei verify-export {case}: {verify_res.stdout} {verify_res.stderr}")
                gate_res = subprocess.run(
                    ["qa-sensei", "gate", "--bundle", str(bundle)],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(gate_res.returncode, expected_exit, f"qa-sensei gate {case}: {gate_res.stdout} {gate_res.stderr}")
                self.assertEqual(_tree_snapshot(case_dir), snap_before)

    def test_04_wheel_peer_import_isolation_across_all_four_wheels(self):
        wheels = self._require_env("M2_QUALIFICATION_WHEELS")
        modules = {
            "manager-sensei": ("manager_sensei",),
            "code-sensei": ("code_sensei",),
            "review-sensei": ("review_sensei",),
            "qa-sensei": ("qasensei", "qasensei_contracts"),
        }
        pkg_owner = {mod: name for name, mods in modules.items() for mod in mods}
        for name in modules:
            candidates = sorted(wheels.glob(name.replace("-", "_") + "-*.whl"))
            self.assertEqual(len(candidates), 1, f"Expected 1 wheel for {name}, got {candidates}")
            with zipfile.ZipFile(candidates[0]) as zf:
                for member in zf.namelist():
                    if not member.endswith(".py"):
                        continue
                    tree = ast.parse(zf.read(member), filename=member)
                    for node in ast.walk(tree):
                        targets = []
                        if isinstance(node, ast.Import):
                            targets = [a.name for a in node.names]
                        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                            if (
                                name == "code-sensei"
                                and member == "code_sensei/manager_handoff.py"
                                and node.module == "manager_sensei.review_exchange"
                                and [a.name for a in node.names] == ["read_handoff_v1"]
                            ):
                                continue
                            targets = [node.module]
                        for mod in targets:
                            owner = pkg_owner.get(mod.partition(".")[0], name)
                            self.assertEqual(owner, name, f"Disallowed peer import in {name}:{member}: {mod}")


if __name__ == "__main__":
    unittest.main()
