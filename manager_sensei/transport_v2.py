"""Bounded, transport-independent artifact references and verified manifest transfer (v2).

Supports complete byte-level transfer of up to 32 QA checks, 64 stdout/stderr
streams, plan.json, receipt.json, manifest.json, export.json, and the original
COMPLETE marker while preserving the strict distinction between native
component evidence and operator attestation.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import tempfile
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
from typing import Any

from .core import HEX, ID, MAX_BYTES, Refusal, closed, parse, require, sha, string
from .portable_v2 import DELIVERY_AUTHORIZED, FABRICATED_PASSES, PUBLICATION

ARTIFACT_REF_SCHEMA = "sensei.artifact-ref/2.0"
MANIFEST_TRANSFER_SCHEMA = "sensei.manifest-transfer/2.0"

MAX_QA_CHECKS = 32
MAX_QA_STREAMS = 64
MAX_QA_MANIFEST_ENTRIES = 66  # plan.json + receipt.json + up to 64 streams
MAX_ENVELOPE_ARTIFACTS = 3    # export.json + manifest.json + COMPLETE
MAX_TRANSFER_ARTIFACTS = MAX_QA_MANIFEST_ENTRIES + MAX_ENVELOPE_ARTIFACTS  # 69
MAX_ARTIFACT_BYTES = MAX_BYTES  # 1 MiB per artifact
MAX_STREAM_TOTAL_BYTES = MAX_QA_CHECKS * MAX_BYTES  # 32 MiB combined streams

PROVENANCE_CLASSES = frozenset({"native_component_evidence", "operator_attestation"})
NATIVE_PROVENANCE = "native_component_evidence"
ATTESTATION_PROVENANCE = "operator_attestation"

ARTIFACT_REF_FIELDS = (
    "schema",
    "artifact_id",
    "kind",
    "logical_path",
    "sha256",
    "bytes",
    "media_type",
    "producer",
    "producer_revision",
    "provenance_class",
    "indexed_ordinal",
)

MANIFEST_TRANSFER_FIELDS = (
    "schema",
    "transfer_id",
    "portable_identity_sha256",
    "plan_sha256",
    "receipt_sha256",
    "manifest_sha256",
    "export_sha256",
    "complete_marker_sha256",
    "provenance_class",
    "qa_check_count",
    "stream_count",
    "stream_total_bytes",
    "artifacts",
    "transfer_sha256",
)

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _raw_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_hex64(value: Any, where: str) -> str:
    require(
        type(value) is str and bool(HEX.fullmatch(value)),
        "invalid_transport_v2",
        f"{where} must be a 64-character lowercase hex SHA-256.",
    )
    return value


def _require_ident(value: Any, where: str) -> str:
    require(
        type(value) is str and bool(ID.fullmatch(value)),
        "invalid_transport_v2",
        f"{where} must be a valid identifier.",
    )
    return value


def validate_logical_path(logical_path: Any) -> str:
    """Validate a portable, transport-independent relative POSIX artifact path."""
    require(
        type(logical_path) is str and bool(logical_path),
        "invalid_logical_path",
        "logical_path must be a non-empty relative POSIX path.",
    )
    require(
        not logical_path.startswith(("/", "\\", "~"))
        and not logical_path.endswith("/")
        and "\\" not in logical_path
        and "\x00" not in logical_path
        and "://" not in logical_path
        and not _WIN_DRIVE_RE.match(logical_path),
        "invalid_logical_path",
        f"logical_path must be relative and transport-independent: {logical_path!r}.",
    )
    parts = logical_path.split("/")
    require(
        all(part and part not in (".", "..") for part in parts),
        "invalid_logical_path",
        f"logical_path contains unsafe segment: {logical_path!r}.",
    )
    # Normalize check: no redundant slashes.
    require(
        PurePosixPath(*parts).as_posix() == logical_path,
        "invalid_logical_path",
        f"logical_path must be normalized POSIX form: {logical_path!r}.",
    )
    return logical_path


def validate_artifact_ref(ref: Any) -> dict[str, Any]:
    """Validate a closed sensei.artifact-ref/2.0 object."""
    closed(ref, ARTIFACT_REF_FIELDS, "ArtifactRef v2")
    require(
        ref["schema"] == ARTIFACT_REF_SCHEMA,
        "unsupported_schema",
        f"Expected schema {ARTIFACT_REF_SCHEMA}.",
    )
    _require_ident(ref["artifact_id"], "artifact_ref.artifact_id")
    string(ref["kind"], "artifact_ref.kind")
    validate_logical_path(ref["logical_path"])
    _require_hex64(ref["sha256"], "artifact_ref.sha256")
    size = ref["bytes"]
    require(
        type(size) is int and 0 <= size <= MAX_ARTIFACT_BYTES,
        "artifact_too_large",
        f"Artifact bytes must be an integer in 0..{MAX_ARTIFACT_BYTES}.",
        3,
    )
    string(ref["media_type"], "artifact_ref.media_type")
    string(ref["producer"], "artifact_ref.producer")
    string(ref["producer_revision"], "artifact_ref.producer_revision")
    require(
        type(ref["provenance_class"]) is str and ref["provenance_class"] in PROVENANCE_CLASSES,
        "invalid_provenance",
        f"provenance_class must be one of {sorted(PROVENANCE_CLASSES)}.",
        3,
    )
    ordinal = ref["indexed_ordinal"]
    require(
        ordinal is None or (type(ordinal) is int and 0 <= ordinal < MAX_QA_MANIFEST_ENTRIES),
        "invalid_transport_v2",
        f"indexed_ordinal must be null or integer in 0..{MAX_QA_MANIFEST_ENTRIES - 1}.",
    )
    return dict(ref)


def build_artifact_ref(
    *,
    artifact_id: str,
    kind: str,
    logical_path: str,
    content: bytes,
    media_type: str,
    producer: str,
    producer_revision: str,
    provenance_class: str,
    indexed_ordinal: int | None = None,
) -> dict[str, Any]:
    """Create and validate a sensei.artifact-ref/2.0 bound to raw content bytes."""
    require(type(content) is bytes, "invalid_transport_v2", "Artifact content must be bytes.")
    require(
        len(content) <= MAX_ARTIFACT_BYTES,
        "artifact_too_large",
        f"Artifact exceeds {MAX_ARTIFACT_BYTES} byte limit.",
        3,
    )
    ref = {
        "schema": ARTIFACT_REF_SCHEMA,
        "artifact_id": artifact_id,
        "kind": kind,
        "logical_path": logical_path,
        "sha256": _raw_sha256(content),
        "bytes": len(content),
        "media_type": media_type,
        "producer": producer,
        "producer_revision": producer_revision,
        "provenance_class": provenance_class,
        "indexed_ordinal": indexed_ordinal,
    }
    return validate_artifact_ref(ref)


def _check_json_artifact(raw: bytes, label: str) -> Any:
    require(type(raw) is bytes, "invalid_transport_v2", f"{label} must be bytes.")
    require(
        len(raw) <= MAX_ARTIFACT_BYTES,
        "artifact_too_large",
        f"{label} exceeds {MAX_ARTIFACT_BYTES} byte limit.",
        3,
    )
    return parse(raw)


def _parse_qa_marker(raw: bytes, expected_plan_sha256: str) -> dict[str, Any]:
    marker = _check_json_artifact(raw, "COMPLETE marker")
    closed(marker, ("version", "kind", "state", "plan_sha256"), "QA completion marker")
    require(
        type(marker["version"]) is int
        and marker["version"] == 1
        and marker["kind"] == "qa_run_marker"
        and marker["state"] == "complete"
        and marker["plan_sha256"] == expected_plan_sha256,
        "artifact_integrity",
        "COMPLETE marker does not bind the expected QA plan.",
        3,
    )
    return marker


def _parse_qa_manifest(
    raw: bytes,
    expected_plan_sha256: str,
    expected_receipt_sha256: str,
) -> list[dict[str, Any]]:
    manifest = _check_json_artifact(raw, "QA manifest")
    closed(manifest, ("version", "kind", "plan_sha256", "receipt_sha256", "artifacts"), "QA manifest")
    require(
        type(manifest["version"]) is int
        and manifest["version"] == 1
        and manifest["kind"] == "qa_bundle_manifest"
        and manifest["plan_sha256"] == expected_plan_sha256
        and manifest["receipt_sha256"] == expected_receipt_sha256,
        "artifact_integrity",
        "QA manifest does not bind the expected plan and receipt.",
        3,
    )
    entries = manifest["artifacts"]
    require(
        type(entries) is list and 2 <= len(entries) <= MAX_QA_MANIFEST_ENTRIES,
        "manifest_limit_exceeded",
        f"QA manifest must contain 2..{MAX_QA_MANIFEST_ENTRIES} entries.",
        3,
    )
    seen_paths: set[str] = set()
    for item in entries:
        closed(item, ("path", "sha256", "size"), "QA manifest entry")
        path = validate_logical_path(item["path"])
        require(path not in seen_paths, "artifact_integrity", f"Duplicate manifest entry: {path}.", 3)
        seen_paths.add(path)
        _require_hex64(item["sha256"], "manifest entry sha256")
        require(
            type(item["size"]) is int and 0 <= item["size"] <= MAX_ARTIFACT_BYTES,
            "artifact_too_large",
            f"Manifest entry {path} exceeds {MAX_ARTIFACT_BYTES} bytes.",
            3,
        )
    return entries


def _compute_transfer_sha256(manifest_doc: dict[str, Any]) -> str:
    return sha({k: v for k, v in manifest_doc.items() if k != "transfer_sha256"})


def build_qa_transfer_manifest(
    *,
    transfer_id: str,
    portable_identity_sha256: str,
    plan_bytes: bytes,
    receipt_bytes: bytes,
    manifest_bytes: bytes,
    export_bytes: bytes,
    complete_marker_bytes: bytes,
    streams: list[tuple[str, str, bytes]],
    provenance_class: str = NATIVE_PROVENANCE,
    producer: str = "qa-sensei",
    producer_revision: str = "v2",
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Build a bounded, complete manifest transfer and content-addressed blob map.

    Each item in ``streams`` is ``(relative_bundle_path, kind, raw_bytes)`` where
    ``kind`` is ``"qa_stdout"`` or ``"qa_stderr"``.
    """
    _require_ident(transfer_id, "transfer_id")
    _require_hex64(portable_identity_sha256, "portable_identity_sha256")
    require(
        provenance_class in PROVENANCE_CLASSES,
        "invalid_provenance",
        f"provenance_class must be one of {sorted(PROVENANCE_CLASSES)}.",
        3,
    )
    string(producer, "producer")
    string(producer_revision, "producer_revision")

    # Validate core documents and sizes.
    _check_json_artifact(plan_bytes, "plan.json")
    _check_json_artifact(receipt_bytes, "receipt.json")
    _check_json_artifact(export_bytes, "export.json")

    plan_sha = _raw_sha256(plan_bytes)
    receipt_sha = _raw_sha256(receipt_bytes)
    manifest_sha = _raw_sha256(manifest_bytes)
    export_sha = _raw_sha256(export_bytes)
    marker_sha = _raw_sha256(complete_marker_bytes)

    _parse_qa_marker(complete_marker_bytes, plan_sha)
    entries = _parse_qa_manifest(manifest_bytes, plan_sha, receipt_sha)

    require(type(streams) is list, "invalid_transport_v2", "streams must be a list.")
    require(
        len(streams) <= MAX_QA_STREAMS,
        "stream_limit_exceeded",
        f"Transfer exceeds maximum of {MAX_QA_STREAMS} QA streams.",
        3,
    )
    require(
        len(streams) % 2 == 0,
        "incomplete_streams",
        "QA check streams must be supplied as complete stdout/stderr pairs.",
        3,
    )
    qa_check_count = len(streams) // 2
    require(
        qa_check_count <= MAX_QA_CHECKS,
        "check_limit_exceeded",
        f"Transfer exceeds maximum of {MAX_QA_CHECKS} QA checks.",
        3,
    )

    stream_total = 0
    indexed_bytes_by_path: dict[str, tuple[str, bytes, str]] = {
        "plan.json": ("qa_plan", plan_bytes, "application/json"),
        "receipt.json": ("native_receipt", receipt_bytes, "application/json"),
    }
    stdout_count = 0
    stderr_count = 0
    for rel_path, kind, content in streams:
        norm = validate_logical_path(rel_path)
        require(
            kind in ("qa_stdout", "qa_stderr"),
            "invalid_transport_v2",
            f"Stream kind must be qa_stdout or qa_stderr, got {kind!r}.",
        )
        if kind == "qa_stdout":
            stdout_count += 1
        else:
            stderr_count += 1
        require(
            norm not in indexed_bytes_by_path,
            "artifact_integrity",
            f"Duplicate stream path: {norm}.",
            3,
        )
        require(type(content) is bytes, "invalid_transport_v2", f"Stream {norm} must be bytes.")
        require(
            len(content) <= MAX_ARTIFACT_BYTES,
            "artifact_too_large",
            f"Stream {norm} exceeds {MAX_ARTIFACT_BYTES} bytes.",
            3,
        )
        stream_total += len(content)
        indexed_bytes_by_path[norm] = (kind, content, "text/plain; charset=utf-8")

    require(
        stdout_count == stderr_count == qa_check_count,
        "incomplete_streams",
        "QA check streams must include one qa_stdout and one qa_stderr per check.",
        3,
    )

    require(
        stream_total <= MAX_STREAM_TOTAL_BYTES,
        "stream_total_limit_exceeded",
        f"Combined stream bytes ({stream_total}) exceed {MAX_STREAM_TOTAL_BYTES}.",
        3,
    )

    # Check manifest entry set matches plan.json + receipt.json + provided streams exactly.
    manifest_paths = [e["path"] for e in entries]
    require(
        set(manifest_paths) == set(indexed_bytes_by_path),
        "artifact_integrity",
        "QA manifest entries do not match supplied plan, receipt, and stream artifacts.",
        3,
    )

    artifacts: list[dict[str, Any]] = []
    blobs: dict[str, bytes] = {}

    for ordinal, entry in enumerate(entries):
        rel = entry["path"]
        kind, content, media_type = indexed_bytes_by_path[rel]
        actual_sha = _raw_sha256(content)
        require(
            entry["sha256"] == actual_sha and entry["size"] == len(content),
            "artifact_integrity",
            f"QA manifest entry {rel} does not match supplied bytes.",
            3,
        )
        ref = build_artifact_ref(
            artifact_id=f"indexed.{ordinal}",
            kind=kind,
            logical_path=f"bundle/{rel}",
            content=content,
            media_type=media_type,
            producer=producer,
            producer_revision=producer_revision,
            provenance_class=provenance_class,
            indexed_ordinal=ordinal,
        )
        artifacts.append(ref)
        blobs[actual_sha] = content

    # Separate unindexed envelope artifacts (export, manifest, original COMPLETE marker).
    envelope_items = (
        ("qa_export", "qa_export", "export.json", export_bytes, "application/json", export_sha),
        ("qa_bundle_manifest", "qa_bundle_manifest", "bundle/manifest.json", manifest_bytes, "application/json", manifest_sha),
        ("qa_complete_marker", "qa_complete_marker", "bundle/COMPLETE", complete_marker_bytes, "application/json", marker_sha),
    )
    for aid, kind, lpath, content, media_type, digest_val in envelope_items:
        artifacts.append(
            build_artifact_ref(
                artifact_id=aid,
                kind=kind,
                logical_path=lpath,
                content=content,
                media_type=media_type,
                producer=producer,
                producer_revision=producer_revision,
                provenance_class=provenance_class,
                indexed_ordinal=None,
            )
        )
        blobs[digest_val] = content

    require(
        len(artifacts) <= MAX_TRANSFER_ARTIFACTS,
        "manifest_limit_exceeded",
        f"Transfer exceeds maximum of {MAX_TRANSFER_ARTIFACTS} total artifact references.",
        3,
    )

    doc: dict[str, Any] = {
        "schema": MANIFEST_TRANSFER_SCHEMA,
        "transfer_id": transfer_id,
        "portable_identity_sha256": portable_identity_sha256,
        "plan_sha256": plan_sha,
        "receipt_sha256": receipt_sha,
        "manifest_sha256": manifest_sha,
        "export_sha256": export_sha,
        "complete_marker_sha256": marker_sha,
        "provenance_class": provenance_class,
        "qa_check_count": qa_check_count,
        "stream_count": len(streams),
        "stream_total_bytes": stream_total,
        "artifacts": artifacts,
        "transfer_sha256": "",
    }
    doc["transfer_sha256"] = _compute_transfer_sha256(doc)
    return doc, blobs


