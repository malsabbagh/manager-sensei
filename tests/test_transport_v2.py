"""Tests for bounded transport-independent artifact references and manifest transfer v2."""
from __future__ import annotations

import copy
import hashlib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.transport_v2 import (
    ATTESTATION_PROVENANCE,
    MANIFEST_TRANSFER_SCHEMA,
    MAX_ARTIFACT_BYTES,
    MAX_QA_CHECKS,
    MAX_QA_STREAMS,
    MAX_STREAM_TOTAL_BYTES,
    MAX_TRANSFER_ARTIFACTS,
    NATIVE_PROVENANCE,
    build_artifact_ref,
    build_qa_transfer_manifest,
    extract_transfer_from_dir,
    materialize_transfer,
    validate_logical_path,
    verify_transfer,
)


def _raw_sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_qa_fixture(
    num_checks: int = 2,
    *,
    empty_stderr: bool = False,
    provenance_class: str = NATIVE_PROVENANCE,
    portable_id: str | None = None,
) -> tuple[dict, dict[str, bytes]]:
    plan_bytes = canonical({"version": 1, "kind": "qa_plan", "checks": num_checks})
    receipt_bytes = canonical({"version": 1, "kind": "qa_report", "checks": num_checks})
    plan_sha = _raw_sha(plan_bytes)
    receipt_sha = _raw_sha(receipt_bytes)

    streams: list[tuple[str, str, bytes]] = []
    manifest_entries = [
        {"path": "plan.json", "sha256": plan_sha, "size": len(plan_bytes)},
        {"path": "receipt.json", "sha256": receipt_sha, "size": len(receipt_bytes)},
    ]
    for i in range(num_checks):
        out = f"check-{i:02d}-stdout-ok\n".encode("utf-8")
        err = b"" if empty_stderr else f"check-{i:02d}-stderr-diag\n".encode("utf-8")
        out_path = f"checks/c{i:02d}/stdout.log"
        err_path = f"checks/c{i:02d}/stderr.log"
        streams.append((out_path, "qa_stdout", out))
        streams.append((err_path, "qa_stderr", err))
        manifest_entries.append({"path": out_path, "sha256": _raw_sha(out), "size": len(out)})
        manifest_entries.append({"path": err_path, "sha256": _raw_sha(err), "size": len(err)})

    manifest_bytes = canonical(
        {
            "version": 1,
            "kind": "qa_bundle_manifest",
            "plan_sha256": plan_sha,
            "receipt_sha256": receipt_sha,
            "artifacts": manifest_entries,
        }
    )
    export_bytes = canonical({"schema": "sensei.qa/1.0", "verdict": "passed", "checks": num_checks})
    marker_bytes = canonical(
        {
            "version": 1,
            "kind": "qa_run_marker",
            "state": "complete",
            "plan_sha256": plan_sha,
        }
    )
    return build_qa_transfer_manifest(
        transfer_id=f"xfer-{num_checks}",
        portable_identity_sha256=portable_id or sha({"portable": "v2"}),
        plan_bytes=plan_bytes,
        receipt_bytes=receipt_bytes,
        manifest_bytes=manifest_bytes,
        export_bytes=export_bytes,
        complete_marker_bytes=marker_bytes,
        streams=streams,
        provenance_class=provenance_class,
    )


