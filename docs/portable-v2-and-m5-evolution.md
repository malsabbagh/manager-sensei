# Portable Candidate v2, Evidence Transport, M4 Calibration, and M5 Journal Evolution

Status: **offline qualification slice (`malsabbagh/manager-sensei#12`)** —
`delivery_authorized: false`, `publication: null`, `fabricated_passes: 0`.
No release, live execution, state migration, or cross-product package extraction
is authorized by this document.

## 1. Additive `sensei.candidate/2.0` Contract (`manager_sensei/portable_v2.py`)

`sensei.candidate/1.0` and all historical v1 validators, receipts, and journals
remain completely untouched. The new v2 contract separates immutable identity
from runtime bindings using canonical UTF-8 JSON
(`sort_keys=True, separators=(",", ":"), ensure_ascii=False`, lowercase 64-hex SHA-256):

| Schema | Closed fields | Key guarantees |
| --- | --- | --- |
| `sensei.source-subject/2.0` | `schema`, `repository_id`, `base_commit`, `merge_base_commit`, `commit`, `tree`, `diff_sha256`, `dirty`, `untracked_sha256` | `repository_id` is a logical slug or remote URI (never a local filesystem path); `dirty` must be `false`. |
| `sensei.verification-contract/2.0` | `schema`, `policy_sha256`, `suite_id`, `oracle_sha256`, `fixture_sha256`, `required_roles` | `required_roles` is a sorted, non-empty, unique subset of `["code", "manager", "qa", "review"]`. |
| `sensei.execution-binding/2.0` | `schema`, `component`, `execution_id`, `workspace_digest`, `environment_sha256`, `tool_version`, `generation_profile` | `workspace_digest` is a 64-hex hash and never enters `SourceSubject`. |
| `sensei.candidate/2.0` | `schema`, `source_subject`, `source_subject_sha256`, `verification_contract`, `verification_contract_sha256`, `portable_identity_sha256`, `execution_binding`, `execution_binding_sha256`, `v1_projection_sha256` | `portable_identity_sha256` hashes only `source_subject_sha256` and `verification_contract_sha256`. |

`prove_two_workspace_portability` verifies that one source subject and one
verification contract evaluated in two distinct workspaces yield one identical
`portable_identity_sha256` and distinct `workspace_digest` and
`execution_binding_sha256` values. Changed subjects (`subject_mismatch`) or
changed verification contracts (`verification_contract_mismatch`) refuse with
exit code `3`.

## 2. Bounded Evidence Transport v2 (`manager_sensei/transport_v2.py`)

Transport-independent artifact references (`sensei.artifact-ref/2.0`) use
normalized relative POSIX `logical_path` values with zero host paths and bind
every file to its raw SHA-256, byte length, producer, producer revision,
optional `indexed_ordinal`, and explicit `provenance_class`.

Complete verified manifest transfer (`sensei.manifest-transfer/2.0`) bounds:

- Up to **32** QA checks (`MAX_QA_CHECKS = 32`)
- Up to **64** stdout/stderr streams (`MAX_QA_STREAMS = 64`)
- Up to **66** manifest-indexed entries (`plan.json`, `receipt.json`, streams)
- **3** separate envelope artifacts (`export.json`, `bundle/manifest.json`, original `bundle/COMPLETE` marker)
- Up to **69** total artifact references (`MAX_TRANSFER_ARTIFACTS = 69`)
- Up to **1 MiB** per artifact (`MAX_ARTIFACT_BYTES = 1048576`)
- Up to **32 MiB** combined stream bytes (`MAX_STREAM_TOTAL_BYTES = 33554432`)

Verification rejects missing blobs (including empty stderr logs), extra
unreferenced blobs or files, tampered bytes/digests, invalid `COMPLETE` markers,
unsafe paths, symlinks, and over-limit inputs.

**Native evidence vs operator attestation:**
`native_component_evidence` and `operator_attestation` are strictly separated.
Mixed provenance inside a single transfer or supplying an operator attestation
where native component evidence is required refuses with `provenance_mismatch`
(exit `3`).

## 3. M4 Compatibility and `#79` Boundary Calibration (`tests/test_m4_boundary_calibration.py`)

- **Coordinator v2 over native v1 story journals:** `initiative.sqlite` uses
  `PRAGMA user_version = 2` while each story child journal
  (`children/<story_id>.rev<N>.sqlite`) remains a native v1 journal
  (`PRAGMA user_version = 1`).
- **Incompatible-reader rejection:** `core.Journal` rejects v2 and v3 databases
  with `unsupported_journal` (exit `3`), and `InitiativeJournal` rejects v0,
  v1, and v3 databases with `unsupported_journal` (exit `3`).
- **Graph safety invariants:** plans cannot drop mandatory `review`, `qa`, or
  `manager` obligations, broaden permitted effects or write scopes, inject
  override directives, or reset `max_handoffs` below consumed+reserved usage.
