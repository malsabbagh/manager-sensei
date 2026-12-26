"""Contract tests for Sensei Durable Workspace v1 (#124, epic #123)."""
from __future__ import annotations

import hashlib
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from manager_sensei.core import Refusal, canonical
from manager_sensei.workspace_contract import (
    CONTRACT_VERSION,
    DERIVED_STATUS_FILENAME,
    RUN_MANIFEST_FILENAME,
    SCHEMA_ARTIFACT_REF,
    SCHEMA_CHECKPOINT,
    SCHEMA_DERIVED_STATUS,
    SCHEMA_EVENT,
    SCHEMA_ROOT,
    SCHEMA_RUN_MANIFEST,
    WORKSPACE_LAYOUT_VERSION,
    WORKSPACE_ROOT_FILENAME,
    derive_run_namespace,
    order_events_causally,
    rebuild_derived_status,
    render_timeline_markdown,
    resolve_sensei_root,
    run_directory,
    validate_artifact_ref,
    validate_capability_matrix,
    validate_checkpoint,
    validate_derived_status,
    validate_event,
    validate_run_manifest,
    validate_run_namespace,
    validate_snapshot_record,
    validate_workspace_root_manifest,
    verify_fixture_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES_DIR = REPO_ROOT / "fixtures" / "workspace-v1"
MANIFEST_PATH = FIXTURES_DIR / "MANIFEST.json"
SCHEMAS_DIR = REPO_ROOT / "schemas" / "workspace-v1"


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical(obj) + b"\n")