def verify_transfer(
    transfer_manifest: Any,
    blobs: Any,
    *,
    expected_provenance_class: str | None = None,
    expected_portable_identity_sha256: str | None = None,
) -> dict[str, Any]:
    """Verify a complete manifest transfer and its exact content-addressed blobs."""
    closed(transfer_manifest, MANIFEST_TRANSFER_FIELDS, "ManifestTransfer v2")
    require(
        transfer_manifest["schema"] == MANIFEST_TRANSFER_SCHEMA,
        "unsupported_schema",
        f"Expected schema {MANIFEST_TRANSFER_SCHEMA}.",
    )
    _require_ident(transfer_manifest["transfer_id"], "transfer_id")
    for field in (
        "portable_identity_sha256",
        "plan_sha256",
        "receipt_sha256",
        "manifest_sha256",
        "export_sha256",
        "complete_marker_sha256",
        "transfer_sha256",
    ):
        _require_hex64(transfer_manifest[field], field)

    require(
        transfer_manifest["transfer_sha256"] == _compute_transfer_sha256(transfer_manifest),
        "digest_mismatch",
        "transfer_sha256 does not match canonical manifest transfer.",
        3,
    )

    if expected_portable_identity_sha256 is not None:
        _require_hex64(expected_portable_identity_sha256, "expected_portable_identity_sha256")
        require(
            transfer_manifest["portable_identity_sha256"] == expected_portable_identity_sha256,
            "identity_mismatch",
            "Transfer portable_identity_sha256 does not match expected candidate.",
            3,
        )

    prov = transfer_manifest["provenance_class"]
    require(
        type(prov) is str and prov in PROVENANCE_CLASSES,
        "invalid_provenance",
        f"provenance_class must be one of {sorted(PROVENANCE_CLASSES)}.",
        3,
    )
    if expected_provenance_class is not None:
        require(
            prov == expected_provenance_class,
            "provenance_mismatch",
            f"Transfer provenance {prov!r} cannot satisfy required {expected_provenance_class!r}.",
            3,
        )

    check_count = transfer_manifest["qa_check_count"]
    stream_count = transfer_manifest["stream_count"]
    stream_total = transfer_manifest["stream_total_bytes"]
    require(
        type(check_count) is int and 0 <= check_count <= MAX_QA_CHECKS,
        "check_limit_exceeded",
        f"qa_check_count must be 0..{MAX_QA_CHECKS}.",
        3,
    )
    require(
        type(stream_count) is int and 0 <= stream_count <= MAX_QA_STREAMS,
        "stream_limit_exceeded",
        f"stream_count must be 0..{MAX_QA_STREAMS}.",
        3,
    )
    require(
        stream_count == 2 * check_count,
        "incomplete_streams",
        "stream_count must equal 2 * qa_check_count.",
        3,
    )
    require(
        type(stream_total) is int and 0 <= stream_total <= MAX_STREAM_TOTAL_BYTES,
        "stream_total_limit_exceeded",
        f"stream_total_bytes must be 0..{MAX_STREAM_TOTAL_BYTES}.",
        3,
    )

    refs_raw = transfer_manifest["artifacts"]
    require(
        type(refs_raw) is list and 1 <= len(refs_raw) <= MAX_TRANSFER_ARTIFACTS,
        "manifest_limit_exceeded",
        f"artifacts must contain 1..{MAX_TRANSFER_ARTIFACTS} entries.",
        3,
    )
    require(type(blobs) is dict, "invalid_transport_v2", "blobs must be a dict mapping sha256 to bytes.")

    refs = [validate_artifact_ref(r) for r in refs_raw]
    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    referenced_digests: set[str] = set()
    indexed: list[dict[str, Any]] = []
    unindexed: dict[str, dict[str, Any]] = {}

    for ref in refs:
        require(
            ref["provenance_class"] == prov,
            "provenance_mismatch",
            f"Artifact {ref['artifact_id']} provenance {ref['provenance_class']!r} conflicts with transfer {prov!r}.",
            3,
        )
        require(ref["artifact_id"] not in seen_ids, "artifact_integrity", "Duplicate artifact_id.", 3)
        require(ref["logical_path"] not in seen_paths, "artifact_integrity", "Duplicate logical_path.", 3)
        seen_ids.add(ref["artifact_id"])
        seen_paths.add(ref["logical_path"])
        referenced_digests.add(ref["sha256"])
        if ref["indexed_ordinal"] is not None:
            indexed.append(ref)
        else:
            require(
                ref["kind"] not in unindexed,
                "artifact_integrity",
                f"Duplicate unindexed artifact kind: {ref['kind']}.",
                3,
            )
            unindexed[ref["kind"]] = ref

    # Reject missing or extra blobs strictly.
    missing = referenced_digests - set(blobs.keys())
    require(
        not missing,
        "missing_artifact",
        f"Missing {len(missing)} referenced artifact blob(s).",
        3,
    )
    extra = set(blobs.keys()) - referenced_digests
    require(
        not extra,
        "extra_artifact",
        f"Unexpected {len(extra)} unreferenced extra blob(s).",
        3,
    )

    for digest_key, content in blobs.items():
        require(type(content) is bytes, "artifact_integrity", f"Blob {digest_key} must be bytes.", 3)
        require(
            len(content) <= MAX_ARTIFACT_BYTES,
            "artifact_too_large",
            f"Blob {digest_key} exceeds {MAX_ARTIFACT_BYTES} bytes.",
            3,
        )
        require(
            _raw_sha256(content) == digest_key,
            "artifact_integrity",
            f"Blob bytes tampered for digest {digest_key}.",
            3,
        )

    for ref in refs:
        content = blobs[ref["sha256"]]
        require(
            len(content) == ref["bytes"],
            "artifact_integrity",
            f"Byte length mismatch for {ref['artifact_id']}.",
            3,
        )

    # Required unindexed envelope roles at canonical logical paths.
    canonical_envelope_paths = {
        "qa_export": "export.json",
        "qa_bundle_manifest": "bundle/manifest.json",
        "qa_complete_marker": "bundle/COMPLETE",
    }
    require(
        set(unindexed.keys()) == set(canonical_envelope_paths.keys()),
        "artifact_integrity",
        "Transfer must carry exact unindexed qa_export, qa_bundle_manifest, and qa_complete_marker.",
        3,
    )
    for env_kind, expected_path in canonical_envelope_paths.items():
        require(
            unindexed[env_kind]["logical_path"] == expected_path,
            "artifact_integrity",
            f"Envelope artifact {env_kind} must use canonical logical_path {expected_path!r}.",
            3,
        )
    require(
        unindexed["qa_export"]["sha256"] == transfer_manifest["export_sha256"]
        and unindexed["qa_bundle_manifest"]["sha256"] == transfer_manifest["manifest_sha256"]
        and unindexed["qa_complete_marker"]["sha256"] == transfer_manifest["complete_marker_sha256"],
        "artifact_integrity",
        "Envelope artifact digests disagree with transfer header.",
        3,
    )

    # Verify manifest entries and contiguous ordinals.
    indexed_sorted = sorted(indexed, key=lambda r: r["indexed_ordinal"])
    require(
        [r["indexed_ordinal"] for r in indexed_sorted] == list(range(len(indexed_sorted))),
        "artifact_integrity",
        "indexed_ordinal values must be contiguous starting at 0.",
        3,
    )
    manifest_entries = _parse_qa_manifest(
        blobs[transfer_manifest["manifest_sha256"]],
        transfer_manifest["plan_sha256"],
        transfer_manifest["receipt_sha256"],
    )
    _parse_qa_marker(
        blobs[transfer_manifest["complete_marker_sha256"]],
        transfer_manifest["plan_sha256"],
    )
    _check_json_artifact(blobs[transfer_manifest["plan_sha256"]], "plan.json")
    _check_json_artifact(blobs[transfer_manifest["receipt_sha256"]], "receipt.json")
    _check_json_artifact(blobs[transfer_manifest["export_sha256"]], "export.json")

    require(
        len(indexed_sorted) == len(manifest_entries),
        "artifact_integrity",
        "Indexed artifact references disagree with QA manifest entry count.",
        3,
    )
    observed_stream_count = 0
    observed_stream_bytes = 0
    by_bundle_rel: dict[str, dict[str, Any]] = {}
    for ref, entry in zip(indexed_sorted, manifest_entries):
        expected_lpath = f"bundle/{entry['path']}"
        require(
            ref["logical_path"] == expected_lpath
            and ref["sha256"] == entry["sha256"]
            and ref["bytes"] == entry["size"],
            "artifact_integrity",
            f"Indexed reference {ref['artifact_id']} disagrees with QA manifest entry {entry['path']}.",
            3,
        )
        by_bundle_rel[entry["path"]] = ref
        if entry["path"] == "plan.json":
            require(ref["kind"] == "qa_plan", "artifact_integrity", "plan.json must have kind qa_plan.", 3)
        elif entry["path"] == "receipt.json":
            require(ref["kind"] == "native_receipt", "artifact_integrity", "receipt.json must have kind native_receipt.", 3)
        else:
            require(
                ref["kind"] in ("qa_stdout", "qa_stderr"),
                "artifact_integrity",
                f"Indexed stream {entry['path']} must have kind qa_stdout or qa_stderr.",
                3,
            )
            observed_stream_count += 1
            observed_stream_bytes += ref["bytes"]

    require(
        by_bundle_rel.get("plan.json", {}).get("sha256") == transfer_manifest["plan_sha256"]
        and by_bundle_rel.get("receipt.json", {}).get("sha256") == transfer_manifest["receipt_sha256"],
        "artifact_integrity",
        "Transfer omits or alters bound plan.json or receipt.json.",
        3,
    )
    require(
        observed_stream_count == stream_count and observed_stream_bytes == stream_total,
        "artifact_integrity",
        "Recorded stream counts or byte totals disagree with indexed streams.",
        3,
    )

    return {
        "verified": True,
        "transfer_id": transfer_manifest["transfer_id"],
        "transfer_sha256": transfer_manifest["transfer_sha256"],
        "portable_identity_sha256": transfer_manifest["portable_identity_sha256"],
        "artifact_count": len(refs),
        "unique_blob_count": len(blobs),
        "qa_check_count": check_count,
        "stream_count": stream_count,
        "stream_total_bytes": stream_total,
        "provenance_class": prov,
        "native_evidence": prov == NATIVE_PROVENANCE,
        "delivery_authorized": DELIVERY_AUTHORIZED,
        "publication": PUBLICATION,
        "fabricated_passes": FABRICATED_PASSES,
    }


