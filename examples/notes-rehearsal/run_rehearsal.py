#!/usr/bin/env python3
"""Issue #81 two-stage notes-persistence rehearsal driver (pure Python 3.11+ stdlib + manager_sensei)."""
from __future__ import annotations

import argparse
import concurrent.futures
import copy
import hashlib
import importlib.util
import json
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
PLAN_TEMPLATE = REPO_ROOT / "examples" / "initiative" / "notes-initiative-plan.json"
ORACLE_SCRIPT = HERE / "qa_oracle.py"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from manager_sensei.core import behavior_digest, sha
from manager_sensei.hosted_rehearsal import child_environment
from manager_sensei.initiative_exec import InjectedCrash, advance_initiative, record_initiative_receipt
from manager_sensei.initiative_plan import derive_story_native_plan
from manager_sensei.initiative_profiles import (
    UNIT_QA_PROFILE, qualify_qa_adapter,
)
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES, with_computed_digests
from manager_sensei.initiative_store import InitiativeJournal

STAGE2_OWNERS = {
    "malsabbagh/code-sensei#100": "Build provenance receipt contract",
    "malsabbagh/code-sensei#101": "Requirement-driven non-hash-pinned Code route",
    "malsabbagh/qa-sensei#19": "Verifiable QA evidence contract",
    "malsabbagh/qa-sensei#20": "Container and dependency lifecycle runtime",
    "malsabbagh/qa-sensei#21": "Frozen QA checks contract",
    "malsabbagh/qa-sensei#23": "Real browser assertion runtime",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_notes_app():
    spec = importlib.util.spec_from_file_location("notes_app", HERE / "notes_app.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load notes_app.py from {HERE}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parse_manager_cmd(raw: str | list[str] | None) -> list[str]:
    if isinstance(raw, list):
        return list(raw)
    if raw:
        return [raw] if Path(raw).exists() else (shlex.split(raw) or [raw])
    found = shutil.which("manager-sensei")
    return [found] if found else [sys.executable, "-m", "manager_sensei"]


def _cli_env(manager_cmd: list[str]) -> dict[str, str]:
    env = child_environment()
    if manager_cmd == [sys.executable, "-m", "manager_sensei"] and (REPO_ROOT / "manager_sensei" / "__init__.py").is_file():
        env["PYTHONPATH"] = str(REPO_ROOT)
    return env


def _redact(value: Any) -> Any:
    home = str(Path.home())
    if isinstance(value, str):
        return value.replace(home, "<HOME>") if home else value
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items()}
    return value


def _write_json(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _parse_json(stdout: str, stderr: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if text:
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return {"raw_stdout": text, "raw_stderr": (stderr or "").strip()}


class _Runner:
    def __init__(self, manager_cmd: list[str], work_dir: Path) -> None:
        self.manager_cmd, self.work_dir = manager_cmd, work_dir
        self._lock = threading.Lock()
        self.cli_invocations = 0
        self.qa_executions = 0

    def cli(self, args: list[str], *, expect_rc: int | None = None) -> tuple[dict[str, Any], int]:
        with self._lock:
            self.cli_invocations += 1
        proc = subprocess.run([*self.manager_cmd, *args], cwd=str(self.work_dir),
                              env=_cli_env(self.manager_cmd), capture_output=True, text=True, check=False)
        data = _parse_json(proc.stdout, proc.stderr)
        if expect_rc is not None and proc.returncode != expect_rc:
            raise AssertionError(f"CLI {args[:4]} exited {proc.returncode}, expected {expect_rc}: {data}")
        if data.get("schema") == "sensei.manager.command/1.0" and data.get("ok") is True and isinstance(data.get("data"), dict):
            return data["data"], proc.returncode
        return data, proc.returncode

    def oracle(self, criterion: str, repo: Path, commit: str, work_dir: Path,
               *, compare_datastore_id: str | None = None, fault: str | None = None) -> tuple[dict[str, Any], int]:
        with self._lock:
            self.qa_executions += 1
        work_dir.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, str(ORACLE_SCRIPT), "--criterion", criterion,
               "--repo", str(repo), "--commit", commit, "--work-dir", str(work_dir)]
        if compare_datastore_id:
            cmd += ["--compare-datastore-id", compare_datastore_id]
        if fault:
            cmd += ["--fault", fault]
        proc = subprocess.run(cmd, cwd=str(work_dir), env=child_environment(), capture_output=True, text=True, check=False)
        return _parse_json(proc.stdout, proc.stderr), proc.returncode


def _build_stage1_plan(repo_dir: Path, commit_o: str, oracle_sha: str) -> dict[str, Any]:
    plan = json.loads(PLAN_TEMPLATE.read_text(encoding="utf-8"))
    plan["source"]["repository"] = str(repo_dir)
    plan["source"]["base_commit"] = commit_o
    plan["baseline_plan"]["oracle_sha256"] = oracle_sha
    for ob in plan["obligations"]:
        ob["oracle_sha256"] = oracle_sha
    if not any(o["obligation_id"] == "OB-F-save-review-int" for o in plan["obligations"]):
        tpl = next(o for o in plan["obligations"] if o["obligation_id"] == "OB-S1-review")
        plan["obligations"].append({
            "obligation_id": "OB-F-save-review-int", "criterion_id": "C-restart",
            "owning_scope": "F-save", "role": "review", "producer": "review-sensei",
            "purpose": "review_candidate", "gate_stage": "integration", "settlement_target": None,
            "subject_selection": "integrated_candidate",
            "mandatory_evidence": ["native_receipt", "assessment"], "handoff_charge": 1,
            "check_id": "CHK-F-save-review-int", "shared_scopes": [],
            "expected_observation": "Independent Review verifies combined O->B diff satisfies C-restart.",
            "profile_id": tpl["profile_id"], "profile_sha256": tpl["profile_sha256"],
            "oracle_ref": tpl["oracle_ref"], "oracle_sha256": oracle_sha,
        })
    return with_computed_digests(plan)


def _rcpt(hid: str, role: str, purpose: str, stage: str, outcome: str, commit: str,
          *, ob_id: str | None = None, sid: str | None = None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    raw = json.dumps({"h": hid, "c": commit, "o": outcome}, sort_keys=True).encode("utf-8")
    doc: dict[str, Any] = {
        "schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": hid,
        "role": role, "purpose": purpose, "gate_stage": stage, "outcome": outcome,
        "subject": {"base_commit": commit, **({"story_id": sid} if sid else {})},
        "artifacts": [{"kind": "native_receipt", "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}],
    }
    if ob_id is not None:
        doc["obligation_id"] = ob_id
    if sid is not None:
        doc["story_id"] = sid
    if outcome == "passed":
        doc["state"] = "passed"
        doc["effects"] = "confirmed"
    if extra:
        doc.update(extra)
    return doc


def _step(r: _Runner, db: Path, rcpts: Path, seq: int, pfx: str, hid: str, step: str,
          commit: str, receipt: dict[str, Any], *, sid: str | None = None, ob_id: str | None = None) -> tuple[int, dict[str, Any]]:
    adv_args = ["initiative", "advance", "--db", str(db), "--command-id", f"{pfx}-adv",
                "--expected-seq", str(seq), "--handoff-id", hid, "--step", step,
                "--resolved-base-commit", commit, "--json"]
    if sid:
        adv_args += ["--story-id", sid]
    if ob_id:
        adv_args += ["--obligation-id", ob_id]
    adv, _ = r.cli(adv_args, expect_rc=0)
    rpath = _write_json(rcpts / f"{hid}.json", receipt)
    rec, _ = r.cli(["initiative", "record", "--db", str(db), "--command-id", f"{pfx}-rec",
                    "--expected-seq", str(adv["seq"]), "--handoff-id", hid,
                    "--receipt", str(rpath), "--json"], expect_rc=0)
    return int(rec["seq"]), rec


def _approve_all(r: _Runner, db: Path, seq: int, pfx: str, eff: str, bsha: str, *, allow_det: bool = True) -> int:
    for kind in ("baseline", "behavior", "implementation"):
        args = ["initiative", "approve", "--db", str(db), "--command-id", f"{pfx}-{kind}",
                "--expected-seq", str(seq), "--kind", kind, "--authority-ref", f"auth:{pfx}:{kind}",
                "--owner", "product-owner", "--digest", eff, "--baseline-digest", bsha, "--json"]
        if allow_det and kind != "baseline":
            args.append("--allow-deterministic-derivation")
        res, _ = r.cli(args, expect_rc=0)
        seq = int(res["seq"])
        if kind == "baseline":
            assert res["state"] == "awaiting_approval"
    return seq


def _case(cid: str, eff: str, osha: str, crit: str, stage: str, subj: str,
          rsha: str | None, exp: str, obs: str, dec: str, reason: str, cleanup: Any = "resolved") -> dict[str, Any]:
    return {"case_id": cid, "plan_digest": eff, "oracle_sha256": osha, "criterion": crit,
            "stage": stage, "subject": subj, "receipt_sha256": rsha, "expected": exp,
            "observed": obs, "decision": dec, "reason": reason,
            "cleanup": cleanup if isinstance(cleanup, (dict, str)) else str(cleanup)}


def _run_happy_path(r: _Runner, notes_app: Any, info: dict[str, Any], plan_path: Path,
                    root: Path, osha: str) -> tuple[dict[str, Any], Path, str]:
    c, t, repo = info["commits"], info["trees"], Path(info["repo_dir"])
    db, rcpts, qa_tmp = root / "primary.sqlite", root / "receipts", root / "qa-primary"
    qa_tmp.mkdir(parents=True, exist_ok=True)
    cases, avoided = [], 0

    adm, _ = r.cli(["initiative", "admit", "--plan", str(plan_path), "--db", str(db),
                    "--command-id", "adm-1", "--expected-seq", "0", "--json"], expect_rc=0)
    eff, seq, cdir = adm["effective_plan_digest"], int(adm["seq"]), db.parent / "children"
    assert adm["state"] == "awaiting_approval"
    assert set(adm["missing_authority"]) >= {"baseline", "behavior", "implementation"}
    assert not cdir.exists() or not list(cdir.glob("*.sqlite"))

    # Stage 0 baseline on O (expected healthy 404 loss).
    bqa, brc = r.oracle("C-restart", repo, c["O"], qa_tmp / "base")
    assert brc == 1 and bqa["outcome"] == "failed", bqa
    seq, brec = _step(r, db, rcpts, seq, "base", "H-baseline", "baseline", c["O"],
                      _rcpt("H-baseline", "qa", "qualify_route", "baseline", "passed", c["O"], ob_id="OB-baseline",
                            extra={"witnessed_baseline_defect": True, "baseline_oracle_outcome": bqa["outcome"],
                                   "oracle_sha256": bqa["oracle_sha256"], "reason": bqa["reason"]}),
                      ob_id="OB-baseline")
    bsha = brec["receipt_sha256"]
    cases.append(_case("stage0-baseline-O", eff, osha, "C-restart", "baseline", c["O"], bsha,
                       "failed", bqa["outcome"], "passed_qualification", bqa["reason"], bqa.get("cleanup", "resolved")))
    seq = _approve_all(r, db, seq, "app", eff, bsha, allow_det=True)

    # Stale digest and premature S2 refused without story charge.
    _, src = r.cli(["initiative", "approve", "--db", str(db), "--command-id", "app-stale",
                    "--expected-seq", str(seq), "--kind", "behavior", "--authority-ref", "auth:stale",
                    "--owner", "product-owner", "--digest", "0" * 64, "--json"])
    _, erc = r.cli(["initiative", "advance", "--db", str(db), "--command-id", "adv-early-s2",
                    "--expected-seq", str(seq), "--handoff-id", "H-early-S2", "--step", "story",
                    "--story-id", "S2", "--resolved-base-commit", c["A"], "--json"])
    assert src == 3 and erc == 3
    avoided += 2

    # Stories S1 (O->A) and S2 (A->B).
    for sid, prev, curr, crit, qob, rob, cob in (
        ("S1", c["O"], c["A"], "C-store", "OB-S1-qa", "OB-S1-review", "OB-S1-continuity"),
        ("S2", c["A"], c["B"], "C-save", "OB-S2-qa", "OB-S2-review", "OB-S2-continuity"),
    ):
        seq, _ = _step(r, db, rcpts, seq, f"{sid}-c", f"H-{sid}-code", "story", prev,
                       _rcpt(f"H-{sid}-code", "code", "propose_patch", "story", "passed", prev,
                             sid=sid, extra={"candidate_commit": curr}), sid=sid)
        assert (cdir / f"{sid}.rev1.sqlite").is_file()
        seq, _ = _step(r, db, rcpts, seq, f"{sid}-r", f"H-{sid}-rev", "obligation", curr,
                       _rcpt(f"H-{sid}-rev", "review", "review_candidate", "story", "passed", curr,
                             ob_id=rob, sid=sid, extra={"profile_mode": "fixture", "diff_range": f"{prev}..{curr}"}),
                       ob_id=rob)
        sqa, sqrc = r.oracle(crit, repo, curr, qa_tmp / sid.lower())
        assert sqrc == 0 and sqa["outcome"] == "passed", sqa
        seq, sqrec = _step(r, db, rcpts, seq, f"{sid}-q", f"H-{sid}-qa", "obligation", curr,
                           _rcpt(f"H-{sid}-qa", "qa", "verify_candidate", "story", sqa["outcome"], curr,
                                 ob_id=qob, sid=sid, extra={"oracle_sha256": sqa["oracle_sha256"],
                                                            "artifact_sha256": sqa["artifact_sha256"],
                                                            "datastore_id": sqa["datastore_id"]}),
                           ob_id=qob)
        cases.append(_case(f"{sid}-{crit}", eff, osha, crit, "story", curr, sqrec["receipt_sha256"],
                           "passed", sqa["outcome"], "passed", sqa["reason"], sqa.get("cleanup", "resolved")))
        seq, _ = _step(r, db, rcpts, seq, f"{sid}-m", f"H-{sid}-cont", "obligation", curr,
                       _rcpt(f"H-{sid}-cont", "manager", "prove_continuity", "story", "passed", curr,
                             ob_id=cob, sid=sid), ob_id=cob)

    # Combined integration O->B: Review 3 (settlement_target=null), C-save-int, fresh C-restart-int.
    seq, r3 = _step(r, db, rcpts, seq, "int-r", "H-int-rev", "obligation", c["B"],
                    _rcpt("H-int-rev", "review", "review_candidate", "integration", "passed", c["B"],
                          ob_id="OB-F-save-review-int",
                          extra={"profile_mode": "fixture", "diff_range": f"{c['O']}..{c['B']}", "settlement_target": None}),
                    ob_id="OB-F-save-review-int")
    r3_case = _case("int-review3-OB", eff, osha, "C-restart", "integration", c["B"],
                    r3["receipt_sha256"], "passed", "passed", "passed", "full O->B diff reviewed")
    r3_case["settlement_target"] = None
    cases.append(r3_case)
    isave, isrc = r.oracle("C-save", repo, c["B"], qa_tmp / "int-save")
    assert isrc == 0 and isave["outcome"] == "passed"
    seq, _ = _step(r, db, rcpts, seq, "int-s", "H-int-save", "obligation", c["B"],
                   _rcpt("H-int-save", "qa", "verify_candidate", "integration", isave["outcome"], c["B"],
                         ob_id="OB-F-save-save-int", extra={"oracle_sha256": isave["oracle_sha256"],
                                                            "artifact_sha256": isave["artifact_sha256"],
                                                            "datastore_id": isave["datastore_id"]}),
                   ob_id="OB-F-save-save-int")
    irst, irrc = r.oracle("C-restart", repo, c["B"], qa_tmp / "int-rst")
    assert irrc == 0 and irst["outcome"] == "passed"
    pm_ds = irst["datastore_id"]
    pm_rcpt = _rcpt("H-int-rst", "qa", "verify_candidate", "integration", irst["outcome"], c["B"],
                    ob_id="OB-F-save-restart-int", extra={"oracle_sha256": irst["oracle_sha256"],
                                                          "artifact_sha256": irst["artifact_sha256"],
                                                          "datastore_id": pm_ds})
    seq, irrec = _step(r, db, rcpts, seq, "int-rst", "H-int-rst", "obligation", c["B"],
                       pm_rcpt, ob_id="OB-F-save-restart-int")
    cases.append(_case("int-C-restart-B", eff, osha, "C-restart", "integration", c["B"],
                       irrec["receipt_sha256"], "passed", irst["outcome"], "passed", irst["reason"], irst.get("cleanup", "resolved")))

    pre_gate, _ = r.cli(["initiative", "gate", "--db", str(db), "--scope", "pre-merge", "--decision", "--json"], expect_rc=0)
    assert pre_gate["decision"] == "passed" and pre_gate["delivery_authorized"] is False
    for held in ("release", "initiative"):
        hg, _ = r.cli(["initiative", "gate", "--db", str(db), "--scope", held, "--decision", "--json"], expect_rc=3)
        assert hg["delivery_authorized"] is False

    # Separate local landing B_landed: refuse copied pre-merge receipt, then record verified build provenance.
    radv, _ = r.cli(["initiative", "advance", "--db", str(db), "--command-id", "rel-adv",
                     "--expected-seq", str(seq), "--handoff-id", "H-release-landed", "--step", "obligation",
                     "--obligation-id", "OB-release-landed", "--resolved-base-commit", c["B_landed"], "--json"], expect_rc=0)
    seq = int(radv["seq"])
    copied = dict(copy.deepcopy(pm_rcpt), handoff_id="H-release-landed", obligation_id="OB-release-landed", gate_stage="pre-merge")
    copied["subject"]["base_commit"] = c["B_landed"]
    _, copy_rc = r.cli(["initiative", "record", "--db", str(db), "--command-id", "rel-copy",
                        "--expected-seq", str(seq), "--handoff-id", "H-release-landed",
                        "--receipt", str(_write_json(rcpts / "H-rel-copy.json", copied)), "--json"])
    assert copy_rc == 3
    avoided += 1

    lqa, lrc = r.oracle("C-landed", repo, c["B_landed"], qa_tmp / "landed", compare_datastore_id=pm_ds)
    assert lrc == 0 and lqa["outcome"] == "passed", lqa
    art_sha = notes_app.artifact_digest_for_commit(repo, c["B_landed"])
    rel_rcpt = _rcpt("H-release-landed", "qa", "verify_release", "release", "passed", c["B_landed"],
                     ob_id="OB-release-landed", extra={
                         "oracle_sha256": lqa["oracle_sha256"],
                         "landing_receipt": {"source_commit": c["B"], "b_landed": c["B_landed"]},
                         "build_receipt": {
                             "source_commit": c["B_landed"], "tree": t["B_landed"],
                             "recipe": "notes-rehearsal-build-v1",
                             "material_inputs": [c["B_landed"], t["B_landed"]],
                             "builder": "local-rehearsal-builder-v1", "platform": platform.platform(),
                             "operation_id": "op-release-landed-1", "stage": "release",
                             "output_sha256": art_sha, "representation": "notes-app-tree-v1",
                             "digest_scope": "app_bundle", "provenance_verified": True,
                         },
                         "qa_observation": {
                             "observed_artifact_sha256": lqa["artifact_sha256"],
                             "representation": "notes-app-tree-v1", "digest_scope": "app_bundle",
                             "behavioral_outcome": lqa["outcome"],
                             "instance_id": f"inst-landed-{c['B_landed'][:8]}",
                             "datastore_id": lqa["datastore_id"],
                         },
                     })
    rel_rec, _ = r.cli(["initiative", "record", "--db", str(db), "--command-id", "rel-rec",
                        "--expected-seq", str(seq), "--handoff-id", "H-release-landed",
                        "--receipt", str(_write_json(rcpts / "H-release-landed.json", rel_rcpt)), "--json"], expect_rc=0)
    cases.append(_case("release-C-landed-B_landed", eff, osha, "C-landed", "release", c["B_landed"],
                       rel_rec["receipt_sha256"], "passed", lqa["outcome"], "passed", lqa["reason"], lqa.get("cleanup", "resolved")))
    rel_gate, _ = r.cli(["initiative", "gate", "--db", str(db), "--scope", "release", "--decision", "--json"], expect_rc=0)
    init_gate, _ = r.cli(["initiative", "gate", "--db", str(db), "--scope", "initiative", "--decision", "--json"], expect_rc=0)
    assert rel_gate["decision"] == "passed" and rel_gate["delivery_authorized"] is False
    assert init_gate["decision"] == "passed" and init_gate["delivery_authorized"] is False
    return {"cases": cases, "initiative_gate": init_gate, "avoided_work": avoided,
            "copied_receipt_refused": True, "stale_digest_refused": True, "early_s2_refused": True}, db, eff


def _run_explicit_child_check(r: _Runner, plan: dict[str, Any], plan_path: Path, commit_o: str, root: Path) -> dict[str, Any]:
    ec_dir = root / "explicit-child"
    ec_dir.mkdir(parents=True, exist_ok=True)
    db, rcpts = ec_dir / "initiative.sqlite", ec_dir / "receipts"
    adm, _ = r.cli(["initiative", "admit", "--plan", str(plan_path), "--db", str(db),
                    "--command-id", "ec-adm", "--expected-seq", "0", "--json"], expect_rc=0)
    eff, seq = adm["effective_plan_digest"], int(adm["seq"])
    seq, brec = _step(r, db, rcpts, seq, "ec-b", "H-ec-base", "baseline", commit_o,
                      _rcpt("H-ec-base", "qa", "qualify_route", "baseline", "passed", commit_o, ob_id="OB-baseline"),
                      ob_id="OB-baseline")
    seq = _approve_all(r, db, seq, "ec", eff, brec["receipt_sha256"], allow_det=False)
    _, r_rc = r.cli(["initiative", "advance", "--db", str(db), "--command-id", "ec-refuse",
                     "--expected-seq", str(seq), "--handoff-id", "H-ec-s1-no", "--step", "story",
                     "--story-id", "S1", "--resolved-base-commit", commit_o, "--json"])
    assert r_rc == 3
    cdigest = behavior_digest(derive_story_native_plan(plan, "S1", commit_o)["child_plan"])
    for kind in ("child_behavior", "child_implementation"):
        res, _ = r.cli(["initiative", "approve", "--db", str(db), "--command-id", f"ec-{kind}",
                        "--expected-seq", str(seq), "--kind", kind, "--authority-ref", f"auth:ec:{kind}",
                        "--owner", "product-owner", "--digest", cdigest, "--story-id", "S1",
                        "--resolved-base-commit", commit_o, "--json"], expect_rc=0)
        seq = int(res["seq"])
    r.cli(["initiative", "advance", "--db", str(db), "--command-id", "ec-ok", "--expected-seq", str(seq),
           "--handoff-id", "H-ec-s1-ok", "--step", "story", "--story-id", "S1",
           "--resolved-base-commit", commit_o, "--json"], expect_rc=0)
    return {"refused_without_child_approval": True, "accepted_with_child_approval": True}


def _run_known_bad_control(r: _Runner, info: dict[str, Any], plan_path: Path, root: Path, osha: str) -> dict[str, Any]:
    c, repo = info["commits"], Path(info["repo_dir"])
    bad_dir = root / "bad-control"
    db, rcpts, qa_tmp = bad_dir / "initiative.sqlite", bad_dir / "receipts", bad_dir / "qa"
    qa_tmp.mkdir(parents=True, exist_ok=True)
    adm, _ = r.cli(["initiative", "admit", "--plan", str(plan_path), "--db", str(db),
                    "--command-id", "bad-adm", "--expected-seq", "0", "--json"], expect_rc=0)
    eff, seq = adm["effective_plan_digest"], int(adm["seq"])
    seq, brec = _step(r, db, rcpts, seq, "bad-b", "H-bad-base", "baseline", c["O"],
                      _rcpt("H-bad-base", "qa", "qualify_route", "baseline", "passed", c["O"], ob_id="OB-baseline"),
                      ob_id="OB-baseline")
    bsha = brec["receipt_sha256"]
    seq = _approve_all(r, db, seq, "bad", eff, bsha, allow_det=True)

    seq, _ = _step(r, db, rcpts, seq, "bad-s1", "H-bad-S1", "story", c["O"],
                   _rcpt("H-bad-S1", "code", "propose_patch", "story", "passed", c["O"],
                         sid="S1", extra={"candidate_commit": c["A"]}), sid="S1")
    s1_qa, s1_rc = r.oracle("C-store", repo, c["A"], qa_tmp / "s1")
    assert s1_rc == 0
    for ob_id, role, purpose, out in (
        ("OB-S1-review", "review", "review_candidate", "passed"),
        ("OB-S1-qa", "qa", "verify_candidate", s1_qa["outcome"]),
        ("OB-S1-continuity", "manager", "prove_continuity", "passed"),
    ):
        seq, _ = _step(r, db, rcpts, seq, f"b-{ob_id}", f"H-b-{ob_id}", "obligation", c["A"],
                       _rcpt(f"H-b-{ob_id}", role, purpose, "story", out, c["A"], ob_id=ob_id, sid="S1"), ob_id=ob_id)

    seq, _ = _step(r, db, rcpts, seq, "bad-s2", "H-bad-S2", "story", c["A"],
                   _rcpt("H-bad-S2", "code", "propose_patch", "story", "passed", c["A"], sid="S2"), sid="S2")
    bsave, bsrc = r.oracle("C-save", repo, c["B_bad"], qa_tmp / "save")
    brst, brrc = r.oracle("C-restart", repo, c["B_bad"], qa_tmp / "rst")
    assert bsrc == 0 and brrc == 1 and brst["outcome"] == "failed"
    for ob_id, role, purpose, stage, sid, out in (
        ("OB-S2-review", "review", "review_candidate", "story", "S2", "passed"),
        ("OB-S2-qa", "qa", "verify_candidate", "story", "S2", bsave["outcome"]),
        ("OB-S2-continuity", "manager", "prove_continuity", "story", "S2", "passed"),
        ("OB-F-save-review-int", "review", "review_candidate", "integration", None, "passed"),
        ("OB-F-save-save-int", "qa", "verify_candidate", "integration", None, "passed"),
        ("OB-F-save-restart-int", "qa", "verify_candidate", "integration", None, "failed"),
    ):
        seq, _ = _step(r, db, rcpts, seq, f"b-{ob_id}", f"H-b-{ob_id}", "obligation", c["B_bad"],
                       _rcpt(f"H-b-{ob_id}", role, purpose, stage, out, c["B_bad"], ob_id=ob_id, sid=sid), ob_id=ob_id)

    pf, _ = r.cli(["initiative", "gate", "--db", str(db), "--scope", "pre-merge", "--decision", "--json"], expect_rc=3)
    rb, _ = r.cli(["initiative", "gate", "--db", str(db), "--scope", "release", "--decision", "--json"], expect_rc=3)
    assert pf["decision"] == "failed"
    used_before = int(pf["usage"]["handoffs_used"])

    hold_ch = _write_json(root / "change-hold.json", {"story_ids": ["S2"], "max_handoffs": used_before - 1})
    _, hrc = r.cli(["initiative", "supersede", "--db", str(db), "--change", str(hold_ch), "--commit",
                    "--command-id", "sup-hold", "--expected-seq", str(seq), "--decision-digest", sha({"h": 1}),
                    "--reason", "insufficient budget", "--json"])
    assert hrc == 3

    sup, _ = r.cli(["initiative", "supersede", "--db", str(db),
                    "--change", str(_write_json(root / "change-s2.json", {"story_ids": ["S2"]})),
                    "--commit", "--command-id", "sup-s2", "--expected-seq", str(seq),
                    "--decision-digest", sha({"fix": "B_bad->B"}), "--reason", "replace B_bad with B", "--json"], expect_rc=0)
    seq = int(sup["seq"])
    st_sup, _ = r.cli(["initiative", "status", "--db", str(db), "--json"], expect_rc=0)
    for kind in ("baseline", "behavior", "implementation"):
        if kind in st_sup.get("missing_authority", ()):
            args = ["initiative", "approve", "--db", str(db), "--command-id", f"reapp-{kind}",
                    "--expected-seq", str(seq), "--kind", kind, "--authority-ref", f"auth:sup:{kind}",
                    "--owner", "product-owner", "--digest", sup["effective_plan_digest"],
                    "--baseline-digest", bsha, "--json"]
            if kind != "baseline":
                args.insert(-1, "--allow-deterministic-derivation")
            res, _ = r.cli(args, expect_rc=0)
            seq = int(res["seq"])

    seq, _ = _step(r, db, rcpts, seq, "fix-s2", "H-fix-S2", "story", c["A"],
                   _rcpt("H-fix-S2", "code", "propose_patch", "story", "passed", c["A"], sid="S2"), sid="S2")
    assert (db.parent / "children" / "S2.rev2.sqlite").is_file()
    frst, frc = r.oracle("C-restart", repo, c["B"], qa_tmp / "fix-rst")
    assert frc == 0 and frst["outcome"] == "passed"
    for ob_id, role, purpose, stage, sid in (
        ("OB-S2-review", "review", "review_candidate", "story", "S2"),
        ("OB-S2-qa", "qa", "verify_candidate", "story", "S2"),
        ("OB-S2-continuity", "manager", "prove_continuity", "story", "S2"),
        ("OB-F-save-review-int", "review", "review_candidate", "integration", None),
        ("OB-F-save-save-int", "qa", "verify_candidate", "integration", None),
        ("OB-F-save-restart-int", "qa", "verify_candidate", "integration", None),
    ):
        seq, _ = _step(r, db, rcpts, seq, f"f-{ob_id}", f"H-f-{ob_id}", "obligation", c["B"],
                       _rcpt(f"H-f-{ob_id}", role, purpose, stage, "passed", c["B"], ob_id=ob_id, sid=sid), ob_id=ob_id)
    st_after, _ = r.cli(["initiative", "status", "--db", str(db), "--json"], expect_rc=0)
    used_after = int(st_after["allowances"]["used_handoffs"])
    assert used_after > used_before
    return {"b_bad_save_outcome": bsave["outcome"], "b_bad_restart_outcome": brst["outcome"],
            "pre_merge_on_b_bad": pf["decision"], "release_on_b_bad": rb["decision"],
            "insufficient_budget_held": True, "superseded_revision": sup["plan_revision"],
            "s2_rev2_child_created": True, "s1_retained": (db.parent / "children" / "S1.rev1.sqlite").is_file(),
            "used_handoffs_before_supersede": used_before, "used_handoffs_after_fix": used_after,
            "corrected_b_restart_outcome": frst["outcome"], "oracle_sha256": osha}


def _seed_ready(db_path: Path, plan: dict[str, Any], commit_o: str) -> tuple[InitiativeJournal, int]:
    j = InitiativeJournal(db_path, create=True)
    adm = j.admit(plan, "cw-admit", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
    eff = adm["effective_plan_digest"]
    adv = advance_initiative(j, command_id="cw-b-adv", expected_seq=1, handoff_id="H-cw-base",
                             step="baseline", resolved_base_commit=commit_o)
    rec = record_initiative_receipt(j, command_id="cw-b-rec", expected_seq=adv["seq"], handoff_id="H-cw-base",
                                    receipt=_rcpt("H-cw-base", "qa", "qualify_route", "baseline", "passed", commit_o, ob_id="OB-baseline"))
    seq, bsha = rec["seq"], rec["receipt_sha256"]
    seq = j.approve("cw-base", seq, "baseline", "auth:cw:base", "product-owner", eff, baseline_digest=bsha)["seq"]
    for kind in ("behavior", "implementation"):
        seq = j.approve(f"cw-{kind}", seq, kind, f"auth:cw:{kind}", "product-owner", eff,
                        baseline_digest=bsha, allow_deterministic_derivation=True)["seq"]
    return j, seq


def _run_crash_windows(r: _Runner, plan: dict[str, Any], commit_o: str, root: Path) -> dict[str, Any]:
    cw_root = root / "crash-windows"
    cw_root.mkdir(parents=True, exist_ok=True)
    results: dict[str, Any] = {}
    dup_work = 0
    for win in ("1a", "1b", "2", "3", "4", "5"):
        wdir = cw_root / f"win-{win}"
        wdir.mkdir(parents=True, exist_ok=True)
        db = wdir / "initiative.sqlite"
        j, seq = _seed_ready(db, plan, commit_o)
        try:
            hook = lambda w, target=win: (_ for _ in ()).throw(InjectedCrash(target)) if w == target else None
            if win in ("1a", "1b", "2", "5"):
                try:
                    advance_initiative(j, command_id=f"cw-adv-{win}", expected_seq=seq, handoff_id=f"H-cw-{win}",
                                       step="story", story_id="S1", resolved_base_commit=commit_o, fault_hook=hook)
                    raise AssertionError(f"Expected InjectedCrash({win})")
                except InjectedCrash:
                    pass
            else:
                adv = advance_initiative(j, command_id=f"cw-adv-{win}", expected_seq=seq, handoff_id=f"H-cw-{win}",
                                         step="story", story_id="S1", resolved_base_commit=commit_o)
                try:
                    record_initiative_receipt(j, command_id=f"cw-rec-{win}", expected_seq=adv["seq"],
                                              handoff_id=f"H-cw-{win}",
                                              receipt=_rcpt(f"H-cw-{win}", "code", "propose_patch", "story", "passed", commit_o, sid="S1"),
                                              fault_hook=hook)
                    raise AssertionError(f"Expected InjectedCrash({win})")
                except InjectedCrash:
                    pass
        finally:
            j.close()

        extra: dict[str, Any] = {}
        if win == "4":
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(r.cli, ["initiative", "resume", "--db", str(db), "--json"])
                f2 = pool.submit(r.cli, ["initiative", "resume", "--db", str(db), "--json"])
                r1, _ = f1.result()
                r2, _ = f2.result()
            total_promoted = len(r1.get("promoted", [])) + len(r2.get("promoted", []))
            assert total_promoted == 1
            extra["dual_resume_promoted"] = total_promoted
        else:
            r.cli(["initiative", "resume", "--db", str(db), "--json"], expect_rc=0)
        if win == "5":
            rep, _ = r.cli(["initiative", "advance", "--db", str(db), "--command-id", "cw-adv-5",
                            "--expected-seq", str(seq), "--handoff-id", "H-cw-5", "--step", "story",
                            "--story-id", "S1", "--resolved-base-commit", commit_o, "--json"], expect_rc=0)
            _, mut_rc = r.cli(["initiative", "advance", "--db", str(db), "--command-id", "cw-adv-5",
                               "--expected-seq", str(seq), "--handoff-id", "H-cw-5-MUTATED", "--step", "story",
                               "--story-id", "S1", "--resolved-base-commit", commit_o, "--json"])
            assert rep.get("replayed") is True and mut_rc == 3
            extra.update(replay_after_resume=True, mutated_payload_refused=True)

        chk = InitiativeJournal(db, create=False)
        try:
            rows = int(chk.db.execute("SELECT COUNT(*) FROM budget_ledger WHERE logical_task_id='story:S1:implement'").fetchone()[0])
            dup_work += max(0, rows - 1)
            assert rows == 1
        finally:
            chk.close()
        r.cli(["initiative", "status", "--db", str(db), "--json"], expect_rc=0)
        r.cli(["initiative", "gate", "--db", str(db), "--scope", "story:S1", "--json"], expect_rc=3)
        results[win] = {"recovered": True, "budget_rows_for_s1": rows, **extra}

    ctrl_dir = cw_root / "control"
    ctrl_dir.mkdir(parents=True, exist_ok=True)
    cj, cseq = _seed_ready(ctrl_dir / "initiative.sqlite", plan, commit_o)
    try:
        advance_initiative(cj, command_id="cw-ctrl", expected_seq=cseq, handoff_id="H-cw-ctrl",
                           step="story", story_id="S1", resolved_base_commit=commit_o)
        ctrl_rows = int(cj.db.execute("SELECT COUNT(*) FROM budget_ledger WHERE logical_task_id='story:S1:implement'").fetchone()[0])
    finally:
        cj.close()
    results["control"] = {"budget_rows_for_s1": ctrl_rows, "duplicate_work": dup_work}
    return results


def _run_cleanup_and_offline(r: _Runner, db: Path, repo_dir: Path, root: Path) -> dict[str, Any]:
    ev_before, _ = r.cli(["events", "--db", str(db), "--json"], expect_rc=0)
    art_sha = next(
        (p["receipt_sha256"] for ev in ev_before.get("events", [])
         for p in (ev.get("payload") or {},)
         if p.get("story_id") and isinstance(p.get("receipt_sha256"), str)),
        None,
    )
    shutil.rmtree(repo_dir, ignore_errors=True)
    shutil.rmtree(root / "receipts", ignore_errors=True)
    rep, _ = r.cli(["report", "--db", str(db), "--json"], expect_rc=0)
    evs, _ = r.cli(["events", "--db", str(db), "--json"], expect_rc=0)
    gate_off, _ = r.cli(["initiative", "gate", "--db", str(db), "--scope", "release", "--decision", "--json"], expect_rc=0)
    _, cur_rc = r.cli(["initiative", "gate", "--db", str(db), "--scope", "release", "--require-current", "--json"])
    assert cur_rc == 3
    exported = False
    if art_sha:
        out = root / "exported-artifact.bin"
        _, exp_rc = r.cli(["export-artifact", "--db", str(db), "--sha256", art_sha, "--output", str(out)])
        exported = exp_rc == 0 and out.is_file()
    return {"disposable_repo_deleted": not repo_dir.exists(), "report_mode": rep.get("history_mode"),
            "events_count": len(evs.get("events", [])), "artifact_exported": exported,
            "offline_release_gate": gate_off["decision"], "require_current_refused_missing_source": cur_rc == 3}


def run_stage_1(work_dir: Path | None = None, manager_cmd: list[str] | None = None) -> tuple[dict[str, Any], int]:
    """Run Stage 1 fixture-backed rehearsal over installed manager-sensei CLI and qa_oracle."""
    t_wall, cmd = time.monotonic(), _parse_manager_cmd(manager_cmd)
    owned = tempfile.TemporaryDirectory(prefix="ms-81-s1-") if work_dir is None else None
    root = Path(owned.name) if owned is not None else Path(work_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    try:
        r = _Runner(cmd, root)
        ver, _ = r.cli(["--version"])
        caps, _ = r.cli(["capabilities", "--json"], expect_rc=0)
        notes_app = _load_notes_app()
        info = notes_app.build_rehearsal_repo(root / "disposable-repo")
        osha = hashlib.sha256(ORACLE_SCRIPT.read_bytes()).hexdigest()
        plan = _build_stage1_plan(Path(info["repo_dir"]), info["commits"]["O"], osha)
        plan_path = _write_json(root / "stage1-plan.json", plan)
        r.cli(["initiative", "validate", "--plan", str(plan_path), "--for-admission", "--json"], expect_rc=0)

        t_act = time.monotonic()
        happy, primary_db, eff = _run_happy_path(r, notes_app, info, plan_path, root, osha)
        explicit_child = _run_explicit_child_check(r, plan, plan_path, info["commits"]["O"], root)
        bad_ctrl = _run_known_bad_control(r, info, plan_path, root, osha)
        crash_win = _run_crash_windows(r, plan, info["commits"]["O"], root)
        offline = _run_cleanup_and_offline(r, primary_db, Path(info["repo_dir"]), root)
        active_s = round(time.monotonic() - t_act, 3)

        scope_counts = {
            s["scope_id"]: {"passed": int(s["status"] == "passed"), "failed": int(s["status"] == "failed"),
                            "unverified": int(s["status"] not in ("passed", "failed"))}
            for s in happy["initiative_gate"].get("scopes", [])
        }
        report = {
            "stage": 1, "status": "passed", "recorded_at": _now_iso(), "delivery_authorized": False,
            "inventory": {"manager_cmd": cmd, "manager_version": ver.get("raw_stdout") or caps.get("version"),
                          "python_version": platform.python_version(), "commits": info["commits"],
                          "effective_plan_digest": eff, "oracle_sha256": osha},
            "producer_profiles": {
                "code": {"mode": "fixture", "profile_id": "cli:code-sensei"},
                "review": {"mode": "fixture", "profile_id": "cli:review-sensei:fixture"},
                "qa": {"mode": "controlled", "profile_id": "cli:qa-sensei"},
                "manager": {"mode": "actual", "profile_id": "cli:manager-sensei"},
            },
            "cases": happy["cases"], "explicit_child_approval": explicit_child,
            "known_bad_control": bad_ctrl, "crash_windows": crash_win,
            "cleanup": {"disposable_repo_deleted": offline["disposable_repo_deleted"], "status": "resolved"},
            "offline_readback": offline,
            "metrics": {
                "scope_counts": scope_counts,
                "deferrals": len(happy["initiative_gate"].get("deferred_criteria", [])),
                "regressions_caught": 1, "false_blocks": 0,
                "active_seconds": active_s, "wall_seconds": round(time.monotonic() - t_wall, 3),
                "usage": None, "cost": None, "duplicate_work": crash_win["control"]["duplicate_work"],
                "avoided_work": happy["avoided_work"], "cli_invocations": r.cli_invocations,
                "provider_calls": 0, "qa_executions": r.qa_executions,
            },
        }
        return _redact(report), 0
    finally:
        if owned is not None:
            owned.cleanup()


def _probe_qa_v2_capabilities(qa_bin: str | None) -> dict[str, Any]:
    """Probe optional QA-Sensei v2 capabilities without altering v1 pins."""
    empty = {"available": False, "schema": None, "has_oracle": False, "profiles": {}}
    if not qa_bin:
        return empty
    try:
        proc = subprocess.run(
            [qa_bin, "capabilities", "--profiles", "--json"],
            env=child_environment(), capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return empty
    if proc.returncode != 0 or not proc.stdout.strip():
        return empty
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return empty
    if not isinstance(payload, dict) or payload.get("schema") != "sensei.qa.capabilities/2.0":
        return empty
    raw_profiles = payload.get("profiles") if isinstance(payload.get("profiles"), list) else []
    profiles = {}
    for profile in raw_profiles:
        if not isinstance(profile, dict) or not isinstance(profile.get("id"), str):
            return empty
        if profile["id"] in profiles:
            return empty
        profiles[profile["id"]] = profile
    schema_digests = payload.get("schema_digests") if isinstance(payload.get("schema_digests"), dict) else {}
    return {
        "available": True,
        "schema": payload["schema"],
        "has_oracle": "oracle" in schema_digests,
        "profiles": profiles,
    }


def _probe_code_capabilities(code_bin: str | None) -> dict[str, Any]:
    """Probe optional Code-Sensei #100 (build-receipt) and #101 (requirement-handoff) routes."""
    out = {"has_build_receipt": False, "has_requirement_route": False}
    if not code_bin:
        return out
    try:
        br = subprocess.run([code_bin, "build-receipt", "--help"], env=child_environment(), capture_output=True, text=True, timeout=10, check=False)
        out["has_build_receipt"] = br.returncode == 0
        rh = subprocess.run([code_bin, "requirement-handoff-policy", "--json"], env=child_environment(), capture_output=True, text=True, timeout=10, check=False)
        if rh.returncode == 0 and rh.stdout.strip():
            payload = json.loads(rh.stdout)
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            out["has_requirement_route"] = bool(
                data.get("schema") == "code-sensei.requirement-handoff-policy/1"
                and data.get("profile") == "code-sensei.requirement-handoff/1"
                and data.get("preselected_hashes") is False
            )
    except (OSError, ValueError, subprocess.SubprocessError):
        return out
    return out


def _probe_review_capabilities(review_bin: str | None) -> dict[str, Any]:
    """Probe optional Review-Sensei #681 closed envelope CLI."""
    out = {"has_envelopes": False}
    if not review_bin:
        return out
    try:
        env_p = subprocess.run([review_bin, "envelope", "--help"], env=child_environment(), capture_output=True, text=True, timeout=10, check=False)
        out["has_envelopes"] = env_p.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return out
    return out


def run_stage_2(
    work_dir: Path | None = None,
    manager_cmd: list[str] | None = None,
    *,
    max_provider_calls: int = 64,
    max_story_rounds: int = 3,
    max_coder_request_bytes: int | None = None,
    allow_feedback_batches: bool = False,
    live_llm: bool = False,
) -> tuple[dict[str, Any], int]:
    """Stage 2 prerequisite probe + live execution when all peer prerequisites are qualified."""
    if type(max_provider_calls) is not int or max_provider_calls < 1:
        raise ValueError("max_provider_calls must be a positive integer")
    cmd = _parse_manager_cmd(manager_cmd)
    code_bin = shutil.which("code-sensei")
    review_bin = shutil.which("review-sensei")
    qa_bin = shutil.which("qa-sensei")
    code_caps = _probe_code_capabilities(code_bin)
    review_caps = _probe_review_capabilities(review_bin)
    qa_v2 = _probe_qa_v2_capabilities(qa_bin)
    unit_q = qualify_qa_adapter(UNIT_QA_PROFILE, ["local_runner", "receipt_export"])

    def runtime(profile_id: str) -> tuple[bool, str]:
        # Stage 2 needs the installed QA v2 profile. Executable discovery
        # cannot establish its platform support or override a negative result.
        profile = qa_v2["profiles"].get(profile_id, {})
        ready = (
            profile.get("qualified") is True and profile.get("available") is True
            and profile.get("installed") is True
            and profile.get("missing_prerequisites") == []
        )
        detail = "qualified and available" if ready else "held, inspect qa-sensei capabilities --profiles --json"
        return ready, f"qa-sensei v2 {profile_id} {detail}"

    container_ready, container_detail = runtime("container-service/1")
    browser_ready, browser_detail = runtime("browser-journey/1")
    prerequisites = [
        {"id": "code-sensei-cli", "available": bool(code_bin and code_caps["has_build_receipt"]), "owner": "malsabbagh/code-sensei#100", "detail": "Build provenance receipt route (Code #100)"},
        {"id": "code-requirement-route", "available": bool(code_caps["has_requirement_route"]), "owner": "malsabbagh/code-sensei#101", "detail": "Requirement-driven non-hash-pinned Code route (Code #101)"},
        {"id": "qa-sensei-cli", "available": bool(qa_bin), "owner": "malsabbagh/qa-sensei#19", "detail": "Verifiable QA evidence route (QA #19)" + (" [v2 capabilities detected]" if qa_v2["available"] else "")},
        {"id": "qa-container-runtime", "available": container_ready, "owner": "malsabbagh/qa-sensei#20", "detail": container_detail},
        {"id": "qa-frozen-checks", "available": bool(qa_v2["has_oracle"]), "owner": "malsabbagh/qa-sensei#21", "detail": "Frozen QA checks contract (QA #21)" + (" [oracle schema detected]" if qa_v2["has_oracle"] else "")},
        {"id": "qa-browser-runtime", "available": browser_ready, "owner": "malsabbagh/qa-sensei#23", "detail": browser_detail},
        {"id": "review-sensei-cli", "required": True, "available": bool(review_bin and review_caps["has_envelopes"]), "owner": "malsabbagh/review-sensei#681", "detail": "Complete coverage assessment and closed envelopes (Review #681)"},
        {"id": "review-app-approval-separation", "required": False, "available": False, "status": "tracked_separately_on_product_pr", "owner": "malsabbagh/review-sensei#682", "detail": "Native GitHub App approval is collected separately on the product PR outside Code's local handoff (Review #682; not satisfied by #681 envelopes)"},
        {"id": "qa-unit-adapter", "required": True, "available": bool(unit_q["qualified"]), "owner": "malsabbagh/manager-sensei#81", "detail": "Local unit QA adapter capability snapshot"},
    ]
    missing = [p["id"] for p in prerequisites if p.get("required", True) and not p["available"]]
    if missing:
        return _redact({
            "stage": 2, "stage2_status": "held_missing_external_prerequisites", "recorded_at": _now_iso(),
            "delivery_authorized": False, "manager_cmd": cmd, "qa_v2_capabilities": qa_v2["schema"],
            "prerequisites": prerequisites,
            "missing_external_routes": missing,
            "owners": STAGE2_OWNERS, "fabricated_passes": 0,
        }), 3

    spec = importlib.util.spec_from_file_location("stage2_driver", HERE / "stage2_driver.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load stage2_driver.py from {HERE}")
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    return driver.run_stage_2_live(
        work_dir=work_dir,
        manager_cmd=cmd,
        max_provider_calls=max_provider_calls,
        max_story_rounds=max_story_rounds, max_coder_request_bytes=max_coder_request_bytes,
        allow_feedback_batches=allow_feedback_batches,
        live_llm=live_llm,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Issue #81 notes-persistence rehearsal runner.")
    parser.add_argument("--stage", type=int, choices=(1, 2), required=True)
    parser.add_argument("--work-dir")
    parser.add_argument("--manager-cmd")
    parser.add_argument("--output")
    parser.add_argument("--max-provider-calls", type=int, default=64)
    parser.add_argument("--max-story-rounds", type=int, help="Maximum Stage 2 rounds per story, including the first (default 3).")
    parser.add_argument("--max-coder-request-bytes", type=int, help="Local limit on the serialized coder request.")
    parser.add_argument("--allow-feedback-batches", action="store_true",
                        help="Allow whole-finding continuation within the existing attempt and call ceilings.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live-llm", dest="live_llm", action="store_true", default=None,
                      help="Explicitly enable live Stage 2 provider calls.")
    mode.add_argument("--no-live-llm", dest="live_llm", action="store_false",
                      help="Run Stage 2 with deterministic code and review fixtures.")
    args = parser.parse_args(argv)
    if args.stage == 2 and args.live_llm is None:
        parser.error("Stage 2 requires --live-llm or --no-live-llm")
    if args.stage == 1 and args.live_llm:
        parser.error("Stage 1 is deterministic and cannot use --live-llm")
    if args.max_coder_request_bytes is not None and args.max_coder_request_bytes < 1:
        parser.error("--max-coder-request-bytes must be >= 1")
    if args.max_story_rounds is not None and args.max_story_rounds < 1:
        parser.error("--max-story-rounds must be >= 1")
    if args.stage == 1 and (args.allow_feedback_batches or args.max_coder_request_bytes is not None
                            or args.max_story_rounds is not None):
        parser.error("Coder settings are specific to Stage 2")
    if args.max_provider_calls < 1:
        parser.error("--max-provider-calls must be >= 1")
    wdir = Path(args.work_dir) if args.work_dir else None
    mcmd = _parse_manager_cmd(args.manager_cmd)
    if args.stage == 1:
        result, code = run_stage_1(wdir, mcmd)
    else:
        result, code = run_stage_2(
            wdir, mcmd, max_provider_calls=args.max_provider_calls, live_llm=args.live_llm,
            max_coder_request_bytes=args.max_coder_request_bytes,
            allow_feedback_batches=args.allow_feedback_batches, max_story_rounds=args.max_story_rounds or 3,
        )
    encoded = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded, encoding="utf-8")
    sys.stdout.write(encoded)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
