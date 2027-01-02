"""Tests for EN-M1 (#183), EN-M5 (#184), and all 8 Manager activation cases (S0..R0).

Verifies CLI and typed library parity across:
- Core absent (lazy optional import invariant)
- Core installed but unactivated (standalone unchanged)
- Incompatible same-version Core build (missing hooks / wrong capability digest)
- Compatible Core build (real sensei-core when available locally, plus self-contained
  in-process contract tests so public CI stays 100% self-contained)
"""
from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import urllib.error

from core_snapshot_fixtures import fact, local_repo
from manager_sensei import cli, planner_transport
from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.core_activation import (
    ACTIVATION_SCHEMA,
    DIAGNOSTIC_SCHEMA,
    ManagerCoreOptions,
    PINNED_CAPABILITY_DIGEST,
    explain_manager_activation,
    format_manager_explanation_human,
    resolve_manager_activation,
    run_initiative_impact,
)
from manager_sensei.native_effects import (
    ALL_COUNTERS,
    evaluate_effect_verdict,
    observe_native_effects,
    read_effect_record,
    write_effect_record,
)
from manager_sensei.planner_contracts import PlannerDispatchHold
from manager_sensei.planner_orchestrator import PLANNER_DRAFT_SCHEMA, run_model_planner
from manager_sensei.planner_stages import source_requirement_digest
from manager_sensei.workspace_adapter import (
    backup_manager_workspace_run,
    bind_manager_run,
    inspect_manager_run,
    restore_manager_workspace_run,
    resume_manager_run,
)
from manager_sensei.workspace_planner_journal import JOURNAL
from native_planner_fixture import NativePlannerFixtureCase
from test_planner_orchestrator import _arch, _delivery, _pm_brief, _request
from test_protected_planner_m3 import _LoopbackPlannerServer, _loopback_planner_cfg
from test_sensei_core_2 import evidence, story
from test_sensei_core_4 import HTTP

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _optional_core_src() -> Path | None:
    if os.environ.get("MANAGER_TEST_IGNORE_SIBLING_CORE") == "1":
        return None
    env_path = os.environ.get("SENSEI_CORE_SRC")
    if env_path and Path(env_path).is_dir():
        return Path(env_path)
    sibling = _REPO_ROOT.parent / "sensei-core-enablement" / "src"
    if sibling.is_dir():
        return sibling
    return None


def _has_installed_core_activation() -> bool:
    if os.environ.get("MANAGER_TEST_IGNORE_SIBLING_CORE") == "1":
        return False
    import importlib.util

    try:
        if importlib.util.find_spec("sensei_core") is None:
            return False
        return importlib.util.find_spec("sensei_core.activation") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _run_manager_cli_subprocess(
    argv: list[str],
    *,
    extra_pythonpath: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
    cwd: Path | None = None,
    check_no_core_import: bool = False,
) -> tuple[int, str, str]:
    paths = [str(_REPO_ROOT)]
    if extra_pythonpath:
        paths.extend(extra_pythonpath)
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "PYTHONPATH": os.pathsep.join(paths),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if extra_env:
        env.update(extra_env)
    if check_no_core_import:
        code = (
            "import sys\n"
            "from manager_sensei import cli\n"
            f"rc = cli.main({argv!r})\n"
            "assert 'sensei_core' not in sys.modules, 'sensei_core was unexpectedly imported'\n"
            "raise SystemExit(rc)\n"
        )
        cmd = [sys.executable, "-B", "-c", code]
    else:
        cmd = [sys.executable, "-B", "-m", "manager_sensei", *argv]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd or _REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _write_impact_bundle(root: Path, *, stale_tree: bool = False) -> tuple[Path, dict, dict]:
    src_root = local_repo(root, "orchard", {
        "src/evidence/anchors.py": b"def anchors():\n    return 1\n",
        "src/evidence/renames.py": b"def renames():\n    return 2\n",
    })
    facts = [fact(src_root, "orchard", f"src/evidence/{n}.py", n) for n in ("anchors", "renames")]
    scopes = [
        story("S1", "orchard", "src/evidence/anchors.py", obligations=["C-R1"]),
        story("S2", "orchard", "src/evidence/renames.py", obligations=["C-R2"], predecessors=["S1"]),
    ]
    inputs = evidence({"orchard": src_root}, facts, scopes)
    grant = json.loads(json.dumps(inputs["grant"]))
    if stale_tree:
        grant["repositories"][0]["tree"] = "0" * 40
    bundle_dir = root / "impact_bundle"
    bundle_dir.mkdir(exist_ok=True)
    (bundle_dir / "snapshot.json").write_bytes(inputs["raw"])
    (bundle_dir / "grant.json").write_bytes(canonical(grant))
    (bundle_dir / "roots.json").write_bytes(canonical(inputs["roots"]))
    bundle_path = bundle_dir / "impact.json"
    bundle_path.write_bytes(canonical({
        "snapshot": "snapshot.json",
        "grant": "grant.json",
        "roots": "roots.json",
        "request": inputs["request"],
    }))
    req = _request(
        initiative_id="INIT-M1-BUNDLE",
        repository="example/orchard",
        base_commit=inputs["grant"]["repositories"][0]["commit"],
    )
    return bundle_path, inputs, req