- **Provisional `#79` limit calibration:**

| Limit | Provisional bound | Actual max observed in fixture plans | Boundary tested |
| --- | --- | --- | --- |
| `max_phases` | `8` | `2` (`notes-initiative`, `notes-prd`, `notes-bizreq`) | `8` accepted, `9` rejected |
| `max_stories` | `16` | `2` (`notes-initiative`, `notes-prd`, `notes-bizreq`) | `17` rejected |
| `max_features` | `16` | `2` (`notes-initiative`, `notes-prd`, `notes-bizreq`) | `16` accepted, `17` rejected |
| `max_criteria` | `64` | `5` (`notes-bizreq`) | `65` rejected |
| `max_profiles` | `16` | `4` (all 4 fixture plans) | `16` accepted, `17` rejected |
| `max_obligations` | `64` | `9` (`notes-initiative`, `notes-prd`, `notes-bizreq`) | `65` rejected |
| `input_bytes` / `artifact_bytes` | `1048576` (1 MiB) | `23784` bytes (`notes-bizreq`) | `1 MiB + 1` rejected |
| `artifacts_per_receipt` | `16` | `<= 6` per receipt | Enforced in `core.validate_receipt` |

All provisional `#79` bounds provide substantial headroom for multi-phase
planning while bounding validation cost and memory; no bound expansion is
required. A single combined Manager–Code journal remains outside this slice
and would require a separately qualified Manager–Code exchange.

## 4. M5 Journal Evolution (`manager_sensei/journal_evolution.py`)

- **Export / import round-trip:** exports a quiescent SQLite journal (v0, v1,
  v2, or v3) as `journal.sqlite`, `archive-manifest.json`
  (`sensei.manager.journal-archive/2.0`), and a `COMPLETE` marker. Rejects
  active non-empty WAL sidecars, symlinks, extra files, missing markers, and
  tampered bytes. Verifies exact round-trip SHA-256 byte identity on import.
- **Interrupted transfer safety:** fault-injection hooks prove interrupted
  exports omit `COMPLETE` and leave source journals untouched; interrupted
  imports remove staging temp files and leave destinations untouched.
- **Lossless retention & archival:** retention policies
  (`sensei.manager.retention-policy/1.0`) must keep `keep_all_originals`,
  `retain_unknown_effects`, `retain_pending_operations`, and
  `retain_allowances` all `true`. Archival refuses `remove_original=True`
  (`original_preservation_required`, exit `3`).
- **Explicit migration with rollback:** only the explicit additive `v2 -> v3`
  migration is defined (`journal_evolution_meta` and `portable_binding` tables),
  requiring an explicit `migration_id`, `from_version`, `to_version`,
  `authority_ref`, and `migrated_at`. A verified backup is written before
  copy-on-migrate staging. All 12 v2 tables, unknown effects, pending
  operations, and budget allowances are verified verbatim before atomic swap.
  Interrupted migrations discard staged files without modifying the original.
  `rollback_migration` restores exact pre-migration bytes only after verifying
  the backup digest. Silent rewrites, v0/v1 migrations into v2/v3, and
  downgrades are refused (`unsupported_migration`, exit `3`).

## 5. Passive Shared-Helper Evaluation and Justified Deferral Record

Each candidate passive helper category was evaluated under the rule that
extraction requires **two working consumers needing identical semantics**, plus
a common conformance corpus covering admission, evidence, and recovery:

| Candidate helper | Consumers verified | Decision | Rationale |
| --- | --- | --- | --- |
| Canonical JSON & SHA-256 digest helper | Manager (`core.canonical`/`core.sha`) vs peers (external repos) | **Deferred** | Zero peer imports enforced; identical formula is frozen in the shared `sensei.candidate/2.0` spec and verified by conformance tests without a new runtime dependency. |
| Provider adapter helper | Single local consumer per product | **Deferred** | Manager delegates inference/execution to native product CLIs and owns no direct provider adapter. |
| Inference client helper | None in Manager | **Deferred** | Manager explicitly declares `direct_provider_execution` and `provider_fallback` unsupported. |
| Execution runner helper | Single product-local runner (`native.invoke`) | **Deferred** | Code, QA, and Review have distinct sandboxing, timeout, and effect semantics; premature extraction risks coupling authority. |
| Evidence-store helper | Manager SQLite journal vs peer bundle stores | **Deferred** | Storage schemas and retention invariants differ per product; cross-product exchange uses closed artifact references and manifest transfers instead. |

**Explicitly prohibited shared runtime components:**
No shared mutable journal, no shared scheduler, no shared credential broker,
and no shared retry authority may be extracted across Sensei products. Each
product retains independent ownership of its own journal, credentials, retries,
and native evidence.