class TransportV2Tests(unittest.TestCase):
    def test_full_32_checks_64_streams_69_refs_round_trip(self):
        manifest, blobs = _make_qa_fixture(num_checks=MAX_QA_CHECKS, empty_stderr=True)
        self.assertEqual(manifest["schema"], MANIFEST_TRANSFER_SCHEMA)
        self.assertEqual(manifest["qa_check_count"], MAX_QA_CHECKS)
        self.assertEqual(manifest["stream_count"], MAX_QA_STREAMS)
        self.assertEqual(len(manifest["artifacts"]), MAX_TRANSFER_ARTIFACTS)
        self.assertEqual(len(manifest["artifacts"]), 69)

        with TemporaryDirectory() as src_tmp, TemporaryDirectory() as dst_tmp:
            summary = materialize_transfer(
                manifest,
                blobs,
                src_tmp,
                expected_provenance_class=NATIVE_PROVENANCE,
            )
            self.assertTrue(summary["verified"])
            self.assertTrue(summary["native_evidence"])
            self.assertFalse(summary["delivery_authorized"])
            self.assertIsNone(summary["publication"])
            self.assertEqual(summary["fabricated_passes"], 0)
            self.assertEqual(summary["artifact_count"], 69)
            # Empty stderr logs share one content-addressed blob while keeping all 69 refs.
            self.assertLess(summary["unique_blob_count"], 69)

            extracted = extract_transfer_from_dir(src_tmp, manifest)
            self.assertEqual(set(extracted.keys()), set(blobs.keys()))
            for digest, raw in blobs.items():
                self.assertEqual(extracted[digest], raw)

            summary_2 = materialize_transfer(manifest, extracted, dst_tmp)
            self.assertTrue(summary_2["verified"])
            self.assertTrue((Path(dst_tmp) / "bundle" / "COMPLETE").is_file())
            self.assertTrue((Path(dst_tmp) / "bundle" / "manifest.json").is_file())
            self.assertTrue((Path(dst_tmp) / "export.json").is_file())
            self.assertEqual(
                (Path(dst_tmp) / "bundle" / "COMPLETE").read_bytes(),
                blobs[manifest["complete_marker_sha256"]],
            )

    def test_reject_missing_extra_and_tampered_data(self):
        manifest, blobs = _make_qa_fixture(num_checks=2, empty_stderr=False)

        # Missing blob (including empty/small stderr).
        missing_blobs = dict(blobs)
        dropped = next(r["sha256"] for r in manifest["artifacts"] if r["kind"] == "qa_stderr")
        del missing_blobs[dropped]
        with self.assertRaises(Refusal) as ctx:
            verify_transfer(manifest, missing_blobs)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("missing_artifact", 3))

        # Extra unreferenced blob.
        extra_blobs = dict(blobs)
        extra_raw = b"unexpected-extra"
        extra_blobs[_raw_sha(extra_raw)] = extra_raw
        with self.assertRaises(Refusal) as ctx:
            verify_transfer(manifest, extra_blobs)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("extra_artifact", 3))

        # Tampered blob bytes under original digest key.
        tampered_blobs = dict(blobs)
        target_sha = manifest["export_sha256"]
        tampered_blobs[target_sha] = b'{"schema":"sensei.qa/1.0","verdict":"failed"}'
        with self.assertRaises(Refusal) as ctx:
            verify_transfer(manifest, tampered_blobs)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("artifact_integrity", 3))

        # Tampered transfer header digest.
        bad_manifest = copy.deepcopy(manifest)
        bad_manifest["transfer_sha256"] = "0" * 64
        with self.assertRaises(Refusal) as ctx:
            verify_transfer(bad_manifest, blobs)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("digest_mismatch", 3))

        # Extra file inside materialized transfer directory.
        with TemporaryDirectory() as tmp:
            materialize_transfer(manifest, blobs, tmp)
            (Path(tmp) / "bundle" / "rogue.txt").write_bytes(b"rogue")
            with self.assertRaises(Refusal) as ctx:
                extract_transfer_from_dir(tmp, manifest)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("extra_artifact", 3))

        # Missing required file inside transfer directory.
        with TemporaryDirectory() as tmp:
            materialize_transfer(manifest, blobs, tmp)
            (Path(tmp) / "bundle" / "COMPLETE").unlink()
            with self.assertRaises(Refusal) as ctx:
                extract_transfer_from_dir(tmp, manifest)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("missing_artifact", 3))

        # Refuses materializing into a non-empty directory.
        with TemporaryDirectory() as tmp:
            (Path(tmp) / "existing.txt").write_bytes(b"keep")
            with self.assertRaises(Refusal) as ctx:
                materialize_transfer(manifest, blobs, tmp)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("destination_exists", 3))

        # Duplicate unindexed artifact kind rejected.
        dup_manifest = copy.deepcopy(manifest)
        extra_marker = copy.deepcopy(next(r for r in dup_manifest["artifacts"] if r["kind"] == "qa_complete_marker"))
        extra_marker["artifact_id"] = "qa_complete_marker_dup"
        extra_marker["logical_path"] = "bundle/COMPLETE_DUP"
        dup_manifest["artifacts"].append(extra_marker)
        dup_manifest["transfer_sha256"] = sha({k: v for k, v in dup_manifest.items() if k != "transfer_sha256"})
        with self.assertRaises(Refusal) as ctx:
            verify_transfer(dup_manifest, blobs)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("artifact_integrity", 3))

    def test_reject_tampered_complete_marker(self):
        manifest, blobs = _make_qa_fixture(num_checks=1)
        bad_marker = canonical(
            {
                "version": 1,
                "kind": "qa_run_marker",
                "state": "incomplete",
                "plan_sha256": manifest["plan_sha256"],
            }
        )
        new_blobs = dict(blobs)
        del new_blobs[manifest["complete_marker_sha256"]]
        new_sha = _raw_sha(bad_marker)
        new_blobs[new_sha] = bad_marker
        bad_manifest = copy.deepcopy(manifest)
        bad_manifest["complete_marker_sha256"] = new_sha
        for ref in bad_manifest["artifacts"]:
            if ref["kind"] == "qa_complete_marker":
                ref["sha256"] = new_sha
                ref["bytes"] = len(bad_marker)
        bad_manifest["transfer_sha256"] = sha({k: v for k, v in bad_manifest.items() if k != "transfer_sha256"})
        with self.assertRaises(Refusal) as ctx:
            verify_transfer(bad_manifest, new_blobs)
        self.assertEqual(ctx.exception.code, "artifact_integrity")

    def test_reject_over_limit_checks_streams_and_bytes(self):
        # 33 checks (66 streams) rejected.
        with self.assertRaises(Refusal) as ctx:
            _make_qa_fixture(num_checks=MAX_QA_CHECKS + 1)
        self.assertIn(ctx.exception.code, {"manifest_limit_exceeded", "stream_limit_exceeded", "check_limit_exceeded"})

        # Single artifact at exact 1 MiB succeeds; 1 MiB + 1 byte rejected.
        exact_ref = build_artifact_ref(
            artifact_id="exact-1m",
            kind="qa_stdout",
            logical_path="bundle/checks/c00/stdout.log",
            content=b"x" * MAX_ARTIFACT_BYTES,
            media_type="text/plain",
            producer="qa-sensei",
            producer_revision="v2",
            provenance_class=NATIVE_PROVENANCE,
            indexed_ordinal=0,
        )
        self.assertEqual(exact_ref["bytes"], MAX_ARTIFACT_BYTES)
        with self.assertRaises(Refusal) as ctx:
            build_artifact_ref(
                artifact_id="too-big",
                kind="qa_stdout",
                logical_path="bundle/checks/c00/stdout.log",
                content=b"x" * (MAX_ARTIFACT_BYTES + 1),
                media_type="text/plain",
                producer="qa-sensei",
                producer_revision="v2",
                provenance_class=NATIVE_PROVENANCE,
                indexed_ordinal=0,
            )
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("artifact_too_large", 3))

        # Non-canonical logical_path for unindexed envelope artifact rejected.
        non_canon_manifest, non_canon_blobs = _make_qa_fixture(num_checks=1)
        for ref in non_canon_manifest["artifacts"]:
            if ref["kind"] == "qa_export":
                ref["logical_path"] = "other/export.json"
        non_canon_manifest["transfer_sha256"] = sha(
            {k: v for k, v in non_canon_manifest.items() if k != "transfer_sha256"}
        )
        with self.assertRaises(Refusal) as ctx:
            verify_transfer(non_canon_manifest, non_canon_blobs)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("artifact_integrity", 3))

        # Combined stream total > 32 MiB rejected at header verification.
        manifest, blobs = _make_qa_fixture(num_checks=1)
        over_total = copy.deepcopy(manifest)
        over_total["stream_total_bytes"] = MAX_STREAM_TOTAL_BYTES + 1
        over_total["transfer_sha256"] = sha({k: v for k, v in over_total.items() if k != "transfer_sha256"})
        with self.assertRaises(Refusal) as ctx:
            verify_transfer(over_total, blobs)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("stream_total_limit_exceeded", 3))

    def test_reject_unsafe_logical_paths_and_symlinks(self):
        for bad in (
            "/abs/file.json",
            "bundle/../escape.json",
            "bundle\\file.json",
            "file:///bundle/a.json",
            "bundle//a.json",
            "~/a.json",
            "C:\\a.json",
            "bundle/",
            "",
        ):
            with self.subTest(bad=bad), self.assertRaises(Refusal) as ctx:
                validate_logical_path(bad)
            self.assertEqual(ctx.exception.code, "invalid_logical_path")

        manifest, blobs = _make_qa_fixture(num_checks=1)
        with TemporaryDirectory() as tmp:
            materialize_transfer(manifest, blobs, tmp)
            link_path = Path(tmp) / "bundle" / "link.txt"
            link_path.symlink_to(Path(tmp) / "export.json")
            with self.assertRaises(Refusal) as ctx:
                extract_transfer_from_dir(tmp, manifest)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("unsafe_path", 3))

    def test_preserves_native_evidence_vs_operator_attestation(self):
        att_manifest, att_blobs = _make_qa_fixture(num_checks=1, provenance_class=ATTESTATION_PROVENANCE)
        res = verify_transfer(att_manifest, att_blobs, expected_provenance_class=ATTESTATION_PROVENANCE)
        self.assertTrue(res["verified"])
        self.assertFalse(res["native_evidence"])
        self.assertEqual(res["provenance_class"], ATTESTATION_PROVENANCE)

        # Operator attestation MUST NOT pass when native component evidence is required.
        with self.assertRaises(Refusal) as ctx:
            verify_transfer(att_manifest, att_blobs, expected_provenance_class=NATIVE_PROVENANCE)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("provenance_mismatch", 3))

        # Mixing an operator attestation ref inside a native transfer is rejected.
        nat_manifest, nat_blobs = _make_qa_fixture(num_checks=1, provenance_class=NATIVE_PROVENANCE)
        mixed = copy.deepcopy(nat_manifest)
        mixed["artifacts"][0]["provenance_class"] = ATTESTATION_PROVENANCE
        mixed["transfer_sha256"] = sha({k: v for k, v in mixed.items() if k != "transfer_sha256"})
        with self.assertRaises(Refusal) as ctx:
            verify_transfer(mixed, nat_blobs)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("provenance_mismatch", 3))


if __name__ == "__main__":
    unittest.main()
