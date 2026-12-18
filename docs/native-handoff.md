# Inspect one original submission

Use `handoff` with a [native submission receipt](native-submit.md).
It records a fresh command against the original task, attempt and handoff.
The command cannot start work or allocate a replacement. This interface
does not accept older `dispatch` IDs without a matching submission.

```sh
rev=$(manager-sensei status --db workflow.db | jq -r .data.revision)
manager-sensei handoff --db workflow.db --action observe \
  --command-id inspect-1 --submission-id submit-baseline \
  --handoff-operation-id baseline-once --expected-revision "$rev"
```

Use a different command ID and the latest revision for each new action.
Manager checks the expected revision when committing a new request.
Reads of the same saved request still work with a stale revision.
On response loss repeat the same arguments. The command returns the
original observation, even if a later command has recovered the task.
Use `status` or a fresh observation to see the latest state.

| Action | What Manager commits | What follows |
| --- | --- | --- |
| `observe` | `observed` and the original receipt digest, if one exists | Reads only the local journal. No component call. |
| `cancel` | `cancellation_unsupported`, exit 3 | No stop request. This route has no qualified native cancellation acknowledgment. No timeout, missing ID or human request confirms cancellation. |
| `reconcile` | `already_recorded` for settled work or `reconciliation_requested` for outstanding work | Only the winner of a new pending request asks the existing adapter to reconcile the original operation, with dispatch disabled. The owner may finish an eligible settlement. The acknowledgment describes the request, even when completion is still unknown. |

A successful command records a `native_followup.v1` event and an immutable
`sensei.manager.followup/1.0` acknowledgment. The envelope's `ok` reports
that the observation was recorded. For cancellation always check the exit
and `outcome`. The original request SHA-256, handoff SHA-256, revision and
identities identify the operation. Only a bound Code run ID is reported
as `native_run_id`. A Review directory or QA bundle path stays private.
A null run ID alone tells you nothing about effects. Read `effects` and
`unresolved` separately. Candidate observation can be confirmed while
acceptance still awaits independent Review.

An interruption after recording the request may leave reconciliation
unfinished. A later settlement write can also fail after acknowledgment.
In that case `reconciliation_io_failed` (exit 4) reports the saved request.
Malformed observations can return `reconciliation_invalid` (exit 2).
Native refusals retain their own codes. A recorded blocked observation
remains visible through `status` even when the command itself succeeded.

Replaying the acknowledgment never invokes a tool. Use
`status` first. For an outstanding operation use a fresh reconciliation
command or `resume`. Keep the original limits, obligations and accounting.
No additional authority or allowance comes from any of these actions.
An integrity refusal requires preserving the original journal and evidence.

Receipt ingestion still uses its own record ID. Operator `record` cannot
substitute for native settlement. Native adapters retain `native_receipt.v1`
under a separate ID derived from the complete receipt. The [installed
controls](../tests/qualify_handoff.py) check response loss, conflicting
evidence, interrupted QA, concurrent reconciliation, failed settlement writes and operator record
replay. A Code refusal with `not_sent` and an interrupted QA operation with
`unknown` both lack a returned run ID. Only the latter spent a handoff in
this control. The cases use synthetic inputs.