def _make_incompatible_same_version_core(dest: Path) -> Path:
    """Create a synthetic same-version sensei_core 0.1.0 build missing activation hooks."""
    pkg = dest / "sensei_core"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
    return dest


def _make_compatible_core_double(dest: Path) -> Path:
    """Create a faithful in-tempdir `sensei_core` double matching `sensei.activation/1`.

    Used automatically when real `sensei_core` is not installed (e.g., public CI)
    so every activation-matrix test runs with zero skips.
    """
    pkg = dest / "sensei_core"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
    activation_code = f'''from __future__ import annotations
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

CORE_VERSION = "0.1.0"
CAPABILITY_DIGEST = {PINNED_CAPABILITY_DIGEST!r}
KNOWN_CAPABILITIES = frozenset({{
    "activation.v1",
    "context.packing.v1",
    "context.ranking.v1",
    "envelope.v1",
    "knowledge.managed_index.v1",
    "knowledge.v1",
    "privacy.boundary.v1",
    "privacy.session.v1",
    "providers.route.v1",
    "usage.reservations.v1",
    "workspace.v1",
}})
MODE_RANK = {{"standalone": 0, "preview": 1, "enabled": 2}}


@dataclass(frozen=True)
class ActivationRequest:
    product: str
    workflow: str
    route_class: str = "offline"
    requested_mode: str | None = None
    profile_path: Path | None = None
    required_capabilities: tuple[str, ...] = ()
    admitted_mode: str | None = None
    grant_state: str = "unspecified"
    source_state: str = "unspecified"
    destination_state: str = "unspecified"
    coverage: str = "unknown"
    cache_decision: str = "none"
    budget_state: str = "unspecified"
    expected_capability_digest: str | None = None


def describe_core_build() -> dict[str, Any]:
    return {{"core_version": CORE_VERSION, "capability_digest": CAPABILITY_DIGEST, "capabilities": sorted(KNOWN_CAPABILITIES)}}


def check_compatibility(expected_capability_digest: str | None = None) -> dict[str, Any]:
    if expected_capability_digest is not None and expected_capability_digest != CAPABILITY_DIGEST:
        return {{
            "status": "incompatible",
            "reason_code": "incompatible_build",
            "adapter_kind": "same_version_wrong_build",
            "hooks_verified": False,
            "core_version": CORE_VERSION,
            "capability_digest": CAPABILITY_DIGEST,
        }}
    return {{
        "status": "compatible",
        "reason_code": "ok",
        "adapter_kind": "in_process",
        "hooks_verified": True,
        "core_version": CORE_VERSION,
        "capability_digest": CAPABILITY_DIGEST,
    }}


def _resolve_profile(path: Path | None, product: str, workflow: str):
    mode = "standalone"
    origins = ["builtin_default"]
    limits = {{
        "allow_network": False,
        "budget_units": 0,
        "privacy": "strict",
        "allowed_routes": ["offline"],
        "cache_enabled": False,
    }}
    fps: dict[str, str] = {{}}
    if path is None:
        return mode, origins, limits, fps
    raw = Path(path).read_bytes()
    fps["profile_sha256"] = sha256(raw).hexdigest()
    doc = json.loads(raw.decode("utf-8"))
    defaults = doc.get("defaults") or {{}}
    if "mode" in defaults:
        mode = defaults["mode"]
        origins.append("profile:defaults")
    if isinstance(defaults.get("limits"), dict):
        limits.update(defaults["limits"])
    prod = (doc.get("products") or {{}}).get(product) or {{}}
    if "mode" in prod:
        mode = prod["mode"]
        origins.append(f"profile:product:{{product}}")
    if isinstance(prod.get("limits"), dict):
        limits.update(prod["limits"])
    wf = (prod.get("workflows") or {{}}).get(workflow) or {{}}
    if "mode" in wf:
        mode = wf["mode"]
        origins.append(f"profile:workflow:{{workflow}}")
    if isinstance(wf.get("limits"), dict):
        limits.update(wf["limits"])
    return mode, origins, limits, fps


def resolve_activation(req: ActivationRequest) -> dict[str, Any]:
    prof_mode, origins, limits, fps = _resolve_profile(req.profile_path, req.product, req.workflow)
    effective = req.requested_mode if req.requested_mode is not None else prof_mode
    requested = req.requested_mode or effective
    if req.requested_mode is not None:
        origins = [*origins, "invocation"]
    compat = check_compatibility(req.expected_capability_digest)
    cap_states = {{c: ("available" if c in KNOWN_CAPABILITIES else "missing") for c in req.required_capabilities}}

    status = "ready"
    reason_code = "standalone_default" if effective == "standalone" else (
        "preview_ready" if effective == "preview" else "enabled_ready"
    )
    exit_code = 0

    if req.admitted_mode in MODE_RANK and MODE_RANK[effective] < MODE_RANK[req.admitted_mode]:
        status, reason_code, exit_code = "refused", "admitted_downgrade_forbidden", 1
    elif effective != "standalone" and compat["status"] != "compatible":
        status, reason_code, exit_code = "hold", "incompatible_build", 1
    elif effective != "standalone" and any(v != "available" for v in cap_states.values()):
        status, reason_code, exit_code = "hold", "unsupported_capability", 1
    elif effective == "enabled" and req.route_class not in limits.get("allowed_routes", ["offline"]):
        status, reason_code, exit_code = "hold", "unsupported_route", 1
    elif effective == "enabled" and req.route_class != "offline" and not limits.get("allow_network", False):
        status, reason_code, exit_code = "hold", "unsupported_route", 1
    elif effective == "enabled" and req.route_class != "offline" and int(limits.get("budget_units", 0)) <= 0:
        status, reason_code, exit_code = "hold", "insufficient_budget", 1

    return {{
        "schema": "sensei.activation-explain/1",
        "product": req.product,
        "workflow": req.workflow,
        "route_class": req.route_class,
        "requested_mode": requested,
        "effective_mode": effective,
        "core_version": CORE_VERSION,
        "capability_digest": CAPABILITY_DIGEST,
        "adapter_compatibility": compat,
        "capabilities": cap_states,
        "qualification_scope": "offline_only" if req.route_class == "offline" else "local_synthetic_only",
        "config_origins": {{"mode": origins}},
        "effective_limits": limits,
        "allowed_effects": {{
            "local_read": True,
            "local_write": effective == "enabled",
            "network": effective == "enabled" and bool(limits.get("allow_network")),
            "dispatch": effective == "enabled",
            "scheduling": effective == "enabled",
            "authorization": False,
        }},
        "input_fingerprints": fps,
        "coverage": req.coverage,
        "cache_decision": req.cache_decision,
        "budget_state": "zero" if int(limits.get("budget_units", 0)) <= 0 else "bounded",
        "status": status,
        "reason_code": reason_code,
        "affected_field": None,
        "next_action": reason_code,
        "remediation": reason_code,
        "exit_code": exit_code,
        "authorization_granted": False,
        "effects_occurred": False,
    }}


def explain_activation(req: ActivationRequest) -> dict[str, Any]:
    return resolve_activation(req)


def format_explanation_human(doc: dict[str, Any]) -> str:
    compat = doc["adapter_compatibility"]
    limits = doc["effective_limits"]
    return "\\n".join([
        f"schema: {{doc['schema']}}",
        f"product: {{doc['product']}}",
        f"workflow: {{doc['workflow']}}",
        f"route_class: {{doc['route_class']}}",
        f"mode: requested={{doc['requested_mode']}} effective={{doc['effective_mode']}}",
        f"core_version: {{doc['core_version'] or 'none'}}",
        f"capability_digest: {{doc['capability_digest'] or 'none'}}",
        (
            "adapter_compatibility: "
            f"status={{compat['status']}} adapter={{compat['adapter_kind']}} "
            f"hooks_verified={{str(compat['hooks_verified']).lower()}} reason={{compat['reason_code']}}"
        ),
        f"qualification_scope: {{doc['qualification_scope']}}",
        f"status: {{doc['status']}}",
        f"reason_code: {{doc['reason_code']}}",
        f"exit_code: {{doc['exit_code']}}",
        f"authorization_granted: {{str(doc['authorization_granted']).lower()}}",
        f"effects_occurred: {{str(doc['effects_occurred']).lower()}}",
        (
            "effective_limits: "
            f"allow_network={{str(limits['allow_network']).lower()}} "
            f"budget_units={{limits['budget_units']}} privacy={{limits['privacy']}} "
            f"cache_enabled={{str(limits['cache_enabled']).lower()}} "
            f"allowed_routes={{','.join(limits['allowed_routes'])}}"
        ),
        f"next_action: {{doc['next_action']}}",
    ]) + "\\n"
'''
    (pkg / "activation.py").write_text(activation_code, encoding="utf-8")
    return dest