def _safe_read_relative(root: Path, logical_path: str) -> bytes:
    rel = validate_logical_path(logical_path)
    parts = rel.split("/")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_NOFOLLOW
    with ExitStack() as stack:
        try:
            parent = os.open(root, dir_flags)
            stack.callback(os.close, parent)
            for part in parts[:-1]:
                parent = os.open(part, dir_flags, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(parts[-1], file_flags, dir_fd=parent)
            stack.callback(os.close, fd)
        except OSError as exc:
            raise Refusal("missing_artifact", f"Cannot safely read artifact {rel}.", 3) from exc
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode), "unsafe_path", f"Artifact {rel} must be a regular file.", 3)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            require(
                total <= MAX_ARTIFACT_BYTES,
                "artifact_too_large",
                f"Artifact {rel} exceeds {MAX_ARTIFACT_BYTES} bytes.",
                3,
            )
            chunks.append(chunk)
        return b"".join(chunks)


def materialize_transfer(
    transfer_manifest: dict[str, Any],
    blobs: dict[str, bytes],
    target_dir: str | Path,
    *,
    expected_provenance_class: str | None = None,
    expected_portable_identity_sha256: str | None = None,
) -> dict[str, Any]:
    """Verify and materialize every artifact in a transfer into ``target_dir``."""
    summary = verify_transfer(
        transfer_manifest,
        blobs,
        expected_provenance_class=expected_provenance_class,
        expected_portable_identity_sha256=expected_portable_identity_sha256,
    )
    root = Path(target_dir)
    require(not root.is_symlink(), "unsafe_path", "target_dir must not be a symlink.", 3)
    if root.exists():
        require(root.is_dir(), "unsafe_path", "target_dir must be a directory.", 3)
        require(
            not any(root.iterdir()),
            "destination_exists",
            "Refusing to materialize transfer into a non-empty directory.",
            3,
        )
    root.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".materialize-v2-", dir=str(root.parent)))
    try:
        resolved_stage = stage.resolve()
        for ref in transfer_manifest["artifacts"]:
            rel = validate_logical_path(ref["logical_path"])
            parts = rel.split("/")
            cur = resolved_stage
            for part in parts[:-1]:
                cur = cur / part
                require(not cur.is_symlink(), "unsafe_path", f"Refusing to traverse symlink directory: {rel}.", 3)
                cur.mkdir(exist_ok=True)
            dest = cur / parts[-1]
            resolved_dest = dest.resolve()
            require(
                resolved_dest.is_relative_to(resolved_stage),
                "unsafe_path",
                f"Materialized path escapes target directory: {rel}.",
                3,
            )
            require(
                not dest.is_symlink(),
                "unsafe_path",
                f"Refusing to overwrite symlink: {rel}.",
                3,
            )
            content = blobs[ref["sha256"]]
            try:
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            except OSError as exc:
                raise Refusal("unsafe_path", f"Cannot safely materialize artifact {rel}.", 3) from exc
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
            readback = _safe_read_relative(resolved_stage, rel)
            require(readback == content, "artifact_integrity", f"Readback mismatch for {rel}.", 3)
        os.replace(stage, root)
    except BaseException:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        raise
    return summary


