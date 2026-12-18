# Retained command acknowledgments

In the fixed v1 journal, a command ID names its original canonical command.
If a caller loses a response, it can retry the same ID and command. The
existing acknowledgment does not claim another task, advance the revision,
repeat a native call, or refill the original allowance. A changed command
under that ID returns `operation_conflict`. A different ID still has to
pass the current revision and task reservation checks.

Readback compares the retained acknowledgment to its committed event and
revision. A receipt acknowledgment must still describe the original task,
receipt digest and outcome. A Review capture must still have the original
observed exit status and artifact digests. Missing or inconsistent records
return `operation_evidence_mismatch` for a retry; recovery does not treat
them as new work or confirmed output. Preserve the journal and resolve the
original operation rather than allocating a replacement.

This is a consistency check on Manager's trusted local journal. It does not
authenticate an imported database, authorize cancellation or move component
state into Manager. It does not change the database layout or rewrite
historical records. The archived digest-only Muse settlement remains readable
as historical evidence, not as a current pass. Native dispatch still reports
the current workflow when the original intent is retried; it does not
redispatch that intent.

For a new native dispatch, [`submit`](native-submit.md) separates the
command from the handoff. It retains the original input bytes and
reservation in the same transaction, including on process interruption.

This control addresses the existing v1 replay boundary of
[Manager #18](https://github.com/malsabbagh/manager-sensei/issues/18).
[Follow-up commands](native-handoff.md) distinguish observation,
reconciliation and unsupported cancellation for a submitted operation.
Remote cancellation requires its own verified native acknowledgement.
