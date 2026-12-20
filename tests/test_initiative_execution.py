"""Tests for Issue #80 profiles, build provenance, two-file execution, and CLI dispatch."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from manager_sensei.core import Journal, MAX_ARTIFACTS, MAX_BYTES, Refusal, sha
from manager_sensei.initiative_exec import (
    advance_initiative, pin_child_identity, record_initiative_receipt, verify_child_journal,
)
from manager_sensei.initiative_profiles import (
    BROWSER_QA_PROFILE, CONTAINER_QA_PROFILE, REQUIREMENT_CODE_PROFILE,
    admit_requirement_code, qualify_qa_adapter, validate_evidence_bounds,
    verify_build_provenance, verify_requirement_code_freeze,
)
from manager_sensei.initiative_schema import INITIATIVE_DISABLED_ENV, KNOWN_INITIATIVE_PROFILES
from manager_sensei.initiative_store import InitiativeJournal, journal_user_version

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "examples" / "initiative"
COMMIT_O = "2222222222222222222222222222222222222222"
COMMIT_A, COMMIT_B, COMMIT_LANDED = "a" * 40, "b" * 40, "c" * 40


def _admit_notes(db_path: Path) -> tuple[InitiativeJournal, dict, str]:
    plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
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
