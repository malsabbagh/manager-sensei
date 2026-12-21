# Failure handling and recovery for `manager-sensei-operate`

## Exit codes

| Exit code | Meaning | Next action |
| --- | --- | --- |
| `0` | Command succeeded, or gate scope passed (`delivery_authorized: false`). | Report facts and next safe step. |
| `2` | Invalid CLI, malformed JSON, missing journal (`workflow_missing` / `initiative_missing`), or malformed `--scope`. | Check arguments and journal path; no journal is created on read. |
| `3` | Policy/state refusal or held/failed gate (`task_blocked`, `unsupported_journal`, `idempotency_conflict`, `operation_conflict`, `stale_sequence`, `revision_conflict`, `writer_busy`, `cancellation_unsupported`, `receipt_mismatch`, `stale_candidate`, `stale_approval`, `supersede_held`, `initiative_disabled`, `native_evidence`). | Inspect `ok`, `error.code`, or `data.decision` and resolve the exact blocker before retrying. |
| `4` | Local I/O or SQLite error (`local_operation_failed`, `reconciliation_io_failed`). | Preserve the journal and inspect disk/permissions before retrying. |

## Key recovery rules

- **Two different exit-3 outcomes**: on `gate`, exit `3` with `ok: true` means a valid report/decision that is held or failed; on `claim`/`advance`/`record`/`handoff`, exit `3` with `ok: false` means a refused transition. Always inspect `ok` and `error.code` or `data.decision`.
- **Lost response**: repeat the exact same `command_id` / `operation_id` and identical input bytes. Manager returns the original acknowledgment (`replayed: true` on v2) with zero extra handoff charge. Never reuse a `command_id` with a modified payload (`idempotency_conflict` / `operation_conflict`, exit `3`).
- **Unsupported cancellation**: `handoff --action cancel` and `initiative handoff --action cancel` exit `3` with `outcome: "cancellation_unsupported"`. Never treat this as a confirmed stop or launch a replacement.
- **Interrupted handoffs (`initiative resume`)**: reconciles staged child receipts and transitions unverified `launch_claimed` handoffs to `unknown` without double-charging `budget_ledger`. Repeating `initiative resume` is idempotent.
- **Writer lock (`writer_busy`) and supersede (`supersede_held`)**: only one active Code writer may hold `writer_lock` at a time. Reconcile active/unknown handoffs before advancing another Code story or running `initiative supersede --commit`.
- **Journal version mismatch (`unsupported_journal`)**: use `initiative status`/`initiative gate` for v2 coordinator journals and `status`/`gate` for v0/v1 journals (including `children/<story_id>.rev<N>.sqlite`). Top-level `report` and `events` read all versions safely.
- **Rollback kill switch (`MANAGER_INITIATIVE_DISABLED=1`)**: blocks fresh `advance` and `supersede --commit` (`initiative_disabled`, exit `3`), while `status`, `gate`, `resume`, `record`, `events`, `report`, and exact replays stay available.
