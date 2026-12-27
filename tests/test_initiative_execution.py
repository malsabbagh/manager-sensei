"""Tests for Issue #80 profiles, build provenance, two-file execution, and CLI dispatch."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from initiative_fixtures import BASE_COMMIT as COMMIT_O, CANDIDATE_COMMIT, INDEPENDENT_COMMIT, plan_with_git_source
from manager_sensei.core import Journal, MAX_ARTIFACTS, MAX_BYTES, Refusal, sha
from manager_sensei.initiative_exec import (
    advance_initiative, pin_child_identity, record_initiative_receipt, verify_child_journal,
)
from manager_sensei.initiative_plan import derive_story_native_plan
from manager_sensei.initiative_profiles import (
    BROWSER_QA_PROFILE, CONTAINER_QA_PROFILE, REQUIREMENT_CODE_PROFILE,
    admit_requirement_code, qualify_qa_adapter, validate_evidence_bounds,
    verify_build_provenance, verify_requirement_code_freeze,
)
from manager_sensei.initiative_schema import INITIATIVE_DISABLED_ENV, KNOWN_INITIATIVE_PROFILES
from manager_sensei.initiative_store import InitiativeJournal, journal_user_version

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "examples" / "initiative"
COMMIT_A, COMMIT_B, COMMIT_LANDED = "a" * 40, "b" * 40, "c" * 40


def _admit_notes(db_path: Path) -> tuple[InitiativeJournal, dict, str]:
    plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
    plan = plan_with_git_source(plan, db_path.parent / "checkout")
    j = InitiativeJournal(db_path, create=True)
    adm = j.admit(plan, "cmd-admit", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
    return j, plan, adm["effective_plan_digest"]


def _rcpt(role: str, hid: str, *, ob: str | None = None, story: str | None = None,
          base: str = COMMIT_O, outcome: str = "passed", purpose: str | None = None,
          gate_stage: str | None = None, extra: dict | None = None) -> dict:
    data: dict = {
        "schema": "sensei.manager.initiative.receipt/1.0", "handoff_id": hid, "role": role,
        "obligation_id": ob, "story_id": story, "subject": {"base_commit": base, "story_id": story},
        "outcome": outcome,
        "artifacts": [{"kind": "native_receipt", "sha256": sha({"h": hid, "ob": ob}), "bytes": 32}],
    }
    if purpose:
        data["purpose"] = purpose
    if gate_stage:
        data["gate_stage"] = gate_stage
    if extra:
        data.update(extra)
    return data


def _run_cli(*args: str, env_extra: dict[str, str] | None = None) -> tuple[int, dict]:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run([sys.executable, "-m", "manager_sensei", *args],
                          cwd=str(REPO_ROOT), capture_output=True, text=True, env=env, timeout=30)
    return proc.returncode, json.loads(proc.stdout)


def _complete_baseline_and_approve(j: InitiativeJournal, eff: str) -> int:
    adv = advance_initiative(j, command_id="cmd-base-adv", expected_seq=1, handoff_id="H-base", step="baseline")
    rec = record_initiative_receipt(
        j, command_id="cmd-base-rec", expected_seq=adv["seq"], handoff_id="H-base",
        receipt=_rcpt("qa", "H-base", ob="OB-baseline", purpose="qualify_route", gate_stage="baseline"),
    )
    seq = rec["seq"]
    bsha = rec["receipt_sha256"]
    seq = j.approve("cmd-app-base", seq, "baseline", "auth:base:1", "product-owner", eff, baseline_digest=bsha)["seq"]
    for kind in ("behavior", "implementation"):
        seq = j.approve(f"cmd-app-{kind}", seq, kind, f"auth:{kind}:1", "product-owner", eff,
                        baseline_digest=bsha, allow_deterministic_derivation=True)["seq"]
    return seq


class InitiativeProfileAndProvenanceTests(unittest.TestCase):
    def test_requirement_code_admission_and_freeze(self):
        source = {"repository": "synthetic/notes", "base_commit": COMMIT_O}
        task = {"task_id": "S1", "write_paths": ["src/storage"]}
        settings = {
            "state_dir": "/tmp/code-state", "run_id": "run-1",
            "request": {"repository": "synthetic/notes", "base_commit": COMMIT_O, "writable_paths": ["src/storage"]},
        }
        adm = admit_requirement_code(task, settings, source)
        self.assertFalse(adm["preselected_hashes"])
        with self.assertRaises(Refusal):
            admit_requirement_code(task, dict(settings, expectations=[{"path": "src/storage/a.py", "sha256": "1" * 64}]), source)

        cand = {"repository": "synthetic/notes", "base_commit": COMMIT_O, "commit": COMMIT_A, "tree": "3" * 40}
        ok = verify_requirement_code_freeze(
            {"candidate": cand, "proposal_sha256": "1" * 64, "diff_sha256": "2" * 64,
             "publication": None, "observed_postimages": {"src/storage/store.py": "4" * 64}},
            task, source,
        )
        self.assertTrue(ok["verified"], ok["reasons"])
        coll = verify_requirement_code_freeze(
            {"candidate": cand, "proposal_sha256": "1" * 64, "diff_sha256": "1" * 64,
             "publication": None, "observed_postimages": {"src/storage/store.py": "4" * 64}},
            task, source,
        )
        self.assertFalse(coll["verified"])
        pub = verify_requirement_code_freeze(
            {"candidate": cand, "proposal_sha256": "1" * 64, "diff_sha256": "2" * 64,
             "publication": {"pr": 12}, "observed_postimages": {"src/storage/store.py": "4" * 64}},
            task, source,
        )
        self.assertFalse(pub["verified"])

    def test_qa_adapter_qualification_and_evidence_bounds(self):
        b_ok = qualify_qa_adapter(BROWSER_QA_PROFILE, capabilities={"browser_runtime", "dom_capture", "receipt_export"})
        self.assertTrue(b_ok["qualified"])
        self.assertEqual(b_ok["missing_capabilities"], [])
        c_ok = qualify_qa_adapter(CONTAINER_QA_PROFILE, capabilities={"container_runtime", "isolated_network", "receipt_export"})
        self.assertTrue(c_ok["qualified"])
        miss = qualify_qa_adapter(BROWSER_QA_PROFILE, capabilities=set())
        self.assertFalse(miss["qualified"])
        self.assertTrue(miss["missing_capabilities"] and miss["hold_reason"])

        ok_bounds = validate_evidence_bounds({"artifacts": [{"kind": "a", "bytes": 64, "sha256": "a" * 64}]})
        self.assertEqual(ok_bounds["mandatory_count"], 1)
        with self.assertRaises(Refusal):
            validate_evidence_bounds({"artifacts": [{"kind": "big", "bytes": MAX_BYTES + 1, "sha256": "b" * 64}]})
        with self.assertRaises(Refusal):
            validate_evidence_bounds({"artifacts": [
                {"kind": f"art-{i}", "bytes": 8, "sha256": f"{i:064x}"} for i in range(MAX_ARTIFACTS + 1)]})

    def test_build_provenance_three_lineage_states(self):
        art = "d" * 64
        full_build = {
            "source_commit": COMMIT_LANDED, "tree": "3" * 40, "recipe": "Dockerfile",
            "material_inputs": ["src/app.py"], "builder": "buildx", "platform": "linux/amd64",
            "operation_id": "build-rel-1", "stage": "release", "output_sha256": art,
            "representation": "oci-image", "digest_scope": "manifest", "provenance_verified": True,
        }
        qa_pass = {
            "observed_artifact_sha256": art, "representation": "oci-image", "digest_scope": "manifest",
            "behavioral_outcome": "passed", "instance_id": "app-1", "datastore_id": "db-1",
        }
        v = verify_build_provenance(full_build, qa_pass, expected_commit=COMMIT_LANDED, expected_stage="release")
        self.assertTrue(v["artifact_match"])
        self.assertEqual(v["lineage_status"], "verified")
        self.assertTrue(v["source_qualified"])

        unv = verify_build_provenance(dict(full_build, provenance_verified=False), qa_pass)
        self.assertTrue(unv["artifact_match"])
        self.assertEqual(unv["lineage_status"], "unverified")
        self.assertFalse(unv["source_qualified"])
        self.assertEqual(unv["behavioral_outcome"], "passed")

        mis = verify_build_provenance(
            dict(full_build, source_commit=COMMIT_B),
            dict(qa_pass, behavioral_outcome="failed"),
            expected_commit=COMMIT_LANDED,
        )
        self.assertTrue(mis["artifact_match"])
        self.assertEqual(mis["lineage_status"], "mismatch")
        self.assertEqual(mis["behavioral_outcome"], "failed")


class InitiativeExecutionFlowTests(unittest.TestCase):
    def test_legacy_handoff_uses_issuing_revision_not_later_limits(self):
        from manager_sensei.core import canonical
        from manager_sensei.initiative_exec import _append_event, _bump_seq
        from manager_sensei.initiative_schema import with_computed_digests

        # Model an imported legacy journal. The current supersede command
        # cannot edit artifact limits or supersede a running handoff.
        def append_legacy_revision(journal, revision, size, count):
            with journal._write_transaction():
                plan, meta = journal._active_plan_locked()
                parent = meta["active_revision_digest"]
                plan.update(plan_revision=revision, parent_revision_digest=parent)
                plan["limits"].update(artifact_bytes=size, artifacts_per_receipt=count)
                seq, ts = _bump_seq(journal)
                plan["history"]["recorded_at"] = ts
                saved = with_computed_digests(plan)
                eff, rev = saved["history"]["effective_plan_digest"], saved["history"]["revision_digest"]
                journal.db.execute("INSERT INTO plan_revision VALUES (?, ?, ?, ?, ?, ?)",
                                   (revision, parent, eff, rev, canonical(saved).decode(), ts))
                journal.db.execute("UPDATE initiative_meta SET active_revision=?, active_effective_digest=?, "
                                   "active_revision_digest=? WHERE id=1", (revision, eff, rev))
                _append_event(journal, seq, f"legacy-{revision}", "initiative.supersede.v1",
                              {"plan_revision": revision, "effective_plan_digest": eff, "revision_digest": rev}, ts)
                return seq

        with TemporaryDirectory() as tmp, closing(InitiativeJournal(Path(tmp) / "j.db", create=True)) as j:
            plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
            plan["limits"].update(artifact_bytes=24, artifacts_per_receipt=1)
            plan = plan_with_git_source(plan, Path(tmp) / "checkout")
            j.admit(plan, "cmd-admit", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
            seq = append_legacy_revision(j, 2, 32, 2)
            advance_initiative(j, command_id="adv", expected_seq=seq, handoff_id="H-base", step="baseline")
            legacy = json.loads(j.db.execute("SELECT request_json FROM handoff WHERE handoff_id='H-base'").fetchone()[0])
            self.assertEqual(legacy.pop("plan_revision"), 2)
            j.db.execute("UPDATE handoff SET request_json=?, request_digest=? WHERE handoff_id='H-base'",
                         (canonical(legacy).decode(), sha(legacy)))
            seq = append_legacy_revision(j, 3, 16, 1)
            self.assertEqual([j.get_revision(i)["limits"]["artifact_bytes"] for i in (1, 2, 3)], [24, 32, 16])
            self.assertEqual(j.active_plan()[0]["plan_revision"], 3)
            receipt = _rcpt("qa", "H-base", ob="OB-baseline", purpose="qualify_route", gate_stage="baseline")
            receipt["artifacts"].append({"kind": "details", "bytes": 16, "sha256": "f" * 64})
            receipt["artifacts"][0]["bytes"] = 33
            with self.assertRaises(Refusal) as caught:
                record_initiative_receipt(j, command_id="too-large", expected_seq=seq,
                                          handoff_id="H-base", receipt=receipt)
            self.assertEqual(caught.exception.code, "evidence_bound_exceeded")
            receipt["artifacts"][0]["bytes"] = 32
            saved = record_initiative_receipt(j, command_id="fits-issuing-plan", expected_seq=seq,
                                              handoff_id="H-base", receipt=receipt)
            self.assertEqual(saved["receipt_sha256"], sha(receipt))

    def test_receipt_honors_authored_artifact_bounds_before_promotion(self):
        with TemporaryDirectory() as tmp, closing(InitiativeJournal(Path(tmp) / "j.db", create=True)) as j:
            plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
            plan["limits"].update(artifact_bytes=32, artifacts_per_receipt=1)
            plan = plan_with_git_source(plan, Path(tmp) / "checkout")
            j.admit(plan, "cmd-admit", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
            adv = advance_initiative(j, command_id="adv", expected_seq=1, handoff_id="H-base", step="baseline")
            receipt = _rcpt("qa", "H-base", ob="OB-baseline", purpose="qualify_route", gate_stage="baseline")
            artifact = receipt["artifacts"][0]
            for artifacts in ([dict(artifact, bytes=33)], [artifact, artifact]):
                with self.subTest(artifacts=artifacts), self.assertRaises(Refusal) as caught:
                    record_initiative_receipt(j, command_id="rec", expected_seq=adv["seq"],
                                              handoff_id="H-base", receipt=dict(receipt, artifacts=artifacts))
                self.assertEqual(caught.exception.code, "evidence_bound_exceeded")
            # Leave one slot free to isolate the optional capture byte boundary.
            for size, dropped in ((32, []), (33, ["preview"])):
                preview = dict(artifact, kind="preview", bytes=size)
                bounds = validate_evidence_bounds(
                    dict(receipt, optional_captures=[preview]),
                    limits=dict(plan["limits"], artifacts_per_receipt=2),
                )
                self.assertEqual(bounds["dropped_optional"], dropped)
            preview = dict(artifact, kind="preview", bytes=32)
            optional = [dict(preview, kind="too_big", bytes=33), preview, dict(preview, kind="overflow")]
            bounds = validate_evidence_bounds(
                dict(receipt, optional_captures=optional), limits=dict(plan["limits"], artifacts_per_receipt=2),
            )
            self.assertEqual(bounds["dropped_optional"], ["too_big", "overflow"])
            self.assertEqual(bounds["optional_captures"], [preview])
            self.assertEqual(bounds["optional_count"], 1)
            receipt["optional_captures"] = [preview]
            accepted = record_initiative_receipt(j, command_id="rec", expected_seq=adv["seq"],
                                                 handoff_id="H-base", receipt=receipt)
            self.assertEqual(accepted["dropped_optional"], ["preview"])
            self.assertEqual(accepted["outcome"], "passed")

    def test_explicit_child_approval_requires_the_override_commit(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "initiative.sqlite"
            j, plan, eff = _admit_notes(db_path)
            with closing(j):
                missing_base = "f" * 40
                seq = _complete_baseline_and_approve(j, eff)
                digest = derive_story_native_plan(plan, "S1", missing_base)["child_behavior_digest"]
                for kind in ("child_behavior", "child_implementation"):
                    seq = j.approve(
                        f"approve-{kind}", seq, kind, f"auth:{kind}", "product-owner", digest,
                        story_id="S1", resolved_base_commit=missing_base,
                    )["seq"]
                with self.assertRaises(Refusal) as ctx:
                    advance_initiative(j, command_id="advance-override", expected_seq=seq, handoff_id="H-override",
                                       step="story", story_id="S1", resolved_base_commit=missing_base)
                self.assertEqual(ctx.exception.code, "unverified_source_commit")
                self.assertEqual(j.status_summary()["journal_sequence"], seq)
                self.assertFalse((db_path.parent / "children").exists())

    def test_first_story_at_an_override_requires_both_child_decisions(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "initiative.sqlite"
            j, plan, eff = _admit_notes(db_path)
            try:
                seq = _complete_baseline_and_approve(j, eff)
                digest = derive_story_native_plan(plan, "S1", INDEPENDENT_COMMIT)["child_behavior_digest"]

                def advance() -> tuple[int, dict]:
                    return _run_cli(
                        "initiative", "advance", "--db", str(db_path), "--command-id", "cmd-override",
                        "--expected-seq", str(seq), "--handoff-id", "H-override", "--step", "story",
                        "--story-id", "S1", "--resolved-base-commit", INDEPENDENT_COMMIT,
                    )

                for kind in ("child_behavior", "child_implementation"):
                    rc, result = advance()
                    self.assertEqual((rc, result["error"]["code"]), (3, "missing_child_approval"))
                    self.assertEqual(j.status_summary()["journal_sequence"], seq)
                    self.assertFalse((db_path.parent / "children").exists())
                    rc, result = _run_cli(
                        "initiative", "approve", "--db", str(db_path), "--command-id", f"cmd-{kind}",
                        "--expected-seq", str(seq), "--kind", kind, "--authority-ref", f"auth:{kind}",
                        "--owner", "product-owner", "--digest", digest, "--story-id", "S1",
                        "--resolved-base-commit", INDEPENDENT_COMMIT,
                    )
                    self.assertEqual(rc, 0, result)
                    seq = result["data"]["seq"]

                rc, result = advance()
                self.assertEqual(rc, 0, result)
                binding = result["data"]["child_binding"]
                self.assertEqual(binding["resolved_base_commit"], INDEPENDENT_COMMIT)
                child = Journal(Path(binding["path"]))
                try:
                    native, _ = child._workflow()
                    self.assertEqual(native["source"]["base_commit"], INDEPENDENT_COMMIT)
                    self.assertEqual(native["approvals"]["behavior"]["authority_ref"], "auth:child_behavior")
                    self.assertEqual(native["approvals"]["implementation"]["authority_ref"], "auth:child_implementation")
                finally:
                    child.close()
            finally:
                j.close()

    def test_full_two_file_flow_baseline_to_release(self):
        with TemporaryDirectory() as tmp:
            j, plan, eff = _admit_notes(Path(tmp) / "initiative.sqlite")
            try:
                # Baseline pre-approval runs and does NOT grant authority.
                adv_b = advance_initiative(j, command_id="cmd-b-adv", expected_seq=1, handoff_id="H-base", step="baseline")
                rec_b = record_initiative_receipt(
                    j, command_id="cmd-b-rec", expected_seq=adv_b["seq"], handoff_id="H-base",
                    receipt=_rcpt("qa", "H-base", ob="OB-baseline", purpose="qualify_route", gate_stage="baseline"),
                )
                seq = rec_b["seq"]
                self.assertEqual(j.status_summary()["state"], "awaiting_approval")

                # RS-7569DF: mismatched baseline_digest rejected against recorded baseline evidence.
                with self.assertRaises(Refusal) as ctx:
                    j.approve("cmd-unver-b", seq, "behavior", "auth:bad", "product-owner", eff, baseline_digest="9" * 64)
                self.assertEqual(ctx.exception.code, "stale_approval")

                bsha = rec_b["receipt_sha256"]
                seq = j.approve("cmd-app-base", seq, "baseline", "auth:base:1", "product-owner", eff, baseline_digest=bsha)["seq"]
                for kind in ("behavior", "implementation"):
                    seq = j.approve(f"cmd-app-{kind}", seq, kind, f"auth:{kind}:1", "product-owner", eff,
                                    baseline_digest=bsha, allow_deterministic_derivation=True)["seq"]

                # S1 child journal created with v1 schema.
                s1 = advance_initiative(j, command_id="cmd-s1", expected_seq=seq, handoff_id="H-s1",
                                        step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                child_p = Path(s1["child_binding"]["path"])
                self.assertEqual(journal_user_version(child_p), 1)
                self.assertTrue(verify_child_journal(s1["child_binding"])["verified"])
                seq = record_initiative_receipt(
                    j, command_id="cmd-s1-rec", expected_seq=s1["seq"], handoff_id="H-s1",
                    receipt=_rcpt("code", "H-s1", story="S1", purpose="propose_patch"),
                )["seq"]
                for ob in plan["obligations"]:
                    if ob["owning_scope"] == "S1":
                        a = advance_initiative(j, command_id=f"adv-{ob['obligation_id']}", expected_seq=seq,
                                               handoff_id=f"H-{ob['obligation_id']}", step="obligation",
                                               obligation_id=ob["obligation_id"], resolved_base_commit=COMMIT_O)
                        seq = record_initiative_receipt(
                            j, command_id=f"rec-{ob['obligation_id']}", expected_seq=a["seq"],
                            handoff_id=f"H-{ob['obligation_id']}",
                            receipt=_rcpt(ob["role"], f"H-{ob['obligation_id']}", ob=ob["obligation_id"],
                                          story="S1", purpose=ob["purpose"], gate_stage=ob["gate_stage"]),
                        )["seq"]
            finally:
                j.close()

    def test_tampered_and_forged_receipt_refusals(self):
        with TemporaryDirectory() as tmp:
            j, _plan, eff = _admit_notes(Path(tmp) / "initiative.sqlite")
            try:
                seq = _complete_baseline_and_approve(j, eff)
                s1 = advance_initiative(j, command_id="cmd-s1-tamper", expected_seq=seq, handoff_id="H-s1-t",
                                        step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                with self.assertRaises(Refusal) as ctx:
                    record_initiative_receipt(
                        j, command_id="cmd-s1-wrong-base", expected_seq=s1["seq"], handoff_id="H-s1-t",
                        receipt=_rcpt("code", "H-s1-t", story="S1", purpose="propose_patch", base=INDEPENDENT_COMMIT,
                                      extra={"candidate_commit": CANDIDATE_COMMIT}),
                    )
                self.assertEqual(ctx.exception.code, "receipt_mismatch")
                seq = record_initiative_receipt(
                    j, command_id="cmd-s1-t-rec", expected_seq=s1["seq"], handoff_id="H-s1-t",
                    receipt=_rcpt("code", "H-s1-t", story="S1", purpose="propose_patch"),
                )["seq"]
                a = advance_initiative(j, command_id="cmd-s1-rev", expected_seq=seq, handoff_id="H-s1-rev",
                                       step="obligation", obligation_id="OB-S1-review", resolved_base_commit=COMMIT_O)
                for bad in (
                    _rcpt("qa", "H-s1-rev", ob="OB-S1-review", purpose="review_candidate"),
                    _rcpt("review", "H-s1-rev", ob="OB-S1-review", story="S2", purpose="review_candidate"),
                    _rcpt("review", "H-s1-rev", ob="OB-S1-review", base="f" * 40, purpose="review_candidate"),
                ):
                    with self.assertRaises(Refusal) as ctx:
                        record_initiative_receipt(j, command_id=f"cmd-bad-{sha(bad)[:8]}", expected_seq=a["seq"],
                                                  handoff_id="H-s1-rev", receipt=bad)
                    self.assertEqual(ctx.exception.exit_code, 3)
            finally:
                j.close()

    def test_symlink_replacement_writer_lock_rollback_and_v2_cli(self):
        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            db_path = t / "initiative.sqlite"
            j, _plan, eff = _admit_notes(db_path)
            try:
                seq = _complete_baseline_and_approve(j, eff)
                s1 = advance_initiative(j, command_id="cmd-s1", expected_seq=seq, handoff_id="H-s1",
                                        step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                seq = s1["seq"]
                # Single active Code writer lock.
                with self.assertRaises(Refusal) as ctx:
                    advance_initiative(j, command_id="cmd-s1-dup", expected_seq=seq, handoff_id="H-s1-dup",
                                       step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                self.assertEqual(ctx.exception.code, "writer_busy")

                # Symlink refusal.
                link = t / "child-link.sqlite"
                link.symlink_to(s1["child_binding"]["path"])
                with self.assertRaises(Refusal) as ctx2:
                    pin_child_identity(link)
                self.assertEqual(ctx2.exception.code, "unsafe_path")

                # Byte-identical replacement copy rejected via inode mismatch.
                copy_file = t / "replacement.sqlite"
                copy_file.write_bytes(Path(s1["child_binding"]["path"]).read_bytes())
                tampered = dict(s1["child_binding"], path=str(copy_file))
                with self.assertRaises(Refusal) as ctx3:
                    verify_child_journal(tampered)
                self.assertEqual(ctx3.exception.code, "child_identity_mismatch")

                # Rollback kill switch blocks fresh advance while preserving readback.
                with mock.patch.dict(os.environ, {INITIATIVE_DISABLED_ENV: "1"}):
                    with self.assertRaises(Refusal) as ctx4:
                        advance_initiative(j, command_id="cmd-dis", expected_seq=seq, handoff_id="H-dis",
                                           step="obligation", obligation_id="OB-S1-review")
                    self.assertEqual(ctx4.exception.code, "initiative_disabled")
                    self.assertEqual(j.status_summary()["journal_sequence"], seq)
            finally:
                j.close()

            # Direct core.Journal(v2) STILL raises unsupported_journal (exit 3).
            with self.assertRaises(Refusal) as ctx5:
                Journal(db_path)
            self.assertEqual((ctx5.exception.code, ctx5.exception.exit_code), ("unsupported_journal", 3))

            # Top-level read-only CLI version dispatch works on v2.
            for sub in ("events", "report"):
                rc, payload = _run_cli(sub, "--db", str(db_path))
                self.assertEqual(rc, 0, payload)
                self.assertEqual(payload["data"]["history_mode"], "retained_readback")

    def test_predecessor_receipt_cli_and_code_selection(self):
        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            db_path = t / "initiative.sqlite"
            j, plan, eff = _admit_notes(db_path)
            try:
                seq = _complete_baseline_and_approve(j, eff)
                s1 = advance_initiative(j, command_id="cmd-s1-code", expected_seq=seq, handoff_id="H-s1-code",
                                        step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                seq = record_initiative_receipt(
                    j, command_id="cmd-s1-code-rec", expected_seq=s1["seq"], handoff_id="H-s1-code",
                    # Canonical receipt carrying outcome='passed' without redundant state/effects keys.
                    receipt=_rcpt("code", "H-s1-code", story="S1", purpose="propose_patch",
                                  extra={"candidate_commit": CANDIDATE_COMMIT}),
                )["seq"]
                # Later QA/review/continuity receipts on S1 must not shadow S1's code receipt.
                for ob in plan["obligations"]:
                    if ob["owning_scope"] == "S1":
                        a = advance_initiative(j, command_id=f"adv-p-{ob['obligation_id']}", expected_seq=seq,
                                               handoff_id=f"H-p-{ob['obligation_id']}", step="obligation",
                                               obligation_id=ob["obligation_id"], resolved_base_commit=COMMIT_O)
                        seq = record_initiative_receipt(
                            j, command_id=f"rec-p-{ob['obligation_id']}", expected_seq=a["seq"],
                            handoff_id=f"H-p-{ob['obligation_id']}",
                            receipt=_rcpt(ob["role"], f"H-p-{ob['obligation_id']}", ob=ob["obligation_id"],
                                          story="S1", purpose=ob["purpose"], gate_stage=ob["gate_stage"]),
                        )["seq"]
                with self.assertRaises(Refusal) as ctx:
                    advance_initiative(j, command_id="cmd-s2-override", expected_seq=seq, handoff_id="H-s2-override",
                                       step="story", story_id="S2", resolved_base_commit=COMMIT_O)
                self.assertEqual(ctx.exception.code, "missing_child_approval")
                self.assertEqual(j.status_summary()["journal_sequence"], seq)
                s2 = advance_initiative(j, command_id="cmd-s2-auto", expected_seq=seq, handoff_id="H-s2-auto",
                                        step="story", story_id="S2", resolved_base_commit=CANDIDATE_COMMIT)
                self.assertEqual(s2["story_id"], "S2")
                self.assertEqual(s2["child_binding"]["resolved_base_commit"], CANDIDATE_COMMIT)
                with closing(Journal(Path(s2["child_binding"]["path"]))) as child:
                    native, _ = child._workflow()
                    for kind in ("behavior", "implementation"):
                        self.assertEqual(native["approvals"][kind]["authority_ref"], f"auth:{kind}:1:derived:S2")
            finally:
                j.close()

            # CLI --predecessor-receipts accepts a dict file and rejects non-dict JSON.
            cli_dir = t / "cli"
            cli_dir.mkdir()
            db_cli = cli_dir / "initiative-cli.sqlite"
            j2, _plan2, eff2 = _admit_notes(db_cli)
            try:
                seq2 = _complete_baseline_and_approve(j2, eff2)
                s1c = advance_initiative(j2, command_id="cmd-s1c", expected_seq=seq2, handoff_id="H-s1c",
                                         step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                seq2 = record_initiative_receipt(
                    j2, command_id="cmd-s1c-rec", expected_seq=s1c["seq"], handoff_id="H-s1c",
                    receipt=_rcpt("code", "H-s1c", story="S1", purpose="propose_patch",
                                  extra={"outputs": {"storage-schema-v1": {"commit": CANDIDATE_COMMIT}}}),
                )["seq"]
            finally:
                j2.close()

            bad_preds = t / "bad-preds.json"
            bad_preds.write_text(json.dumps(["S1"]), encoding="utf-8")
            rc_bad, payload_bad = _run_cli(
                "initiative", "advance", "--db", str(db_cli), "--command-id", "cmd-s2-bad",
                "--expected-seq", str(seq2), "--handoff-id", "H-s2-bad", "--step", "story",
                "--story-id", "S2", "--resolved-base-commit", CANDIDATE_COMMIT,
                "--predecessor-receipts", str(bad_preds),
            )
            self.assertEqual(rc_bad, 2, payload_bad)
            self.assertEqual(payload_bad["error"]["code"], "invalid_contract")

            preds = t / "preds.json"
            preds.write_text(json.dumps({"S1": {"state": "passed", "effects": "confirmed"}}), encoding="utf-8")
            rc_ok, payload_ok = _run_cli(
                "initiative", "advance", "--db", str(db_cli), "--command-id", "cmd-s2-cli",
                "--expected-seq", str(seq2), "--handoff-id", "H-s2-cli", "--step", "story",
                "--story-id", "S2", "--resolved-base-commit", CANDIDATE_COMMIT,
                "--predecessor-receipts", str(preds),
            )
            self.assertEqual(rc_ok, 0, payload_ok)
            self.assertEqual(payload_ok["data"]["story_id"], "S2")

    def test_successor_requires_a_qualified_retained_candidate(self):
        cases = (
            ({}, CANDIDATE_COMMIT, "missing_predecessor_output"),
            ({"candidate_commit": CANDIDATE_COMMIT, "partial": True}, CANDIDATE_COMMIT, "missing_predecessor_output"),
            ({"candidate_commit": CANDIDATE_COMMIT, "effects": "unknown"}, CANDIDATE_COMMIT, "missing_predecessor_output"),
            ({"outputs": {"storage-schema-v1": {"commit": CANDIDATE_COMMIT, "outcome": "failed"}}},
             CANDIDATE_COMMIT, "missing_predecessor_output"),
            ({"candidate_commit": INDEPENDENT_COMMIT}, INDEPENDENT_COMMIT, "unverified_source_commit"),
        )
        for output, base, reason in cases:
            with self.subTest(output=output), TemporaryDirectory() as tmp:
                j, _plan, eff = _admit_notes(Path(tmp) / "initiative.sqlite")
                try:
                    seq = _complete_baseline_and_approve(j, eff)
                    first = advance_initiative(j, command_id="advance-first", expected_seq=seq, handoff_id="H-first",
                                               step="story", story_id="S1")
                    seq = record_initiative_receipt(
                        j, command_id="record-first", expected_seq=first["seq"], handoff_id="H-first",
                        receipt=_rcpt("code", "H-first", story="S1", purpose="propose_patch", extra=output),
                    )["seq"]
                    with self.assertRaises(Refusal) as ctx:
                        advance_initiative(
                            j, command_id="advance-second", expected_seq=seq, handoff_id="H-second",
                            step="story", story_id="S2", resolved_base_commit=base,
                            predecessor_receipts={"S1": {"state": "passed", "candidate_commit": base}},
                        )
                    self.assertEqual(ctx.exception.code, reason)
                    self.assertEqual(j.status_summary()["journal_sequence"], seq)
                    self.assertFalse((Path(tmp) / "children" / "S2.rev1.sqlite").exists())
                finally:
                    j.close()

    def test_gate_stage_mismatch_refused_in_record(self):
        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            db_path = t / "initiative.sqlite"
            j, plan, eff = _admit_notes(db_path)
            try:
                seq = _complete_baseline_and_approve(j, eff)
                s1 = advance_initiative(j, command_id="cmd-s1-gs", expected_seq=seq, handoff_id="H-s1-gs",
                                        step="story", story_id="S1", resolved_base_commit=COMMIT_O)
                seq = record_initiative_receipt(
                    j, command_id="cmd-s1-gs-rec", expected_seq=s1["seq"], handoff_id="H-s1-gs",
                    receipt=_rcpt("code", "H-s1-gs", story="S1", purpose="propose_patch",
                                  extra={"candidate_commit": COMMIT_O}),
                )["seq"]
                a_rev = advance_initiative(j, command_id="cmd-rev-gs", expected_seq=seq, handoff_id="H-rev-gs",
                                           step="obligation", obligation_id="OB-S1-review", resolved_base_commit=COMMIT_O)
                seq = a_rev["seq"]
            finally:
                j.close()

            bad_rcpt = t / "bad-stage.json"
            bad_rcpt.write_text(json.dumps(
                _rcpt("review", "H-rev-gs", ob="OB-S1-review", story="S1",
                      purpose="review_candidate", gate_stage="release")
            ), encoding="utf-8")
            rc_bad, payload_bad = _run_cli(
                "initiative", "record", "--db", str(db_path), "--command-id", "cmd-rev-gs-bad",
                "--expected-seq", str(seq), "--handoff-id", "H-rev-gs", "--receipt", str(bad_rcpt),
            )
            self.assertEqual(rc_bad, 3, payload_bad)
            self.assertEqual(payload_bad["error"]["code"], "receipt_mismatch")

            # Omitting gate_stage remains allowed.
            ok_rcpt = t / "ok-stage.json"
            ok_rcpt.write_text(json.dumps(
                _rcpt("review", "H-rev-gs", ob="OB-S1-review", story="S1",
                      purpose="review_candidate", gate_stage=None)
            ), encoding="utf-8")
            rc_ok, payload_ok = _run_cli(
                "initiative", "record", "--db", str(db_path), "--command-id", "cmd-rev-gs-ok",
                "--expected-seq", str(seq), "--handoff-id", "H-rev-gs", "--receipt", str(ok_rcpt),
            )
            self.assertEqual(rc_ok, 0, payload_ok)

            # Release obligation still refuses copied pre-merge receipt with explicit message.
            j3 = InitiativeJournal(db_path, create=False)
            try:
                seq3 = payload_ok["data"]["seq"]
                for ob in plan["obligations"]:
                    if ob["owning_scope"] == "S1" and ob["obligation_id"] != "OB-S1-review":
                        a = advance_initiative(j3, command_id=f"adv-gs-{ob['obligation_id']}", expected_seq=seq3,
                                               handoff_id=f"H-gs-{ob['obligation_id']}", step="obligation",
                                               obligation_id=ob["obligation_id"], resolved_base_commit=COMMIT_O)
                        seq3 = record_initiative_receipt(
                            j3, command_id=f"rec-gs-{ob['obligation_id']}", expected_seq=a["seq"],
                            handoff_id=f"H-gs-{ob['obligation_id']}",
                            receipt=_rcpt(ob["role"], f"H-gs-{ob['obligation_id']}", ob=ob["obligation_id"],
                                          story="S1", purpose=ob["purpose"], gate_stage=ob["gate_stage"]),
                        )["seq"]
                s2 = advance_initiative(j3, command_id="cmd-s2-gs", expected_seq=seq3, handoff_id="H-s2-gs",
                                        step="story", story_id="S2", resolved_base_commit=COMMIT_O,
                                        predecessor_receipts={"S1": {"state": "passed", "effects": "confirmed"}})
                seq3 = record_initiative_receipt(
                    j3, command_id="cmd-s2-gs-rec", expected_seq=s2["seq"], handoff_id="H-s2-gs",
                    receipt=_rcpt("code", "H-s2-gs", story="S2", purpose="propose_patch"),
                )["seq"]
                for ob in plan["obligations"]:
                    if ob["gate_stage"] in ("story", "integration") and ob["owning_scope"] != "S1":
                        a = advance_initiative(j3, command_id=f"adv-gs-{ob['obligation_id']}", expected_seq=seq3,
                                               handoff_id=f"H-gs-{ob['obligation_id']}", step="obligation",
                                               obligation_id=ob["obligation_id"], resolved_base_commit=COMMIT_O)
                        seq3 = record_initiative_receipt(
                            j3, command_id=f"rec-gs-{ob['obligation_id']}", expected_seq=a["seq"],
                            handoff_id=f"H-gs-{ob['obligation_id']}",
                            receipt=_rcpt(
                                ob["role"], f"H-gs-{ob['obligation_id']}", ob=ob["obligation_id"],
                                story=ob["owning_scope"] if ob["owning_scope"].startswith("S") else None,
                                purpose=ob["purpose"], gate_stage=ob["gate_stage"],
                            ),
                        )["seq"]
                rel_ob = next(o for o in plan["obligations"] if o["gate_stage"] == "release")
                a_rel = advance_initiative(j3, command_id="cmd-rel-gs", expected_seq=seq3, handoff_id="H-rel-gs",
                                           step="obligation", obligation_id=rel_ob["obligation_id"],
                                           resolved_base_commit=COMMIT_O)
                with self.assertRaises(Refusal) as ctx:
                    record_initiative_receipt(
                        j3, command_id="cmd-rel-gs-bad", expected_seq=a_rel["seq"], handoff_id="H-rel-gs",
                        receipt=_rcpt(rel_ob["role"], "H-rel-gs", ob=rel_ob["obligation_id"],
                                      purpose=rel_ob["purpose"], gate_stage="pre-merge"),
                    )
                self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("receipt_mismatch", 3))
                self.assertIn("Copied pre-merge receipt cannot satisfy release.", ctx.exception.message)
            finally:
                j3.close()
