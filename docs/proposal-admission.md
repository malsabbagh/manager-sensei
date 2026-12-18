# Inspect a configured proposal without submitting it

Use this opt-in check **only in an isolated synthetic workflow**. The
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
a retry. A plan with this owner record cannot be used with the manual
freeze procedure.

[Installed controls](../tests/qualify_proposal_admission.py) exercise
changed inputs, wrong owners, an uninitialized directory, an existing key,
manual approvals, stale revisions, a conflicting lookup, missing execute
permission and repeated observation.
