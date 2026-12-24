"""Tests for M5 journal export, import, retention, archival, migration, and rollback."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from initiative_fixtures import BASE_COMMIT as COMMIT_O, plan_with_git_source
from manager_sensei.core import Journal, Refusal, sha
from manager_sensei.initiative_exec import advance_initiative, record_initiative_receipt, resume_initiative
from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES
from manager_sensei.initiative_store import InitiativeJournal
from manager_sensei.journal_evolution import (
    ARCHIVE_COMPLETE_FILENAME,
    ARCHIVE_JOURNAL_FILENAME,
    archive_journal,
    default_retention_policy,
    export_journal_archive,
    import_journal_archive,
    inspect_journal,
    migrate_journal_explicit,
    rollback_migration,
    validate_retention_policy,
)

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "initiative"


def _file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_v2_journal_with_unknown_and_allowance(db_path: Path) -> dict:
    plan = json.loads((EXAMPLES / "notes-initiative-plan.json").read_text(encoding="utf-8"))
    plan = plan_with_git_source(plan, db_path.parent / "checkout")
    j = InitiativeJournal(db_path, create=True)
    try:
        adm = j.admit(plan, "cmd-admit", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
        eff = adm["effective_plan_digest"]
        adv_b = advance_initiative(j, command_id="cmd-b-adv", expected_seq=1, handoff_id="H-base", step="baseline")
        rec_b = record_initiative_receipt(
            j,
            command_id="cmd-b-rec",
            expected_seq=adv_b["seq"],
            handoff_id="H-base",
            receipt={
                "schema": "sensei.manager.initiative.receipt/1.0",
                "handoff_id": "H-base",
                "role": "qa",
                "purpose": "qualify_route",
                "obligation_id": "OB-baseline",
                "gate_stage": "baseline",
                "outcome": "passed",
                "artifacts": [{"kind": "native_receipt", "sha256": sha({"b": 1}), "bytes": 16}],
            },
        )
        seq = rec_b["seq"]
        bsha = rec_b["receipt_sha256"]
        seq = j.approve("cmd-app-base", seq, "baseline", "auth:base:1", "product-owner", eff, baseline_digest=bsha)["seq"]
        for kind in ("behavior", "implementation"):
            seq = j.approve(
                f"cmd-app-{kind}", seq, kind, f"auth:{kind}:1", "product-owner", eff,
                baseline_digest=bsha, allow_deterministic_derivation=True,
            )["seq"]
        # Leave an unresolved story handoff with unknown effects.
        advance_initiative(
            j,
            command_id="cmd-s1-adv",
            expected_seq=seq,
            handoff_id="H-s1-unk",
            step="story",
            story_id="S1",
            resolved_base_commit=COMMIT_O,
        )
        resume_initiative(j)
    finally:
        j.close()
    return inspect_journal(db_path)


def _create_v0_journal(db_path: Path) -> None:
    j = Journal(db_path, create=True)
    j.close()


def _create_v1_journal(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE native_workflow (id INTEGER PRIMARY KEY CHECK(id=1), plan TEXT NOT NULL, revision INTEGER NOT NULL)")
    conn.execute("CREATE TABLE task (id TEXT PRIMARY KEY, state TEXT NOT NULL, attempts INTEGER NOT NULL, active_operation TEXT, receipt TEXT)")
    conn.execute("CREATE TABLE event (seq INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, timestamp TEXT NOT NULL, payload TEXT NOT NULL)")
    conn.execute("CREATE TABLE artifact (sha256 TEXT PRIMARY KEY, content BLOB NOT NULL)")
    conn.execute(
        "INSERT INTO native_workflow VALUES (1, ?, 1)",
        (json.dumps({"limits": {"max_handoffs": 5}}),),
    )
    conn.execute("INSERT INTO task VALUES ('t1', 'running', 1, 'op-1', ?)", (json.dumps({"effects": "unknown"}),))
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()


class JournalEvolutionTests(unittest.TestCase):
    def test_v2_round_trip_export_import_preserves_bytes_unknown_effects_and_allowances(self):
        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            src = t / "initiative.sqlite"
            before = _create_v2_journal_with_unknown_and_allowance(src)
            self.assertEqual(before["journal_version"], 2)
            self.assertGreater(before["unknown_effect_count"], 0)
            self.assertGreater(before["pending_operation_count"], 0)
            self.assertTrue(before["allowance_snapshot"]["unknown_usage"])

            archive_dir = t / "archive"
            manifest = export_journal_archive(src, archive_dir, archive_id="arch-v2-01")
            self.assertEqual(manifest["journal_sha256"], before["journal_sha256"])

            imported_path = t / "restored.sqlite"
            res = import_journal_archive(
                archive_dir,
                imported_path,
                expected_archive_sha256=manifest["archive_sha256"],
            )
            self.assertTrue(res["byte_identical"])
            self.assertEqual(_file_sha(imported_path), before["journal_sha256"])
            self.assertEqual(res["unknown_effect_count"], before["unknown_effect_count"])
            self.assertEqual(res["pending_operation_count"], before["pending_operation_count"])
            self.assertTrue(res["allowances_preserved"])
            self.assertFalse(res["delivery_authorized"])
            self.assertIsNone(res["publication"])
            self.assertEqual(res["fabricated_passes"], 0)

    def test_v0_and_v1_journals_round_trip_without_rewrite(self):
        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            for label, creator, expected_ver in (
                ("v0", _create_v0_journal, 0),
                ("v1", _create_v1_journal, 1),
            ):
                src = t / f"{label}.sqlite"
                creator(src)
                orig_sha = _file_sha(src)
                manifest = export_journal_archive(src, t / f"arch-{label}", archive_id=f"arch-{label}")
                self.assertEqual(manifest["journal_version"], expected_ver)
                dst = t / f"restored-{label}.sqlite"
                import_journal_archive(t / f"arch-{label}", dst)
                self.assertEqual(_file_sha(dst), orig_sha)
                self.assertEqual(_file_sha(src), orig_sha)

    def test_interrupted_export_and_import_refuse_partial_state(self):
        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            src = t / "initiative.sqlite"
            orig = _create_v2_journal_with_unknown_and_allowance(src)

            for stage in ("after_temp_write", "before_manifest_commit"):
                adir = t / f"partial-{stage}"
                hook = lambda s, target=stage: (_ for _ in ()).throw(RuntimeError("boom")) if s == target else None
                with self.assertRaises(RuntimeError):
                    export_journal_archive(src, adir, archive_id=f"arch-{stage}", fault_hook=hook)
                self.assertFalse((adir / ARCHIVE_COMPLETE_FILENAME).exists())
                self.assertEqual(_file_sha(src), orig["journal_sha256"])
                with self.assertRaises(Refusal) as ctx:
                    import_journal_archive(adir, t / f"out-{stage}.sqlite")
                self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("incomplete_archive", 3))

            # Clean export, then interrupt import before install.
            good_dir = t / "good-archive"
            export_journal_archive(src, good_dir, archive_id="arch-good")
            dst = t / "target.sqlite"
            for stage in ("after_stage_write", "before_atomic_install"):
                hook = lambda s, target=stage: (_ for _ in ()).throw(RuntimeError("boom")) if s == target else None
                with self.assertRaises(RuntimeError):
                    import_journal_archive(good_dir, dst, fault_hook=hook)
                self.assertFalse(dst.exists())
            self.assertEqual([p.name for p in t.glob(".import-journal-*")], [])

    def test_tampered_or_extra_archive_entries_are_rejected(self):
        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            src = t / "initiative.sqlite"
            _create_v2_journal_with_unknown_and_allowance(src)
            adir = t / "arch"
            export_journal_archive(src, adir, archive_id="arch-tamper")

            # Extra file rejected.
            extra = adir / "unexpected.bin"
            extra.write_bytes(b"extra")
            with self.assertRaises(Refusal) as ctx:
                import_journal_archive(adir, t / "out1.sqlite")
            self.assertEqual(ctx.exception.code, "extra_artifact")
            extra.unlink()

            # Tampered journal bytes rejected.
            orig_bytes = (adir / ARCHIVE_JOURNAL_FILENAME).read_bytes()
            (adir / ARCHIVE_JOURNAL_FILENAME).write_bytes(orig_bytes[:-1] + bytes([orig_bytes[-1] ^ 0xFF]))
            with self.assertRaises(Refusal) as ctx:
                import_journal_archive(adir, t / "out2.sqlite")
            self.assertEqual(ctx.exception.code, "artifact_integrity")

    def test_retention_policy_and_archival_preserve_original(self):
        for flag in (
            "keep_all_originals",
            "retain_unknown_effects",
            "retain_pending_operations",
            "retain_allowances",
        ):
            bad = default_retention_policy()
            bad[flag] = False
            with self.subTest(flag=flag), self.assertRaises(Refusal) as ctx:
                validate_retention_policy(bad)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("unsafe_retention_policy", 3))

        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            src = t / "initiative.sqlite"
            orig = _create_v2_journal_with_unknown_and_allowance(src)

            with self.assertRaises(Refusal) as ctx:
                archive_journal(src, t / "archives", archive_id="a1", remove_original=True)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("original_preservation_required", 3))

            receipt = archive_journal(src, t / "archives", archive_id="a2")
            self.assertTrue(receipt["original_preserved"])
            self.assertEqual(_file_sha(src), orig["journal_sha256"])
            self.assertTrue(receipt["allowances_preserved"])
            self.assertEqual(receipt["unknown_effect_count"], orig["unknown_effect_count"])

    def test_explicit_migration_v2_to_v3_with_interrupt_and_rollback(self):
        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            src = t / "initiative.sqlite"
            before = _create_v2_journal_with_unknown_and_allowance(src)

            # Interrupted migration never mutates original journal.
            for stage in ("after_backup_and_stage", "before_migration_commit", "before_atomic_swap"):
                bkp = t / f"backup-{stage}.sqlite"
                hook = lambda s, target=stage: (_ for _ in ()).throw(RuntimeError("crash")) if s == target else None
                with self.assertRaises(RuntimeError):
                    migrate_journal_explicit(
                        src, bkp, migration_id=f"mig-{stage}",
                        from_version=2, to_version=3,
                        authority_ref="auth:mig:test", migrated_at="2026-12-21T00:00:00Z",
                        fault_hook=hook,
                    )
                self.assertEqual(_file_sha(src), before["journal_sha256"])

            # Successful explicit migration preserves unknown effects, pending ops, and allowances.
            backup = t / "backup-ok.sqlite"
            mig = migrate_journal_explicit(
                src, backup, migration_id="mig-v2-v3",
                from_version=2, to_version=3,
                authority_ref="auth:mig:1", migrated_at="2026-12-21T00:00:00Z",
            )
            after = inspect_journal(src)
            self.assertEqual(after["journal_version"], 3)
            self.assertIn("journal_evolution_meta", after["tables"])
            self.assertIn("portable_binding", after["tables"])
            self.assertEqual(after["unknown_effect_count"], before["unknown_effect_count"])
            self.assertEqual(after["pending_operation_count"], before["pending_operation_count"])
            self.assertEqual(after["allowance_snapshot"], before["allowance_snapshot"])
            self.assertTrue(mig["rollback_available"])

            # Incompatible readers reject v3 journal cleanly without mutation.
            v3_sha = _file_sha(src)
            with self.assertRaises(Refusal) as ctx:
                Journal(src)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("unsupported_journal", 3))
            with self.assertRaises(Refusal) as ctx:
                InitiativeJournal(src)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("unsupported_journal", 3))
            self.assertEqual(_file_sha(src), v3_sha)

            # Rollback restores exact original v2 bytes.
            rb = rollback_migration(mig, src)
            self.assertTrue(rb["rolled_back"])
            self.assertTrue(rb["byte_identical"])
            self.assertEqual(rb["restored_version"], 2)
            self.assertEqual(_file_sha(src), before["journal_sha256"])

            # Tampered backup refuses unsafe rollback.
            backup.write_bytes(b"corrupted")
            with self.assertRaises(Refusal) as ctx:
                rollback_migration(mig, src)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("backup_integrity", 3))

    def test_unsupported_migrations_and_active_wal_are_refused(self):
        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            v0 = t / "v0.sqlite"
            v1 = t / "v1.sqlite"
            _create_v0_journal(v0)
            _create_v1_journal(v1)
            for label, p, frm, to in (
                ("v0->v2", v0, 0, 2),
                ("v1->v2", v1, 1, 2),
                ("v0->v3", v0, 0, 3),
                ("v3->v2", v1, 3, 2),
            ):
                with self.subTest(label=label), self.assertRaises(Refusal) as ctx:
                    migrate_journal_explicit(
                        p, t / f"bkp-{frm}-{to}.sqlite",
                        migration_id=f"mig-{frm}-{to}",
                        from_version=frm, to_version=to,
                        authority_ref="auth:x", migrated_at="2026-12-21T00:00:00Z",
                    )
                self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("unsupported_migration", 3))

            # Non-empty WAL, SHM, and rollback-journal sidecars refuse snapshot.
            v2 = t / "wal.sqlite"
            _create_v2_journal_with_unknown_and_allowance(v2)
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = Path(f"{v2}{suffix}")
                sidecar.write_bytes(b"uncheckpointed")
                with self.subTest(suffix=suffix), self.assertRaises(Refusal) as ctx:
                    export_journal_archive(v2, t / f"arch-{suffix}", archive_id=f"arch-{suffix.lstrip('-')}")
                self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("journal_active_wal", 3))
                sidecar.unlink()

            # Dangling WAL symlink refuses cleanly (never raw FileNotFoundError).
            dangling = Path(f"{v2}-wal")
            dangling.symlink_to(t / "nonexistent-wal")
            with self.assertRaises(Refusal) as ctx:
                export_journal_archive(v2, t / "arch-dangling", archive_id="arch-dangling")
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("journal_active_wal", 3))
            dangling.unlink()

            # Malformed retained JSON in journal raises Refusal, not raw JSONDecodeError.
            bad_json_db = t / "corrupt-json.sqlite"
            _create_v1_journal(bad_json_db)
            c = sqlite3.connect(str(bad_json_db))
            c.execute("UPDATE native_workflow SET plan='{not-json' WHERE id=1")
            c.commit()
            c.close()
            with self.assertRaises(Refusal) as ctx:
                inspect_journal(bad_json_db)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("invalid_journal", 3))

    def test_concurrent_source_mutation_refuses_migration_and_rollback_clears_stale_sidecars(self):
        with TemporaryDirectory() as tmp:
            t = Path(tmp)
            src = t / "initiative.sqlite"
            before = _create_v2_journal_with_unknown_and_allowance(src)

            # Mutate source right before atomic swap -> must refuse with journal_changed.
            mutated_bytes = b"concurrent-writer-marker"
            orig_size = src.stat().st_size

            def _mutate_before_swap(stage: str) -> None:
                if stage == "before_atomic_swap":
                    with src.open("ab") as fh:
                        fh.write(mutated_bytes)

            with self.assertRaises(Refusal) as ctx:
                migrate_journal_explicit(
                    src, t / "bkp-race.sqlite",
                    migration_id="mig-race", from_version=2, to_version=3,
                    authority_ref="auth:mig:race", migrated_at="2026-12-21T00:00:00Z",
                    fault_hook=_mutate_before_swap,
                )
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("journal_changed", 3))
            self.assertEqual(src.stat().st_size, orig_size + len(mutated_bytes))

            # Clean migration, drop stale -wal and -shm sidecars, verify rollback refuses while sidecars exist.
            clean_dir = t / "clean_dir"
            clean_dir.mkdir()
            clean = clean_dir / "clean.sqlite"
            _create_v2_journal_with_unknown_and_allowance(clean)
            clean_before = _file_sha(clean)
            mig = migrate_journal_explicit(
                clean, t / "bkp-clean.sqlite",
                migration_id="mig-clean", from_version=2, to_version=3,
                authority_ref="auth:mig:clean", migrated_at="2026-12-21T00:00:00Z",
            )
            # Zero-length sidecar also refuses quiescence check.
            wal_sidecar = Path(f"{clean}-wal")
            shm_sidecar = Path(f"{clean}-shm")
            wal_sidecar.write_bytes(b"")
            with self.assertRaises(Refusal) as ctx:
                rollback_migration(mig, clean)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("journal_active_wal", 3))
            wal_sidecar.unlink()

            # Non-empty sidecars refuse rollback without silently deleting them.
            wal_sidecar.write_bytes(b"stale-v3-wal")
            shm_sidecar.write_bytes(b"stale-v3-shm")
            with self.assertRaises(Refusal) as ctx:
                rollback_migration(mig, clean)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("journal_active_wal", 3))
            self.assertTrue(wal_sidecar.exists())
            self.assertTrue(shm_sidecar.exists())

            # Once sidecars are removed cleanly, rollback restores exact v2 bytes.
            wal_sidecar.unlink()
            shm_sidecar.unlink()
            rb = rollback_migration(mig, clean)
            self.assertTrue(rb["rolled_back"])
            self.assertEqual(_file_sha(clean), clean_before)

            # Forged receipt with mismatched migration metadata refuses rollback.
            mig_again = migrate_journal_explicit(
                clean, t / "bkp-clean-2.sqlite",
                migration_id="mig-clean-2", from_version=2, to_version=3,
                authority_ref="auth:mig:clean-2", migrated_at="2026-12-21T00:00:00Z",
            )
            forged = dict(mig_again)
            forged["migration_id"] = "mig-forged"
            with self.assertRaises(Refusal) as ctx:
                rollback_migration(forged, clean)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("invalid_migration_receipt", 3))


if __name__ == "__main__":
    unittest.main()
