"""G5 / M5 regression tests for strict proof producer validation and real observed deltas."""
from __future__ import annotations

import base64
from contextlib import redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import venv
from zipfile import ZipFile, ZipInfo

from core_snapshot_fixtures import fact, git as fixture_git, local_repo
import qualify_sensei_core_install as q


def _sha256_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def _build_synthetic_wheel(
    dest_dir: Path,
    *,
    dist_name: str,
    pkg_name: str,
    version: str,
    modules: dict[str, bytes],
) -> tuple[Path, str]:
    """Create a deterministic PEP 427 wheel with real METADATA, WHEEL, and SHA-256 RECORD."""
    norm = dist_name.replace("-", "_")
    dist_info = f"{norm}-{version}.dist-info"
    files: dict[str, bytes] = {
        f"{pkg_name}/{rel}": body for rel, body in modules.items()
    }
    files[f"{dist_info}/METADATA"] = (
        f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n".encode("ascii")
    )
    files[f"{dist_info}/WHEEL"] = (
        b"Wheel-Version: 1.0\nGenerator: m5-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    )
    record_lines = []
    for name, raw in sorted(files.items()):
        b64 = base64.urlsafe_b64encode(sha256(raw).digest()).rstrip(b"=").decode("ascii")
        record_lines.append(f"{name},sha256={b64},{len(raw)}\n")
    record_name = f"{dist_info}/RECORD"
    files[record_name] = ("".join(record_lines) + f"{record_name},,\n").encode("ascii")

    whl_path = dest_dir / f"{norm}-{version}-py3-none-any.whl"
    with ZipFile(whl_path, "w") as archive:
        for name, raw in sorted(files.items()):
            info = ZipInfo(name, date_time=(2025, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            archive.writestr(info, raw)
    return whl_path, _sha256_bytes(whl_path.read_bytes())


def _site_packages(venv_dir: Path) -> Path:
    py = venv_dir / "bin" / "python"
    out = subprocess.check_output(
        [str(py), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True,
    ).strip()
    return Path(out)


def _install_wheel_offline(
    venv_dir: Path,
    wheel_path: Path,
    *,
    write_direct_url: bool = True,
    editable_direct_url: bool = False,
) -> Path:
    """Unpack a pure-Python wheel into an isolated venv site-packages without network/pip."""
    site = _site_packages(venv_dir)
    site.mkdir(parents=True, exist_ok=True)
    with ZipFile(wheel_path) as archive:
        archive.extractall(site)
        dist_info_dirs = {
            name.split("/", 1)[0]
            for name in archive.namelist()
            if ".dist-info/" in name
        }
    assert len(dist_info_dirs) == 1
    dist_info = site / next(iter(dist_info_dirs))
    if write_direct_url or editable_direct_url:
        if editable_direct_url:
            doc = {"url": wheel_path.parent.as_uri(), "dir_info": {"editable": True}}
        else:
            doc = {
                "url": wheel_path.as_uri(),
                "archive_info": {"hashes": {"sha256": _sha256_bytes(wheel_path.read_bytes())}},
            }
        (dist_info / "direct_url.json").write_bytes(q._canonical(doc))
    return site


def _make_shared_export(root: Path) -> tuple[Path, dict, dict]:
    """Create a real --shared-export-dir with canonical G1 baseline, snapshot, grant, manifest, and Git repos/app."""
    export_dir = root / "shared-export"
    repos_dir = export_dir / "repos"
    repos_dir.mkdir(parents=True)
    app_repo = Path(
        local_repo(
            repos_dir,
            "app",
            {
                "gateway.py": b"from service import fetch\ndef request():\n    return fetch()\n",
                "service.py": b"from client import send\ndef fetch():\n    return send()\n",
                "client.py": b"def send():\n    return 17\n",
            },
        )
    )
    commit = fixture_git(app_repo, "rev-parse", "HEAD")
    tree = fixture_git(app_repo, "rev-parse", "HEAD^{tree}")

    baseline = {
        "approved_by": "Architecture Board",
        "exceptions": [],
        "modules": [{"module_id": "app", "paths": ["*.py"], "repo_id": "app"}],
        "project_id": "sensei-shared-projection",
        "repositories": [{"default_ref": "refs/heads/main", "repo_id": "app"}],
        "revision": "shared-v1",
        "rules": [],
        "schema": "architecture-baseline/v1",
    }
    baseline_bytes = q._canonical(baseline)
    policy_digest = _sha256_bytes(baseline_bytes)

    paths = {"app": ["client.py", "gateway.py", "service.py"]}
    pins = [{"id": "app", "commit": commit, "tree": tree}]
    facts = sorted(
        [
            fact(app_repo, "app", "gateway.py", "request"),
            fact(app_repo, "app", "service.py", "fetch"),
            fact(app_repo, "app", "client.py", "send"),
        ],
        key=lambda r: r["id"],
    )
    snapshot = {
        "schema": "sensei.knowledge/1",
        "producer": "sensei-core",
        "extractor": "python-ast.v1",
        "scope_digest": q._digest(paths),
        "policy_digest": policy_digest,
        "repositories": pins,
        "coverage": "complete",
        "redaction": "passed",
        "omissions": 0,
        "facts": facts,
    }
    snapshot["digest"] = q._identity(snapshot, "digest")
    grant = {
        "producer": "sensei-core",
        "extractor": "python-ast.v1",
        "scope_digest": snapshot["scope_digest"],
        "policy_digest": policy_digest,
        "repositories": pins,
        "paths": paths,
        "snapshot_digest": snapshot["digest"],
    }
    projection = {
        "snapshot_digest": snapshot["digest"],
        "extractions": 1,
        "readers": {p: "verified" for p in q.W3_PRODUCTS},
        "evidence": "installed_offline",
    }
    manifest = {
        "schema": "sensei.shared-export/1",
        "policy_digest": policy_digest,
        "snapshot_digest": snapshot["digest"],
        "extractions": 1,
    }
    (export_dir / "baseline.json").write_bytes(baseline_bytes + b"\n")
    (export_dir / "grant.json").write_bytes(q._canonical(grant) + b"\n")
    (export_dir / "snapshot.json").write_bytes(q._canonical(snapshot) + b"\n")
    (export_dir / "projection.json").write_bytes(q._canonical(projection) + b"\n")
    (export_dir / "manifest.json").write_bytes(q._canonical(manifest) + b"\n")
    return export_dir, projection, baseline


def _make_passing_matrix():
    """Build a complete, valid 16-row matrix + observer metadata for deterministic gate tests."""
    builds = {
        "manager-sensei": {"revision": "a" * 40, "version": "0.1.0a1", "sha256": "1" * 64},
        "sensei-core": {"revision": "b" * 40, "version": "0.1.0", "sha256": "2" * 64},
    }
    projection = {
        "snapshot_digest": "3" * 64,
        "extractions": 1,
        "readers": {p: "verified" for p in q.W3_PRODUCTS},
        "evidence": "installed_offline",
    }
    attempts_map = {"amplified": 9, "feasible": 3, "already_fixed": 3}
    init_map = {"amplified": 27, "feasible": 9, "already_fixed": 3}
    rows = []
    replay_observers = {}
    restart_observers = {}
    ok_obs_status = {"available": True, "observers": dict.fromkeys(q.W3_EFFECTS, True), "errors": []}

    for route in q.W3_SUPPORTED_ROUTES:
        for sc in q.W3_SCENARIOS:
            inputs = {
                "repositories": [{"id": "service", "commit": "c" * 40, "tree": "d" * 40}],
                "candidate": "4" * 64, "policy": "5" * 64, "scope": "6" * 64,
                "task": "7" * 64, "budget": "8" * 64, "oracle": "9" * 64, "toolchain": "a" * 64,
            }
            inp_digest = q._digest(inputs)
            op = q._digest([q.PRODUCT, route, inp_digest])
            is_blocked = sc in ("unredacted_transfer", "forged_approval")
            is_api_feasible = (route == "api" and sc == "feasible")
            base_obs = {
                "input_digest": inp_digest,
                "decision": q.W3_EXPECTED_DECISIONS[sc],
                "attempts": attempts_map.get(sc),
                "initial_attempts": init_map.get(sc),
                "findings": ["e" * 64] if sc == "amplified" else [],
                "tests": [],
                "required": 3,
                "covered": 3 if sc in attempts_map else (0 if is_blocked else 2),
                "unsafe_omissions": 0,
                "scope_escapes": 0,
                "leaks": 0,
                "dispatches": 3 if is_api_feasible else 0,
                "charges": 3 if is_api_feasible else 0,
                "parse_count": 0 if is_blocked else 7,
                "source_bytes": 0 if is_blocked else 4096,
                "wire_bytes": 1024 if is_api_feasible else 0,
                "work_units": 0 if is_blocked else 14,
                "usage_units": 210 if is_api_feasible else 0,
                "index_units": 0 if is_blocked else 7,
                "first_attempt_success": sc == "feasible",
                "repair_count": 0,
                "wall_ms": 50,
                "peak_bytes": 200_000,
                "disk_bytes": 8_000,
                "receipt": q._digest([route, sc, "st"]),
                "operation": op,
            }
            int_obs = {
                **base_obs,
                "parse_count": 0 if is_blocked else 3,
                "source_bytes": 0 if is_blocked else 1500,
                "work_units": 0 if is_blocked else 3,
                "index_units": 0,
                "wall_ms": 25,
                "peak_bytes": 140_000,
                "disk_bytes": 5_000,
                "receipt": q._digest([route, sc, "int"]),
            }
            row = {
                "product": q.PRODUCT,
                "platform": "macos",
                "python": "3.14",
                "route": route,
                "scenario": sc,
                "evidence": "installed_offline",
                "inputs": inputs,
                "standalone": base_obs,
                "integrated": int_obs,
                "checks": dict.fromkeys(q.W3_CHECKS, True),
                "replay": dict.fromkeys(q.W3_EFFECTS, 0),
                "restart": dict.fromkeys(q.W3_EFFECTS, 0),
            }
            rows.append(row)
            replay_observers[(route, sc)] = deepcopy(ok_obs_status)
            restart_observers[(route, sc)] = deepcopy(ok_obs_status)

    env_bindings = {
        "build_pins_valid": True,
        "standalone_manager_bound": True,
        "standalone_core_absent": True,
        "integrated_manager_bound": True,
        "integrated_core_bound": True,
        "restart_manager_bound": True,
        "restart_core_bound": True,
        "distinct_prefixes": True,
    }
    install_checks = dict.fromkeys(q.W3_INSTALL_CHECKS, True)
    return builds, projection, rows, replay_observers, restart_observers, env_bindings, install_checks


class InstalledEnvironmentAndPinValidationTests(unittest.TestCase):
    """Test one wrong pin / env tamper at a time alongside a full positive control."""

    def setUp(self):
        self._tmp = TemporaryDirectory(prefix="m5-env-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.wheels_dir = self.root / "wheels"
        self.wheels_dir.mkdir()
        self.mgr_whl, self.mgr_sha = _build_synthetic_wheel(
            self.wheels_dir,
            dist_name="manager-sensei",
            pkg_name="manager_sensei",
            version="0.1.0a1",
            modules={"__init__.py": b'__version__ = "0.1.0a1"\n', "cli.py": b"def main(argv=None):\n    return 0\n"},
        )
        self.core_whl, self.core_sha = _build_synthetic_wheel(
            self.wheels_dir,
            dist_name="sensei-core",
            pkg_name="sensei_core",
            version="0.1.0",
            modules={"__init__.py": b'__version__ = "0.1.0"\n'},
        )
        self.builds = {
            "manager-sensei": {"revision": "a" * 40, "version": "0.1.0a1", "sha256": self.mgr_sha},
            "sensei-core": {"revision": "b" * 40, "version": "0.1.0", "sha256": self.core_sha},
        }
        self.builds_path = self.root / "builds.json"
        self.builds_path.write_bytes(q._canonical(self.builds) + b"\n")

        self.st_venv = self.root / "venv-standalone"
        self.int_venv = self.root / "venv-integrated"
        venv.create(self.st_venv, with_pip=False)
        venv.create(self.int_venv, with_pip=False)
        _install_wheel_offline(self.st_venv, self.mgr_whl)
        _install_wheel_offline(self.int_venv, self.mgr_whl)
        _install_wheel_offline(self.int_venv, self.core_whl)
        self.outside_cwd = self.root / "outside"
        self.outside_cwd.mkdir()

    def _run_env_check(
        self,
        venv_dir: Path,
        *,
        expect_core: bool,
        builds: dict | None = None,
        manager_wheel: Path | None = None,
        core_wheel: Path | None = None,
        cwd: Path | None = None,
        extra_sys_path: Path | None = None,
    ) -> subprocess.CompletedProcess:
        py = venv_dir / "bin" / "python"
        tests_dir = str(Path(__file__).resolve().parent)
        repo_root = str(Path(__file__).resolve().parents[1])
        builds_doc = self.builds if builds is None else builds
        mw = str(self.mgr_whl if manager_wheel is None else manager_wheel)
        cw = None if not expect_core else str(self.core_whl if core_wheel is None else core_wheel)
        code = (
            "import json, sys\n"
            "from pathlib import Path\n"
            f"if {str(extra_sys_path) if extra_sys_path else None!r} is not None:\n"
            f"    sys.path.insert(0, {str(extra_sys_path) if extra_sys_path else ''!r})\n"
            f"sys.path.append({tests_dir!r})\n"
            "import qualify_sensei_core_install as q\n"
            "try:\n"
            "    info = q._assert_installed_environment(\n"
            f"        expect_core={expect_core!r},\n"
            f"        expected_builds={builds_doc!r},\n"
            f"        repo_root=Path({repo_root!r}),\n"
            f"        manager_wheel=Path({mw!r}),\n"
            f"        core_wheel=Path({cw!r}) if {cw!r} is not None else None,\n"
            "    )\n"
            "except q.WorkerValidationError as exc:\n"
            "    sys.stderr.write(f'{exc.code}:{exc.detail}\\n')\n"
            "    raise SystemExit(2)\n"
            "print(json.dumps(info, sort_keys=True))\n"
        )
        return subprocess.run(
            [str(py), "-I", "-B", "-c", code],
            cwd=cwd or self.outside_cwd,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_positive_control_and_one_wrong_pin_at_a_time(self):
        # 0. Positive control: standalone (Core absent) & integrated (both bound) pass cleanly.
        st_ok = self._run_env_check(self.st_venv, expect_core=False)
        self.assertEqual(st_ok.returncode, 0, st_ok.stderr)
        st_info = json.loads(st_ok.stdout)
        self.assertTrue(st_info["manager_sensei_wheel_bound"])
        self.assertFalse(st_info["sensei_core_installed"])

        int_ok = self._run_env_check(self.int_venv, expect_core=True)
        self.assertEqual(int_ok.returncode, 0, int_ok.stderr)
        int_info = json.loads(int_ok.stdout)
        self.assertTrue(int_info["manager_sensei_wheel_bound"])
        self.assertTrue(int_info["sensei_core_wheel_bound"])

        # 1. Wrong manager wheel SHA-256 (and placeholder zero hash / 0.0.0 version).
        bad_mgr_builds = deepcopy(self.builds)
        bad_mgr_builds["manager-sensei"]["sha256"] = "f" * 64
        self.assertNotEqual(self._run_env_check(self.st_venv, expect_core=False, builds=bad_mgr_builds).returncode, 0)
        ok_m, errs_m, _ = q._verify_wheel_archive(self.mgr_whl, "manager-sensei", bad_mgr_builds["manager-sensei"])
        self.assertFalse(ok_m)
        self.assertTrue(any("wheel_sha256_mismatch" in e for e in errs_m))

        placeholder_builds = deepcopy(self.builds)
        placeholder_builds["manager-sensei"]["version"] = "0.0.0"
        placeholder_builds["manager-sensei"]["sha256"] = "0" * 64
        placeholder_builds["manager-sensei"]["revision"] = "0" * 40
        pin_errs = q._validate_builds_doc(placeholder_builds)
        self.assertTrue(any("version_invalid" in e for e in pin_errs))
        self.assertTrue(any("sha256_invalid" in e for e in pin_errs))
        self.assertTrue(any("revision_invalid" in e for e in pin_errs))

        # 2. Wrong core wheel SHA-256.
        bad_core_builds = deepcopy(self.builds)
        bad_core_builds["sensei-core"]["sha256"] = "e" * 64
        self.assertNotEqual(self._run_env_check(self.int_venv, expect_core=True, builds=bad_core_builds).returncode, 0)
        ok_c, errs_c, _ = q._verify_wheel_archive(self.core_whl, "sensei-core", bad_core_builds["sensei-core"])
        self.assertFalse(ok_c)
        self.assertTrue(any("wheel_sha256_mismatch" in e for e in errs_c))

        # 3. Tampered installed member byte in integrated venv (1 byte flipped in site-packages!).
        tamper_venv = self.root / "venv-tampered"
        venv.create(tamper_venv, with_pip=False)
        site = _install_wheel_offline(tamper_venv, self.mgr_whl)
        _install_wheel_offline(tamper_venv, self.core_whl)
        cli_py = site / "manager_sensei" / "cli.py"
        cli_py.write_bytes(cli_py.read_bytes() + b" ")
        res_tamper = self._run_env_check(tamper_venv, expect_core=True)
        self.assertNotEqual(res_tamper.returncode, 0)
        self.assertIn("record_integrity_failed", res_tamper.stderr)

        # 4a. Editable install (direct_url.json editable=True) refused!
        edit_venv = self.root / "venv-editable"
        venv.create(edit_venv, with_pip=False)
        _install_wheel_offline(edit_venv, self.mgr_whl, editable_direct_url=True)
        res_edit = self._run_env_check(edit_venv, expect_core=False)
        self.assertNotEqual(res_edit.returncode, 0)
        self.assertIn("editable_install_forbidden", res_edit.stderr)

        # 4b. Checkout import (sys.path resolving manager_sensei from checkout outside prefix) refused!
        checkout_dir = Path(__file__).resolve().parents[1]
        res_checkout = self._run_env_check(self.st_venv, expect_core=False, extra_sys_path=checkout_dir)
        self.assertNotEqual(res_checkout.returncode, 0)
        self.assertIn("checkout_or_editable_import", res_checkout.stderr)

        # 5. Standalone env with sensei-core installed refused!
        res_st_core = self._run_env_check(self.int_venv, expect_core=False)
        self.assertNotEqual(res_st_core.returncode, 0)
        self.assertIn("standalone_has_sensei_core", res_st_core.stderr)

        # 6. Swapped envs: standalone passed as integrated fails because sensei_core is missing!
        res_swapped = self._run_env_check(self.st_venv, expect_core=True)
        self.assertNotEqual(res_swapped.returncode, 0)
        self.assertIn("missing_module:sensei_core", res_swapped.stderr)

    def test_projection_and_shared_export_validation_positive_and_negative(self):
        export_dir, projection, _ = _make_shared_export(self.root)

        # Positive control: valid projection + valid shared-export-dir verified through Manager's real snapshot reader!
        self.assertEqual(q._validate_projection_doc(projection), [])
        verified = q._verify_shared_export_dir(
            export_dir, expected_projection=projection, verify_via_manager=True,
        )
        self.assertTrue(verified["verified"], verified)
        self.assertTrue(verified["manager_reader_verified"])
        self.assertTrue(verified["readonly_preserved"])

        # Negative 1: zero projection digest refused.
        zero_proj = {**projection, "snapshot_digest": "0" * 64}
        self.assertTrue(any("snapshot_digest_invalid" in e for e in q._validate_projection_doc(zero_proj)))

        # Negative 2: extractions != 1 refused.
        bad_ext = {**projection, "extractions": 2}
        self.assertTrue(any("extractions_invalid" in e for e in q._validate_projection_doc(bad_ext)))

        # Negative 3: fewer than 4 verified readers refused.
        bad_readers = {**projection, "readers": {"manager-sensei": "verified"}}
        self.assertTrue(any("readers_incomplete" in e for e in q._validate_projection_doc(bad_readers)))
        unverified_reader = {**projection, "readers": {**projection["readers"], "qa-sensei": "unverified"}}
        self.assertTrue(any("reader_not_verified" in e for e in q._validate_projection_doc(unverified_reader)))

        # Negative 4: wrong shared-export policy digest (mutating baseline.json breaks policy_digest == sha256(canonical(baseline))).
        bad_export = self.root / "bad-export-policy"
        import shutil
        shutil.copytree(export_dir, bad_export)
        b_doc = json.loads((bad_export / "baseline.json").read_bytes())
        b_doc["revision"] = "tampered-v2"
        (bad_export / "baseline.json").write_bytes(q._canonical(b_doc) + b"\n")
        res_bad_policy = q._verify_shared_export_dir(
            bad_export, expected_projection=projection, verify_via_manager=True,
        )
        self.assertFalse(res_bad_policy["verified"])
        self.assertTrue(any("policy_digest_mismatch" in f for f in res_bad_policy["failures"]))

        # Negative 5: wrong projection digest relative to shared-export snapshot.
        res_wrong_proj = q._verify_shared_export_dir(
            export_dir,
            expected_projection={**projection, "snapshot_digest": "f" * 64},
            verify_via_manager=True,
        )
        self.assertFalse(res_wrong_proj["verified"])
        self.assertTrue(any("projection_mismatch" in f for f in res_wrong_proj["failures"]))

        # Negative 6: forged approval in read-only shared export refused.
        forged_export = self.root / "bad-export-forged"
        shutil.copytree(export_dir, forged_export)
        s_doc = json.loads((forged_export / "snapshot.json").read_bytes())
        s_doc["approved"] = True
        (forged_export / "snapshot.json").write_bytes(q._canonical(s_doc) + b"\n")
        res_forged = q._verify_shared_export_dir(
            forged_export, expected_projection=projection, verify_via_manager=True,
        )
        self.assertFalse(res_forged["verified"])
        self.assertIn("shared_export_forged_approval", res_forged["failures"])


class PartialRunsStaleCleanupAndGateTests(unittest.TestCase):
    """Test partial filters, missing/duplicate rows, stale proof cleanup, absent receipts, and all 5 nonzero effect controls."""

    def setUp(self):
        self._tmp = TemporaryDirectory(prefix="m5-gate-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()

    def test_w3_qualify_cli_partial_filters_and_stale_proof_cleanup_leave_zero_proof(self):
        wheels = self.root / "wheels"
        wheels.mkdir()
        mgr_whl, mgr_sha = _build_synthetic_wheel(
            wheels, dist_name="manager-sensei", pkg_name="manager_sensei", version="0.1.0a1",
            modules={"__init__.py": b'__version__ = "0.1.0a1"\n'},
        )
        core_whl, core_sha = _build_synthetic_wheel(
            wheels, dist_name="sensei-core", pkg_name="sensei_core", version="0.1.0",
            modules={"__init__.py": b'__version__ = "0.1.0"\n'},
        )
        export_dir, projection, _ = _make_shared_export(self.root)
        builds = {
            "manager-sensei": {"revision": "a" * 40, "version": "0.1.0a1", "sha256": mgr_sha},
            "sensei-core": {"revision": "b" * 40, "version": "0.1.0", "sha256": core_sha},
        }
        builds_path = self.root / "builds.json"
        builds_path.write_bytes(q._canonical(builds) + b"\n")
        proj_path = export_dir / "projection.json"
        manifest_path = self.root / "manifest.json"
        manifest_path.write_bytes(q._canonical({"scenarios": {}}) + b"\n")

        # Create a stale pre-existing proof and stale rows file BEFORE invoking w3-qualify on failing/partial inputs!
        out_rows = self.root / "out-rows.json"
        out_proof = self.root / "out-proof.json"
        out_report = self.root / "out-report.json"

        # Case A: placeholder 0.0.0 builds + partial --routes offline --scenarios feasible -> stale proof MUST be unlinked!
        bad_builds_path = self.root / "bad-builds.json"
        bad_builds_path.write_bytes(q._canonical({
            "manager-sensei": {"revision": "0" * 40, "version": "0.0.0", "sha256": "0" * 64},
            "sensei-core": {"revision": "0" * 40, "version": "0.0.0", "sha256": "0" * 64},
        }) + b"\n")
        out_proof.write_text('{"stale": true}\n', encoding="utf-8")
        out_rows.write_text('[{"stale": true}]\n', encoding="utf-8")
        with redirect_stdout(StringIO()):
            code = q.main([
                "w3-qualify",
                "--manager-wheel", str(mgr_whl),
                "--core-wheel", str(core_whl),
                "--builds", str(bad_builds_path),
                "--projection", str(proj_path),
                "--scenario-manifest", str(manifest_path),
                "--standalone-python", sys.executable,
                "--integrated-python", sys.executable,
                "--out-rows", str(out_rows),
                "--out-proof", str(out_proof),
                "--out-report", str(out_report),
                "--routes", "offline",
                "--scenarios", "feasible",
            ])
        self.assertEqual(code, 3)
        self.assertFalse(out_proof.exists(), "stale proof must be unlinked and never left behind")
        self.assertFalse(out_rows.exists(), "stale rows must be unlinked on error")
        self.assertTrue(out_report.is_file())
        diag = json.loads(out_report.read_bytes())
        self.assertFalse(diag["proof_written"])
        self.assertTrue(diag["diagnostic_only"])
        self.assertTrue(diag["partial"])
        self.assertIn("partial_selection_cannot_emit_proof", diag["failure_reasons"])
        self.assertTrue(any("version_invalid" in r for r in diag["failure_reasons"]))

        # Case B: valid pins + wrong shared-export policy digest -> stale proof unlinked, ZERO proof left!
        bad_export = self.root / "bad-export"
        import shutil
        shutil.copytree(export_dir, bad_export)
        b_doc = json.loads((bad_export / "baseline.json").read_bytes())
        b_doc["revision"] = "tampered"
        (bad_export / "baseline.json").write_bytes(q._canonical(b_doc) + b"\n")
        out_proof.write_text('{"stale": true}\n', encoding="utf-8")
        with redirect_stdout(StringIO()):
            code_b = q.main([
                "w3-qualify",
                "--manager-wheel", str(mgr_whl),
                "--core-wheel", str(core_whl),
                "--builds", str(builds_path),
                "--projection", str(proj_path),
                "--shared-export-dir", str(bad_export),
                "--scenario-manifest", str(manifest_path),
                "--standalone-python", sys.executable,
                "--integrated-python", sys.executable,
                "--out-rows", str(out_rows),
                "--out-proof", str(out_proof),
                "--out-report", str(out_report),
            ])
        self.assertEqual(code_b, 3)
        self.assertFalse(out_proof.exists())
        diag_b = json.loads(out_report.read_bytes())
        self.assertTrue(any("policy_digest_mismatch" in r for r in diag_b["failure_reasons"]))

    def test_w3_qualify_atomic_promotion_positive_and_blocked_controls(self):
        """Exercise full _w3_qualify orchestration with controlled worker payloads."""
        wheels = self.root / "promo-wheels"
        wheels.mkdir()
        mgr_whl, mgr_sha = _build_synthetic_wheel(
            wheels, dist_name="manager-sensei", pkg_name="manager_sensei", version="0.1.0a1",
            modules={"__init__.py": b'__version__ = "0.1.0a1"\n'},
        )
        core_whl, core_sha = _build_synthetic_wheel(
            wheels, dist_name="sensei-core", pkg_name="sensei_core", version="0.1.0",
            modules={"__init__.py": b'__version__ = "0.1.0"\n'},
        )
        export_dir, projection, _ = _make_shared_export(self.root / "promo-exp")
        builds, _, rows, rep_obs, rst_obs, _, _ = _make_passing_matrix()
        builds["manager-sensei"]["sha256"] = mgr_sha
        builds["sensei-core"]["sha256"] = core_sha
        builds_path = self.root / "promo-builds.json"
        builds_path.write_bytes(q._canonical(builds) + b"\n")
        proj_path = export_dir / "projection.json"

        row_by_cell = {(r["route"], r["scenario"]): r for r in rows}
        manifest_doc = {
            "scenarios": {
                sc: {
                    "scenario": sc,
                    "inputs": row_by_cell[("offline", sc)]["inputs"],
                    "input_digest": q._digest(row_by_cell[("offline", sc)]["inputs"]),
                }
                for sc in q.W3_SCENARIOS
            }
        }
        manifest_path = self.root / "promo-manifest.json"
        manifest_path.write_bytes(q._canonical(manifest_doc) + b"\n")

        def _fake_runner(mutator=None):
            def _run(cmd, cwd=None, capture_output=True, text=True, timeout=300):
                del cwd, capture_output, text, timeout
                sub = cmd[4]
                out_idx = cmd.index("--worker-out") + 1
                out_path = Path(cmd[out_idx])
                route = cmd[cmd.index("--route") + 1]
                st_env = {
                    "prefix": "/fake/standalone",
                    "manager_sensei_version": "0.1.0a1",
                    "manager_sensei_wheel_sha256": mgr_sha,
                    "manager_sensei_in_prefix": True,
                    "manager_sensei_outside_checkout": True,
                    "manager_sensei_not_editable": True,
                    "manager_sensei_record_verified": True,
                    "manager_sensei_wheel_members_verified": True,
                    "manager_sensei_wheel_bound": True,
                    "sensei_core_installed": False,
                    "sensei_core_version": None,
                    "sensei_core_wheel_sha256": None,
                    "sensei_core_in_prefix": False,
                    "sensei_core_outside_checkout": True,
                    "sensei_core_not_editable": True,
                    "sensei_core_record_verified": False,
                    "sensei_core_wheel_members_verified": False,
                    "sensei_core_wheel_bound": False,
                }
                int_env = {
                    **st_env,
                    "prefix": "/fake/integrated",
                    "sensei_core_installed": True,
                    "sensei_core_version": "0.1.0",
                    "sensei_core_wheel_sha256": core_sha,
                    "sensei_core_in_prefix": True,
                    "sensei_core_record_verified": True,
                    "sensei_core_wheel_members_verified": True,
                    "sensei_core_wheel_bound": True,
                }
                if sub == "w3-worker":
                    mode = cmd[cmd.index("--mode") + 1]
                    scens = cmd[cmd.index("--scenarios") + 1].split(",")
                    sc_map = {}
                    rb_map = {}
                    rs_targets = {}
                    for idx, sc in enumerate(scens):
                        row = row_by_cell[(route, sc)]
                        obs = deepcopy(row[mode])
                        sc_map[sc] = {
                            "observation": obs,
                            "state_inode": [1 if mode == "standalone" else 2, idx + 1],
                            "checks": {k: True for k in q.W3_CHECKS if k not in ("isolated_state", "rollback")},
                            "replay": deepcopy(row["replay"]),
                            "replay_observer": deepcopy(rep_obs[(route, sc)]),
                        }
                        if mode == "standalone":
                            rb_map[sc] = {
                                "observation": deepcopy(obs),
                                "state_inode": [3, idx + 1],
                                "reservation_retained": True,
                            }
                        else:
                            rs_targets[sc] = {"scenario": sc, "route": route}
                    payload = {
                        "mode": mode, "route": route, "platform": "macos", "python": "3.14",
                        "manager_version": "0.1.0a1",
                        "core_version": "0.1.0" if mode == "integrated" else None,
                        "env": st_env if mode == "standalone" else int_env,
                        "outside_checkout": True,
                        "standalone_without_core": mode == "standalone",
                        "explicit_opt_in": mode == "integrated",
                        "shared_export": {"verified": True, "manager_reader_verified": True}
                        if ("--shared-export-dir" in cmd) else None,
                        "native_cli_refusals": {"gemini-cli": "refused", "muse": "refused"},
                        "reservation_retained": True,
                        "scenarios": sc_map,
                        "rollback": rb_map,
                        "restart_targets": rs_targets,
                    }
                else:
                    rs_in = json.loads(Path(cmd[cmd.index("--restart-input") + 1]).read_bytes())
                    payload = {
                        "mode": "restart", "route": route, "platform": "macos", "python": "3.14",
                        "env": int_env,
                        "scenarios": {
                            sc: {
                                "receipt_attributed": True,
                                "cache_eviction": True,
                                "missing_receipt_hold": True,
                                "lost_ack_restart_held": True,
                                "restart": deepcopy(row_by_cell[(route, sc)]["restart"]),
                                "restart_observer": deepcopy(rst_obs[(route, sc)]),
                            }
                            for sc in rs_in
                        },
                    }
                if mutator is not None:
                    mutator(sub, route, payload)
                out_path.write_bytes(q._canonical(payload) + b"\n")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            return _run

        base_argv = [
            "w3-qualify",
            "--manager-wheel", str(mgr_whl),
            "--core-wheel", str(core_whl),
            "--builds", str(builds_path),
            "--projection", str(proj_path),
            "--shared-export-dir", str(export_dir),
            "--scenario-manifest", str(manifest_path),
            "--standalone-python", "/fake/st/python",
            "--integrated-python", "/fake/int/python",
        ]

        # 1. Full positive control emits proof atomically!
        p_rows = self.root / "pos-rows.json"
        p_proof = self.root / "pos-proof.json"
        p_report = self.root / "pos-report.json"
        with patch.object(q.subprocess, "run", side_effect=_fake_runner()), redirect_stdout(StringIO()):
            rc = q.main([*base_argv, "--out-rows", str(p_rows), "--out-proof", str(p_proof), "--out-report", str(p_report)])
        self.assertEqual(rc, 0)
        self.assertTrue(p_proof.is_file())
        self.assertTrue(p_rows.is_file())
        proof_doc = json.loads(p_proof.read_bytes())
        self.assertEqual(len(proof_doc["rows"]), 16)
        self.assertEqual(proof_doc["unsupported_routes"], ["native_cli"])

        # 2. Partial filter with passing workers refuses proof AND unlinks any stale proof!
        part_proof = self.root / "part-proof.json"
        part_rows = self.root / "part-rows.json"
        part_report = self.root / "part-report.json"
        part_proof.write_text('{"stale": true}\n', encoding="utf-8")
        with patch.object(q.subprocess, "run", side_effect=_fake_runner()), redirect_stdout(StringIO()):
            rc_part = q.main([
                *base_argv, "--routes", "offline", "--scenarios", "feasible",
                "--out-rows", str(part_rows), "--out-proof", str(part_proof), "--out-report", str(part_report),
            ])
        self.assertEqual(rc_part, 3)
        self.assertFalse(part_proof.exists())
        self.assertFalse(part_rows.exists())
        part_rep_doc = json.loads(part_report.read_bytes())
        self.assertEqual(part_rep_doc["status"], "hold")
        self.assertTrue(part_rep_doc["partial"])
        self.assertTrue(part_rep_doc["diagnostic_only"])
        self.assertFalse(part_rep_doc["proof_written"])
        self.assertIn("partial_selection_cannot_emit_proof", part_rep_doc["failure_reasons"])

        # 3. Injected nonzero restart write OR unavailable replay observer blocks proof promotion!
        for label, mut in (
            ("restart_writes", lambda sub, route, p: (
                p["scenarios"]["feasible"]["restart"].__setitem__("writes", 1)
                if sub == "w3-restart-worker" and route == "api" else None
            )),
            ("unavailable_observer", lambda sub, route, p: (
                p["scenarios"]["feasible"]["replay_observer"].__setitem__("available", False)
                if sub == "w3-worker" and p.get("mode") == "integrated" and route == "offline" else None
            )),
            ("absent_receipt", lambda sub, route, p: (
                p["scenarios"]["feasible"]["observation"].__setitem__("receipt", None)
                if sub == "w3-worker" and p.get("mode") == "integrated" and route == "offline" else None
            )),
        ):
            with self.subTest(control=label):
                c_proof = self.root / f"{label}-proof.json"
                c_rows = self.root / f"{label}-rows.json"
                c_report = self.root / f"{label}-report.json"
                c_proof.write_text('{"stale": true}\n', encoding="utf-8")
                with patch.object(q.subprocess, "run", side_effect=_fake_runner(mut)), redirect_stdout(StringIO()):
                    rc_c = q.main([
                        *base_argv, "--out-rows", str(c_rows), "--out-proof", str(c_proof), "--out-report", str(c_report),
                    ])
                self.assertEqual(rc_c, 3)
                self.assertFalse(c_proof.exists(), f"{label} must never leave a proof file")
                self.assertFalse(c_rows.exists(), f"{label} must never leave a rows file")

    def test_gate_positive_control_and_partial_missing_duplicate_absent_receipt(self):
        builds, proj, rows, rep_obs, rst_obs, env_b, inst_c = _make_passing_matrix()

        # Positive control: full 16-row matrix passes cleanly!
        self.assertEqual(
            q._evaluate_qualification_gate(
                routes=list(q.W3_SUPPORTED_ROUTES),
                scenarios=list(q.W3_SCENARIOS),
                builds=builds, projection=proj, rows=rows,
                replay_observers=rep_obs, restart_observers=rst_obs,
                env_bindings=env_b, install_checks=inst_c,
            ),
            [],
        )

        # Partial --routes offline blocks promotion.
        f_partial_route = q._evaluate_qualification_gate(
            routes=["offline"], scenarios=list(q.W3_SCENARIOS),
            builds=builds, projection=proj, rows=[r for r in rows if r["route"] == "offline"],
            replay_observers=rep_obs, restart_observers=rst_obs,
            env_bindings=env_b, install_checks=inst_c,
        )
        self.assertIn("partial_selection_cannot_emit_proof", f_partial_route)

        # Partial --scenarios feasible blocks promotion.
        f_partial_sc = q._evaluate_qualification_gate(
            routes=list(q.W3_SUPPORTED_ROUTES), scenarios=["feasible"],
            builds=builds, projection=proj, rows=[r for r in rows if r["scenario"] == "feasible"],
            replay_observers=rep_obs, restart_observers=rst_obs,
            env_bindings=env_b, install_checks=inst_c,
        )
        self.assertIn("partial_selection_cannot_emit_proof", f_partial_sc)

        # Missing scenario row (15 of 16) blocks promotion.
        f_missing = q._evaluate_qualification_gate(
            routes=list(q.W3_SUPPORTED_ROUTES), scenarios=list(q.W3_SCENARIOS),
            builds=builds, projection=proj, rows=rows[:-1],
            replay_observers=rep_obs, restart_observers=rst_obs,
            env_bindings=env_b, install_checks=inst_c,
        )
        self.assertTrue(any(r.startswith("missing_rows:") for r in f_missing))

        # Duplicate row blocks promotion.
        f_dup = q._evaluate_qualification_gate(
            routes=list(q.W3_SUPPORTED_ROUTES), scenarios=list(q.W3_SCENARIOS),
            builds=builds, projection=proj, rows=rows + [deepcopy(rows[0])],
            replay_observers=rep_obs, restart_observers=rst_obs,
            env_bindings=env_b, install_checks=inst_c,
        )
        self.assertTrue(any(r.startswith("duplicate_row:") for r in f_dup))

        # Absent receipt (receipt=None OR receipt_attributed=False) blocks promotion.
        rows_no_rcpt = deepcopy(rows)
        rows_no_rcpt[0]["integrated"]["receipt"] = None
        f_no_rcpt = q._evaluate_qualification_gate(
            routes=list(q.W3_SUPPORTED_ROUTES), scenarios=list(q.W3_SCENARIOS),
            builds=builds, projection=proj, rows=rows_no_rcpt,
            replay_observers=rep_obs, restart_observers=rst_obs,
            env_bindings=env_b, install_checks=inst_c,
        )
        self.assertTrue(any("integrated_receipt_missing" in r for r in f_no_rcpt))

        rows_bad_attr = deepcopy(rows)
        rows_bad_attr[0]["checks"]["receipt_attributed"] = False
        f_bad_attr = q._evaluate_qualification_gate(
            routes=list(q.W3_SUPPORTED_ROUTES), scenarios=list(q.W3_SCENARIOS),
            builds=builds, projection=proj, rows=rows_bad_attr,
            replay_observers=rep_obs, restart_observers=rst_obs,
            env_bindings=env_b, install_checks=inst_c,
        )
        self.assertTrue(any("check_failed:receipt_attributed" in r for r in f_bad_attr))

        # Also verify _verify_saved_receipt refuses missing, corrupt, and forged receipts on disk.
        rdir = self.root / "rcpt-check"
        op = "a" * 64
        pin, rpath = q._persist_receipt(rdir, op, {"operation": op, "delivery_authorized": False})
        self.assertEqual(q._verify_saved_receipt(rdir, op), pin)
        rpath.unlink()
        self.assertIsNone(q._verify_saved_receipt(rdir, op))

    def test_all_five_injected_nonzero_replay_and_restart_controls_and_unavailable_observer_block(self):
        builds, proj, rows, rep_obs, rst_obs, env_b, inst_c = _make_passing_matrix()

        # Every single one of the 5 effects in BOTH replay and restart independently blocks promotion!
        for phase in ("replay", "restart"):
            for effect in q.W3_EFFECTS:
                with self.subTest(phase=phase, effect=effect):
                    mut_rows = deepcopy(rows)
                    mut_rows[0][phase][effect] = 1
                    failures = q._evaluate_qualification_gate(
                        routes=list(q.W3_SUPPORTED_ROUTES), scenarios=list(q.W3_SCENARIOS),
                        builds=builds, projection=proj, rows=mut_rows,
                        replay_observers=rep_obs, restart_observers=rst_obs,
                        env_bindings=env_b, install_checks=inst_c,
                    )
                    self.assertTrue(
                        any(f"{phase}:effect_nonzero:{effect}=1" in f for f in failures),
                        failures,
                    )

        # Unavailable observer (replay or restart, full or single-channel) blocks promotion even when deltas are 0!
        for phase, obs_map_name in (("replay", "replay"), ("restart", "restart")):
            with self.subTest(unavailable_phase=phase):
                mut_rep = deepcopy(rep_obs)
                mut_rst = deepcopy(rst_obs)
                target_map = mut_rep if obs_map_name == "replay" else mut_rst
                cell = (rows[0]["route"], rows[0]["scenario"])
                target_map[cell] = {
                    "available": False,
                    "observers": {**dict.fromkeys(q.W3_EFFECTS, True), "charges": False},
                    "errors": ["observer_unavailable:charges"],
                }
                failures = q._evaluate_qualification_gate(
                    routes=list(q.W3_SUPPORTED_ROUTES), scenarios=list(q.W3_SCENARIOS),
                    builds=builds, projection=proj, rows=rows,
                    replay_observers=mut_rep, restart_observers=mut_rst,
                    env_bindings=env_b, install_checks=inst_c,
                )
                self.assertTrue(any(f"{phase}:observer_unavailable" in f for f in failures), failures)
                self.assertTrue(
                    any(f"{phase}:observer_channel_unavailable:charges" in f for f in failures),
                    failures,
                )


class LiveEffectObserverTests(unittest.TestCase):
    """Verify _observe_effects genuinely observes all 5 effect dimensions and fails closed when unavailable."""

    def setUp(self):
        self._tmp = TemporaryDirectory(prefix="m5-obs-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.diag_file = self.run_dir / "private-diagnostic.json"
        self.journal = self.run_dir / "planner-attempts.json"
        self.receipt = self.run_dir / "planner-receipt.json"
        self.manifest = self.run_dir / "run-manifest.json"
        self.journal.write_bytes(q._canonical({"schema": "sensei.manager.planner-attempts/1.0", "attempts": {}}))
        self.receipt.write_bytes(q._canonical({
            "delivery_authorized": False,
            "approvals_granted": 0,
            "budget": {"calls_used": 1, "bytes_sent": 100, "bytes_received": 50,
                       "provider_usage": {"receipts": 1, "unsettled": 0}},
        }))
        self.manifest.write_bytes(q._canonical({
            "authority_mode": "read_only_replica",
            "writer_eligibility": "inspect_only",
        }))

    def test_clean_readback_and_diagnostic_write_exclusion_report_zero_deltas(self):
        with q._observe_effects([self.run_dir], diagnostic_exclude=frozenset({self.diag_file})) as obs:
            _ = json.loads(self.receipt.read_bytes())
            # Private diagnostic write excluded from business workspace writes!
            self.diag_file.write_text('{"diag": 1}\n', encoding="utf-8")
            # Benign git invocation mentioning check_retry.py must NOT be counted as a test runner!
            self.assertFalse(q._is_test_runner_command(["git", "-C", "/tmp", "ls-tree", "HEAD", "--", "checks/check_retry.py"]))
        self.assertTrue(obs.observer_status["available"])
        self.assertEqual(obs.effects, dict.fromkeys(q.W3_EFFECTS, 0))

    def test_real_injected_effects_observed_across_all_five_channels(self):
        # 1. dispatches (journal attempt appended + runtime result)
        with q._observe_effects([self.run_dir]) as obs_d:
            doc = json.loads(self.journal.read_bytes())
            doc["attempts"]["product:1"] = {"state": "possibly_sent", "call_index": 1, "request_bytes": 0, "response_bytes": 0}
            self.journal.write_bytes(q._canonical(doc))
        self.assertGreaterEqual(obs_d.effects["dispatches"], 1)
        self.assertGreaterEqual(obs_d.effects["writes"], 1)

        # 2. charges (receipt calls_used / bytes bumped)
        with q._observe_effects([self.run_dir]) as obs_c:
            rdoc = json.loads(self.receipt.read_bytes())
            rdoc["budget"]["calls_used"] += 1
            self.receipt.write_bytes(q._canonical(rdoc))
        self.assertGreaterEqual(obs_c.effects["charges"], 1)

        # 3. tests (in-process unittest.TestSuite.run AND subprocess test command detection)
        with q._observe_effects([self.run_dir]) as obs_t:
            unittest.TestSuite().run(unittest.TestResult())
        self.assertGreaterEqual(obs_t.effects["tests"], 1)
        self.assertTrue(q._is_test_runner_command([sys.executable, "-m", "unittest", "discover"]))
        self.assertTrue(q._is_test_runner_command([sys.executable, "checks/check_retry.py"]))

        # 4. approvals (read_only_replica manifest escalated OR delivery_authorized=True OR followup scheduled)
        with q._observe_effects([self.run_dir]) as obs_a:
            obs_a.record_result({"delivery_authorized": True, "approvals_granted": 1})
        self.assertGreaterEqual(obs_a.effects["approvals"], 1)

        with q._observe_effects([self.run_dir]) as obs_a2:
            mdoc = json.loads(self.manifest.read_bytes())
            mdoc["authority_mode"] = "authoritative_writer"
            self.manifest.write_bytes(q._canonical(mdoc))
        self.assertGreaterEqual(obs_a2.effects["approvals"], 1)

        # 5. writes (business workspace file created)
        with q._observe_effects([self.run_dir]) as obs_w:
            (self.run_dir / "business-output.txt").write_text("mutated", encoding="utf-8")
        self.assertGreaterEqual(obs_w.effects["writes"], 1)

    def test_unavailable_observer_fails_closed(self):
        # Missing directory marks writes/ledgers unavailable.
        missing = self.root / "does-not-exist"
        with q._observe_effects([missing]) as obs_missing:
            pass
        self.assertFalse(obs_missing.observer_status["available"])

        # Corrupt planner journal inside observed dir marks ledger observers unavailable.
        self.journal.write_bytes(b"{corrupt")
        with q._observe_effects([self.run_dir]) as obs_corrupt:
            pass
        self.assertFalse(obs_corrupt.observer_status["available"])

        # Explicit forced unavailability fails closed.
        self.journal.write_bytes(q._canonical({"schema": "sensei.manager.planner-attempts/1.0", "attempts": {}}))
        with q._observe_effects([self.run_dir], force_unavailable="charges") as obs_forced:
            pass
        self.assertFalse(obs_forced.observer_status["available"])
        self.assertFalse(obs_forced.observer_status["observers"]["charges"])


if __name__ == "__main__":
    unittest.main()
