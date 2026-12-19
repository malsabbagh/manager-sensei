# Inspect and reserve a configured fixture proposal

Use this opt-in route **only in an isolated synthetic workflow**. The
operator controls the CLI directories, the inert fixture executable, the
checkout, the journal and the Code State. The profile's name and digest
identify the selection. Manager checks the original executable bytes and
execute permission. They cannot make an unknown executable trustworthy.
Use no credentials, private source or live account. See the [installed
settlement policy](keyed-review.md#read-the-installed-settlement-policy)
for the required Code and Review profiles and the live refusal.

## Pin the owner before approving the plan

Use the shared pinned installation, a clean disposable checkout, and
separate canonical absolute paths for the existing Code State and checkout.
Prepare the approved request and fixture profile as JSON objects. Use
Code's `providers --existing-state` and `prepare-provider-task codex
--request "$request" --existing-state` with the explicit State directory
to obtain the configuration and plan digests.

```sh
manager-sensei proposal-owner --repository "$repo" --state-dir "$state" \
  --command-id propose-addition --handoff-operation-id op-implement \
  --json > owner.json
```

Use a private directory outside the checkout for all local inputs and
outputs. Take `data` from the successful command as the `proposal_owner`
member of the [Code admission](keyed-review.md#bind-the-request-before-implementation).
Keep the Code key in the admission's `command_id` separate from the
Manager commands. The owner record binds the two Manager IDs, Code
installation, checkout and State identities and a digest of the entire
installed policy result. It selects one local fixture submission as the
maximum. It does not establish that Code is configured or that work began.

Compute `code_admission_sha256` over the **whole** updated admission before
approving the native plan. Use both approvals and the declared handoff
allowance. Never retrofit this member into a prior approval. Existing
manual admissions keep their original shape.

## Check a new request after baseline QA

Run baseline QA first. For this check use its expected behavioral failure
as described in the [native pilot](native-pilot.md). Prepare a private JSON
object with exactly `state_dir`, `admission`, `profile` and `request`. The
last three values are the corresponding original JSON objects. Use the
same approved owner IDs and an unused Code key.

```sh
manager-sensei qualify-proposal --db "$journal" --task-id implement \
  --task-revision 1 --expected-revision "$revision" \
  --command-id propose-addition --handoff-operation-id op-implement \
  --input "$proposal" --json
```

A successful `sensei.manager.proposal-preflight/1.0` observation names the
workflow revision, exact input digest, owner and handoff digests, request
plan and configuration, synthetic model, context request, enforced limits,
capabilities and handoff allowance. Code limits each attempt to 60 seconds,
4 MiB of output, 8,192 records, 1 MiB per record and 65,536 proposal bytes.
The one-submission limit applies to the Code controller. Internal retries,
actual effort and remote cancellation are unknown. Requested context
inclusion carries no isolation guarantee. Token and hard cost caps are
unsupported. Unobserved cost remains `null`.

The check reads the current journal and calls only public inspection
commands between two short snapshots. It rechecks both directory
identities around each State probe and refuses a changed workflow
revision or owner. Keep these directories stable throughout the check.
Both the configuration and the plan must be successful
observations with no associated run, warning or recovery action.
SQLite readers can leave temporary log and shared-memory files.
There is no reservation, journal event, patch, model submission, frozen
candidate or dispatch permission. A fresh check can become stale at once.
If a key is already in use, preserve the original operation. If a prerequisite
is missing, unverifiable or unsupported, stop. Missing evidence never grants
a retry. Only the selected Manager command may start this proposal.

[Installed controls](../tests/qualify_proposal_admission.py) exercise
changed inputs, wrong owners, an uninitialized directory, an existing key,
manual approvals, stale revisions, a conflicting lookup, missing execute
permission and repeated observation.

## Reserve one original operation

A successful preflight still requires a new check at dispatch. To authorize
one local synthetic attempt, both original approvals must cover the owner
record. Use the same input bytes, immutable task revision, command ID and
handoff operation ID. Keep the approval, checkout and Code State unchanged.

```sh
manager-sensei propose --db "$journal" --task-id implement \
  --task-revision 1 --expected-revision "$revision" \
  --command-id propose-addition --handoff-operation-id op-implement \
  --input "$proposal" --json
manager-sensei status --db "$journal" --json
```

The `sensei.manager.proposal-reservation/1.0` response confirms the
reservation only. Manager records one attempt and the original command
before invoking Code. A matching retry reads that acknowledgement even
after the workflow advances. Preserve the exact bytes, including spaces.
A different command or handoff cannot reissue this work. Concurrent
starters can observe a local lock or a stale revision. Inspect status and
retry only the identical request. The owner of the first reservation
rechecks the approved profile, limits and source before the launch.

If the reply is missing, repeat the identical Manager command to recover
the acknowledgement. For `read_existing_proposal` use
`manager-sensei resume --db "$journal" --json`. Only Code's original
`provider-operation` lookup can supply the observation. A lost launch,
unavailable lookup or incomplete response can leave the attempt charged
and its effects unknown. Preserve that hold, even when the provider
reports no key. Do not retry `run` or start another implementation.

## Inspect, apply and freeze

`awaiting_candidate_freeze` means Manager observed the original proposal.
The implementation is still pending. To inspect the exact patch privately,
use the approved **Code** key from the admission, the original Code
request and digests, and `handoff_digest` from the Manager reservation.

```sh
code-sensei --state-dir "$state" --json provider-operation \
  --provider codex --request "$request" --key "$code_key" \
  --expected-plan-digest "$request_digest" \
  --expected-configuration-digest "$configuration_digest" \
  --handoff-digest "$handoff_digest" --include-reservation
```

Code allocates the run ID after Manager's reservation. The initial
Manager acknowledgement cannot predict it. The approved Code reader
looks up the key and verifies the recorded request, configuration, plan
and handoff before reading the run from the original State. Manager
checks its own command, handoff, installation and launcher against the
approved owner and retains the original response. A replacement reader
or a rewritten State is outside this trusted local fixture. Stop and
preserve the evidence if either trust assumption fails.

Before retaining a completed proposal Manager also runs the same keyed
read without `--include-reservation`. Both invocations use only the
approved settings and original handoff, never an ID from a reply.
The plain result must match the complete extended result after removing
the extension. A disagreement or failed confirmation leaves the original
reservation in place. Both reads are local and cannot submit work.
This checks consistency across separate reads of one trusted Code store.
It cannot authenticate a replacement owner.

Manager requires Code's `extensions["code-sensei:reservation-v1"]`.
The record joins the original key, request and output selection, approved
plan, configuration, handoff and run ID. Both the envelope and the native
event must agree with that run. On this pinned profile the reported
default output must be `<state>/provider-output/<run_id>`. Manager checks
its `control` directory and `proposed.patch` names as strings only. It
does not open those locations. Code reopens its original reservation and
event independently at freeze. The deadline records the original bound.
It never authorizes another submission. The freeze must identify this
same Code record by `reservation_sha256`, separately from the Manager
acknowledgement.

Match the run ID and patch digest. Inspect the patch at `proposal_path`,
apply only the approved changes in the disposable repository, commit, run
developer checks and freeze the candidate using the same baseline and
oracle. Follow [steps 2–5](keyed-review.md#move-the-existing-run-forward)
with that `run_id`, the admission including `proposal_owner` and the
original handoff ID. For [submit](native-submit.md) use a fresh command
ID such as `freeze-addition`. This completes the original handoff within
its existing attempt. Stop on a mismatch. Only independent typed Review,
verified Code settlement, candidate QA and continuity permit a current
fixture decision. No step grants authority to publish.

## What two passing sums prove

The [installed fixture fidelity test](../tests/qualify_proposal.py) starts
two independent workflows at the same Git baseline. Both can change only
`arithmetic.py`. The same QA check observes `-1` before each change and
`5` afterward. One run proposes `a + b` and the other `sum((a, b))`.

Each plan binds the [expected file bytes](keyed-review.md#bind-the-request-before-implementation)
before the proposal runs. Both candidates pass QA and fixture Review.
Each Code run refuses the other checkout's candidate. It also refuses
both freeze and settlement with the other journal.
Only its own Review receipt settles the original freeze. The checks use
complete candidates and journals, so rejection can occur at the owner
identity check before Code inspects individual Review documents.

This proves that two passing results stay with their respective runs.
It cannot measure a provider's ability to produce a previously unknown
implementation. The fixture gate grants no delivery authority.

Run this control from outside the checkouts in the
[installed pilot](native-pilot.md#qualification).

```sh
python -I -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_proposal.py \
  -k test_paired_fixture_fidelity_keeps_two_passing_sums_separate -v
```

## Journal compatibility

The opt-in route adds `native_proposal.v1` with the exact request blob and
`native_proposal_observed.v1` with the original Code readback blob. Keep
them private with the existing journal. The observation uses Manager's
reserved `capture.` namespace. The dispatch retains the reservation digest.
The public reader checks the retained order, original subject, postimage
and run before accepting the freeze. Code must report a successful root
exit and a complete capture. An unknown effective model or effort remains
unknown. A conflicting observation stops the handoff. The freeze must
identify the same complete native event, including its digest, even if
the patch is identical. None of these checks prove descendant cessation.
No new table or migration is needed. Continue to use this Manager
version for these operations. Older
readers lack these records and cannot reconcile them. Previous manual
handoffs need no new proposal record.

[Installed recovery controls](../tests/qualify_proposal.py) interrupt the
Manager process after a synthetic Code call, race two callers, change
inputs and verify the same original operation through settlement.
