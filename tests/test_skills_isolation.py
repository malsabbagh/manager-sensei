"""Isolated tests for standalone .agents/skills/manager-sensei-plan and manager-sensei-operate."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_ROOT = REPO_ROOT / ".agents" / "skills"
LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
CODE_BLOCK_RE = re.compile(r"```sh\n(.*?)```", re.DOTALL)


def _snapshot_tree(root: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_file():
            snap[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        elif p.is_dir():
            snap[rel + "/"] = "dir"
    return snap


def _frontmatter(skill_md: Path) -> dict[str, str]:
    text = skill_md.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        raise AssertionError(f"Missing YAML frontmatter in {skill_md}")
    end = text.index("\n---\n", 4)
    data: dict[str, str] = {}
    for line in text[4:end].splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            data[k.strip()] = v.strip()
    return data


def _extract_sh_blocks(md_path: Path) -> list[str]:
    return [m.group(1) for m in CODE_BLOCK_RE.finditer(md_path.read_text(encoding="utf-8"))]


def _make_isolated_env(work_root: Path, skill_dir: Path) -> tuple[dict[str, str], Path]:
    home = work_root / "home"
    home.mkdir(parents=True, exist_ok=True)
    bin_dir = work_root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    calls_log = work_root / "cli-calls.log"

    # When MANAGER_SKILL_TEST_INSTALLED=1 (installed wheel smoke test), invoke the
    # installed manager-sensei executable with NO PYTHONPATH. Otherwise, wrap
    # `sys.executable -m manager_sensei` with PYTHONPATH=REPO_ROOT for source tests.
    installed = os.environ.get("MANAGER_SKILL_TEST_INSTALLED") == "1"
    real_cli = shutil.which("manager-sensei")
    wrapper = bin_dir / "manager-sensei"
    if installed:
        if not real_cli:
            raise AssertionError("MANAGER_SKILL_TEST_INSTALLED=1 requires manager-sensei on PATH")
        wrapper.write_text(
            f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"{calls_log}\"\nexec \"{real_cli}\" \"$@\"\n",
            encoding="utf-8",
        )
    else:
        wrapper.write_text(
            f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"{calls_log}\"\n"
            f"PYTHONPATH=\"{REPO_ROOT}\" exec \"{sys.executable}\" -m manager_sensei \"$@\"\n",
            encoding="utf-8",
        )
    wrapper.chmod(0o755)

    # Minimal PATH: our recording wrapper + python3 + POSIX utilities.
    py_dir = str(Path(sys.executable).parent)
    minimal_path = os.pathsep.join(
        dict.fromkeys([str(bin_dir), py_dir, "/usr/bin", "/bin", "/usr/local/bin"])
    )
    env = {
        "HOME": str(home),
        "PATH": minimal_path,
        "SKILL_DIR": str(skill_dir),
        "LC_ALL": "C",
    }
    return env, calls_log


def _run_sh(script: str, *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/sh", "-eu", "-c", script],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _rebind_digests(plan: dict) -> dict:
    def canon_sha(v) -> str:
        raw = json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        return hashlib.sha256(raw).hexdigest()

    p = copy.deepcopy(plan)
    eff = canon_sha({k: v for k, v in p.items() if k not in ("approvals", "history", "plan_revision", "parent_revision_digest")})
    p["history"]["effective_plan_digest"] = eff
    p["history"]["revision_digest"] = None
    r = dict(p)
    r["history"] = {k: v for k, v in p["history"].items() if k != "revision_digest"}
    p["history"]["revision_digest"] = canon_sha(r)
    return p


class SkillContractTests(unittest.TestCase):
    def test_frontmatter_and_relative_links_stay_inside_folder(self):
        for name in ("manager-sensei-plan", "manager-sensei-operate"):
            folder = SKILLS_ROOT / name
            self.assertTrue(folder.is_dir(), f"Missing skill folder {folder}")
            skill_md = folder / "SKILL.md"
            self.assertTrue(skill_md.is_file())
            fm = _frontmatter(skill_md)
            self.assertEqual(fm.get("name"), name)
            self.assertTrue(fm.get("description"))
            self.assertLess(len(fm["description"]), 1024)
            self.assertNotIn("disable-model-invocation", fm)
            self.assertLessEqual(len(skill_md.read_text(encoding="utf-8").splitlines()), 200)

            for md in folder.rglob("*.md"):
                text = md.read_text(encoding="utf-8")
                for target in LINK_RE.findall(text):
                    if target.startswith(("http://", "https://", "#")):
                        continue
                    rel = target.split("#", 1)[0]
                    resolved = (md.parent / rel).resolve()
                    self.assertTrue(
                        resolved.is_relative_to(folder.resolve()),
                        f"Link {target!r} in {md} escapes {folder}",
                    )
                    self.assertTrue(resolved.exists(), f"Broken link {target!r} in {md}")


class ManagerSenseiPlanIsolationTests(unittest.TestCase):
    def test_plan_skill_examples_refusals_and_repeat_in_isolation(self):
        with TemporaryDirectory(prefix="ms-plan-iso-") as tmp:
            root = Path(tmp)
            project = root / "project"
            skill_dst = project / ".agents" / "skills" / "manager-sensei-plan"
            shutil.copytree(SKILLS_ROOT / "manager-sensei-plan", skill_dst)
            work = root / "work"
            work.mkdir()
            env, calls_log = _make_isolated_env(root, skill_dst)

            blocks = _extract_sh_blocks(skill_dst / "references" / "examples.md")
            # Blocks 0..3: small-fix, notes-prd, g34 fixed plan, ambiguous request.
            for idx in (0, 1, 2, 3):
                res = _run_sh(blocks[idx], cwd=work, env=env)
                self.assertEqual(res.returncode, 0, f"block {idx} failed: {res.stderr}\n{res.stdout}")

            # 1. One-story repair verified.
            sf_val = json.loads((work / "small-fix.validate.json").read_text(encoding="utf-8"))
            self.assertTrue(sf_val["data"]["valid"])
            self.assertEqual(sf_val["data"]["state"], "awaiting_approval")

            # 2. Two-story durable-notes PRD requires restart integration check even if stories pass.
            np_plan = json.loads((work / "notes-prd.plan.json").read_text(encoding="utf-8"))
            self.assertEqual(len(np_plan["stories"]), 2)
            self.assertTrue(
                any(
                    o["obligation_id"] == "OB-F-save-restart-int"
                    and o["gate_stage"] == "integration"
                    and o["criterion_id"] == "C-restart"
                    for o in np_plan["obligations"]
                )
            )
            np_val = json.loads((work / "notes-prd.validate.json").read_text(encoding="utf-8"))
            self.assertTrue(np_val["data"]["valid"])

            # 3. Fixed G34 plan saved `data` (not `data.plan`).
            g34_iv = json.loads((work / "g34.interview.json").read_text(encoding="utf-8"))
            self.assertEqual(g34_iv["data"]["unavailable_routes"], ["code", "qa", "review"])

            # 4. Ambiguous request refused for admission with unresolved_questions + missing_oracle.
            amb_val = json.loads((work / "ambig.validate.json").read_text(encoding="utf-8"))
            self.assertFalse(amb_val["data"]["valid"])
            amb_codes = {d["code"] for d in amb_val["data"]["diagnostics"]}
            self.assertIn("unresolved_questions", amb_codes)
            self.assertIn("missing_oracle", amb_codes)

            # 5. Repeat: re-running notes-prd plan is deterministic (same effective_plan_digest).
            res_rep = _run_sh(blocks[1], cwd=work, env=env)
            self.assertEqual(res_rep.returncode, 0, res_rep.stderr)
            np_val2 = json.loads((work / "notes-prd.validate.json").read_text(encoding="utf-8"))
            self.assertEqual(
                np_val["data"]["effective_plan_digest"],
                np_val2["data"]["effective_plan_digest"],
            )

            # 6. Refusal mutations: cycle, story-only cross-story check, unavailable profile,
            #    unauthorized deferral, and criterion edit invalidating earlier binding.
            def validate_mut(plan_obj: dict, extra: list[str] = ()) -> tuple[int, dict]:
                p = work / "mut.plan.json"
                p.write_text(json.dumps(plan_obj), encoding="utf-8")
                cmd = ["manager-sensei", "initiative", "validate", "--plan", str(p), "--for-admission", *extra]
                proc = subprocess.run(cmd, cwd=str(work), env=env, capture_output=True, text=True, timeout=30)
                return proc.returncode, json.loads(proc.stdout)

            # Cycle -> exit 2
            cyc = copy.deepcopy(np_plan)
            cyc["stories"][0]["predecessor_story_ids"] = ["S2"]
            rc, out = validate_mut(_rebind_digests(cyc))
            self.assertEqual(rc, 2)
            self.assertIn("dependency_cycle", {d["code"] for d in out["data"]["diagnostics"]})

            # Cross-story restart check downgraded to story -> exit 3 (component_check_substitution)
            sub = copy.deepcopy(np_plan)
            for o in sub["obligations"]:
                if o["obligation_id"] == "OB-F-save-restart-int":
                    o["gate_stage"] = "story"
                    o["owning_scope"] = "S2"
            rc, out = validate_mut(_rebind_digests(sub))
            self.assertEqual(rc, 3)
            self.assertIn("component_check_substitution", {d["code"] for d in out["data"]["diagnostics"]})

            # Unavailable profile -> exit 3 (unavailable_route)
            profs = json.loads((skill_dst / "assets" / "trusted-profiles.json").read_text(encoding="utf-8"))
            profs.pop("cli:qa-sensei")
            no_qa = work / "no-qa.json"
            no_qa.write_text(json.dumps(profs), encoding="utf-8")
            rc, out = validate_mut(np_plan, ["--trusted-profiles", str(no_qa)])
            self.assertEqual(rc, 3)
            self.assertIn("unavailable_route", {d["code"] for d in out["data"]["diagnostics"]})

            # Unauthorized deferral of non-waivable criterion -> exit 3 (non_waivable_deferred)
            defn = copy.deepcopy(np_plan)
            defn["selected_criterion_ids"].remove("C-restart")
            defn["deferred_criteria"].append(
                {"criterion_id": "C-restart", "reason": "later", "scope": "P3", "decision_ref": "NONE", "owner": "product-owner"}
            )
            defn["obligations"] = [o for o in defn["obligations"] if o["criterion_id"] != "C-restart"]
            rc, out = validate_mut(_rebind_digests(defn))
            self.assertEqual(rc, 3)
            self.assertIn("non_waivable_deferred", {d["code"] for d in out["data"]["diagnostics"]})

            # Changed criterion invalidates earlier binding -> digest_mismatch / stale_approval (exit 3)
            edited = copy.deepcopy(np_plan)
            for c in edited["original_criteria"]:
                if c["criterion_id"] == "C-restart":
                    c["observable_outcome"] = "Reopening the saved note after restart shows identical content."
            rc, out = validate_mut(edited)
            self.assertEqual(rc, 3)
            self.assertIn("digest_mismatch", {d["code"] for d in out["data"]["diagnostics"]})
            rebound = _rebind_digests(edited)
            self.assertNotEqual(
                rebound["history"]["effective_plan_digest"],
                np_plan["history"]["effective_plan_digest"],
            )
            rebound["approvals"]["behavior"] = {
                "digest": np_plan["history"]["effective_plan_digest"],
                "authority_ref": "SYNTHETIC-old",
                "scope": "initiative",
                "owner": rebound["decision_owner"],
                "baseline_digest": None,
                "allow_deterministic_derivation": False,
                "status": "active",
            }
            rc, out = validate_mut(rebound)
            self.assertEqual(rc, 3)
            self.assertIn("stale_approval", {d["code"] for d in out["data"]["diagnostics"]})

            # No SQLite journal or children/ directory created anywhere.
            self.assertEqual(list(work.glob("*.sqlite*")), [])
            self.assertEqual(list(work.glob("*.db")), [])
            self.assertFalse((work / "children").exists())
            self.assertGreaterEqual(len(calls_log.read_text(encoding="utf-8").splitlines()), 18)


class ManagerSenseiOperateIsolationTests(unittest.TestCase):
    def test_operate_skill_examples_recovery_refusals_and_gates_in_isolation(self):
        with TemporaryDirectory(prefix="ms-op-iso-") as tmp:
            root = Path(tmp)
            project = root / "project"
            skill_dst = project / ".agents" / "skills" / "manager-sensei-operate"
            shutil.copytree(SKILLS_ROOT / "manager-sensei-operate", skill_dst)
            work = root / "work"
            work.mkdir()
            env, calls_log = _make_isolated_env(root, skill_dst)

            blocks = _extract_sh_blocks(skill_dst / "references" / "examples.md")

            # 1. Blocked G34 draft control (block 0).
            res0 = _run_sh(blocks[0], cwd=work, env=env)
            self.assertEqual(res0.returncode, 0, f"G34 block failed: {res0.stderr}\n{res0.stdout}")
            self.assertEqual(
                (work / "g34.status1.json").read_bytes(),
                (work / "g34.status2.json").read_bytes(),
            )
            claim = json.loads((work / "g34.claim.json").read_text(encoding="utf-8"))
            self.assertFalse(claim["ok"])
            self.assertEqual(claim["error"]["code"], "task_blocked")
            gate = json.loads((work / "g34.gate.json").read_text(encoding="utf-8"))
            self.assertTrue(gate["ok"])
            self.assertFalse(gate["data"]["complete"])
            self.assertEqual(gate["data"]["handoffs_used"], 0)
            events = json.loads((work / "g34.events.json").read_text(encoding="utf-8"))
            self.assertEqual(events["data"]["events"], [])

            # Repeat read-only status has zero observable writes to draft.db.
            db_before = _snapshot_tree(work)
            r_ro = subprocess.run(
                ["manager-sensei", "status", "--db", "draft.db"],
                cwd=str(work), env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r_ro.returncode, 0)
            self.assertEqual(db_before, _snapshot_tree(work))

            # 2. Initiative v2 admit/baseline/approve (block 1) and recovery/replay/stale (block 2).
            res1 = _run_sh(blocks[1], cwd=work, env=env)
            self.assertEqual(res1.returncode, 0, f"admit block failed: {res1.stderr}\n{res1.stdout}")
            res2 = _run_sh(blocks[2], cwd=work, env=env)
            self.assertEqual(res2.returncode, 0, f"recovery block failed: {res2.stderr}\n{res2.stdout}")

            adv_rep = json.loads((work / "adv-s1-replay.json").read_text(encoding="utf-8"))
            self.assertTrue(adv_rep["data"]["replayed"])
            adv_mut = json.loads((work / "adv-s1-mut.json").read_text(encoding="utf-8"))
            self.assertEqual(adv_mut["error"]["code"], "idempotency_conflict")
            r1 = json.loads((work / "resume1.json").read_text(encoding="utf-8"))
            r2 = json.loads((work / "resume2.json").read_text(encoding="utf-8"))
            self.assertEqual(r1["data"]["held_unknown"], ["H-S1"])
            self.assertEqual(r2["data"]["held_unknown"], ["H-S1"])
            self.assertEqual(r1["data"]["status"]["journal_sequence"], r2["data"]["status"]["journal_sequence"])
            self.assertEqual(r2["data"]["status"]["allowances"]["used_handoffs"], 1)
            stale = json.loads((work / "rec-s1-stale.json").read_text(encoding="utf-8"))
            self.assertEqual(stale["error"]["code"], "receipt_mismatch")

            # 3. Record S1, S2, and pre-merge obligations -> pre-merge passes (exit 0, delivery_authorized=false)
            #    while release stays held (exit 3).
            def cli(*args: str) -> tuple[int, dict]:
                p = subprocess.run(["manager-sensei", *args], cwd=str(work), env=env, capture_output=True, text=True, timeout=30)
                return p.returncode, json.loads(p.stdout)

            def cur_seq() -> str:
                rc, d = cli("initiative", "status", "--db", "initiative.sqlite")
                self.assertEqual(rc, 0)
                return str(d["data"]["journal_sequence"])

            commit = "2222222222222222222222222222222222222222"
            plan = json.loads((skill_dst / "assets" / "notes-initiative-plan.json").read_text(encoding="utf-8"))

            def rec_file(name: str, obj: dict) -> str:
                p = work / name
                p.write_text(json.dumps(obj), encoding="utf-8")
                return str(p)

            def make_rcpt(hid: str, role: str, outcome: str = "passed", **kw) -> dict:
                h = hashlib.sha256(f"{hid}:{outcome}".encode()).hexdigest()
                return {
                    "schema": "sensei.manager.initiative.receipt/1.0",
                    "handoff_id": hid, "role": role, "outcome": outcome,
                    "state": outcome, "effects": "confirmed",
                    "artifacts": [{"kind": "native_receipt", "sha256": h, "bytes": 16}],
                    **kw,
                }

            # Settle H-S1
            rc, _ = cli("initiative", "record", "--db", "initiative.sqlite",
                        "--command-id", "rec-s1-ok", "--expected-seq", cur_seq(), "--handoff-id", "H-S1",
                        "--receipt", rec_file("s1-ok.json", make_rcpt("H-S1", "code", purpose="propose_patch", story_id="S1", subject={"base_commit": commit, "story_id": "S1"})))
            self.assertEqual(rc, 0)

            for oid in ("OB-S1-review", "OB-S1-qa", "OB-S1-continuity"):
                o = next(x for x in plan["obligations"] if x["obligation_id"] == oid)
                rc, _ = cli("initiative", "advance", "--db", "initiative.sqlite",
                            "--command-id", f"adv-{oid}", "--expected-seq", cur_seq(),
                            "--handoff-id", f"H-{oid}", "--step", "obligation",
                            "--obligation-id", oid, "--resolved-base-commit", commit)
                self.assertEqual(rc, 0)
                rc, _ = cli("initiative", "record", "--db", "initiative.sqlite",
                            "--command-id", f"rec-{oid}", "--expected-seq", cur_seq(),
                            "--handoff-id", f"H-{oid}",
                            "--receipt", rec_file(f"{oid}.json", make_rcpt(f"H-{oid}", o["role"], purpose=o["purpose"], obligation_id=oid, gate_stage=o["gate_stage"])))
                self.assertEqual(rc, 0)

            rc, _ = cli("initiative", "advance", "--db", "initiative.sqlite",
                        "--command-id", "adv-S2", "--expected-seq", cur_seq(),
                        "--handoff-id", "H-S2", "--step", "story", "--story-id", "S2",
                        "--resolved-base-commit", commit)
            self.assertEqual(rc, 0)
            rc, _ = cli("initiative", "record", "--db", "initiative.sqlite",
                        "--command-id", "rec-S2", "--expected-seq", cur_seq(), "--handoff-id", "H-S2",
                        "--receipt", rec_file("s2-ok.json", make_rcpt("H-S2", "code", purpose="propose_patch", story_id="S2", subject={"base_commit": commit, "story_id": "S2"})))
            self.assertEqual(rc, 0)

            for oid in ("OB-S2-review", "OB-S2-qa", "OB-S2-continuity", "OB-F-save-save-int", "OB-F-save-restart-int"):
                o = next(x for x in plan["obligations"] if x["obligation_id"] == oid)
                rc, _ = cli("initiative", "advance", "--db", "initiative.sqlite",
                            "--command-id", f"adv-{oid}", "--expected-seq", cur_seq(),
                            "--handoff-id", f"H-{oid}", "--step", "obligation",
                            "--obligation-id", oid, "--resolved-base-commit", commit)
                self.assertEqual(rc, 0)
                rc, _ = cli("initiative", "record", "--db", "initiative.sqlite",
                            "--command-id", f"rec-{oid}", "--expected-seq", cur_seq(),
                            "--handoff-id", f"H-{oid}",
                            "--receipt", rec_file(f"{oid}.json", make_rcpt(f"H-{oid}", o["role"], purpose=o["purpose"], obligation_id=oid, gate_stage=o["gate_stage"])))
                self.assertEqual(rc, 0)

            rc_pm, pm = cli("initiative", "gate", "--db", "initiative.sqlite", "--scope", "pre-merge")
            self.assertEqual(rc_pm, 0)
            self.assertEqual(pm["data"]["decision"], "passed")
            self.assertIs(pm["data"]["delivery_authorized"], False)

            rc_rel, rel = cli("initiative", "gate", "--db", "initiative.sqlite", "--scope", "release")
            self.assertEqual(rc_rel, 3)
            self.assertEqual(rel["data"]["decision"], "blocked")

            # 4. Failure alongside an unknown effect on a fresh disposable journal.
            work_fail = root / "work-fail"
            work_fail.mkdir()
            res_f = _run_sh(blocks[1], cwd=work_fail, env=env)
            self.assertEqual(res_f.returncode, 0, res_f.stderr)
            def cli_f(*args: str) -> tuple[int, dict]:
                p = subprocess.run(["manager-sensei", *args], cwd=str(work_fail), env=env, capture_output=True, text=True, timeout=30)
                return p.returncode, json.loads(p.stdout)
            def seq_f() -> str:
                return str(cli_f("initiative", "status", "--db", "initiative.sqlite")[1]["data"]["journal_sequence"])

            cli_f("initiative", "advance", "--db", "initiative.sqlite", "--command-id", "a-s1", "--expected-seq", seq_f(), "--handoff-id", "H-s1", "--step", "story", "--story-id", "S1", "--resolved-base-commit", commit)
            p_s1 = work_fail / "s1.json"
            p_s1.write_text(json.dumps(make_rcpt("H-s1", "code", purpose="propose_patch", story_id="S1", subject={"base_commit": commit, "story_id": "S1"})), encoding="utf-8")
            cli_f("initiative", "record", "--db", "initiative.sqlite", "--command-id", "r-s1", "--expected-seq", seq_f(), "--handoff-id", "H-s1", "--receipt", str(p_s1))
            cli_f("initiative", "advance", "--db", "initiative.sqlite", "--command-id", "a-qa", "--expected-seq", seq_f(), "--handoff-id", "H-qa", "--step", "obligation", "--obligation-id", "OB-S1-qa", "--resolved-base-commit", commit)
            p_qa = work_fail / "qa-fail.json"
            p_qa.write_text(json.dumps(make_rcpt("H-qa", "qa", "failed", purpose="verify_candidate", obligation_id="OB-S1-qa", gate_stage="story")), encoding="utf-8")
            cli_f("initiative", "record", "--db", "initiative.sqlite", "--command-id", "r-qa", "--expected-seq", seq_f(), "--handoff-id", "H-qa", "--receipt", str(p_qa))
            cli_f("initiative", "advance", "--db", "initiative.sqlite", "--command-id", "a-rev", "--expected-seq", seq_f(), "--handoff-id", "H-rev", "--step", "obligation", "--obligation-id", "OB-S1-review", "--resolved-base-commit", commit)
            cli_f("initiative", "resume", "--db", "initiative.sqlite")
            rc_fg, fg = cli_f("initiative", "gate", "--db", "initiative.sqlite", "--scope", "story:S1")
            self.assertEqual(rc_fg, 3)
            self.assertEqual(fg["data"]["decision"], "failed")
            s1_scope = next(s for s in fg["data"]["scopes"] if s["scope_id"] == "story:S1")
            self.assertIn("failed_obligation:OB-S1-qa", s1_scope["blockers"])
            self.assertIn("unresolved_operation:H-rev", s1_scope["blockers"])
            self.assertTrue(any(u["operation_id"] == "H-rev" and u["effects"] == "unknown" for u in fg["data"]["unresolved_operations"]))
            self.assertGreaterEqual(len(calls_log.read_text(encoding="utf-8").splitlines()), 40)


if __name__ == "__main__":
    unittest.main()