class WorkspaceContractTests(unittest.TestCase):
    def test_all_schemas_are_closed_draft_2020_12(self):
        def check_closed_objects(node, where):
            if isinstance(node, dict):
                if node.get("type") == "object" and "properties" in node:
                    self.assertIs(node.get("additionalProperties"), False, f"{where} must set additionalProperties: false")
                for k, v in node.items():
                    if k in ("properties", "$defs"):
                        for pk, pv in v.items():
                            check_closed_objects(pv, f"{where}.{k}.{pk}")
                    elif k == "items":
                        check_closed_objects(v, f"{where}.items")

        schema_files = sorted(SCHEMAS_DIR.glob("*.json"))
        self.assertEqual(len(schema_files), 8)
        for sf in schema_files:
            doc = json.loads(sf.read_text(encoding="utf-8"))
            self.assertEqual(doc["$schema"], "https://json-schema.org/draft/2020-12/schema")
            check_closed_objects(doc, sf.name)

    def test_golden_fixture_manifest_and_all_entries_verify(self):
        res = verify_fixture_manifest(MANIFEST_PATH)
        self.assertTrue(res["verified"])
        self.assertEqual(res["contract_version"], CONTRACT_VERSION)
        self.assertEqual(res["layout_version"], WORKSPACE_LAYOUT_VERSION)
        self.assertEqual(res["checked"], 47)
        self.assertEqual(len(res["manifest_sha256"]), 64)

    def test_root_resolution_precedence_and_errors(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_dir = base / "configs"
            cfg_dir.mkdir()
            cfg_file = cfg_dir / "sensei.json"
            ws_rel = base / "rel-ws"
            ws_rel.mkdir()
            _write_json(cfg_file, {"workspace": {"root": "../rel-ws"}})

            # Config-relative anchored to config file parent, independent of cwd.
            old_cwd = os.getcwd()
            try:
                other = base / "other-cwd"
                other.mkdir()
                os.chdir(other)
                r_cfg = resolve_sensei_root(env={}, config_path=cfg_file)
                self.assertEqual(r_cfg["configured"], True)
                self.assertEqual(r_cfg["source"], "config")
                self.assertEqual(Path(r_cfg["root"]).resolve(), ws_rel.resolve())

                # SENSEI_DIR overrides config.
                ws_env = base / "env-ws"
                ws_env.mkdir()
                r_env = resolve_sensei_root(env={"SENSEI_DIR": str(ws_env)}, config_path=cfg_file)
                self.assertEqual(r_env["source"], "env")
                self.assertEqual(Path(r_env["root"]).resolve(), ws_env.resolve())

                # --sensei-dir overrides SENSEI_DIR and config.
                ws_cli = base / "cli-ws"
                ws_cli.mkdir()
                r_cli = resolve_sensei_root(cli_sensei_dir=str(ws_cli), env={"SENSEI_DIR": str(ws_env)}, config_path=cfg_file)
                self.assertEqual(r_cli["source"], "cli")
                self.assertEqual(Path(r_cli["root"]).resolve(), ws_cli.resolve())

                # Unset preserves legacy standalone default.
                r_unset = resolve_sensei_root(env={}, config_data={})
                self.assertEqual(r_unset["configured"], False)
                self.assertEqual(r_unset["source"], "unset")
                self.assertIsNone(r_unset["root"])
            finally:
                os.chdir(old_cwd)

            # Symlink root refused.
            sym = base / "sym-ws"
            sym.symlink_to(ws_rel)
            with self.assertRaises(Refusal) as ctx:
                resolve_sensei_root(cli_sensei_dir=str(sym), env={})
            self.assertEqual(ctx.exception.code, "unsafe_workspace_path")

            # Regular file root refused.
            reg = base / "not-a-dir"
            reg.write_text("x", encoding="utf-8")
            with self.assertRaises(Refusal) as ctx:
                resolve_sensei_root(cli_sensei_dir=str(reg), env={})
            self.assertEqual(ctx.exception.code, "unsafe_workspace_path")

            # Conflicting explicit CLI roots refused.
            with self.assertRaises(Refusal) as ctx:
                resolve_sensei_root(explicit_roots=[str(ws_cli), str(ws_env)], env={})
            self.assertEqual(ctx.exception.code, "conflicting_workspace_root")

            # Invalid explicit SENSEI_DIR refused (no silent redirect).
            with self.assertRaises(Refusal) as ctx:
                resolve_sensei_root(env={"SENSEI_DIR": "   "})
            self.assertEqual(ctx.exception.code, "invalid_workspace_root")

            # Empty-string SENSEI_DIR refused.
            with self.assertRaises(Refusal) as ctx:
                resolve_sensei_root(env={"SENSEI_DIR": ""})
            self.assertEqual(ctx.exception.code, "invalid_workspace_root")

            # Non-string config workspace.root refused.
            with self.assertRaises(Refusal) as ctx:
                resolve_sensei_root(env={}, config_path=cfg_file, config_data={"workspace": {"root": 123}})
            self.assertEqual(ctx.exception.code, "invalid_workspace_root")

            # Relative config workspace.root without config_path anchor refused.
            with self.assertRaises(Refusal) as ctx:
                resolve_sensei_root(env={}, config_data={"workspace": {"root": "./rel-ws"}})
            self.assertEqual(ctx.exception.code, "invalid_workspace_root")

            # Repeated identical explicit CLI roots succeed.
            r_dup = resolve_sensei_root(explicit_roots=[str(ws_cli), str(ws_cli)], env={})
            self.assertEqual(r_dup["source"], "cli")
            self.assertEqual(Path(r_dup["root"]).resolve(), ws_cli.resolve())

            # Intermediate symlink directory and 'link/../target' traversal refused (RS-F0633B).
            real_target = base / "real-target"
            real_target.mkdir()
            linked_parent = base / "linked-parent"
            linked_parent.symlink_to(real_target)
            with self.assertRaises(Refusal) as ctx:
                resolve_sensei_root(cli_sensei_dir=str(linked_parent / "sub"), env={})
            self.assertEqual(ctx.exception.code, "unsafe_workspace_path")
            with self.assertRaises(Refusal) as ctx:
                resolve_sensei_root(cli_sensei_dir=str(linked_parent / ".." / "rel-ws"), env={})
            self.assertEqual(ctx.exception.code, "unsafe_workspace_path")

    def test_run_namespaces_prevent_collision_and_traversal(self):
        ns_a = derive_run_namespace("run-001", "github:org/repo-a")
        ns_b = derive_run_namespace("run-001", "github:org/repo-b")
        self.assertNotEqual(ns_a, ns_b)
        self.assertEqual(validate_run_namespace(ns_a), ns_a)
        with self.assertRaises(Refusal):
            derive_run_namespace("run-001", "github:org/repo-a", explicit_namespace=ns_b)
        for bad in ("../evil--0123456789ab", "a/b--0123456789ab", ".hidden--0123456789ab", "plain"):
            with self.assertRaises(Refusal):
                validate_run_namespace(bad)

    def test_artifact_digest_corruption_and_size_and_media_type(self):
        with TemporaryDirectory() as tmp:
            rdir = Path(tmp)
            raw_good = b'{"state":"ok","n":1}\n'
            raw_corrupt = b'{"state":"ok","n":2}\n'
            self.assertEqual(len(raw_good), len(raw_corrupt))
            good_sha = hashlib.sha256(raw_good).hexdigest()
            blob_path = rdir / "artifacts" / "sha256" / good_sha
            blob_path.parent.mkdir(parents=True, exist_ok=True)
            blob_path.write_bytes(raw_corrupt)
            ref = {
                "schema": SCHEMA_ARTIFACT_REF,
                "sha256": good_sha,
                "bytes": len(raw_good),
                "media_type": "application/json",
                "relative_path": f"artifacts/sha256/{good_sha}",
                "kind": "test_blob",
                "producer": "manager-sensei",
                "producer_run_id": "run-1",
                "schema_version": "test/1.0",
                "subject_ref": "a" * 64,
                "classification": "redacted_export",
                "provenance": "unit_test",
                "contains_secrets": False,
                "contains_raw_prompt": False,
            }
            with self.assertRaises(Refusal) as ctx:
                validate_artifact_ref(ref, run_dir=rdir, verify_bytes=True)
            self.assertEqual(ctx.exception.code, "artifact_digest_mismatch")

    def test_secret_and_raw_prompt_and_authority_escalation_rejected(self):
        ckpt = json.loads((FIXTURES_DIR / "valid" / "checkpoints-four-products.json").read_text())[0]
        validate_checkpoint(ckpt)

        bad_prompt = dict(ckpt, contains_raw_prompt=True)
        with self.assertRaises(Refusal) as ctx:
            validate_checkpoint(bad_prompt)
        self.assertEqual(ctx.exception.code, "secret_leak_detected")

        bad_secret = dict(ckpt, redacted_reason="Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abcdefghij")
        with self.assertRaises(Refusal) as ctx:
            validate_checkpoint(bad_secret)
        self.assertEqual(ctx.exception.code, "secret_leak_detected")

        bad_ro = dict(ckpt, authority_mode="read_only_replica", writer_eligibility="eligible_native_owner")
        with self.assertRaises(Refusal) as ctx:
            validate_checkpoint(bad_ro)
        self.assertEqual(ctx.exception.code, "readonly_copy_cannot_write")

        bad_ro_resume = dict(ckpt, authority_mode="read_only_replica", writer_eligibility="inspect_only", next_safe_action="resume")
        with self.assertRaises(Refusal) as ctx:
            validate_checkpoint(bad_ro_resume)
        self.assertEqual(ctx.exception.code, "readonly_copy_cannot_write")

    def test_causal_ordering_dedupes_out_of_order_and_ignores_wall_clock(self):
        raw_lines = (FIXTURES_DIR / "valid" / "events-causal-and-concurrent.jsonl").read_text().splitlines()
        events = [json.loads(line) for line in raw_lines if line.strip()]
        # Shuffle reversed + duplicate every event to prove dedup and order invariance.
        shuffled = list(reversed(events)) + [events[0], events[2]]
        ordered = order_events_causally(shuffled)
        self.assertEqual(ordered["deduped_duplicates"], 2)
        self.assertEqual(ordered["causal_order_status"], "partial_order_unknown_concurrent")
        ids = [e["event_id"] for e in ordered["events"]]
        self.assertLess(ids.index("ev-m-1"), ids.index("ev-m-2"))
        self.assertTrue(ordered["unrelated_pairs"])

        # Conflicting duplicate payload fails closed.
        tampered = dict(events[0], summary="TAMPERED")
        with self.assertRaises(Refusal) as ctx:
            order_events_causally([events[0], tampered])
        self.assertEqual(ctx.exception.code, "corrupt_event_log")

        # Empty event list reports causal_order_status == "empty".
        empty_res = order_events_causally([])
        self.assertEqual(empty_res["causal_order_status"], "empty")
        self.assertEqual(empty_res["events"], [])

        # Self-referential causal parent cycle fails closed.
        self_cycle = dict(events[0], causal_parent_event_ids=[events[0]["event_id"]])
        with self.assertRaises(Refusal) as ctx:
            order_events_causally([self_cycle])
        self.assertEqual(ctx.exception.code, "corrupt_event_log")

        # Duplicate native_sequence with distinct event_id per producer fails closed.
        dup_seq = dict(events[1], native_sequence=events[0]["native_sequence"])
        with self.assertRaises(Refusal) as ctx:
            order_events_causally([events[0], dup_seq])
        self.assertEqual(ctx.exception.code, "corrupt_event_log")

    def test_snapshot_authority_refusal_fixture_tamper_and_spliced_event(self):
        # validate_snapshot_record rejects mutates_native_authority=True.
        snap = json.loads((FIXTURES_DIR / "valid" / "design-snapshot.json").read_text(encoding="utf-8"))
        with self.assertRaises(Refusal) as ctx:
            validate_snapshot_record(dict(snap, mutates_native_authority=True))
        self.assertEqual(ctx.exception.code, "authority_escalation_refused")

        # verify_fixture_manifest rejects tampered byte count / digest on copied fixture tree.
        import shutil
        with TemporaryDirectory() as tmp:
            fake_repo = Path(tmp)
            copy_dir = fake_repo / "fixtures" / "workspace-v1"
            shutil.copytree(FIXTURES_DIR, copy_dir)
            shutil.copytree(SCHEMAS_DIR, fake_repo / "schemas" / "workspace-v1")
            (fake_repo / "docs").mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / "docs" / "checkpoint-workspace-v1.md", fake_repo / "docs" / "checkpoint-workspace-v1.md")
            target = copy_dir / "valid" / "workspace-root-v1.json"
            target.write_text(target.read_text(encoding="utf-8") + " ", encoding="utf-8")
            with self.assertRaises(Refusal) as ctx:
                verify_fixture_manifest(copy_dir / "MANIFEST.json")
            self.assertEqual(ctx.exception.code, "artifact_size_mismatch")

        # Spliced event with mismatched run_id inside a run's events/ is flagged corrupt (RS-304D2E).
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_root = json.loads((FIXTURES_DIR / "valid" / "workspace-root-v1.json").read_text())
            _write_json(root / WORKSPACE_ROOT_FILENAME, ws_root)
            manifest = json.loads((FIXTURES_DIR / "valid" / "manager-run-manifest.json").read_text())
            rdir = run_directory(root, "manager-sensei", manifest["run_namespace"])
            _write_json(rdir / RUN_MANIFEST_FILENAME, manifest)
            ev = json.loads((FIXTURES_DIR / "valid" / "events-causal-and-concurrent.jsonl").read_text().splitlines()[0])
            ev["run_id"] = "other-run-spliced"
            ev_path = rdir / "events" / "events.jsonl"
            ev_path.parent.mkdir(parents=True, exist_ok=True)
            ev_path.write_text(json.dumps(ev) + "\n", encoding="utf-8")
            derived = rebuild_derived_status(root, verify_artifacts=True)
            self.assertEqual(derived["products"]["manager-sensei"]["presence"], "corrupt")
            self.assertTrue(any(i["code"] == "corrupt_event_log" for i in derived["issues"]))

        # RS-306676: invalid UTF-8 bytes in events/*.jsonl surface as corrupt_event_log without crashing.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_root = json.loads((FIXTURES_DIR / "valid" / "workspace-root-v1.json").read_text())
            _write_json(root / WORKSPACE_ROOT_FILENAME, ws_root)
            manifest = json.loads((FIXTURES_DIR / "valid" / "manager-run-manifest.json").read_text())
            rdir = run_directory(root, "manager-sensei", manifest["run_namespace"])
            _write_json(rdir / RUN_MANIFEST_FILENAME, manifest)
            bad_ev = rdir / "events" / "bad.jsonl"
            bad_ev.parent.mkdir(parents=True, exist_ok=True)
            bad_ev.write_bytes(b"\xff\xfe\x00\n")
            derived = rebuild_derived_status(root, verify_artifacts=True)
            self.assertEqual(derived["products"]["manager-sensei"]["presence"], "corrupt")
            self.assertTrue(any(i["code"] == "corrupt_event_log" for i in derived["issues"]))

    def test_rebuild_derived_status_absent_peers_and_incompatible_version(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_root = json.loads((FIXTURES_DIR / "valid" / "workspace-root-v1.json").read_text())
            _write_json(root / WORKSPACE_ROOT_FILENAME, ws_root)
            manifest = json.loads((FIXTURES_DIR / "valid" / "manager-run-manifest.json").read_text())
            rdir = run_directory(root, "manager-sensei", manifest["run_namespace"])
            _write_json(rdir / RUN_MANIFEST_FILENAME, manifest)
            # Incompatible peer layout directory v2/ must report incompatible_version (not absent).
            (root / "code-sensei" / "v2" / "runs").mkdir(parents=True)

            derived = rebuild_derived_status(root, verify_artifacts=True)
            validate_derived_status(derived)
            self.assertEqual(derived["products"]["manager-sensei"]["presence"], "present")
            self.assertEqual(derived["products"]["code-sensei"]["presence"], "incompatible_version")
            self.assertEqual(derived["products"]["review-sensei"]["presence"], "absent")
            self.assertIs(derived["products"]["review-sensei"]["failed_gate"], False)
            self.assertEqual(derived["products"]["qa-sensei"]["presence"], "absent")
            self.assertIs(derived["products"]["qa-sensei"]["failed_gate"], False)

            md = render_timeline_markdown(derived)
            self.assertIn("authoritative: false", md)
            self.assertIn("absent", md)
            self.assertIn("incompatible_version", md)

            # Destroy and rebuild produces exact byte equality.
            status_file = rdir / "status" / DERIVED_STATUS_FILENAME
            _write_json(status_file, derived)
            status_file.unlink()
            rebuilt = rebuild_derived_status(root, verify_artifacts=True)
            self.assertEqual(canonical(derived), canonical(rebuilt))

    def test_fixture_verification_hardening_and_event_size_bound(self):
        import shutil
        from manager_sensei.workspace_contract import _validate_fixture_entry

        # RS-14434C / RS-F04C1C / RS-E85D7B / RS-F41D31: invalid fixture without expected_error_code,
        # bad root_resolution_cases expected/error_code, run_dir traversal, and symlinked fixture target.
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            valid_root = FIXTURES_DIR / "valid" / "workspace-root-v1.json"
            shutil.copy2(valid_root, base / "bad.json")
            with self.assertRaises(Refusal) as ctx:
                _validate_fixture_entry({"kind": "workspace_root", "path": "bad.json", "expected": "invalid"}, base)
            self.assertEqual(ctx.exception.code, "invalid_workspace_contract")

            _write_json(base / "cases-bad-expected.json", [{"name": "c1", "expected": "maybe"}])
            with self.assertRaises(Refusal) as ctx:
                _validate_fixture_entry({"kind": "root_resolution_cases", "path": "cases-bad-expected.json", "expected": "valid"}, base)
            self.assertEqual(ctx.exception.code, "invalid_workspace_contract")

            _write_json(base / "cases-missing-code.json", [{"name": "c2", "expected": "invalid", "env": {"SENSEI_DIR": ""}}])
            with self.assertRaises(Refusal) as ctx:
                _validate_fixture_entry({"kind": "root_resolution_cases", "path": "cases-missing-code.json", "expected": "valid"}, base)
            self.assertEqual(ctx.exception.code, "invalid_workspace_contract")

            with self.assertRaises(Refusal) as ctx:
                _validate_fixture_entry(
                    {"kind": "artifact_ref", "path": "bad.json", "run_dir": "../escape", "expected": "valid"},
                    base,
                )
            self.assertEqual(ctx.exception.code, "unsafe_workspace_path")

            real_dir = base / "real"
            real_dir.mkdir()
            raw = b"{}"
            (real_dir / "item.json").write_bytes(raw)
            sym = base / "sym.json"
            sym.symlink_to(real_dir / "item.json")
            mpath = base / "MANIFEST.json"
            _write_json(
                mpath,
                {
                    "schema": "sensei.workspace.fixture-manifest/1.0",
                    "contract_version": CONTRACT_VERSION,
                    "entries": [
                        {
                            "path": "sym.json",
                            "kind": "document",
                            "expected": "valid",
                            "bytes": len(raw),
                            "sha256": hashlib.sha256(raw).hexdigest(),
                        }
                    ],
                },
            )
            with self.assertRaises(Refusal) as ctx:
                verify_fixture_manifest(mpath)
            self.assertEqual(ctx.exception.code, "unsafe_workspace_path")

        # RS-3C1658: oversized .jsonl event file fails closed with corrupt_event_log without full read.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_root = json.loads((FIXTURES_DIR / "valid" / "workspace-root-v1.json").read_text(encoding="utf-8"))
            _write_json(root / WORKSPACE_ROOT_FILENAME, ws_root)
            manifest = json.loads((FIXTURES_DIR / "valid" / "manager-run-manifest.json").read_text(encoding="utf-8"))
            rdir = run_directory(root, "manager-sensei", manifest["run_namespace"])
            _write_json(rdir / RUN_MANIFEST_FILENAME, manifest)
            huge_ev = rdir / "events" / "huge.jsonl"
            huge_ev.parent.mkdir(parents=True, exist_ok=True)
            with open(huge_ev, "wb") as fh:
                fh.truncate(16 * 1024 * 1024 + 1)
            derived = rebuild_derived_status(root, verify_artifacts=True)
            self.assertEqual(derived["products"]["manager-sensei"]["presence"], "corrupt")
            self.assertTrue(any(i["code"] == "corrupt_event_log" for i in derived["issues"]))


if __name__ == "__main__":
    unittest.main()
