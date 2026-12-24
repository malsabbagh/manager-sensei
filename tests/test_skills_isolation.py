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
DOCS_SKILLS_MD = REPO_ROOT / "docs" / "skills.md"
LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
CODE_BLOCK_RE = re.compile(r"```sh\n(.*?)```", re.DOTALL)
PEER_CLIS = ("qa-sensei", "code-sensei", "review-sensei")


def _snapshot_tree(root: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            snap[rel] = f"symlink:{os.readlink(p)}"
        elif p.is_file():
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


def _make_clean_pybin(work_root: Path) -> Path:
    """Expose only python3 via a private directory so /usr/local/bin never leaks onto PATH."""
    py_dir = work_root / "pybin"
    py_dir.mkdir(parents=True, exist_ok=True)
    py_link = py_dir / "python3"
    if not py_link.exists() and not py_link.is_symlink():
        # Preserve sys.executable (without resolving symlinks) so venv pyvenv.cfg stays intact.
        os.symlink(sys.executable, py_link)
    return py_dir


def _make_isolated_env(work_root: Path, skill_dir: Path) -> tuple[dict[str, str], Path]:
    home = work_root / "home"
    home.mkdir(parents=True, exist_ok=True)
    bin_dir = work_root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    py_dir = _make_clean_pybin(work_root)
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

    # Strictly minimal PATH: recording wrapper + private python3 dir + POSIX base utilities.
    # /usr/local/bin is intentionally excluded so peer Sensei CLIs cannot leak onto PATH.
    minimal_path = os.pathsep.join(
        dict.fromkeys([str(bin_dir), str(py_dir), "/usr/bin", "/bin"])
    )
    env = {
        "HOME": str(home),
        "PATH": minimal_path,
        "SKILL_DIR": str(skill_dir),
        "LC_ALL": "C",
    }
    return env, calls_log


def _assert_no_peer_clis(test_case: unittest.TestCase, env: dict[str, str]) -> None:
    path_parts = env["PATH"].split(os.pathsep)
    test_case.assertNotIn("/usr/local/bin", path_parts)
    probe = subprocess.run(
        [
            "python3",
            "-c",
            "import json, shutil; print(json.dumps({n: shutil.which(n) for n in ('qa-sensei', 'code-sensei', 'review-sensei')}))",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    test_case.assertEqual(probe.returncode, 0, probe.stderr)
    found = json.loads(probe.stdout)
    for name in PEER_CLIS:
        test_case.assertIsNone(found[name], f"Peer CLI {name} leaked onto isolated PATH: {found[name]}")


def _run_sh(
    script: str,
    *,
    cwd: Path,
    env: dict[str, str],
    strict: bool = True,
) -> subprocess.CompletedProcess[str]:
    argv = ["/bin/sh", "-eu", "-c", script] if strict else ["/bin/sh", "-c", script]
    return subprocess.run(
        argv,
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

    def test_missing_cli_control_fails_visibly_with_zero_writes(self):
        with TemporaryDirectory(prefix="ms-missing-cli-") as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            py_dir = _make_clean_pybin(root)
            env = {
                "HOME": str(root / "home"),
                "PATH": os.pathsep.join([str(py_dir), "/usr/bin", "/bin"]),
                "LC_ALL": "C",
            }
            (root / "home").mkdir()
            res = _run_sh("manager-sensei --version", cwd=work, env=env)
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(_snapshot_tree(work), {})


class SkillInstallSafetyTests(unittest.TestCase):
    def _init_fixture_repo(self, root: Path, skill: str) -> tuple[Path, str, str, str]:
        """Create a disposable Git repo with base (no skill), rev1, rev2, and dirty working tree."""
        repo = root / "manager-repo"
        repo.mkdir()
        git_env = {
            "HOME": str(root),
            "PATH": "/usr/bin:/bin",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }

        def git(*args: str) -> str:
            p = subprocess.run(["git", "-C", str(repo), *args], env=git_env, capture_output=True, text=True, check=True)
            return p.stdout.strip()

        git("init", "-q")
        (repo / "README.md").write_text("base\n", encoding="utf-8")
        git("add", "README.md")
        git("commit", "-q", "-m", "base without skill")
        no_skill_sha = git("rev-parse", "HEAD")

        src_dir = repo / ".agents" / "skills" / skill
        shutil.copytree(SKILLS_ROOT / skill, src_dir)
        git("add", ".agents")
        git("commit", "-q", "-m", "rev1 skill")
        rev1_sha = git("rev-parse", "HEAD")

        # Create rev2 with a clean, distinguishable edit.
        skill_md = src_dir / "SKILL.md"
        skill_md.write_text(skill_md.read_text(encoding="utf-8") + "\n<!-- REV2 MARKER -->\n", encoding="utf-8")
        git("add", ".agents")
        git("commit", "-q", "-m", "rev2 skill")
        rev2_sha = git("rev-parse", "HEAD")

        # Dirty the mutable working tree (modified file + untracked file) — must NEVER leak!
        skill_md.write_text(skill_md.read_text(encoding="utf-8") + "\n<!-- DIRTY WORKING TREE LEAK -->\n", encoding="utf-8")
        (src_dir / "DIRTY_UNTRACKED.txt").write_text("must not be installed\n", encoding="utf-8")

        return repo, no_skill_sha, rev1_sha, rev2_sha

    def _run_install_doc_scenarios(self, doc_path: Path, skill: str, install_idx: int, update_idx: int, remove_idx: int) -> None:
        blocks = _extract_sh_blocks(doc_path)
        install_sh = blocks[install_idx]
        update_sh = blocks[update_idx]
        remove_sh = blocks[remove_idx]

        # Exercise every lifecycle block verbatim under both plain `/bin/sh` and `/bin/sh -eu`.
        for strict in (False, True):
            with self.subTest(doc=str(doc_path.relative_to(REPO_ROOT)), skill=skill, strict=strict):
                with TemporaryDirectory(prefix="ms-install-") as tmp:
                    root = Path(tmp)
                    tmp_stage = root / "tmp"
                    tmp_stage.mkdir()
                    repo, no_skill_sha, rev1_sha, rev2_sha = self._init_fixture_repo(root, skill)
                    target = root / "target-project"
                    target.mkdir()
                    dst = target / ".agents" / "skills" / skill
                    base_env = {
                        "HOME": str(root),
                        "PATH": "/usr/bin:/bin",
                        "TMPDIR": str(tmp_stage),
                        "MANAGER_REPO": str(repo),
                        "TARGET_PROJECT": str(target),
                        "SKILL": skill,
                        "LC_ALL": "C",
                    }

                    # Apple's Git launcher initializes its xcrun cache in TMPDIR.
                    # Snapshot all bytes after that prerequisite so a leaked stage,
                    # overwritten cache or any other added file still fails the test.
                    subprocess.run(["git", "--version"], cwd=root, env=base_env,
                                   capture_output=True, check=True, timeout=15)
                    initial_tmp = _snapshot_tree(tmp_stage)

                    # Refusal: missing skill in commit creates nothing in target.
                    r_miss = _run_sh(install_sh, cwd=root, env={**base_env, "REVIEWED_SHA": no_skill_sha}, strict=strict)
                    self.assertNotEqual(r_miss.returncode, 0)
                    self.assertFalse((target / ".agents").exists())

                    # Refusal: bad revision, relative path, traversal path.
                    for bad_overrides in (
                        {"REVIEWED_SHA": "HEAD"},
                        {"REVIEWED_SHA": rev1_sha[:12]},
                        {"REVIEWED_SHA": rev1_sha.upper()},
                        {"TARGET_PROJECT": "relative/project"},
                        {"TARGET_PROJECT": str(target / "..")},
                    ):
                        r_bad = _run_sh(install_sh, cwd=root, env={**base_env, "REVIEWED_SHA": rev1_sha, **bad_overrides}, strict=strict)
                        self.assertNotEqual(r_bad.returncode, 0, f"Expected refusal for {bad_overrides}")
                        self.assertFalse((target / ".agents").exists())

                    # Refusal: failed extraction cleans staging and writes nothing to target.
                    fail_tar_bin = root / "fail-tar-bin"
                    fail_tar_bin.mkdir()
                    tar_stub = fail_tar_bin / "tar"
                    tar_stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
                    tar_stub.chmod(0o755)
                    r_tar = _run_sh(
                        install_sh,
                        cwd=root,
                        env={**base_env, "PATH": f"{fail_tar_bin}:/usr/bin:/bin", "REVIEWED_SHA": rev1_sha},
                        strict=strict,
                    )
                    self.assertNotEqual(r_tar.returncode, 0)
                    self.assertFalse((target / ".agents").exists())
                    self.assertEqual(_snapshot_tree(tmp_stage), initial_tmp)

                    # Refusal: symlinked destination refused untouched.
                    link_target = root / "link-target"
                    link_target.mkdir()
                    (target / ".agents" / "skills").mkdir(parents=True)
                    os.symlink(link_target, dst)
                    r_sym = _run_sh(install_sh, cwd=root, env={**base_env, "REVIEWED_SHA": rev1_sha}, strict=strict)
                    self.assertNotEqual(r_sym.returncode, 0)
                    self.assertTrue(dst.is_symlink())
                    dst.unlink()
                    shutil.rmtree(target / ".agents")

                    # Clean Install from REV1 while working tree is DIRTY -> NO dirty marker or untracked file!
                    r_inst = _run_sh(install_sh, cwd=root, env={**base_env, "REVIEWED_SHA": rev1_sha}, strict=strict)
                    self.assertEqual(r_inst.returncode, 0, r_inst.stderr)
                    inst_text = (dst / "SKILL.md").read_text(encoding="utf-8")
                    self.assertNotIn("DIRTY WORKING TREE LEAK", inst_text)
                    self.assertNotIn("REV2 MARKER", inst_text)
                    self.assertFalse((dst / "DIRTY_UNTRACKED.txt").exists())
                    self.assertEqual(_snapshot_tree(tmp_stage), initial_tmp)
                    rev1_snap = _snapshot_tree(dst)

                    # Interrupted replacement (swap mv fails) -> backup restored, original bytes intact!
                    fail_mv_bin = root / "fail-mv-bin"
                    fail_mv_bin.mkdir()
                    mv_stub = fail_mv_bin / "mv"
                    mv_stub.write_text(
                        "#!/bin/sh\n"
                        "case \"$1\" in\n"
                        "  */.*new.*) exit 1 ;;\n"
                        "esac\n"
                        "exec /bin/mv \"$@\"\n",
                        encoding="utf-8",
                    )
                    mv_stub.chmod(0o755)
                    r_swap = _run_sh(
                        update_sh,
                        cwd=root,
                        env={
                            **base_env,
                            "PATH": f"{fail_mv_bin}:/usr/bin:/bin",
                            "PREV_SHA": rev1_sha,
                            "REVIEWED_SHA": rev2_sha,
                        },
                        strict=strict,
                    )
                    self.assertNotEqual(r_swap.returncode, 0)
                    self.assertEqual(_snapshot_tree(dst), rev1_snap)
                    self.assertEqual([p.name for p in dst.parent.iterdir()], [skill])

                    # Interrupted replacement (readback diff fails) -> backup restored!
                    fail_diff_bin = root / "fail-diff-bin"
                    fail_diff_bin.mkdir()
                    diff_count = root / "diff-count"
                    diff_stub = fail_diff_bin / "diff"
                    diff_stub.write_text(
                        f"#!/bin/sh\n"
                        f"n=0\n"
                        f"[ -f \"{diff_count}\" ] && n=$(cat \"{diff_count}\")\n"
                        f"n=$((n + 1))\n"
                        f"printf '%s' \"$n\" > \"{diff_count}\"\n"
                        f"[ \"$n\" -eq 4 ] && exit 1\n"
                        f"exec /usr/bin/diff \"$@\"\n",
                        encoding="utf-8",
                    )
                    diff_stub.chmod(0o755)
                    r_rb = _run_sh(
                        update_sh,
                        cwd=root,
                        env={
                            **base_env,
                            "PATH": f"{fail_diff_bin}:/usr/bin:/bin",
                            "PREV_SHA": rev1_sha,
                            "REVIEWED_SHA": rev2_sha,
                        },
                        strict=strict,
                    )
                    self.assertNotEqual(r_rb.returncode, 0)
                    self.assertEqual(_snapshot_tree(dst), rev1_snap)
                    self.assertEqual([p.name for p in dst.parent.iterdir()], [skill])

                    # Customized destination preserved on BOTH Update and Remove (no deletion/overwrite!).
                    custom_file = dst / "LOCAL_CUSTOM.txt"
                    custom_file.write_text("keep my local edits\n", encoding="utf-8")
                    custom_snap = _snapshot_tree(dst)
                    r_upd_c = _run_sh(
                        update_sh,
                        cwd=root,
                        env={**base_env, "PREV_SHA": rev1_sha, "REVIEWED_SHA": rev2_sha},
                        strict=strict,
                    )
                    self.assertNotEqual(r_upd_c.returncode, 0)
                    self.assertEqual(_snapshot_tree(dst), custom_snap)
                    r_rm_c = _run_sh(remove_sh, cwd=root, env={**base_env, "PREV_SHA": rev1_sha}, strict=strict)
                    self.assertNotEqual(r_rm_c.returncode, 0)
                    self.assertEqual(_snapshot_tree(dst), custom_snap)
                    custom_file.unlink()
                    self.assertEqual(_snapshot_tree(dst), rev1_snap)

                    # Concurrent edit right before swap aborts Update and preserves concurrent edit.
                    race_cp_bin = root / "race-cp-bin"
                    race_cp_bin.mkdir()
                    cp_stub = race_cp_bin / "cp"
                    cp_stub.write_text(
                        f"#!/bin/sh\n"
                        f"/bin/cp \"$@\" || exit $?\n"
                        f"printf 'concurrent\\n' > \"{dst}/CONCURRENT.txt\"\n",
                        encoding="utf-8",
                    )
                    cp_stub.chmod(0o755)
                    r_race = _run_sh(
                        update_sh,
                        cwd=root,
                        env={
                            **base_env,
                            "PATH": f"{race_cp_bin}:/usr/bin:/bin",
                            "PREV_SHA": rev1_sha,
                            "REVIEWED_SHA": rev2_sha,
                        },
                        strict=strict,
                    )
                    self.assertNotEqual(r_race.returncode, 0)
                    self.assertTrue((dst / "CONCURRENT.txt").exists())
                    self.assertNotIn("REV2 MARKER", (dst / "SKILL.md").read_text(encoding="utf-8"))
                    (dst / "CONCURRENT.txt").unlink()
                    self.assertEqual(_snapshot_tree(dst), rev1_snap)

                    # Clean Update from REV1 -> REV2 (working tree still dirty -> no leak!).
                    r_upd = _run_sh(
                        update_sh,
                        cwd=root,
                        env={**base_env, "PREV_SHA": rev1_sha, "REVIEWED_SHA": rev2_sha},
                        strict=strict,
                    )
                    self.assertEqual(r_upd.returncode, 0, r_upd.stderr)
                    upd_text = (dst / "SKILL.md").read_text(encoding="utf-8")
                    self.assertIn("REV2 MARKER", upd_text)
                    self.assertNotIn("DIRTY WORKING TREE LEAK", upd_text)
                    self.assertFalse((dst / "DIRTY_UNTRACKED.txt").exists())
                    self.assertEqual([p.name for p in dst.parent.iterdir()], [skill])
                    self.assertEqual(_snapshot_tree(tmp_stage), initial_tmp)

                    # Clean Remove verified against REV2.
                    r_rm = _run_sh(remove_sh, cwd=root, env={**base_env, "PREV_SHA": rev2_sha}, strict=strict)
                    self.assertEqual(r_rm.returncode, 0, r_rm.stderr)
                    self.assertFalse(dst.exists())
                    self.assertEqual(list(dst.parent.iterdir()), [])
                    self.assertEqual(_snapshot_tree(tmp_stage), initial_tmp)

    def test_plan_install_md_safe_under_plain_sh_and_set_eu(self):
        self._run_install_doc_scenarios(
            SKILLS_ROOT / "manager-sensei-plan" / "references" / "install.md",
            "manager-sensei-plan",
            install_idx=1,
            update_idx=2,
            remove_idx=3,
        )

    def test_operate_install_md_safe_under_plain_sh_and_set_eu(self):
        self._run_install_doc_scenarios(
            SKILLS_ROOT / "manager-sensei-operate" / "references" / "install.md",
            "manager-sensei-operate",
            install_idx=1,
            update_idx=2,
            remove_idx=3,
        )

    def test_docs_skills_md_safe_under_plain_sh_and_set_eu(self):
        self._run_install_doc_scenarios(
            DOCS_SKILLS_MD,
            "manager-sensei-plan",
            install_idx=0,
            update_idx=1,
            remove_idx=2,
        )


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
            _assert_no_peer_clis(self, env)

            def cli(*args: str, env_extra: dict[str, str] | None = None) -> tuple[int, str, str]:
                run_env = {**env, **(env_extra or {})}
                p = subprocess.run(["manager-sensei", *args], cwd=str(work), env=run_env, capture_output=True, text=True, timeout=30)
                return p.returncode, p.stdout, p.stderr

            # 0. Prerequisite checks: --version and capabilities --json.
            rc_ver, ver_out, ver_err = cli("--version")
            self.assertEqual(rc_ver, 0, ver_err)
            self.assertTrue(ver_out.strip())
            rc_cap, cap_out, cap_err = cli("capabilities", "--json")
            self.assertEqual(rc_cap, 0, cap_err)
            caps = json.loads(cap_out)["data"]
            self.assertTrue({"plan", "validate", "interview", "initiative"} <= set(caps["operations"]))
            self.assertIs(caps["initiative_starts_enabled"], True)

            # Run the actual non-Notes recipe with Manager alone. Preserve the
            # editable questions and never pass this worksheet to admission.
            intake, complete = _extract_sh_blocks(skill_dst / "references" / "intake.md")
            held = root / "intake"
            held.mkdir()
            result = _run_sh(intake, cwd=held, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(sorted(p.name for p in held.iterdir()), ["handoff.envelope.json", "handoff.interview.json"])
            worksheet = json.loads((held / "handoff.interview.json").read_text())
            intake_doc = json.loads((skill_dst / "assets" / "handoff-request.json").read_text())
            self.assertEqual([row["text"] for row in worksheet["requirements"]], intake_doc["requirements"])
            self.assertTrue(worksheet["questions"])
            self.assertIsNone(json.loads((held / "handoff.envelope.json").read_text())["data"]["plan"])
            oracle = (skill_dst / intake_doc["oracle_ref"]).read_bytes()
            self.assertEqual(hashlib.sha256(oracle).hexdigest(), intake_doc["oracle_sha256"])
            completed = _run_sh(complete, cwd=held, env=env)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            candidate = json.loads((held / "handoff.plan.json").read_text())
            self.assertEqual(candidate["supplied_requirements"], intake_doc["requirements"])
            self.assertEqual(candidate["stories"][1]["predecessor_story_ids"], ["S1"])
            self.assertEqual(candidate["stories"][1]["inputs"][0]["output_name"], "checkpoint-v1")
            check = json.loads((held / "handoff.validate.json").read_text())["data"]
            self.assertTrue(check["valid"])
            self.assertTrue(check["missing_authority"])
            self.assertEqual(check["revision_digest"], candidate["history"]["revision_digest"])
            self.assertEqual(sorted(p.name for p in held.iterdir()), sorted([
                "handoff.envelope.json", "handoff.interview.json", "handoff.proposal.json",
                "handoff.plan.json", "handoff.validate.json", "handoff.questions.json",
            ]))

            blocks = _extract_sh_blocks(skill_dst / "references" / "examples.md")
            # Blocks 0..3: small-fix, notes-prd, g34 fixed plan, ambiguous request.
            for idx in (0, 1, 2, 3):
                res = _run_sh(blocks[idx], cwd=work, env=env)
                self.assertEqual(res.returncode, 0, f"block {idx} failed: {res.stderr}\n{res.stdout}")

            # 1. One-story repair verified, no approvals fabricated.
            sf_plan = json.loads((work / "small-fix.plan.json").read_text(encoding="utf-8"))
            self.assertIsNone(sf_plan["approvals"]["behavior"])
            self.assertIsNone(sf_plan["approvals"]["implementation"])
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
            g34_env = json.loads((work / "g34.envelope.json").read_text(encoding="utf-8"))
            self.assertNotIn("plan", g34_env["data"])
            g34_iv = json.loads((work / "g34.interview.json").read_text(encoding="utf-8"))
            self.assertEqual(g34_iv["data"]["unavailable_routes"], ["code", "qa", "review"])

            # 4. Ambiguous request refused for admission + interview preserves known answers via --answers.
            amb_val = json.loads((work / "ambig.validate.json").read_text(encoding="utf-8"))
            self.assertFalse(amb_val["data"]["valid"])
            amb_codes = {d["code"] for d in amb_val["data"]["diagnostics"]}
            self.assertIn("unresolved_questions", amb_codes)
            self.assertIn("missing_oracle", amb_codes)
            amb_iv = json.loads((work / "ambig.interview.json").read_text(encoding="utf-8"))
            open_qids = [q["question_id"] for q in amb_iv["data"]["unresolved_questions"]]
            self.assertIn("Q-ambig-1", open_qids)
            answers_file = work / "answers.json"
            answers_file.write_text(
                json.dumps({"Q-ambig-1": {"answer": "Reject empty titles with HTTP 400.", "answer_ref": "SYNTHETIC-ans-1"}}),
                encoding="utf-8",
            )
            rc_ans, ans_out, ans_err = cli("initiative", "interview", "--plan", "ambig.plan.json", "--answers", str(answers_file))
            self.assertEqual(rc_ans, 0, ans_err)
            ans_data = json.loads(ans_out)["data"]
            self.assertNotIn("Q-ambig-1", [q["question_id"] for q in ans_data["unresolved_questions"]])
            self.assertIn("Q-ambig-1", [q["question_id"] for q in ans_data["answered_preserved"]])

            # 5. Repeat: re-running notes-prd plan is deterministic (same effective_plan_digest).
            res_rep = _run_sh(blocks[1], cwd=work, env=env)
            self.assertEqual(res_rep.returncode, 0, res_rep.stderr)
            np_val2 = json.loads((work / "notes-prd.validate.json").read_text(encoding="utf-8"))
            self.assertEqual(
                np_val["data"]["effective_plan_digest"],
                np_val2["data"]["effective_plan_digest"],
            )

            # 6. MANAGER_INITIATIVE_DISABLED=1 blocks initiative plan, leaves validate & interview working.
            rc_dis, dis_out, _ = cli(
                "initiative", "plan", "--input", str(skill_dst / "assets" / "small-fix-request.json"),
                env_extra={"MANAGER_INITIATIVE_DISABLED": "1"},
            )
            self.assertEqual(rc_dis, 3)
            self.assertEqual(json.loads(dis_out)["error"]["code"], "initiative_disabled")
            rc_dv, dv_out, _ = cli(
                "initiative", "validate", "--plan", "notes-prd.plan.json", "--for-admission",
                env_extra={"MANAGER_INITIATIVE_DISABLED": "1"},
            )
            self.assertEqual(rc_dv, 0)
            self.assertTrue(json.loads(dv_out)["data"]["valid"])
            rc_di, _, _ = cli(
                "initiative", "interview", "--plan", "notes-prd.plan.json",
                env_extra={"MANAGER_INITIATIVE_DISABLED": "1"},
            )
            self.assertEqual(rc_di, 0)

            # 7. Refusal mutations: cycle, story-only cross-story check, unbound/removed check,
            #    unavailable profile, unauthorized deferral, and criterion edit invalidating earlier binding.
            def validate_mut(plan_obj: dict, extra: list[str] = ()) -> tuple[int, dict]:
                p = work / "mut.plan.json"
                p.write_text(json.dumps(plan_obj), encoding="utf-8")
                rc, out, _ = cli("initiative", "validate", "--plan", str(p), "--for-admission", *extra)
                return rc, json.loads(out)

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

            # Unbound check (integration obligation removed) -> exit 3 (uncovered_criterion)
            unb = copy.deepcopy(np_plan)
            unb["obligations"] = [o for o in unb["obligations"] if o["obligation_id"] != "OB-F-save-restart-int"]
            rc, out = validate_mut(_rebind_digests(unb))
            self.assertEqual(rc, 3)
            self.assertIn("uncovered_criterion", {d["code"] for d in out["data"]["diagnostics"]})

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

            # Changed criterion invalidates earlier binding -> digest_mismatch / stale_approval (exit 3),
            # and rebound draft without stale approval validates cleanly (exit 0).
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
            rc_clean_rebound, clean_rebound = validate_mut(rebound)
            self.assertEqual(rc_clean_rebound, 0)
            self.assertTrue(clean_rebound["data"]["valid"])
            self.assertEqual(clean_rebound["data"]["state"], "awaiting_approval")

            rebound_stale = copy.deepcopy(rebound)
            rebound_stale["approvals"]["behavior"] = {
                "digest": np_plan["history"]["effective_plan_digest"],
                "authority_ref": "SYNTHETIC-old",
                "scope": "initiative",
                "owner": rebound_stale["decision_owner"],
                "baseline_digest": None,
                "allow_deterministic_derivation": False,
                "status": "active",
            }
            rc, out = validate_mut(rebound_stale)
            self.assertEqual(rc, 3)
            self.assertIn("stale_approval", {d["code"] for d in out["data"]["diagnostics"]})

            # No SQLite journal or children/ directory created anywhere during planning.
            self.assertEqual(list(work.glob("*.sqlite*")), [])
            self.assertEqual(list(work.glob("*.db")), [])
            self.assertFalse((work / "children").exists())
            self.assertGreaterEqual(len(calls_log.read_text(encoding="utf-8").splitlines()), 25)

            # 8. Separate disposable journal confirms supersede preview never commits
            #    and an invalidated decision_digest is refused (exit 2, invalid_digest).
            sup_work = root / "sup-work"
            sup_work.mkdir()
            def sup_cli(*args: str) -> tuple[int, dict]:
                p = subprocess.run(["manager-sensei", *args], cwd=str(sup_work), env=env, capture_output=True, text=True, timeout=30)
                return p.returncode, json.loads(p.stdout)

            rc_adm, _ = sup_cli("initiative", "admit", "--plan", str(work / "notes-prd.plan.json"), "--db", "init.sqlite", "--command-id", "adm-1", "--expected-seq", "0")
            self.assertEqual(rc_adm, 0)
            change = sup_work / "change.json"
            change.write_text(json.dumps({"story_ids": ["S1"], "reason": "scope tweak", "decision_ref": "ADR-1"}), encoding="utf-8")
            before_db = _snapshot_tree(sup_work)
            rc_prev, prev = sup_cli("initiative", "supersede", "--db", "init.sqlite", "--change", str(change))
            self.assertEqual(rc_prev, 0)
            self.assertIs(prev["data"]["committed"], False)
            self.assertEqual(_snapshot_tree(sup_work), before_db)

            rc_inv, inv = sup_cli(
                "initiative", "supersede", "--db", "init.sqlite", "--change", str(change),
                "--commit", "--command-id", "sup-bad", "--expected-seq", "1",
                "--decision-digest", "not-a-valid-64-hex-digest", "--reason", "invalid digest check",
            )
            self.assertEqual(rc_inv, 2)
            self.assertEqual(inv["error"]["code"], "invalid_digest")
            self.assertEqual(_snapshot_tree(sup_work), before_db)
            _, st_after = sup_cli("initiative", "status", "--db", "init.sqlite")
            self.assertEqual(st_after["data"]["plan_revision"], 1)
            self.assertEqual(st_after["data"]["journal_sequence"], 1)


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
            _assert_no_peer_clis(self, env)

            def cli(*args: str) -> tuple[int, dict]:
                p = subprocess.run(["manager-sensei", *args], cwd=str(work), env=env, capture_output=True, text=True, timeout=30)
                return p.returncode, json.loads(p.stdout)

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
            rc_ro, _ = cli("status", "--db", "draft.db")
            self.assertEqual(rc_ro, 0)
            self.assertEqual(db_before, _snapshot_tree(work))

            # Journal version detection: initiative commands refuse v0 draft.db with unsupported_journal.
            rc_u1, u1 = cli("initiative", "status", "--db", "draft.db")
            self.assertEqual(rc_u1, 3)
            self.assertEqual(u1["error"]["code"], "unsupported_journal")
            rc_u2, u2 = cli("initiative", "gate", "--db", "draft.db", "--scope", "initiative")
            self.assertEqual(rc_u2, 3)
            self.assertEqual(u2["error"]["code"], "unsupported_journal")

            # 2. Initiative v2 admit/baseline/approve (block 1) and recovery/replay/stale (block 2).
            res1 = _run_sh(blocks[1], cwd=work, env=env)
            self.assertEqual(res1.returncode, 0, f"admit block failed: {res1.stderr}\n{res1.stdout}")
            res2 = _run_sh(blocks[2], cwd=work, env=env)
            self.assertEqual(res2.returncode, 0, f"recovery block failed: {res2.stderr}\n{res2.stdout}")

            # Journal version detection on v2 initiative.sqlite: report/events work (retained_readback);
            # v0/v1 status and gate refuse with unsupported_journal (exit 3).
            rc_rep_v2, rep_v2 = cli("report", "--db", "initiative.sqlite")
            self.assertEqual(rc_rep_v2, 0)
            self.assertEqual(rep_v2["data"]["history_mode"], "retained_readback")
            rc_ev_v2, ev_v2 = cli("events", "--db", "initiative.sqlite")
            self.assertEqual(rc_ev_v2, 0)
            self.assertEqual(ev_v2["data"]["history_mode"], "retained_readback")
            for v0_cmd in (("status", "--db", "initiative.sqlite"), ("gate", "--db", "initiative.sqlite")):
                rc_v0, out_v0 = cli(*v0_cmd)
                self.assertEqual(rc_v0, 3)
                self.assertEqual(out_v0["error"]["code"], "unsupported_journal")

            # Repeated read-only inspection on v2 leaves initiative.sqlite, events, sequence, allowances unchanged.
            v2_before = _snapshot_tree(work)
            _, st_a = cli("initiative", "status", "--db", "initiative.sqlite")
            _, st_b = cli("initiative", "status", "--db", "initiative.sqlite")
            _, ev_b = cli("events", "--db", "initiative.sqlite")
            self.assertEqual(v2_before, _snapshot_tree(work))
            self.assertEqual(st_a["data"]["journal_sequence"], st_b["data"]["journal_sequence"])
            self.assertEqual(st_a["data"]["allowances"], st_b["data"]["allowances"])
            self.assertEqual(ev_v2["data"]["events"], ev_b["data"]["events"])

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

            def cur_seq() -> str:
                rc, d = cli("initiative", "status", "--db", "initiative.sqlite")
                self.assertEqual(rc, 0)
                return str(d["data"]["journal_sequence"])

            plan = json.loads((work / "notes-fixture.plan.json").read_text(encoding="utf-8"))
            commit = plan["source"]["base_commit"]

            # Unsupported cancellation (cancellation_unsupported, exit 3) leaves H-S1 unresolved.
            rc_can, can = cli(
                "initiative", "handoff", "--db", "initiative.sqlite",
                "--command-id", "cancel-h-s1", "--expected-seq", cur_seq(),
                "--handoff-id", "H-S1", "--action", "cancel",
            )
            self.assertEqual(rc_can, 3)
            self.assertEqual(can["data"]["outcome"], "cancellation_unsupported")

            # Busy writer (writer_busy, exit 3): cannot advance a second Code handoff while H-S1 holds writer lock.
            rc_wb, wb = cli(
                "initiative", "advance", "--db", "initiative.sqlite",
                "--command-id", "adv-s1-busy", "--expected-seq", cur_seq(),
                "--handoff-id", "H-S1-BUSY", "--step", "story", "--story-id", "S1",
                "--resolved-base-commit", commit,
            )
            self.assertEqual(rc_wb, 3)
            self.assertEqual(wb["error"]["code"], "writer_busy")

            # 3. Record S1, S2, and pre-merge obligations -> all pre-merge scopes pass (exit 0, delivery_authorized=false)
            #    while release & initiative stay held (exit 3).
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
                        "--receipt", rec_file("s1-ok.json", make_rcpt("H-S1", "code", purpose="propose_patch", story_id="S1",
                                                                     candidate_commit=commit, subject={"base_commit": commit, "story_id": "S1"})))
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

            # All scope forms: story:, feature:, phase:, pre-merge pass; release & initiative stay held.
            for scope in ("story:S1", "story:S2", "feature:F-save", "phase:P1", "phase:P2", "pre-merge"):
                rc_s, sd = cli("initiative", "gate", "--db", "initiative.sqlite", "--scope", scope)
                self.assertEqual(rc_s, 0, f"expected {scope} passed: {sd}")
                self.assertEqual(sd["data"]["decision"], "passed")
                self.assertIs(sd["data"]["delivery_authorized"], False)

            for held_scope in ("release", "initiative"):
                rc_h, hd = cli("initiative", "gate", "--db", "initiative.sqlite", "--scope", held_scope)
                self.assertEqual(rc_h, 3, f"expected {held_scope} held: {hd}")
                self.assertEqual(hd["data"]["decision"], "blocked")
                self.assertIs(hd["data"]["delivery_authorized"], False)

            # 4. Historical vs --require-current when an absolute local checkout is unavailable.
            work_cur = root / "work-cur"
            work_cur.mkdir()
            def cli_c(*args: str) -> tuple[int, dict]:
                p = subprocess.run(["manager-sensei", *args], cwd=str(work_cur), env=env, capture_output=True, text=True, timeout=30)
                return p.returncode, json.loads(p.stdout)

            missing_repo_plan = copy.deepcopy(plan)
            missing_repo_plan["source"]["repository"] = "/nonexistent/manager-skill-checkout"
            missing_repo_plan = _rebind_digests(missing_repo_plan)
            mr_path = work_cur / "missing-repo.plan.json"
            mr_path.write_text(json.dumps(missing_repo_plan), encoding="utf-8")
            rc_adm_c, adm_c = cli_c("initiative", "admit", "--plan", str(mr_path), "--db", "cur.sqlite", "--command-id", "adm-c", "--expected-seq", "0")
            self.assertEqual(rc_adm_c, 0, adm_c)
            rc_hist, hist = cli_c("initiative", "gate", "--db", "cur.sqlite", "--scope", "pre-merge")
            self.assertEqual(rc_hist, 3)
            self.assertIsNone(hist["data"]["current_candidate"])
            rc_req, req = cli_c("initiative", "gate", "--db", "cur.sqlite", "--scope", "pre-merge", "--require-current")
            self.assertEqual(rc_req, 3)
            # Precedence: failed > needs_decision > blocked > passed (cur.sqlite has no approvals yet).
            self.assertEqual(req["data"]["decision"], "needs_decision")
            self.assertEqual(req["data"]["current_candidate"]["status"], "not_verified")
            self.assertEqual(req["data"]["current_candidate"]["reason"], "missing_checkout")
            pm_scope = next(s for s in req["data"]["scopes"] if s["scope_id"] == "pre-merge")
            self.assertIn("current_candidate_not_verified:missing_checkout", pm_scope["blockers"])

            # 5. Missing peer CLI refusal before reservation (native_evidence, exit 3, zero reservations).
            work_nat = root / "work-nat"
            work_nat.mkdir()
            def cli_n(*args: str) -> tuple[int, dict]:
                p = subprocess.run(["manager-sensei", *args], cwd=str(work_nat), env=env, capture_output=True, text=True, timeout=30)
                return p.returncode, json.loads(p.stdout)

            nat_req = {
                "schema": "sensei.manager.request/1.0",
                "workflow_id": "nat-missing-peer",
                "behavior": {
                    "acceptance": {
                        "check-1": "Verify missing peer CLI refusal before reservation.",
                        "continuity": "Recover the same candidate and verdicts in a fresh process.",
                    },
                    "decision_owner": "operator",
                    "examples": ["Dispatch without peer CLI refuses with native_evidence before reserving."],
                    "goal": "Verify missing peer CLI refusal.",
                    "non_goals": ["No live execution."],
                },
                "source": {"repository": str(work_nat / "repo"), "base_commit": commit},
                "write_paths": ["app.py"],
                "routes": {
                    "code": {"available": True, "capabilities": ["propose_patch"], "profile_ref": "cli:code-sensei", "reason": "Synthetic test route."},
                    "manager": {"available": True, "capabilities": ["prove_continuity"], "profile_ref": "cli:manager-sensei", "reason": "Local journal."},
                    "review": {"available": True, "capabilities": ["review_candidate"], "profile_ref": "cli:review-sensei:fixture", "reason": "Synthetic test route."},
                    "qa": {"available": True, "capabilities": ["qualify_route", "verify_candidate"], "profile_ref": "cli:qa-sensei", "reason": "Synthetic test route."},
                },
                "limits": {"max_handoffs": 5, "repair_limit": 0},
            }
            nat_req_p = work_nat / "nat-req.json"
            nat_req_p.write_text(json.dumps(nat_req), encoding="utf-8")
            rc_np, np_env = cli_n(
                "plan", "--native", "--input", str(nat_req_p),
                "--behavior-authority-ref", "SYNTHETIC-beh",
                "--implementation-authority-ref", "SYNTHETIC-imp",
            )
            self.assertEqual(rc_np, 0, np_env)
            nat_plan_p = work_nat / "nat-plan.json"
            nat_plan_p.write_text(json.dumps(np_env["data"]), encoding="utf-8")
            rc_ni, ni_out = cli_n("init", "--native", "--plan", str(nat_plan_p), "--db", "nat.db", "--operation-id", "init")
            self.assertEqual(rc_ni, 0, ni_out)
            nat_settings = work_nat / "settings.json"
            nat_settings.write_text("{}", encoding="utf-8")
            rc_nd, nd_out = cli_n(
                "dispatch", "--db", "nat.db", "--task-id", "qualify",
                "--operation-id", "try-qa", "--expected-revision", "1", "--input", str(nat_settings),
            )
            self.assertEqual(rc_nd, 3, nd_out)
            self.assertEqual(nd_out["error"]["code"], "native_evidence")
            rc_ns, ns_out = cli_n("status", "--db", "nat.db")
            self.assertEqual(rc_ns, 0)
            self.assertEqual(ns_out["data"]["handoffs_used"], 0)
            self.assertEqual(ns_out["data"]["revision"], 1)

            # 6. Failure alongside an unknown effect on a fresh disposable journal.
            work_fail = root / "work-fail"
            work_fail.mkdir()
            res_f = _run_sh(blocks[1], cwd=work_fail, env=env)
            self.assertEqual(res_f.returncode, 0, res_f.stderr)
            failed_base = json.loads((work_fail / "notes-fixture.plan.json").read_text(encoding="utf-8"))["source"]["base_commit"]
            def cli_f(*args: str) -> tuple[int, dict]:
                p = subprocess.run(["manager-sensei", *args], cwd=str(work_fail), env=env, capture_output=True, text=True, timeout=30)
                return p.returncode, json.loads(p.stdout)
            def seq_f() -> str:
                return str(cli_f("initiative", "status", "--db", "initiative.sqlite")[1]["data"]["journal_sequence"])

            rc_s1, adv_s1 = cli_f("initiative", "advance", "--db", "initiative.sqlite", "--command-id", "a-s1", "--expected-seq", seq_f(), "--handoff-id", "H-s1", "--step", "story", "--story-id", "S1", "--resolved-base-commit", failed_base)
            self.assertEqual(rc_s1, 0, adv_s1)
            p_s1 = work_fail / "s1.json"
            p_s1.write_text(json.dumps(make_rcpt("H-s1", "code", purpose="propose_patch", story_id="S1", subject={"base_commit": failed_base, "story_id": "S1"})), encoding="utf-8")
            cli_f("initiative", "record", "--db", "initiative.sqlite", "--command-id", "r-s1", "--expected-seq", seq_f(), "--handoff-id", "H-s1", "--receipt", str(p_s1))
            cli_f("initiative", "advance", "--db", "initiative.sqlite", "--command-id", "a-qa", "--expected-seq", seq_f(), "--handoff-id", "H-qa", "--step", "obligation", "--obligation-id", "OB-S1-qa", "--resolved-base-commit", failed_base)
            p_qa = work_fail / "qa-fail.json"
            p_qa.write_text(json.dumps(make_rcpt("H-qa", "qa", "failed", purpose="verify_candidate", obligation_id="OB-S1-qa", gate_stage="story")), encoding="utf-8")
            cli_f("initiative", "record", "--db", "initiative.sqlite", "--command-id", "r-qa", "--expected-seq", seq_f(), "--handoff-id", "H-qa", "--receipt", str(p_qa))
            cli_f("initiative", "advance", "--db", "initiative.sqlite", "--command-id", "a-rev", "--expected-seq", seq_f(), "--handoff-id", "H-rev", "--step", "obligation", "--obligation-id", "OB-S1-review", "--resolved-base-commit", failed_base)
            cli_f("initiative", "resume", "--db", "initiative.sqlite")
            rc_fg, fg = cli_f("initiative", "gate", "--db", "initiative.sqlite", "--scope", "story:S1")
            self.assertEqual(rc_fg, 3)
            self.assertEqual(fg["data"]["decision"], "failed")
            s1_scope = next(s for s in fg["data"]["scopes"] if s["scope_id"] == "story:S1")
            self.assertIn("failed_obligation:OB-S1-qa", s1_scope["blockers"])
            self.assertIn("unresolved_operation:H-rev", s1_scope["blockers"])
            self.assertTrue(any(u["operation_id"] == "H-rev" and u["effects"] == "unknown" for u in fg["data"]["unresolved_operations"]))
            self.assertGreaterEqual(len(calls_log.read_text(encoding="utf-8").splitlines()), 45)


if __name__ == "__main__":
    unittest.main()