def extract_transfer_from_dir(
    source_dir: str | Path,
    transfer_manifest: dict[str, Any],
) -> dict[str, bytes]:
    """Read all referenced artifacts from ``source_dir`` safely and return content-addressed blobs."""
    root = Path(source_dir)
    require(root.is_dir() and not root.is_symlink(), "unsafe_path", "source_dir must be a regular directory.", 3)
    resolved_root = root.resolve()
    refs_raw = transfer_manifest.get("artifacts") if type(transfer_manifest) is dict else None
    require(type(refs_raw) is list and 1 <= len(refs_raw) <= MAX_TRANSFER_ARTIFACTS, "manifest_limit_exceeded", "Invalid transfer artifacts list.", 3)
    refs = [validate_artifact_ref(r) for r in refs_raw]
    expected_paths = {r["logical_path"] for r in refs}
    actual_paths: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        dp = Path(dirpath)
        for d in dirnames:
            require(not (dp / d).is_symlink(), "unsafe_path", "Symlinks are forbidden inside transfer directory.", 3)
        for fname in filenames:
            fp = dp / fname
            require(not fp.is_symlink(), "unsafe_path", "Symlinks are forbidden inside transfer directory.", 3)
            actual_paths.add(fp.relative_to(resolved_root).as_posix())
    extra_files = actual_paths - expected_paths
    require(
        not extra_files,
        "extra_artifact",
        f"Unexpected extra file(s) in transfer directory: {sorted(extra_files)}.",
        3,
    )
    missing_files = expected_paths - actual_paths
    require(
        not missing_files,
        "missing_artifact",
        f"Missing required artifact file(s) in transfer directory: {sorted(missing_files)}.",
        3,
    )
    blobs: dict[str, bytes] = {}
    for ref in refs:
        content = _safe_read_relative(resolved_root, ref["logical_path"])
        actual_sha = _raw_sha256(content)
        require(
            actual_sha == ref["sha256"] and len(content) == ref["bytes"],
            "artifact_integrity",
            f"Disk bytes tampered for {ref['logical_path']}.",
            3,
        )
        blobs[actual_sha] = content
    return blobs


__all__ = [
    "ARTIFACT_REF_FIELDS",
    "ARTIFACT_REF_SCHEMA",
    "ATTESTATION_PROVENANCE",
    "MANIFEST_TRANSFER_FIELDS",
    "MANIFEST_TRANSFER_SCHEMA",
    "MAX_ARTIFACT_BYTES",
    "MAX_ENVELOPE_ARTIFACTS",
    "MAX_QA_CHECKS",
    "MAX_QA_MANIFEST_ENTRIES",
    "MAX_QA_STREAMS",
    "MAX_STREAM_TOTAL_BYTES",
    "MAX_TRANSFER_ARTIFACTS",
    "NATIVE_PROVENANCE",
    "PROVENANCE_CLASSES",
    "build_artifact_ref",
    "build_qa_transfer_manifest",
    "extract_transfer_from_dir",
    "materialize_transfer",
    "validate_artifact_ref",
    "validate_logical_path",
    "verify_transfer",
]