class CoreActivationM1AndM5Tests(NativePlannerFixtureCase):
    def test_m1_profile_validation_precedence_and_explain_human_json_parity(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()

            # 1. Invalid mode, duplicate key, unknown field, and credential field fail closed (exit 2).
            bad_dup = root / "dup.json"
            bad_dup.write_text('{"schema": "sensei.activation/1", "schema": "sensei.activation/1"}', encoding="utf-8")
            doc_dup, human_dup, rc_dup = explain_manager_activation(ManagerCoreOptions(core_profile=bad_dup, core_explain=True))
            self.assertEqual((rc_dup, doc_dup["reason_code"]), (2, "duplicate_key"))
            self.assertIn("reason_code: duplicate_key", human_dup)
            self.assertFalse(doc_dup["authorization_granted"])
            self.assertFalse(doc_dup["effects_occurred"])

            bad_cred = root / "cred.json"
            bad_cred.write_text(json.dumps({"schema": ACTIVATION_SCHEMA, "defaults": {"api_key": "nope"}}), encoding="utf-8")
            doc_cred, _, rc_cred = explain_manager_activation(ManagerCoreOptions(core_profile=bad_cred, core_explain=True))
            self.assertEqual((rc_cred, doc_cred["reason_code"]), (2, "credential_field_forbidden"))

            doc_mode, _, rc_mode = explain_manager_activation(ManagerCoreOptions(core_mode="bogus", core_explain=True))
            self.assertEqual((rc_mode, doc_mode["reason_code"]), (2, "invalid_mode"))

            # 2. CLI --core-explain --json vs human --core-explain parity (Core absent -> standalone default ready).
            rc_j, out_j, err_j = _run_manager_cli_subprocess(["--core-explain", "--json"], check_no_core_import=True)
            self.assertEqual(rc_j, 0, err_j)
            parsed_j = json.loads(out_j)
            self.assertEqual(parsed_j["schema"], DIAGNOSTIC_SCHEMA)
            self.assertEqual((parsed_j["effective_mode"], parsed_j["reason_code"]), ("standalone", "standalone_default"))
            self.assertFalse(parsed_j["authorization_granted"])
            self.assertFalse(parsed_j["effects_occurred"])

            rc_h, out_h, err_h = _run_manager_cli_subprocess(["--core-explain"], check_no_core_import=True)
            self.assertEqual(rc_h, 0, err_h)
            self.assertEqual(out_h, format_manager_explanation_human(parsed_j))

            # 3. Sibling workflow stays standalone when profile activates only `initiative`.
            profile_path = root / "profile.json"
            profile_path.write_text(json.dumps({
                "schema": ACTIVATION_SCHEMA,
                "defaults": {"mode": "standalone"},
                "products": {
                    "manager-sensei": {
                        "workflows": {
                            "initiative": {"mode": "preview"},
                            "backlog": {"mode": "standalone"},
                        }
                    }
                },
            }), encoding="utf-8")
            # Core absent: `backlog` remains standalone (exit 0), `initiative` holds with core_absent (exit 1)!
            rc_sib, out_sib, _ = _run_manager_cli_subprocess([
                "--core-explain", "--json", "--core-profile", str(profile_path), "--core-workflow", "backlog",
            ], check_no_core_import=True)
            self.assertEqual(rc_sib, 0)
            self.assertEqual(json.loads(out_sib)["effective_mode"], "standalone")

            rc_init, out_init, _ = _run_manager_cli_subprocess([
                "--core-explain", "--json", "--core-profile", str(profile_path), "--core-workflow", "initiative",
            ], check_no_core_import=True)
            self.assertEqual(rc_init, 1)
            init_doc = json.loads(out_init)
            self.assertEqual((init_doc["effective_mode"], init_doc["reason_code"]), ("preview", "core_absent"))

            # 4. Invocation override beats workflow default (standalone override on preview workflow).
            rc_ovr, out_ovr, _ = _run_manager_cli_subprocess([
                "--core-explain", "--json", "--core-profile", str(profile_path),
                "--core-workflow", "initiative", "--core-mode", "standalone",
            ], check_no_core_import=True)
            self.assertEqual(rc_ovr, 0)
            self.assertEqual(json.loads(out_ovr)["effective_mode"], "standalone")

    def test_s0_and_e1_core_absent_and_same_version_incompatible_build(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            bundle_path, _, req = _write_impact_bundle(root)
            req_path = root / "req.json"
            req_path.write_bytes(canonical(req))

            # S0: Standalone with Core absent -> default behavior, 0 Core import, exit 0.
            rc_s0, out_s0, err_s0 = _run_manager_cli_subprocess(
                ["initiative", "impact", "--input", str(bundle_path)],
                cwd=root,
                check_no_core_import=True,
            )
            self.assertEqual(rc_s0, 0, err_s0)
            s0_doc = json.loads(out_s0)
            self.assertTrue(s0_doc["ok"])
            self.assertEqual(s0_doc["data"]["status"], "ready")
            self.assertFalse(s0_doc["data"]["delivery_authorized"])

            # E1a: Enabled requested with Core absent -> structured hold (core_absent, exit 1), 0 effects.
            rc_e1a, out_e1a, _ = _run_manager_cli_subprocess(
                ["initiative", "plan", "--input", str(req_path), "--proposal-source", "model",
                 "--impact-input", str(bundle_path), "--core-mode", "enabled"],
                cwd=root,
                check_no_core_import=True,
            )
            self.assertEqual(rc_e1a, 1)
            e1a_doc = json.loads(out_e1a)["data"]
            self.assertEqual((e1a_doc["status"], e1a_doc["reason_code"]), ("hold", "core_absent"))
            self.assertFalse(e1a_doc["effects_occurred"])

            # E1b: Same-version wrong build (sensei_core 0.1.0 missing activation hooks) -> incompatible_build (exit 1)!
            bad_core_dir = _make_incompatible_same_version_core(root / "bad_core")
            rc_e1b, out_e1b, _ = _run_manager_cli_subprocess(
                ["--core-explain", "--json", "--core-mode", "enabled"],
                extra_pythonpath=[str(bad_core_dir)],
                cwd=root,
            )
            self.assertEqual(rc_e1b, 1)
            e1b_doc = json.loads(out_e1b)
            self.assertEqual((e1b_doc["status"], e1b_doc["reason_code"]), ("hold", "incompatible_build"))
            self.assertEqual(e1b_doc["adapter_compatibility"]["adapter_kind"], "same_version_wrong_build")
            # E1c: Crashing same-version Core builds (RuntimeError / AssertionError) -> incompatible_build, no crash!
            for idx, stmt in enumerate(('raise RuntimeError("corrupted build")\n', 'assert False, "bad assert"\n')):
                crash_core_dir = root / f"crash_core_{idx}"
                crash_pkg = crash_core_dir / "sensei_core"
                crash_pkg.mkdir(parents=True)
                (crash_pkg / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
                (crash_pkg / "activation.py").write_text(stmt, encoding="utf-8")
                rc_e1c, out_e1c, err_e1c = _run_manager_cli_subprocess(
                    ["--core-explain", "--json", "--core-mode", "enabled"],
                    extra_pythonpath=[str(crash_core_dir)],
                    cwd=root,
                )
                self.assertEqual(rc_e1c, 1, err_e1c)
                e1c_doc = json.loads(out_e1c)
                self.assertEqual((e1c_doc["status"], e1c_doc["reason_code"]), ("hold", "incompatible_build"))
                self.assertEqual(e1c_doc["core_version"], "0.1.0")
                self.assertFalse(e1c_doc["effects_occurred"])

            # Bare CLI without subcommand and without --core-explain still refuses with invalid_cli (exit 2).
            rc_bare, out_bare, _ = _run_manager_cli_subprocess([], cwd=root, check_no_core_import=True)
            self.assertEqual(rc_bare, 2)
            self.assertEqual(json.loads(out_bare)["error"]["code"], "invalid_cli")

            # RS-79AFF3 / RS-1CE9D6: admitted_mode='enabled' refuses downgrade to standalone, preview, or omitted flags!
            for bad_mode in (None, "standalone", "preview"):
                doc_omit = resolve_manager_activation(
                    ManagerCoreOptions(core_mode=bad_mode, workflow="initiative", route_class="api", admitted_mode="enabled")
                )
                self.assertEqual((doc_omit["status"], doc_omit["reason_code"], doc_omit["exit_code"]),
                                 ("refused", "admitted_downgrade_forbidden", 1))

    def test_s1_p0_p1_e0_e1_e2_r0_full_activation_matrix_and_per_workflow_rollback(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            core_src = _optional_core_src()
            if core_src is None and not _has_installed_core_activation():
                # Public CI without private sensei-core checkout: run against a faithful
                # in-tempdir compatible double so the full S1..R0 matrix runs with 0 skips!
                core_src = _make_compatible_core_double(root / "compat_core")
            extra_paths = [str(core_src)] if core_src is not None else []
            bundle_path, inputs, req = _write_impact_bundle(root)
            stale_dir = root / "stale_case"
            stale_dir.mkdir()
            stale_bundle_path, _, stale_req = _write_impact_bundle(stale_dir, stale_tree=True)

            req_path = root / "req.json"
            req_path.write_bytes(canonical(req))
            stale_req_path = stale_dir / "req.json"
            stale_req_path.write_bytes(canonical(stale_req))

            profile_path = root / "profile.json"
            profile_path.write_text(json.dumps({
                "schema": ACTIVATION_SCHEMA,
                "defaults": {
                    "mode": "standalone",
                    "limits": {
                        "allow_network": True,
                        "budget_units": 10,
                        "privacy": "strict",
                        "allowed_routes": ["offline", "api"],
                        "cache_enabled": True,
                    },
                },
                "products": {
                    "manager-sensei": {
                        "workflows": {
                            "initiative": {
                                "mode": "enabled",
                                "capabilities": ["activation.v1", "knowledge.v1", "knowledge.managed_index.v1"],
                            },
                            "backlog": {"mode": "standalone"},
                        }
                    }
                },
            }), encoding="utf-8")

            # --- S1: Core installed, unactivated standalone CLI ---
            rc_s1, out_s1, err_s1 = _run_manager_cli_subprocess(
                ["initiative", "impact", "--input", str(bundle_path)],
                extra_pythonpath=extra_paths,
                cwd=root,
                check_no_core_import=True,
            )
            self.assertEqual(rc_s1, 0, err_s1)
            self.assertEqual(json.loads(out_s1)["data"]["status"], "ready")

            # --- P0: Preview via CLI (`initiative impact` and `initiative plan --impact-input`) ---
            obs_dir = root / "preview_obs"
            obs_dir.mkdir()
            with observe_native_effects([obs_dir], attempt_id="p0-cli-preview") as obs_p0:
                rc_p0_imp, out_p0_imp, err_p0_imp = _run_manager_cli_subprocess(
                    ["initiative", "impact", "--input", str(bundle_path), "--core-mode", "preview"],
                    extra_pythonpath=extra_paths,
                    cwd=obs_dir,
                )
                rc_p0_plan, out_p0_plan, err_p0_plan = _run_manager_cli_subprocess(
                    ["initiative", "plan", "--input", str(req_path), "--proposal-source", "model",
                     "--impact-input", str(bundle_path), "--core-mode", "preview"],
                    extra_pythonpath=extra_paths,
                    cwd=obs_dir,
                )
            self.assertEqual(rc_p0_imp, 0, err_p0_imp)
            self.assertEqual(rc_p0_plan, 0, err_p0_plan)
            p0_plan_data = json.loads(out_p0_plan)["data"]
            self.assertEqual(p0_plan_data["mode"], "preview")
            self.assertEqual(p0_plan_data["status"], "ready")
            self.assertEqual(p0_plan_data["calls_made"], 0)
            self.assertIsNone(p0_plan_data["plan"])
            self.assertEqual(p0_plan_data["proposed_batches"], [["S1"], ["S2"]])
            self.assertFalse(p0_plan_data["delivery_authorized"])
            self.assertFalse(p0_plan_data["effects_occurred"])
            self.assertEqual(obs_p0.deltas, dict.fromkeys(ALL_COUNTERS, 0))

            # RS-1B0726 / RS-58539B: Preview MUST still honor initiative_starts_enabled() and validate --input!
            rc_dis, out_dis, _ = _run_manager_cli_subprocess(
                ["initiative", "plan", "--input", str(req_path), "--proposal-source", "model", "--core-mode", "preview"],
                extra_pythonpath=extra_paths,
                extra_env={"MANAGER_INITIATIVE_DISABLED": "1"},
                cwd=obs_dir,
            )
            self.assertEqual(rc_dis, 3)
            self.assertEqual(json.loads(out_dis)["error"]["code"], "initiative_disabled")

            bad_req_path = root / "bad_req.json"
            bad_req_path.write_text('{"input_kind": "unsupported_kind"}', encoding="utf-8")
            rc_bad_in, out_bad_in, _ = _run_manager_cli_subprocess(
                ["initiative", "plan", "--input", str(bad_req_path), "--proposal-source", "model", "--core-mode", "preview"],
                extra_pythonpath=extra_paths,
                cwd=obs_dir,
            )
            self.assertEqual(rc_bad_in, 2)
            self.assertFalse(json.loads(out_bad_in)["ok"])
            self.assertEqual(json.loads(out_bad_in)["error"]["code"], "invalid_contract")

            # --- P1: Preview with stale baseline -> explicit hold, 0 effects ---
            with observe_native_effects([obs_dir], attempt_id="p1-cli-stale") as obs_p1:
                rc_p1, out_p1, _ = _run_manager_cli_subprocess(
                    ["initiative", "plan", "--input", str(stale_req_path), "--proposal-source", "model",
                     "--impact-input", str(stale_bundle_path), "--core-mode", "preview"],
                    extra_pythonpath=extra_paths,
                    cwd=obs_dir,
                )
            self.assertEqual(rc_p1, 3)
            p1_data = json.loads(out_p1)["data"]
            self.assertEqual(p1_data["status"], "hold")
            self.assertEqual(p1_data["impact"]["snapshot"]["status"], "stale")
            self.assertFalse(p1_data["effects_occurred"])
            self.assertEqual(obs_p1.deltas, dict.fromkeys(ALL_COUNTERS, 0))

            # --- Now load compatible Core in-process for E0, E1, E2, R0 ---
            if core_src is not None:
                sys.path.insert(0, str(core_src))
            try:
                # Verify Core conformance vectors against resolve_manager_activation!
                doc_exp, human_exp, rc_exp = explain_manager_activation(
                    ManagerCoreOptions(core_profile=profile_path, core_explain=True, workflow="initiative", route_class="api")
                )
                self.assertEqual(rc_exp, 0)
                self.assertEqual(doc_exp["effective_mode"], "enabled")
                self.assertEqual(doc_exp["capability_digest"], PINNED_CAPABILITY_DIGEST)
                self.assertIn("effective=enabled", human_exp)
                self.assertFalse(doc_exp["authorization_granted"])
                self.assertFalse(doc_exp["effects_occurred"])

                # E1c: Unknown capability & wrong expected capability digest hold before effects!
                doc_cap, _, rc_cap = explain_manager_activation(
                    ManagerCoreOptions(
                        core_mode="enabled",
                        workflow="initiative",
                        required_capabilities=("activation.v1", "future.unknown.v9"),
                    )
                )
                self.assertEqual((rc_cap, doc_cap["reason_code"]), (1, "unsupported_capability"))

                doc_dig, _, rc_dig = explain_manager_activation(
                    ManagerCoreOptions(
                        core_mode="enabled",
                        workflow="initiative",
                        expected_capability_digest="0" * 64,
                    )
                )
                self.assertEqual((rc_dig, doc_dig["reason_code"]), (1, "incompatible_build"))

                # E0 + E2 + R0: Enabled loopback model plan in workspace, terminal replay, lost-ack, eviction, fresh readback, per-workflow rollback!
                brief = _pm_brief(req)
                arch = _arch(req, brief)
                delivery = _delivery(req, arch)
                with _LoopbackPlannerServer({"pm-fixture": brief, "arch-fixture": arch, "tl-fixture": delivery}) as srv:
                    cfg = _loopback_planner_cfg(srv.endpoint)
                    workspace = root / "ws_e0"
                    initial_draft = {
                        "schema": PLANNER_DRAFT_SCHEMA,
                        "source_requirement_sha256": source_requirement_digest(req),
                        "effective_plan_digest": None,
                        "stages": {},
                        "compiled_plan": None,
                    }
                    bound = bind_manager_run(
                        workspace,
                        repository_id=req["repository"],
                        native_run_id="e0-enabled-run",
                        planner_draft=initial_draft,
                        planner_source_request=req,
                    )
                    enabled_opts = ManagerCoreOptions(
                        core_profile=profile_path,
                        workflow="initiative",
                        route_class="api",
                    )
                    res_e0 = resume_manager_run(
                        workspace,
                        bound["run_namespace"],
                        planner_config=cfg,
                        replan_changed_stages=True,
                        core_options=enabled_opts,
                    )
                    self.assertEqual((res_e0["status"], res_e0["calls_made"]), ("ok", 3))
                    self.assertFalse(res_e0["delivery_authorized"])

                    # Verify saved draft recorded activation_mode == "enabled".
                    saved_draft = json.loads((Path(bound["run_dir"]) / "checkpoints" / "planner-draft.json").read_bytes())
                    self.assertEqual(saved_draft.get("activation_mode"), "enabled")
                    self.assertEqual(saved_draft.get("core_capability_digest"), PINNED_CAPABILITY_DIGEST)

                    # E2a: Terminal replay adds exact ZERO effects across all 7 native counters!
                    with observe_native_effects([workspace], server=srv, attempt_id="e2-terminal-replay") as obs_rep:
                        replayed = resume_manager_run(
                            workspace,
                            bound["run_namespace"],
                            planner_config=cfg,
                            replan_changed_stages=True,
                            core_options=enabled_opts,
                        )
                        obs_rep.record_result(replayed)
                    self.assertEqual(replayed["calls_made"], 0)
                    self.assertEqual(obs_rep.deltas, dict.fromkeys(ALL_COUNTERS, 0))
                    self.assertTrue(evaluate_effect_verdict(obs_rep.record)["clean"])

                    # E2b: Fresh-process readback of redacted observer record!
                    eff_path = root / "e2-effects.json"
                    write_effect_record(eff_path, obs_rep.record)
                    fresh = read_effect_record(eff_path)
                    self.assertTrue(evaluate_effect_verdict(fresh)["clean"])

                    # E2c: Read-only backup cannot take over writer or schedule work!
                    bak_dir = root / "ws_e0_backup"
                    backup_manager_workspace_run(workspace, bound["run_namespace"], bak_dir, archive_id="e2-ro-bak")
                    ws_ro = root / "ws_e0_ro"
                    ro_info = restore_manager_workspace_run(bak_dir, ws_ro, mode="read_only")
                    with self.assertRaises(Refusal) as caught_ro:
                        resume_manager_run(ws_ro, ro_info["run_namespace"], planner_config=cfg, core_options=enabled_opts)
                    self.assertEqual(caught_ro.exception.code, "inspect_only_replica")

                    # E2d: Lost acknowledgement on an enabled run stays uncertain (no duplicate redispatch)
                    # AND if Core disappears later, resume holds without deleting planner-attempts.json!
                    ws_lost = root / "ws_lost_ack"
                    bound_lost = bind_manager_run(
                        ws_lost,
                        repository_id=req["repository"],
                        native_run_id="e2-lost-ack",
                        planner_draft=initial_draft,
                        planner_source_request=req,
                    )
                    lost_server = HTTP(error=urllib.error.URLError("lost ack"))
                    with patch.object(planner_transport.urllib.request, "build_opener", return_value=lost_server):
                        with self.assertRaises(PlannerDispatchHold) as caught_lost:
                            resume_manager_run(
                                ws_lost,
                                bound_lost["run_namespace"],
                                planner_config=cfg,
                                replan_changed_stages=True,
                                core_options=enabled_opts,
                            )
                        self.assertEqual(caught_lost.exception.code, "planner_attempt_uncertain")
                    j_path = Path(bound_lost["run_dir"]) / "checkpoints" / JOURNAL
                    self.assertTrue(j_path.exists())
                    orig_j_bytes = j_path.read_bytes()
                    # Second resume keeps uncertain attempt pending with 0 new sends.
                    with patch.object(planner_transport.urllib.request, "build_opener", return_value=lost_server):
                        with self.assertRaises(PlannerDispatchHold):
                            resume_manager_run(
                                ws_lost,
                                bound_lost["run_namespace"],
                                planner_config=cfg,
                                replan_changed_stages=True,
                                core_options=enabled_opts,
                            )
                    self.assertEqual(len(lost_server.sent), 1)
                    self.assertEqual(j_path.read_bytes(), orig_j_bytes)

                    # R0: Per-workflow rollback!
                    # 1. Previously admitted `enabled` draft refuses downgrade to `standalone`
                    #    whether core_mode is explicitly standalone, omitted, or carries forged admitted_mode!
                    for bad_opts in (
                        ManagerCoreOptions(core_mode="standalone", workflow="initiative", route_class="api"),
                        ManagerCoreOptions(workflow="initiative", route_class="api"),
                        ManagerCoreOptions(core_mode="standalone", admitted_mode="standalone", workflow="initiative", route_class="api"),
                    ):
                        downgrade_res = resume_manager_run(
                            workspace,
                            bound["run_namespace"],
                            planner_config=cfg,
                            replan_changed_stages=True,
                            core_options=bad_opts,
                        )
                        self.assertEqual(downgrade_res["status"], "held")
                        self.assertEqual(downgrade_res["result"]["reason_code"], "admitted_downgrade_forbidden")
                        self.assertEqual(downgrade_res["calls_made"], 0)
                        # RS-9F769C: held resume with zero unsettled attempts leaves no stale attempt journal!
                        self.assertFalse((Path(bound["run_dir"]) / "checkpoints" / JOURNAL).exists())

                    # After held downgrade attempt, clean enabled resume still replays with calls_made == 0!
                    post_hold_replay = resume_manager_run(
                        workspace,
                        bound["run_namespace"],
                        planner_config=cfg,
                        replan_changed_stages=True,
                        core_options=enabled_opts,
                    )
                    self.assertEqual((post_hold_replay["status"], post_hold_replay["calls_made"]), ("replayed", 0))

                    # 2. If required Core adapter disappears while resuming enabled draft, holds cleanly,
                    #    AND on an unsettled lost-ack workspace preserves planner-attempts.json intact!
                    with patch("manager_sensei.core_activation._load_core_activation", return_value=(None, "core_absent", None)):
                        missing_res = resume_manager_run(
                            workspace,
                            bound["run_namespace"],
                            planner_config=cfg,
                            replan_changed_stages=True,
                            core_options=enabled_opts,
                        )
                        missing_lost = resume_manager_run(
                            ws_lost,
                            bound_lost["run_namespace"],
                            planner_config=cfg,
                            replan_changed_stages=True,
                            core_options=enabled_opts,
                        )
                    self.assertEqual(missing_res["status"], "held")
                    self.assertEqual(missing_res["result"]["reason_code"], "core_absent")
                    self.assertEqual(missing_res["calls_made"], 0)
                    self.assertEqual(missing_lost["status"], "held")
                    self.assertEqual(missing_lost["result"]["reason_code"], "core_absent")
                    self.assertTrue(j_path.exists())
                    self.assertEqual(j_path.read_bytes(), orig_j_bytes)

                    # RS-B4349F / RS-9F769C: Once all attempts in `planner-attempts.json` are settled
                    # (`state="completed"`), a held resume (`code != 0`) DOES finalize the journal!
                    from manager_sensei.workspace_planner_journal import _write as _write_journal

                    settled_doc = json.loads(orig_j_bytes)
                    for row in settled_doc["attempts"].values():
                        row.update(state="completed", response_bytes=64, artifact={"ok": True}, receipt={"status": "ok"})
                    _write_journal(j_path, settled_doc)
                    with patch("manager_sensei.core_activation._load_core_activation", return_value=(None, "core_absent", None)):
                        settled_hold = resume_manager_run(
                            ws_lost,
                            bound_lost["run_namespace"],
                            planner_config=cfg,
                            replan_changed_stages=True,
                            core_options=enabled_opts,
                        )
                    self.assertEqual(settled_hold["status"], "held")
                    self.assertEqual(settled_hold["result"]["reason_code"], "core_absent")
                    self.assertFalse(j_path.exists())

                    # 3. Returning `backlog` workflow (new work) to standalone works cleanly while `initiative` stays enabled!
                    backlog_doc, _, backlog_rc = explain_manager_activation(
                        ManagerCoreOptions(core_profile=profile_path, workflow="backlog", core_explain=True)
                    )
                    self.assertEqual((backlog_rc, backlog_doc["effective_mode"]), (0, "standalone"))

                    new_req = _request(initiative_id="INIT-R0-NEW-STANDALONE", repository=req["repository"], base_commit=req["base_commit"])
                    nb = _pm_brief(new_req)
                    na = _arch(new_req, nb)
                    nd = _delivery(new_req, na)
                    with _LoopbackPlannerServer({"pm-fixture": nb, "arch-fixture": na, "tl-fixture": nd}) as srv_new:
                        cfg_new = _loopback_planner_cfg(srv_new.endpoint)
                        new_res, new_code = run_model_planner(
                            new_req,
                            planner_config=cfg_new,
                            core_options=ManagerCoreOptions(core_profile=profile_path, workflow="backlog", route_class="api"),
                        )
                    self.assertEqual(new_code, 0)
                    self.assertNotIn("activation_mode", new_res["draft"])
            finally:
                if core_src is not None and str(core_src) in sys.path:
                    sys.path.remove(str(core_src))
                if core_src is not None and core_src.name == "compat_core":
                    for mod_name in [m for m in list(sys.modules) if m == "sensei_core" or m.startswith("sensei_core.")]:
                        sys.modules.pop(mod_name, None)


if __name__ == "__main__":
    unittest.main()
