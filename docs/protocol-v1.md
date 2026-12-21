# Sensei Protocol v1 qualification examples

The [native catalog](native-catalog.md) preserves the original bytes.
The [Draft 2020-12 schema](../schemas/protocol-v1.schema.json) defines
six closed projections. Review owns the two existing schemas linked below.
All eight are **offline examples**. They authorize no implementation,
inference, retry, publication or delivery. None is passed to a native CLI
that expects its own closed input.

## Mapping and support

| Record | Source of truth | Tested reader and limits |
| --- | --- | --- |
| `sensei.task/1.0` | The [Code example](../examples/code-handoff/observations.json) binds the immutable task, role, revision, base and criterion. Only its scoped `propose_patch` maps to `implement`. The fixture requires Code, Review, QA and continuity. | Manager's example adapter compares the exact checkpoint and original task hash. The approved write scope and developer check IDs stay in those bytes. |
| `sensei.context/1.0` | Fixture policy requests the task for a local fixture. Observed inclusion and exclusion are unknown (`null`). | Manager checks the destination and digest. A request cannot establish what a provider actually received. |
| `sensei.operation/1.0` | Code uses the proposal binding and canonical task bytes. QA and keyed Code follow-ups use `sensei.manager.followup/1.0` and the retained request bytes. | Checks cover Code `submit`, readback of `record`, and follow-up `observe`, `cancel` and `reconcile` (pending `reconciliation_requested`, settled `already_recorded`, `cancellation_unsupported`, `not_sent` and `unknown`). `cancellation_unsupported` and `cancellation_confirmed: false` stay in the native follow-up record; the projection never manufactures confirmation. A missing run ID conveys no certainty about effects. |
| `sensei.artifact/1.0` | The pinned producer revision, logical kind, byte length and original SHA-256 replace transport paths. A QA evidence index refers to the same ordinal in the verified manifest. | Manager compares the two copies of the Code checkpoint. For QA it verifies the export, manifest, completion marker and each indexed leaf. Keep the original bytes for every reference. |
| `sensei.result/1.0` | The Code operation completed but assessment is pending. Completed QA execution can have a passed, failed or [incomplete assessment](protocol-v1.md#qa-reconciliation-obligation). Each result names its own full candidate digest. | Manager compares exact role, revision, outcome, evidence, obligations and effects. The fixture permits readback only. Token and cost usage are unknown. |
| [`sensei.review.request/1.0`](https://github.com/malsabbagh/review-sensei/blob/12054803528f7e9853c3a06096bffa485bcec90a/docs/protocol/review/v1/request.schema.json) | Review's pinned historical request, candidate, raw diff, inventory, configuration, context and snapshot. | Manager verifies original and normalized digests. The published Review inventory command and Manager agree on the patch. |
| [`sensei.review/1.0`](https://github.com/malsabbagh/review-sensei/blob/12054803528f7e9853c3a06096bffa485bcec90a/docs/protocol/review/v1/review.schema.json) | The original result, outcome and invocation. The finding example also binds its candidate finding and verification. | Manager checks both historical envelopes. A held finding with exit 0 still blocks. Neither example grants App approval. |
| `sensei.gate/1.0` | Either the Code checkpoint fixture policy (blocked) or a complete `sensei.manager.decision/1.0` snapshot bound to one common candidate across Code, Review, QA and continuity (`gate_projection`). | Manager checks both the blocked checkpoint gate and the passing common-subject gate (plus checkout-drift blocking and tampering refusals). Delivery is always unauthorized (`delivery_authorized: false`). |

## QA observation after restart

The [installed test](../tests/qualify_catalog.py) runs the local addition
baseline once. QA observes −1 where the check expects 5. That expected
mismatch qualifies the baseline. Manager then records
[`handoff --action observe`](native-handoff.md) without running QA again.

The test deletes the settings file and moves the source, workflow, QA plan
and run directory aside. Fresh Manager processes read both commands from
`events` and the settled QA receipt from `status`. Manager stores each
command receipt inside a payload with two keys, `kind` and `receipt`.
The [journal reader](../manager_sensei/core.py) reconstructs the command
acknowledgment by adding the event sequence to that receipt as `revision`.

| Journal event | Command ID | What the reader uses |
| --- | --- | --- |
| `native_submit.v1` | `submit-baseline` | The original settings digest retrieves the submitted bytes through `export-artifact`. |
| `native_followup.v1` | `inspect-1` | The observation identifies the same handoff `baseline-once` and binds the settled QA receipt. |

For this fixture, `events[].payload.receipt` has 12 fields for the
[submission](native-submit.md) and 18 for the [observation](native-handoff.md).
The corresponding command's `data` adds `revision` from the event's `seq`.

| Where the field appears | Fields |
| --- | --- |
| Both commands | `schema`, `command_id`, `workflow_id`, `task_id`, `task_revision`, `attempt_id`, `handoff_operation_id`, `request_sha256`, `handoff_sha256` |
| Only `sensei.manager.submission/1.0` | `acknowledgement`, `behavior_digest`, `handoff_revision` |
| Only `sensei.manager.followup/1.0` | `submission_id`, `action`, `outcome`, `component`, `native_run_id`, `effects`, `receipt_sha256`, `unresolved`, `cancellation_confirmed` |

The test requires the listed fields and checks their values for each
command separately. Additional fields can coexist with these examples.
It also matches the submission's `handoff_revision` to the sequence of
the original `dispatch.v1` event for `baseline-once`.
It compares both request digests with the original settings bytes before
checking the projection. The projection reader only receives journal data.

The [example reader](../tests/protocol_examples.py) builds the operation
from the recovered bytes, the nested `native_followup.v1` command receipt
and the settled QA receipt. Before
submission the test fixes the expected subject using the plan's workflow,
task `qualify`, revision 1 and role `qa`. Both command receipts identify the
workflow, task and revision. Status supplies the role. Effects are
`confirmed`. The QA bundle path stays local and
`component_run_ref` is `null`.

A second export using the projected `request_sha256` must reproduce the
original settings, including the final newline. Replaying `inspect-1`
leaves the status and event history unchanged. The temporary plan path
makes the request digest specific to each run. The test uses the locked
schema and leaves the static examples and their digests unchanged.

Run this check in the [installed catalog environment](native-catalog.md#reproduce)
outside the source trees.

```sh
python -I -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_catalog.py -k test_installed_observe_projection -v
```

## Code checkpoint round trip

The [installed catalog test](../tests/qualify_catalog.py) uses an operator
journal for the [addition example](code-handoff-examples.md). Two synthetic
observations precede the pinned Code checkpoint. Only Manager runs during
this test. No command submits work to Code.

| Manager input | Effect on readback | Handoffs used | What remains open |
| --- | --- | --- | --- |
| `observe` a preflight decision | `not_sent` | 0 | No operation to reconcile. The preflight label identifies no Code run. |
| `observe` the original handoff with an uncertain outcome | `unknown` | 1 | Reconcile that handoff without submitting another. |
| `record` the frozen checkpoint for that handoff | `confirmed` | 1 | Assessment stays `pending`. Code, Review, QA and continuity remain outstanding. |

At `record` time, Manager must be able to read the file at the artifact
path in the receipt. It refuses a reserialized copy with the same JSON value
and length under the original digest. After the test removes the checkpoint,
plan and receipt files, `export-artifact` must return the producer's exact
bytes, including the final newline. The adapter rebuilds
all six Code example records from those bytes and the pinned Manager inputs.
The journal still reports `operator_attestations` and `gate` exits 3.

After restart, the test reads the one `record` event from `events` and
matches its `payload.receipt` to the `implement` task in `status`. The
event's `operation_id` becomes the new `command_id` (`retain-confirmed`).
The receipt still names handoff `op-implement` and the original Code run.
The exported checkpoint supplies the task revision and `task_sha256`,
which identifies the original Code request. The test compares the serialized
operation with the pinned `submit` example. Only `command` and `command_id`
change from `submit` and `proposal-1`. Readback never reissues `record`.

## QA evidence round trip

The [two invoice results](../examples/protocol-v1/projections.json) each
reference seven retained files. The [installed test](../tests/qualify_catalog.py)
removes the input copy and restores those files in a fresh directory.
It looks up bytes by SHA-256, checks each length and binds the projected
`qa-sensei` producer to the QA revision in the [native catalog](native-catalog.md).
Each case in the [QA vectors](https://github.com/malsabbagh/qa-sensei/blob/976dbd95b3963a77de3453be0dc24b854b9c8b9d/fixtures/manager-m1/v1/vectors.json)
pins the original files by relative path in its `sha256` map.

| Evidence kind | Restored file | Source of the expected digest |
| --- | --- | --- |
| `qa_export` | `export.json` with the original `qasensei` labels and historical paths | QA case |
| `qa_bundle_manifest` | `bundle/manifest.json` | QA case |
| `qa_complete_marker` | `bundle/COMPLETE`, separate from the index | QA case |
| `indexed.N` | The relative path at zero-based position `N` in the manifest, under `bundle/` | Verified manifest entry |

The four indexed files here are stdout, stderr, the plan and the receipt.
Keep the separately pinned `candidate.json` alongside the export. Its
normalized digest must match the result's `candidate_sha256`. QA reads
the restored native files and never needs the historical checkout.

Withholding even the empty stderr log blocks `qa-sensei verify-export`
with exit 2. Restoring it lets the verifier return each original export
byte for byte with exit 0. The separate `qa-sensei gate` still fails the
325-cent baseline (exit 1) and passes the 725-cent candidate (exit 0).

The installed `test_full_qa_result_restores_all_69_references` case uses
the [pinned QA CLI](https://github.com/malsabbagh/qa-sensei/commit/8e81258c45ecf58872321c43bb0cb746b710c0c6)
to run 32 local arithmetic checks once. Their distinct stdout and stderr
logs, the plan and the receipt fill all 66 manifest entries. The export,
manifest and completion marker bring the projected result to 69 references.
Each check writes its JSON answer to stdout and fills the rest of its
[1 MiB combined log allowance](https://github.com/malsabbagh/qa-sensei/blob/8e81258c45ecf58872321c43bb0cb746b710c0c6/docs/native-evidence.md#storage-and-qualification)
with synthetic diagnostics on stderr. The 32 MiB total counts only logs.
The plan, receipt, manifest, export and marker all require separate storage.

After the original bundle and export are gone, the test validates the
serialized result and restores the files from Manager's retained bytes.
It measures each restored pair against `qa-sensei capabilities --json`
and counts every log once. It supplies the frozen candidate separately.
`qa-sensei verify-export`
returns the original export byte for byte (exit 0). All 32 mismatches
remain failures and `qa-sensei gate` exits 1 without rerunning a check.

### Mixed invoice results

The [mixed invoice tests](native-catalog.md#mixed-invoice-replay) give the
[example mapper](../tests/protocol_examples.py) the receipt from a fresh
Manager process and the eight files recovered with `export-artifact`.
The [QA mapping](https://github.com/malsabbagh/qa-sensei/blob/8e81258c45ecf58872321c43bb0cb746b710c0c6/fixtures/manager-m1/v1/vectors.json)
supplies the expected assessment. The test pins each file before import.
The pilot verifies the QA build revision separately from the fixture bytes.

When the invoice total is wrong, the serialized `sensei.result/1.0` has
execution `completed`, assessment `failed` and effects `confirmed`. Its
`invoice-total` criterion fails and `cart-total` passes. The test checks the
candidate digest, both criteria and all eight references against the original
bytes, including the five indexed entries in manifest order.

The cart-only Manager task illustrates why the result keeps every QA check.
The task names only `cart-total`, which passed. QA also checked the invoice
and failed it. Manager reports the one requested criterion and a failed
task. The [QA mapping](https://github.com/malsabbagh/qa-sensei/blob/8e81258c45ecf58872321c43bb0cb746b710c0c6/fixtures/manager-m1/v1/README.md#proposed-result-mapping)
requires both outcomes in the result. Its assessment stays `failed`.

After restart the mapper matches the export, manifest, completion marker
and native QA receipt to the Manager receipt by kind, producer, digest and
byte count. It compares each exported outcome with the original QA check.
The plan from the `native_init.v1` event identifies the workflow, source
and QA task. Its criteria must be required QA checks. Without the plan the
Manager receipt and export must name exactly the same checks.

### QA reconciliation obligation

In `sensei.result/1.0`, `qa.resolve_evidence_or_effects` means the original
QA observation still requires reconciliation. It maps only the exact
Manager obligation `resolve QA evidence or effects` in this row.

| QA execution | QA verdict and result assessment | Manager task | Effects | Result obligations |
| --- | --- | --- | --- | --- |
| `completed` | `incomplete` | `blocked` | `unknown` | `["qa.resolve_evidence_or_effects"]` |

The invoice stays `blocked` and the cart stays `passed` even when the
Manager task requests only the cart. The result retains all eight QA
references. The original reason and obligation text remain in the Manager
receipt. Missing, additional or unfamiliar obligations cause
`invalid_projection`. A `passed` or `failed` verdict needs the same Manager
state and an empty obligation list.

The ID names the reason for a hold. To identify the work, use the original
workflow, task and `handoff_operation_id` from the retained receipt.
The [native decision](gate-decision.md#how-to-read-the-result) identifies
that same task and operation in `unresolved_operations` and hashes the
original obligation text. Reading the result leaves the operation open
and delivery blocked.

## Review evidence round trip

The [installed catalog test](../tests/qualify_catalog.py) imports the
[clean and advisory examples](https://github.com/malsabbagh/review-sensei/tree/12054803528f7e9853c3a06096bffa485bcec90a/tests/fixtures/review-protocol/v1)
into separate Manager operator journals. Each `observe` records one existing
operation. Both examples have exit 0, confirmed execution and publication
`not_requested`. The original Review 0.9.4 envelopes remain artifacts.

After removing the staged inputs, the test runs `manager-sensei resume`
and `export-artifact` in fresh processes. It compares the original bytes of
the request, review, candidate, patch, inventory, configuration, context,
snapshot, result and outcome. The advisory also retains the finding and
verification files.

| Example | Files restored | Outstanding Review work on resume |
| --- | --- | --- |
| Clean | 10 | None |
| Advisory | 12 | `review.finding.1` requires reconciliation of the original operation |

Review 0.9.5 reads the exported patch with `plan --diff-inventory-only`.
Its output must match all 269 bytes of the historical inventory. The test
compares the ordered paths and hunks with the recovered coverage and checks
the normalized coverage and verdict digests against the review envelope.
Both Manager gates exit 3. Neither example starts a review or grants approval.

From the [installed catalog environment](native-catalog.md#reproduce), run
this check outside the source trees.

```sh
python -I -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_catalog.py -k test_installed_review_round_trip -v
```

## Follow-up operation projections (`observe`, `cancel`, `reconcile`)

`followup_operation` in [`tests/protocol_examples.py`](../tests/protocol_examples.py)
projects `sensei.manager.followup/1.0` events to closed `sensei.operation/1.0`
records for `observe`, `cancel` and `reconcile` across `code`, `review` and `qa`:

- `cancel` requires `outcome: "cancellation_unsupported"` and
  `cancellation_confirmed: false`; any manufactured confirmation is refused.
- `reconcile` requires `outcome: "reconciliation_requested"` when unresolved or
  `"already_recorded"` when settled against a retained receipt.
- `effects` accepts only native `confirmed`, `not_sent` or `unknown`. When no
  receipt exists, `effects` must be `unknown` or `not_sent` and `unresolved` must
  be `true`. Both lack a `component_run_ref` without collapsing into each other.
- Non-Code roles (`qa-sensei`, `review-sensei`) reject any non-null
  `native_run_id`. Keyed Code follow-ups retain the bound `native_run_id`.
- `sensei.operation/1.0` does not carry `outcome` or `cancellation_confirmed`;
  those remain in the native `sensei.manager.followup/1.0` record (with exit 3 on
  `cancel`).

## Common-subject passing gate projection

`gate_projection` in [`tests/protocol_examples.py`](../tests/protocol_examples.py)
projects `sensei.manager.decision/1.0` plus the retained report and native plan
to closed `sensei.gate/1.0`. It verifies `plan_sha256`, `policy_sha256`,
`behavior_sha256`, `evidence_sha256` and `candidate_sha256`, confirms all four
roles (`code`, `review`, `qa`, `manager`) bind the one common candidate subject
when passing (while `qualify` retains the distinct baseline subject), requires
empty obligations and verified `current_candidate` (when checked) on `passed`,
turns checkout drift into `blocked` with `obligations: ["current_candidate"]`,
and enforces `delivery_authorized: false`.

## Evidence and refusal rules

- Map native effects `confirmed`, `not_sent` and `unknown` without conversion.
  `pending` may describe an unfinished assessment or operation. A publication
  that was never requested is `not_requested`. Refuse either as a native effect.
  A confirmed observation can still describe a failed check.
- The catalog defines commit, byte and evidence bounds. QA can have 66
  indexed entries plus the export, manifest and original completion marker.
  Resolve original paths only inside the reader's verified copy. Do not
  infer a producer from a filename or a caller-supplied name.
- SHA-256 of canonical JSON binds each proposed record separately. Code policy
  is the object with `required` in order (`code`, `review`, `qa`, `continuity`),
  `publication` set to `not_requested` and `source_task_sha256` set to the
  Code submission's request digest. A gate hashes the full projected result.
  Original artifacts always use their raw byte digests.
- [Installed tests](../tests/qualify_catalog.py) first pin the files, then
  [rebuild each record](../tests/protocol_examples.py) from the verified
  catalog and trusted fixture policy. They require strict JSON, a supported
  schema and exact agreement. Even a schema-valid substitution of an
  outcome, role, identity, leaf, criterion or policy fails this check.

## Reproduce the comparison

Follow the [installed instructions](native-catalog.md#reproduce). The
[lock](../examples/protocol-v1/projection-lock.json) pins the schema,
[examples](../examples/protocol-v1/projections.json) and every normalized
record. Its SHA-256 is
`62f8dee0bc4ab3c5f0565fc3f855f2ef9930ff7f723892ee9b2325ad369bce24`.
The separate native catalog retains Review's own schema and example digests.
Reproduce the entire comparison after changing a producer or reader.

To update a proposed field, review the original inputs first. Rebuild
the examples and hash each normalized record independently. Update
the two raw file digests and the normalized entries in the lock, then
compare `shasum -a 256 examples/protocol-v1/projection-lock.json` with
the test constant, archived copy check and documentation. The installed
suite verifies the underlying schema and examples before comparing
individual records. A lock change alone cannot establish compatibility.
