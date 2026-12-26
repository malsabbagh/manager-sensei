# Sensei Durable Workspace and Checkpoint Contract v1 (Normative)

**Status:** Normative contract freeze for [ManagerSensei #124](https://github.com/malsabbagh/manager-sensei/issues/124) under [Epic #123](https://github.com/malsabbagh/manager-sensei/issues/123).
**Contract version:** `1.0.0`
**Layout version:** `1`
**Dependencies:** None (language-neutral JSON / JSONL / content-addressed files). Each Sensei CLI implements this specification independently without installing peer CLIs, sharing a runtime package, or writing to a peer's database.

> [!IMPORTANT]
> This specification defines **interoperability envelopes, layout rules, and verification invariants** only. It does **not** create a shared daemon, global scheduler, central writable SQLite database, generic retry engine, or cross-product dispatch authority. Implementations (`#125`, Code `#139`, Review `#867`, QA `#65`) remain separate from this contract and its illustrative golden fixtures.

## 1. Opt-In Root Resolution and Precedence

When no workspace option is configured, each CLI **must** retain its existing standalone default behavior.

When configured, all four CLIs resolve the private workspace root in strict precedence order:

1. Explicit CLI flag: `--sensei-dir PATH`
2. Environment variable: `SENSEI_DIR`
3. Project configuration field: `workspace.root` supplied via `--config PATH` (relative paths **must** resolve against the **configuration file's parent directory**, never the shell `cwd`)
4. Unset: standalone legacy default (`configured: false`, `source: "unset"`)

### Validation and Fail-Closed Rules
- Empty or whitespace-only explicit values, NUL bytes, or non-string values **must** fail closed (`invalid_workspace_root`).
- Conflicting explicit roots (for example, duplicate conflicting `--sensei-dir` invocations or disagreeing explicit root overrides) **must** fail closed (`conflicting_workspace_root`), never silently pick one.
- Symlink roots or non-directory roots (when present on disk) **must** fail closed (`unsafe_workspace_path`).
- Relative config paths resolve strictly relative to the config file's parent directory.
- Invalid explicit settings **must never** silently redirect to a default or temporary directory.

## 2. Directory Layout (Layout Version 1)

```text
<sensei-root>/
  workspace.v1.json                              # Immutable layout & workspace identity
  <product>/v1/runs/<run-namespace>/             # product ∈ {manager-sensei, code-sensei, review-sensei, qa-sensei}
    manifest.json                                # Run identity, subject, native store locator, writer eligibility
    design/                                      # Revisioned high-/low-level design snapshots (<id>.rev<N>.<sha12>.json)
    stories/                                     # Revisioned story snapshots (<id>.rev<N>.<sha12>.json)
    tickets/                                     # Ticket reference snapshots (<id>.rev<N>.<sha12>.json)
    checkpoints/                                 # Native-owned store locator/DB + *.checkpoint.json exports
    artifacts/sha256/<digest>                    # Immutable content-addressed artifact bytes
    events/                                      # Native-sequenced, correlated causal event exports (*.jsonl)
    status/                                      # Disposable, rebuildable derived view (never authoritative)
      derived-status.json
      timeline.md
```

### Safe, Collision-Free Run Namespaces
To prevent alias collisions across repositories or products while keeping paths readable:

```text
<run-namespace> = <sanitized-native-run-id>--<sha256(repository_id + "\0" + native_run_id)[:12]>
```

- `<sanitized-native-run-id>` allows only `[A-Za-z0-9._-]`, trimmed to at most 48 characters.
- Path traversal (`..`, `/`, `\`, leading `.`, NUL) is forbidden (`invalid_run_namespace`).
- Every run manifest binds `(product, repository_id, native_run_id, run_namespace)`. If an existing `manifest.json` in `<run-namespace>` binds a different `product`, `repository_id`, or `native_run_id`, implementations **must** refuse (`run_namespace_collision`).
- Two repositories using the same native run ID (e.g., `run-001`) produce distinct hashes and cannot collide.

## 3. Three-Tier Authority Model

| Tier | Files | Authority | Mutability |
| --- | --- | --- | --- |
| **1. Authoritative Native Store** | Product-private SQLite (`initiative.sqlite`, child `*.sqlite`, Code DB), QA frozen oracle/evidence bundles, Review hosted PR ledger | **Sole source of execution, approval, lock, and effect authority** | Native owner only |
| **2. Immutable Redacted Exports** | `workspace.v1.json`, `manifest.json`, `artifacts/sha256/<digest>`, `checkpoints/*.checkpoint.json`, `events/*.jsonl`, `design/`, `stories/`, `tickets/` | Verifiable read-only interchange and audit evidence; **never grants approval or dispatch authority** | Write-once / content-addressed |
| **3. Disposable Derived Views** | `status/derived-status.json`, `status/timeline.md` | Human inspection and causal summary; **never authoritative** (`authoritative: false, disposable: true, dispatch_authority: false`) | Delete and rebuild at any time |

Editing a snapshot, manifest export, or derived status file **cannot** modify native approvals, change scope, waive a gate, or authorize dispatch/retry.

## 4. Schema Catalog (`schemas/workspace-v1/`)

All schemas use JSON Schema draft 2020-12 with `additionalProperties: false`:

| Schema Identifier | File | Purpose |
| --- | --- | --- |
| `sensei.workspace.root/1.0` | `workspace-root.schema.json` | Root layout version, opaque `workspace_id`, privacy & backend policy |
| `sensei.workspace.run-manifest/1.0` | `run-manifest.schema.json` | Run namespace, product, subject, native store locator, writer eligibility, freshness |
| `sensei.workspace.artifact-ref/1.0` | `artifact-ref.schema.json` | Exact SHA-256, byte size, media type, relative path, producer, provenance, redaction flags |
| `sensei.workspace.checkpoint/1.0` | `checkpoint.schema.json` | Stage checkpoint projection, original native operation ID, sequence, acknowledgment, next safe action |
| `sensei.workspace.event/1.0` | `event.schema.json` | Native-sequenced event export with causal parent references |
| `sensei.workspace.capabilities/1.0` | `capability-matrix.schema.json` | Per-stage declared capability matrix (`inspect`, `reconcile`, `resume`, `replay`, `hold`) |
| `sensei.workspace.derived-status/1.0` | `derived-status.schema.json` | Rebuildable read-only timeline & per-product/role status |
| `sensei.workspace.design/1.0`, `sensei.workspace.story/1.0`, `sensei.workspace.ticket/1.0` | `snapshot-records.schema.json` | Immutable revisioned design, story, and ticket snapshots |

### Key Normative Enumerations
- `product`: `manager-sensei | code-sensei | review-sensei | qa-sensei`
- `authority_mode`: `native_authoritative | adopted_native | projected_from_remote | read_only_replica`
- `writer_eligibility`: `eligible_native_owner | inspect_only | held_requires_reconcile`
- `acknowledgment_state`: `not_started | intent_committed | dispatched_unacknowledged | receipt_staged | acknowledged | not_sent | unknown | superseded`
- `execution_state`: `not_started | running | completed | failed | cancelled | unknown`
- `effect_certainty`: `not_requested | not_sent | pending | confirmed | unknown`
- `next_safe_action`: `inspect | reconcile | resume | replay | hold | unsupported`
- `freshness.mode`: `fresh_readback | last_seen_export | offline_archive`
- `storage_backend.kind`: `local_private_fs | hosted_durable_private | unavailable`
- `presence`: `present | absent | stale | corrupt | incompatible_version`

## 5. Version Negotiation and Fail-Closed Compatibility

- Major versions are strict: a v1 reader accepts only `layout_version == 1` and schema identifiers ending in `/1.0`.
- Unknown schema identifiers, unsupported major versions, or unexpected fields **must** fail closed (`unsupported_schema_version` / `unsupported_layout_version`).
- Readers **must** distinguish:
  - **Absent peer** (`presence: "absent"`): expected in standalone runs; **never** a failed gate or error by itself.
  - **Incompatible peer version** (`presence: "incompatible_version"`): explicit refusal/unsupported status, not coerced to v1.
  - **Fresh readback** (`fresh_readback`) vs **last-seen export** (`last_seen_export`) vs **offline archive** (`offline_archive`): cached exports cannot impersonate live native authority.
  - **Inspect-only replica** (`authority_mode: "read_only_replica"`): `writer_eligibility` **must** be `inspect_only` or `held_requires_reconcile`, **never** `eligible_native_owner`.

## 6. Recovery, Reconciliation, and Hosted Durable Backend Rules

- **Before intent:** No native effect recorded; native owner may initiate one eligible original operation.
- **After intent, launch uncertain:** Reconcile exact `native_operation_id`; if inconclusive, **hold** (`next_safe_action: "hold"`). Never launch a replacement call blindly.
- **After effect, acknowledgment lost:** Read back native original receipt/state, preserve original identity; zero duplicate charges, writes, checks, or approvals.
- **After durable receipt, before derived export:** Complete export/status projection locally from validated receipt; replay twice produces zero additional native effects.
- **Changed subject, plan, or authority:** Old artifacts remain inspectable only; new requirement/candidate creates a new revision or new authorized operation, never a resume of the old one.
- **Hosted ephemeral jobs:** Require a qualified `hosted_durable_private` backend surviving job loss with single-writer ownership and original-operation reconciliation. GitHub Actions caches (`actions_cache`) and writable shared network SQLite (`shared_network_sqlite`) are **forbidden** as authoritative writer stores and **must** fail closed (`unsupported_storage_backend`). When durable state is unavailable, report `unavailable` and **hold**.
- **Read-only copy vs writer:** Copying a SQLite DB or archive produces a `read_only_replica` (`inspect_only`). Resuming a writer requires the owning product's verified native identity/fence/lineage rules.

## 7. Artifact Integrity and Bounded Redaction

- Content-addressed blobs live at `artifacts/sha256/<sha256>` (relative path strictly validated, no symlinks, no traversal).
- Every `ArtifactRef` binds exact lowercase 64-hex `sha256`, exact byte count `bytes >= 0`, `media_type`, `producer`, `schema_version`, `subject_ref`, and `classification`.
- Verification checks byte existence, exact length, exact SHA-256 digest, and non-symlink regular file status. Digest mismatch, size mismatch, missing orphan, or wrong media type **must** fail closed (`artifact_digest_mismatch`, `artifact_size_mismatch`, `artifact_missing`, `artifact_media_type_mismatch`).
- Shared exports **must** be bounded and redacted:
  - `contains_secrets: false` and `contains_raw_prompt: false` are mandatory.
  - Strings are scanned for known credential/token/private-key patterns (`secret_leak_detected`).
  - `redacted_reason` is bounded (at most 512 characters).

## 8. Causal Event Ordering and Timeline Reconstruction

- Event files (`events/*.jsonl`) contain immutable records keyed by `(product, run_id, event_id)` with producer-local monotonic `native_sequence >= 0`, `correlation_id`, and `causal_parent_event_ids`.
- Timeline reconstruction **must**:
  1. Deduplicate identical `(product, run_id, event_id)` entries across repeated or out-of-order exports.
  2. Reject conflicting payloads for the same `(product, run_id, event_id)` or sequence regressions within a producer run (`corrupt_event_log`).
  3. Order events strictly by causal edges (`causal_parent_event_ids`) and same-producer `native_sequence` — **never** by wall-clock timestamps (`emitted_at`).
  4. Report `causal_order_status: "partial_order_unknown_concurrent"` when independent events have no causal relationship, with explicit `unrelated_pairs` / `causal_components`.
- Destroying `status/` and rebuilding from verified immutable exports yields identical deterministic JSON (and deterministic Markdown rendering).

## 9. Non-Destructive Migration, Adoption, Retention, and Rollback

- Existing standalone layouts are **never** destructively migrated or overwritten.
- Explicit discover/adopt registers an existing native store in place (recording canonical path, inode/dev where applicable, schema version, and identity fingerprint) with `authority_mode: "adopted_native"`.
- Quiescent backup/restore uses each product's native consistent backup boundary (for SQLite: no live `-wal`/`-shm`/`-journal` sidecars during archive capture).
- Rollback of an adoption removes **only** workspace projection files while leaving the original authoritative native store intact.
- Retention policy (`retention_policy`) must preserve all originals, unknown effects, pending operations, and allowance/budget records (`keep_all_originals: true`, `retain_unknown_effects: true`, `retain_pending_operations: true`, `retain_allowances: true`).

## 10. Per-Product Native Capability Matrix Summary

Every product publishes its own `sensei.workspace.capabilities/1.0` matrix declaring per-stage support for `inspect`, `reconcile`, `resume`, `replay`, and `hold` (where `hold` **must** always be `"supported"` and `read_only_copy_resumable` **must** always be `false`):

- **manager-sensei:** Authoritative `initiative.sqlite` (v2) and bound child `*.sqlite` (v1), `#118`/`#140` planner stage artifacts, single-writer lock & child inode/lineage fence.
- **code-sensei:** Authoritative Code run DB, keyed attempts, worktree lease/generation, candidate/build/handoff receipts.
- **review-sensei:** Authoritative local session ledger (standalone) and hosted v6 PR-resident ledger + coordinator (hosted); local projection is rebuildable.
- **qa-sensei:** Authoritative frozen oracle, expected pins, native observations, and immutable evidence bundles.

## 11. Golden Fixtures and Pinning

Language-neutral positive and negative fixtures live in `fixtures/workspace-v1/` with exact SHA-256 digests and byte lengths pinned in `fixtures/workspace-v1/MANIFEST.json`. Peer repositories should pin the commit SHA of `#124` and the SHA-256 of `fixtures/workspace-v1/MANIFEST.json` before implementing native adapters.
