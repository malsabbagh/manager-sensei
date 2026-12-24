"""Tests for Issue #80 scoped gate evaluation, precedence, deferrals, and drift."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from initiative_fixtures import BASE_COMMIT as COMMIT_O, plan_with_git_source
from manager_sensei.core import Refusal, sha
from manager_sensei.initiative_exec import advance_initiative, record_initiative_receipt
from manager_sensei.initiative_gate import evaluate_initiative_gate
from manager_sensei.initiative_plan import build_initiative_plan
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES, with_computed_digests
from manager_sensei.initiative_store import InitiativeJournal

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "initiative"


def _ready_fixture_journal(db_path: Path, plan: dict, *, checkout: Path | None = None) -> tuple[InitiativeJournal, int]:
    repository = checkout if checkout is not None else db_path.parent / "checkout"
    return _ready_journal(db_path, plan_with_git_source(plan, repository))


def _ready_journal(db_path: Path, plan: dict) -> tuple[InitiativeJournal, int]:
    j = InitiativeJournal(db_path, create=True)
    adm = j.admit(plan, "cmd-admit", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
    eff = adm["effective_plan_digest"]
    adv_b = advance_initiative(j, command_id="cmd-b-adv", expected_seq=1, handoff_id="H-base", step="baseline")
    rec_b = record_initiative_receipt(
        j, command_id="cmd-b-rec", expected_seq=adv_b["seq"], handoff_id="H-base",
        receipt={"schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": "H-base", "role": "qa",
                 "purpose": "qualify_route", "obligation_id": "OB-baseline", "gate_stage": "baseline",
                 "outcome": "passed", "artifacts": [{"kind": "native_receipt", "sha256": sha({"b": 1}), "bytes": 16}]},
    )
    seq = rec_b["seq"]
    bsha = rec_b["receipt_sha256"]
    seq = j.approve("cmd-app-base", seq, "baseline", "auth:base:1", plan["decision_owner"], eff, baseline_digest=bsha)["seq"]
    for kind in ("behavior", "implementation"):
        seq = j.approve(f"cmd-app-{kind}", seq, kind, f"auth:{kind}:1", plan["decision_owner"], eff,
                        baseline_digest=bsha, allow_deterministic_derivation=True)["seq"]
    return j, seq


def _run_story(j: InitiativeJournal, seq: int, story_id: str, *, base: str = COMMIT_O,
               preds: dict | None = None, candidate: str | None = None) -> int:
    hid = f"H-story-{story_id}"
    adv = advance_initiative(j, command_id=f"adv-{hid}", expected_seq=seq, handoff_id=hid,
                             step="story", story_id=story_id, resolved_base_commit=base,
                             predecessor_receipts=preds)
    return record_initiative_receipt(
        j, command_id=f"rec-{hid}", expected_seq=adv["seq"], handoff_id=hid,
        receipt={"schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": hid,
                 "role": "code", "purpose": "propose_patch", "story_id": story_id,
                 "subject": {"base_commit": base, "story_id": story_id}, "outcome": "passed",
                 **({"candidate_commit": candidate} if candidate else {}),
                 "artifacts": [{"kind": "native_receipt", "sha256": sha({"s": story_id}), "bytes": 16}]},
    )["seq"]


def _pass_all_pre_merge(j: InitiativeJournal, seq: int, plan: dict) -> int:
    seq = _run_story(j, seq, "S1", candidate=COMMIT_O)
    for ob in plan["obligations"]:
        if ob["owning_scope"] == "S1":
            seq = _run_ob(j, seq, ob)
    seq = _run_story(j, seq, "S2", candidate=COMMIT_O, preds={"S1": {"state": "passed", "effects": "confirmed"}})
    for ob in plan["obligations"]:
        if ob["gate_stage"] in ("story", "integration") and ob["owning_scope"] != "S1":
            seq = _run_ob(j, seq, ob)
    return seq


def _run_ob(j: InitiativeJournal, seq: int, ob: dict, *, outcome: str = "passed",
            commit: str | None = None, extra: dict | None = None) -> int:
    hid = f"H-{ob['obligation_id']}"
    adv = advance_initiative(j, command_id=f"adv-{hid}", expected_seq=seq, handoff_id=hid,
                             step="obligation", obligation_id=ob["obligation_id"], resolved_base_commit=commit or COMMIT_O)
    return record_initiative_receipt(
        j, command_id=f"rec-{hid}", expected_seq=adv["seq"], handoff_id=hid,
        receipt={"schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": hid,
                 "role": ob["role"], "purpose": ob["purpose"], "obligation_id": ob["obligation_id"],
                 "gate_stage": ob["gate_stage"], "outcome": outcome,
                 **({"subject": {"base_commit": commit}} if commit else {}), **(extra or {}),
                 "artifacts": [{"kind": "native_receipt", "sha256": sha({"ob": ob["obligation_id"], "o": outcome}), "bytes": 16}]},
    )["seq"]


class InitiativeGateTests(unittest.TestCase):
    def test_all_six_scopes_and_delivery_authorized_always_false(self):
        plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmp:
            j, _seq = _ready_fixture_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                for scope in ("story:S1", "feature:F-save", "phase:P1", "pre-merge", "release", "initiative"):
                    dec, code = evaluate_initiative_gate(j, scope=scope)
                    self.assertEqual(code, 3, scope)
                    self.assertIs(dec["delivery_authorized"], False)
            finally:
                j.close()

    def test_pre_merge_passes_while_release_and_initiative_held(self):
        plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmp:
            j, seq = _ready_fixture_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                seq = _pass_all_pre_merge(j, seq, plan)
                pre_dec, pre_rc = evaluate_initiative_gate(j, scope="pre-merge")
                self.assertEqual((pre_rc, pre_dec["decision"], pre_dec["delivery_authorized"]), (0, "passed", False))
                for held in ("release", "initiative"):
                    dec, rc = evaluate_initiative_gate(j, scope=held)
                    self.assertEqual(rc, 3)
                    self.assertNotEqual(dec["decision"], "passed")
            finally:
                j.close()

    def test_gate_precedence_failed_over_needs_decision_over_blocked_over_passed(self):
        plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmp:
            j, seq = _ready_fixture_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                seq = _run_story(j, seq, "S1")
                s1_rev = next(o for o in plan["obligations"] if o["obligation_id"] == "OB-S1-review")
                _run_ob(j, seq, s1_rev, outcome="failed")
                for scope in ("story:S1", "initiative"):
                    dec, rc = evaluate_initiative_gate(j, scope=scope)
                    self.assertEqual((rc, dec["decision"]), (3, "failed"))
            finally:
                j.close()

    def test_deferred_criterion_allows_feature_pass_holds_initiative(self):
        biz_req = json.loads((EXAMPLES / "notes-bizreq-request.json").read_text(encoding="utf-8"))
        plan = build_initiative_plan(biz_req, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        with TemporaryDirectory() as tmp:
            j, seq = _ready_fixture_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                seq = _pass_all_pre_merge(j, seq, plan)
                feat_dec, feat_rc = evaluate_initiative_gate(j, scope="feature:F-save")
                self.assertEqual((feat_rc, feat_dec["decision"]), (0, "passed"))
                init_dec, init_rc = evaluate_initiative_gate(j, scope="initiative")
                self.assertEqual(init_rc, 3)
                rendered = json.dumps(init_dec)
                self.assertIn("C-search", rendered)
                self.assertIn("product-director", rendered)
            finally:
                j.close()

    def test_require_current_blocks_on_drift_or_inaccessible_checkout(self):
        plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmp:
            j, seq = _ready_fixture_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                seq = _pass_all_pre_merge(j, seq, plan)
                for reason in ("checkout_drift", "checkout_inaccessible"):
                    dec, rc = evaluate_initiative_gate(
                        j, scope="pre-merge", require_current=True,
                        probe_fn=lambda _p, _m, _e, r=reason: {"status": "not_verified", "reason": r},
                    )
                    self.assertEqual(rc, 3)
                    self.assertNotEqual(dec["decision"], "passed")
            finally:
                j.close()

    def test_require_current_without_probe_refuses_nonexistent_relative_slug(self):
        plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "initiative.sqlite"
            with chdir(tmp):
                j, seq = _ready_fixture_journal(db_path, plan, checkout=Path("notes-cli"))
            try:
                with chdir(tmp):
                    _pass_all_pre_merge(j, seq, plan)
                dec, rc = evaluate_initiative_gate(j, scope="pre-merge", require_current=True)
                self.assertEqual(rc, 3)
                self.assertEqual(dec["current_candidate"], {"status": "not_verified", "reason": "missing_checkout"})
                pre_scope = next(s for s in dec["scopes"] if s["scope_id"] == "pre-merge")
                self.assertIn("current_candidate_not_verified:missing_checkout", pre_scope["blockers"])
            finally:
                j.close()

            proc = subprocess.run(
                [sys.executable, "-m", "manager_sensei", "initiative", "gate",
                 "--db", str(db_path), "--scope", "pre-merge", "--require-current"],
                cwd=str(Path(__file__).resolve().parents[1]),
                capture_output=True, text=True, timeout=30,
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(proc.returncode, 3, payload)
            self.assertEqual(payload["data"]["current_candidate"], {"status": "not_verified", "reason": "missing_checkout"})

    def test_malformed_scope_exits_2(self):
        plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as tmp:
            j, _seq = _ready_fixture_journal(Path(tmp) / "initiative.sqlite", plan)
            try:
                for bad in ("", "badscope", "story:", "unknown:S1"):
                    with self.assertRaises(Refusal) as ctx:
                        evaluate_initiative_gate(j, scope=bad)
                    self.assertEqual(ctx.exception.exit_code, 2, bad)
            finally:
                j.close()


@unittest.skipUnless(shutil.which("git"), "Currentness requires Git")
class CurrentCheckoutTests(unittest.TestCase):
    """Real v2 journal and public CLI, with Git as the only external prerequisite."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "history"
        self.source.mkdir()
        self.repo = self.root / "check out"
        self.db = self.root / "initiative.sqlite"
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(self.root), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]), "PYTHONDONTWRITEBYTECODE": "1",
        }
        if os.environ.get("MANAGER_SKILL_TEST_INSTALLED") == "1":
            self.env.pop("PYTHONPATH")
        self.git("init", "-q", "-b", "main", repo=self.source)
        self.git("config", "user.name", "Test", repo=self.source)
        self.git("config", "user.email", "test@example.invalid", repo=self.source)
        commits = []
        for value in ("original", "story", "integrated", "landed"):
            if value != "landed":
                (self.source / "notes").write_text(value)
                self.git("add", "notes", repo=self.source)
            self.git("commit", "-qm", value, "--allow-empty", repo=self.source)
            commits.append(self.git("rev-parse", "HEAD", repo=self.source))
        self.base, self.story, self.candidate, self.landed = commits
        self.git("worktree", "add", "--detach", "-q", str(self.repo), self.candidate, repo=self.source)
        self.tree = self.git("rev-parse", "HEAD^{tree}")
        self.plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text())

    def git(self, *args, repo=None):
        return subprocess.run(["git", *args], cwd=repo or self.repo, env=self.env, capture_output=True,
                              text=True, check=True, timeout=15).stdout.strip()

    def journal(self, *, repository=None, mismatch=False, source=None, tree=None, unbound=False,
                pre_merge_commit=None, no_output=False, landing_extra=None, integration_tree=None,
                integration_outcome=None):
        self.plan["source"].update(repository=repository or str(self.repo), base_commit=self.base)
        plan = with_computed_digests(self.plan)
        journal, seq = _ready_journal(self.db, plan)
        try:
            for sid, base, candidate in (("S1", self.base, self.story), ("S2", self.story, self.candidate)):
                with chdir(self.root):
                    seq = _run_story(journal, seq, sid, base=base, candidate=None if no_output and sid == "S2" else candidate,
                                     preds={"S1": {"state": "passed", "effects": "confirmed"}} if sid == "S2" else None)
                for ob in plan["obligations"]:
                    if ob["owning_scope"] == sid:
                        seq = _run_ob(journal, seq, ob, commit=candidate)
            for ob in plan["obligations"]:
                if ob["gate_stage"] in ("integration", "pre-merge"):
                    commit = self.story if mismatch and "restart" in ob["obligation_id"] else pre_merge_commit or self.candidate
                    extra = dict(integration_outcome or {})
                    if integration_tree is not None:
                        extra["subject"] = {"base_commit": commit, "tree": integration_tree}
                    if unbound:
                        extra["subject"] = {}
                    seq = _run_ob(journal, seq, ob, commit=commit, extra=extra)
            release = next((o for o in plan["obligations"] if o["gate_stage"] == "release"), None)
            if release is None:
                return
            artifact = sha({"bundle": 1})
            _run_ob(journal, seq, release, commit=self.landed, extra={
                "landing_receipt": {"source_commit": source or self.candidate, "b_landed": self.landed,
                                    **(landing_extra or {})},
                "build_receipt": {
                    "source_commit": self.landed, "tree": tree or self.tree, "stage": "release",
                    "recipe": "build", "material_inputs": [self.landed], "builder": "fixture",
                    "platform": "local", "operation_id": "build-release", "output_sha256": artifact,
                    "representation": "bundle", "digest_scope": "bundle", "provenance_verified": True,
                },
                "qa_observation": {
                    "observed_artifact_sha256": artifact, "representation": "bundle", "digest_scope": "bundle",
                    "behavioral_outcome": "passed", "instance_id": "fresh", "datastore_id": "fresh",
                },
            })
        finally:
            journal.close()

    def gate(self, scope="pre-merge", reason=None, *, current=True, cwd=None):
        before = self.db.read_bytes()
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "manager_sensei", "initiative", "gate", "--db", str(self.db),
             "--scope", scope, "--json"] + (["--require-current"] if current else []),
            cwd=cwd or self.root, env=self.env, text=True, capture_output=True, timeout=25,
        )
        self.assertEqual(self.db.read_bytes(), before)
        result = json.loads(proc.stdout)["data"]
        self.assertIs(result["delivery_authorized"], False)
        self.assertEqual(proc.returncode, 3 if reason else 0, result["summary_markdown"])
        self.assertEqual(result["decision"], "blocked" if reason else "passed")
        self.assertEqual(result["current_candidate"], {
            "status": "not_verified" if reason else "verified", "reason": reason,
        } if current else None)
        if reason:
            self.assertIn(reason, result["summary_markdown"])
        return result["usage"]

    def test_selected_candidate_differs_from_story_base_and_landed_commit(self):
        self.journal(repository=self.repo.name, integration_tree=self.tree)
        before = self.gate(current=False)
        index = Path(self.git("rev-parse", "--absolute-git-dir")) / "index"
        index_before = index.read_bytes(), index.stat().st_mtime_ns
        for scope in ("story:S2", "feature:F-save", "phase:P2", "pre-merge"):
            with self.subTest(scope=scope):
                self.assertEqual(self.gate(scope), before)
        other_directory = self.root / "without-checkout"
        other_directory.mkdir()
        self.gate(reason="missing_checkout", cwd=other_directory)
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), index_before)
        self.gate("story:S1", "checkout_commit_mismatch")
        self.gate("release", "checkout_commit_mismatch")
        self.git("checkout", "-q", self.story)
        self.gate("story:S1")
        self.gate("feature:F-audit")
        self.gate(reason="checkout_commit_mismatch")
        self.git("checkout", "-q", self.landed)
        self.assertEqual(self.git("rev-parse", "HEAD^{tree}"), self.tree)
        self.gate(reason="checkout_commit_mismatch")
        self.gate("release")
        self.assertEqual(self.gate("initiative"), before)

    def test_dirty_index_worktree_untracked_and_ambient_git_settings(self):
        self.journal()
        self.env.update(GIT_DIR=str(self.source / ".git"), GIT_INDEX_FILE=str(self.root / "wrong-index"))
        self.gate()
        self.env.pop("GIT_DIR")
        self.env.pop("GIT_INDEX_FILE")
        note = self.repo / "notes"
        note.write_text("edited")
        self.gate(reason="dirty_worktree")
        self.git("add", "notes")
        self.gate(reason="dirty_worktree")
        self.git("restore", "--source=HEAD", "--staged", "--worktree", "notes")
        (self.repo / "extra").write_text("extra")
        self.gate(reason="dirty_worktree")
        self.gate(current=False)

    def test_subdirectory_is_not_the_recorded_root(self):
        subdir = self.source / "qualified"
        self.git("worktree", "move", str(self.repo), str(subdir), repo=self.source)
        self.repo = subdir
        self.journal()
        self.git("worktree", "move", str(subdir), str(self.root / "moved"), repo=self.source)
        subdir.mkdir()
        self.gate(reason="checkout_root_mismatch")

    def test_conflicting_integration_receipts_do_not_pick_a_convenient_commit(self):
        self.journal(mismatch=True)
        self.gate(reason="ambiguous_candidate")
        self.gate(current=False)

    def test_unbound_receipts_are_historical_only(self):
        self.journal(unbound=True)
        self.gate(reason="missing_candidate_binding")
        self.gate(current=False)

    def test_landing_requires_the_same_integrated_source(self):
        self.journal(source=self.story)
        self.git("checkout", "-q", self.landed)
        self.gate("release", "landing_source_mismatch")

    def test_conflicting_landing_alias_does_not_choose_a_convenient_commit(self):
        self.journal(landing_extra={"landed_commit": self.candidate})
        self.git("checkout", "-q", self.landed)
        self.gate("release", "landing_commit_mismatch")

    def test_recorded_base_must_be_in_the_candidate_history(self):
        other_commit = self.git("commit-tree", self.tree, "-m", "Different local history")
        self.journal(pre_merge_commit=other_commit)
        self.git("checkout", "-q", other_commit)
        self.gate(current=False)
        self.gate(reason="checkout_source_mismatch")

    def test_story_requires_an_output_from_its_own_code_handoff(self):
        self.journal(no_output=True)
        self.gate("story:S2", current=False)
        self.gate("story:S2", "missing_candidate_binding")

    def test_worktree_change_after_first_status_holds(self):
        from manager_sensei.initiative_current import invoke
        self.journal()

        def change_after_status(tool, args, *rest, **kwargs):
            result = invoke(tool, args, *rest, **kwargs)
            if "status" in args:
                (self.repo / "late").write_text("concurrent edit")
            return result

        journal = InitiativeJournal(self.db)
        self.addCleanup(journal.close)
        with patch("manager_sensei.initiative_current.invoke", side_effect=change_after_status):
            result, rc = evaluate_initiative_gate(journal, scope="pre-merge", require_current=True)
        self.assertEqual(rc, 3)
        self.assertEqual(result["current_candidate"]["reason"], "dirty_worktree")

    def test_landed_tree_must_match_build(self):
        self.journal(tree=self.git("rev-parse", self.story + "^{tree}"))
        self.git("checkout", "-q", self.landed)
        self.gate("initiative", "checkout_tree_mismatch")

    def test_landed_build_must_match_the_assessed_tree(self):
        landed_tree = self.git("rev-parse", self.story + "^{tree}")
        self.landed = self.git("commit-tree", landed_tree, "-p", self.candidate, "-m", "Landing with changed content")
        self.journal(tree=landed_tree, integration_tree=self.tree)
        self.gate()
        self.git("checkout", "-q", self.landed)
        for scope in ("release", "initiative"):
            with self.subTest(scope=scope):
                self.gate(scope, current=False)
                self.gate(scope, "landing_tree_mismatch")

    def test_initiative_without_release_checks_the_assessed_candidate_using_receipt_aliases(self):
        request = json.loads((EXAMPLES / "notes-prd-request.json").read_text())
        self.plan = build_initiative_plan(dict(request, release_check_required=False),
                                          trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        self.journal(integration_outcome={"outcome": None, "state": "pass"})
        self.gate("initiative", current=False)
        self.gate("initiative")
        self.gate("release", "missing_landing_binding")

    def test_incomplete_checkout_and_hidden_changes_cannot_pass(self):
        self.journal()
        self.git("update-index", "--assume-unchanged", "notes")
        (self.repo / "notes").write_text("changed")
        self.gate(reason="unverifiable_index")
        self.git("update-index", "--no-assume-unchanged", "notes")
        self.git("config", "filter.custom.clean", "false")
        self.gate(reason="unsupported_checkout_filter")
        self.git("config", "--unset", "filter.custom.clean")
        self.git("config", "remote.origin.promisor", "true")
        self.gate(reason="checkout_inaccessible")

    def test_head_switch_during_git_probe_and_git_failure_hold(self):
        from manager_sensei.initiative_current import invoke
        self.journal()

        def change_after_status(tool, args, *rest, **kwargs):
            result = invoke(tool, args, *rest, **kwargs)
            self.assertEqual(kwargs["env"]["GIT_ALLOW_PROTOCOL"], "")
            self.assertEqual(kwargs["env"]["GIT_NO_LAZY_FETCH"], "1")
            self.assertIn("--no-pager", args)
            self.assertNotIn("fetch", args)
            if "status" in args:
                self.git("checkout", "-q", self.landed)
            return result

        journal = InitiativeJournal(self.db)
        self.addCleanup(journal.close)
        for hook, reason in ((change_after_status, "checkout_commit_mismatch"),
                             (PermissionError("unreadable"), "checkout_inaccessible")):
            with patch("manager_sensei.initiative_current.invoke", side_effect=hook):
                result, rc = evaluate_initiative_gate(journal, scope="pre-merge", require_current=True)
                self.assertEqual(rc, 3)
                self.assertEqual(result["current_candidate"]["reason"], reason)

    def test_policy_drift_and_concurrent_journal_revision_or_replacement_hold(self):
        self.journal()
        journal = InitiativeJournal(self.db)
        self.addCleanup(journal.close)
        plan, meta = journal.active_plan()

        def mutate(*_, reason):
            if reason == "journal_revision_changed":
                journal.db.execute("UPDATE initiative_meta SET seq=seq+1")
            elif reason == "policy_drift":
                plan["policy_snapshot"]["baseline_required"] = False
                journal.db.execute("UPDATE plan_revision SET plan_json=? WHERE plan_revision=?",
                                   (json.dumps(plan), meta["active_revision"]))
            else:
                prior = self.db.with_suffix(".prior")
                self.db.rename(prior)
                shutil.copyfile(prior, self.db)
            return True

        for reason in ("journal_revision_changed", "journal_identity_changed", "policy_drift"):
            with self.subTest(reason=reason):
                decision, rc = evaluate_initiative_gate(
                    journal, scope="pre-merge", require_current=True,
                    probe_fn=lambda *args: mutate(*args, reason=reason),
                )
                self.assertEqual(rc, 3)
                self.assertEqual(decision["current_candidate"]["reason"], reason)
                if reason == "journal_identity_changed":
                    self.db.with_suffix(".prior").replace(self.db)

    def test_receipt_rewrite_does_not_rebind_a_handoff(self):
        self.journal()
        journal = InitiativeJournal(self.db)
        self.addCleanup(journal.close)
        journal.db.execute("UPDATE evidence SET receipt_json=replace(receipt_json, ?, ?) WHERE obligation_id=?",
                           (self.candidate, self.story, "OB-F-save-save-int"))
        decision, rc = evaluate_initiative_gate(journal, scope="pre-merge", require_current=True)
        self.assertEqual(rc, 3)
        self.assertEqual(decision["current_candidate"]["reason"], "invalid_candidate_evidence")
