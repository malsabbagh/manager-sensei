# Recover a native submission by command ID

Use `submit` when the caller needs the original reservation receipt in
addition to the current workflow. It uses the same fixed adapters,
trusted settings file, approvals, preflight, one-attempt limit and
post-reservation checks as [`dispatch`](native-pilot.md).
Choose one of these entry points for each new task.

```sh
manager-sensei submit --db workflow.db --task-id qualify --task-revision 1 \
  --command-id submit-baseline --handoff-operation-id baseline-once \
  --expected-revision 1 --input baseline-settings.json
manager-sensei status --db workflow.db
```

This example assumes an initialized native v1 journal at revision 1.
Replace the task and settings with those of the approved plan. Keep the
settings file private. Manager stores its original bytes, including JSON
whitespace, with the journal. Do not include credentials. For keyed Code,
the settings still refer to the original operator-owned implementation
run. A Manager command cannot start a second implementation or grant
permission for a provider call.

## What the response proves

A successful `submit` returns `sensei.manager.submission/1.0` under `data`.
`acknowledgement: reserved` means one handoff was committed. It makes
no claim of execution, effect confirmation, cancellation or acceptance.
Use [`handoff`](native-handoff.md) to record a new observation, cancellation
refusal or reconciliation request for this submission.
Use `status` for the observed component reference and task state,
`resume` to reconcile original pending work and `gate` for readiness.

- The workflow and task ID, immutable task revision 1, attempt ID and
  behavior digest bind the plan. `request_sha256` covers the exact input
  bytes. `export-artifact` can recover those bytes to a new private file.
- The command ID and handoff operation ID must be different and unused.
  Prefixes `receipt.` and `capture.` are reserved for native evidence
  regardless of case. The settings file can be at most 1 MiB.
  The handoff binds the original native intent. `handoff_sha256` covers
  the canonical Manager handoff including its original revision.
- `handoff_revision` is the sequence of that intent. `revision` is the
  next sequence, for its submission receipt. Native work may since have
  advanced the journal. Read the current revision before new commands.

## Lost responses and failures

Repeat the identical `submit` command after response loss. The original
expected revision remains valid for this retry. A changed file, even with
equivalent parsed JSON, is a different submission. Replaying the original
receipt performs no component call. If the process stopped after reservation,
the original effect may still be unknown. Inspect the original operation.
Neither a timeout nor the receipt authorizes a replacement launch.

A fresh command for an already used handoff, an old task revision and a
stale new request all refuse. A changed original reservation or missing
bytes also prevent a successful replay. Do not delete or regenerate evidence
to force progress.

## Journal compatibility

Native journal format 1 keeps its existing tables. This opt-in operation
commits the original `dispatch.v1` event, a new `native_submit.v1` event
and the settings blob in **one** transaction before launch. Only the first
new reservation can launch. Readback checks the original event and both
acknowledgments. Older `dispatch` operations retain their original behavior.
Use the initiating Manager version for submission recovery. Downgraded
clients cannot reconstruct the new command receipt from `status`.

[Installed controls](../tests/qualify_submission.py) exercise conflicting
and concurrent commands, rollback between events, a lost response after
QA execution and replay after Code has accepted the original typed Review.
The Code and Review responses are synthetic. The test grants no live route,
remote cancellation or delivery authority.
