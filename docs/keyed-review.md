# One frozen Code run, one independent Review

Use this **offline fixture** to exercise the installed four-tool handoff.
It does not qualify a live provider, authorize publication, infer a hosted
approval or change how ordinary workflows review a patch. The operator and
the co-installed packages, executable directories and private local stores
are trusted. The exchange authenticates an operation against those local
stores, not against a detached JSON file or a remote signer. Keep journals,
state, fixtures, checkouts and captures private.

## Read the installed settlement policy

Before selecting a task, inspect the co-installed readers from a trusted
directory outside any checkout.

```sh
manager-sensei capabilities --keyed --json
manager-sensei capabilities --keyed --require-live --json
```

The first command checks the pinned Code, QA and Review installations and
launchers before and after one read of `code-sensei manager-handoff-policy`.
It compares the complete reader result to the qualified local contract.
It takes no State, journal, repository, credentials or provider inputs.
Plain `capabilities` still works in a standalone Manager installation.

A successful read reports `sensei.manager.keyed-policy/1.0` under `data`.
Match the Code and Review profiles below. The Code owner requires
`codex` with `synthetic-model` and exactly one controller submission.
Review requires the same locked 0.9.5 wheel, the typed correctness stage,
one `fixture` response from `fixture-v1` and zero retries or model calls.
`reader_sha256` covers the canonical requirements. This read makes zero
model submissions. No candidate or cost was observed.

The second command requires a live settlement reader. Both commands
check the installed payloads and launchers, then the returned contract.
An installation error or `keyed_reader_mismatch` takes precedence over
the live requirement. Only a matching fixture policy reaches the
`keyed_live_unsupported` refusal (exit 3). Neither command grants
dispatch. Use a stable trusted environment throughout the read.
The two observations cannot detect an intervening change restored
before the second check.
An available standalone local reviewer cannot establish a keyed live
route. These commands establish no account, enforcement of a spending
limit, task authority, checkout identity or approval. Continue to require
the original inputs and checks below for any fixture operation.

For an isolated [Manager-owned proposal](proposal-admission.md),
bind the optional owner record before approval. Keep the manual request
below unchanged when using the operator procedure.

## Bind the request before implementation

Use the [native workflow](native-pilot.md) with a fresh canonical journal
outside the checkout. In the native request select these profiles together:

- `routes.code.profile_ref`: `cli:code-sensei:keyed-typed:fixture`
- `routes.review.profile_ref`: `cli:review-sensei:typed-v1:fixture`

Before approving the plan, prepare an inert configured Code profile and
task. Construct this admission (replace the placeholders):

```json
{
  "command_id": "addition-proposal",
  "configuration_digest": "<configure-provider configuration_digest>",
  "request_digest": "<prepare-provider-task digest>",
  "fixture_sha256": "<SHA-256 of the exact Review fixture bytes>",
  "expectations": [
    {"criterion": "sum", "path": "arithmetic.py", "sha256": "<expected file SHA-256>"}
  ]
}
```

Set `code_admission_sha256` in the request to the SHA-256 of the UTF-8
admission encoded with Python `json.dumps(admission, ensure_ascii=False,
sort_keys=True, separators=(",", ":"), allow_nan=False)`. The compiled
implementation task binds that digest into the approved plan. Expectations
must exactly cover the scoped changed postimages and product criteria.
The current keyed Code verifier checks regular postimages only. A file
deletion is ineligible even when the read-only [independent inventory](typed-review.md#what-is-checked)
can cover it.
These are deterministic content checks, **not** behavioral QA.

## Move the existing run forward

1. Dispatch baseline QA. If the approved admission contains `proposal_owner`,
   follow [Manager reservation and inspection](proposal-admission.md#reserve-one-original-operation)
   and go directly to step 2 after manual application. Otherwise use the
   following operator procedure after qualification. Use the configured
   synthetic Code owner once. Use the approved plan and configuration
   values, the original State and the same key for launch and lookup.

   ```sh
   set -- --provider codex --request "$request" --key addition-proposal \
       --expected-plan-digest "$request_digest" \
       --expected-configuration-digest "$configuration_digest"
   code-sensei --state-dir "$state" --json run "$@"
   code-sensei --state-dir "$state" --json provider-operation "$@"
   ```

   The second command only observes a reservation. If the launch reply is
   lost, use that lookup and require the original key, run and proposal.
   An absent or uncertain observation requires reconciliation. Keep the
   original allowance and do not launch a replacement. The installed test
   discards the entire launch response. After observing a completed
   proposal, it exercises identical keyed replays as a duplicate check
   and counts one synthetic submission.

   Inspect and apply the exact patch in the disposable checkout, commit
   it and freeze the QASensei candidate. A proposal still needs independent
   acceptance. In this procedure the operator invokes the configured owner.
2. Dispatch `implement` with settings `state_dir` (canonical Code state
   path), `run_id` (original run), `admission` (object above) and `candidate`
   (complete native candidate object). The inventory-only probe does not
   review the diff. Code validates its original owner, proposal and clean
   Git snapshot. Manager retains `candidate_observed` as a **blocked**
   checkpoint. Only independent Review and candidate QA may proceed.
3. Dispatch `review` with the [typed fixture](typed-review.md) specified
   above. Manager binds the original freeze into the admission and preserves
   the result, outcome, typed evidence and observed process exit together.
   A missing output, stale checkout, changed binding, wrong wheel, finding
   or nonpassing verdict cannot be converted into a pass.
4. Run `resume` to settle the **same** implementation operation. Code reads
   `manager_sensei.review_exchange.read_handoff_v1` in a read transaction
   on the original journal using its operation ID, not supplied assertions.
   It commits one immutable acceptance linked to its freeze. If the response
   is lost, repeat `resume`; neither implementation nor review runs again.
   The owner's original proposal event is preserved. While settlement is
   outstanding, keep the original checkout, Code state and journal in place.
5. Candidate QA can run before or after Review. Continuity still requires
   accepted Code, independent Review and passing QA on the same candidate.
   A final `gate` replays retained evidence, even without the producer
   directories. Use `gate --require-current` separately with the checkout
   available to check current state. Neither substitutes for GitHub CI or
   native ReviewSensei approval.

## Settle Code while QA is incomplete

The [installed decision test](../tests/qualify_decision.py) runs
[candidate QA](qa-admission.md#a-completed-check-can-leave-acceptance-incomplete)
**before** the independent fixture review. The required check reports
`skipped`. QA records `incomplete`, and Code still reports
`candidate_observed` after Review passes. Manager's `resume` settles
the original Code run while keeping the QA receipt unchanged.

The test compares the [Code readback](https://github.com/malsabbagh/code-sensei/blob/0b1306d925cf5dc02472ea70bf454e0acbdf40ef/docs/configured-providers.md#L505-L523)
with the original freeze, Manager's Review receipt digest and the single
recorded typed capture. It counts one fixture review and two QA runs
(baseline and candidate) through a second `resume`. After moving the checkout
and run directory aside, it uses `export-artifact` to recover the result,
outcome and typed evidence by the digests Code returned. Each must match
the original bytes. Code reports the digests. Manager retains the files.

The decision still lists `op-qa` for reconciliation. Continuity remains
blocked and `gate --decision` exits 3. No QA export goes to Code.
Run this case in the [installed pilot](native-pilot.md#qualification)
from outside the checkouts.

```sh
python -I -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_decision.py \
  -k test_original_review_settles_code_with_candidate_qa_already_incomplete -v
```

## Code installation for a keyed freeze

Install the selected [Code revision](native-pilot.md#current-workflow)
from its local pip wheel in the shared virtual environment. The archive
SHA-256 is `0cbc668a87cf7369f52bb275bef8a9a28f5ae13b181b96766737863244e94015`.
For the 218 original wheel members other than `RECORD`, the digest of the
canonical path-to-SHA-256 map is
`25ba48aa756422ead6010b78ebd858d31e055ee5fb5631797cab8b440e3100a5`.
Use the pinned build tools, source modes and timestamp. A version string
or equivalent help output is insufficient.

Manager checks the Code archive origin, installed payload, launcher,
interpreter and pip entry in `RECORD` before Review inventory and again
before committing the implementation handoff. A failed check consumes
no Manager reservation. In this workflow the operator has already
started Code. Preserve its key, State, effects and allowance.

The committed handoff retains the build digests and original launcher.
Manager rechecks them around `manager-handoff freeze` and `settle`.
A change after reservation keeps the original attempt and charge.
If Code already settled, restore the exact installation and run `resume`
to observe the original result. Never restart implementation or Review.
An older pending reservation without a build pin needs its original
tools. Completed historical receipts remain readable from the journal.
The check assumes trusted local stores and a trusted Python environment.
It does not qualify live dispatch or rule out a race on a hostile host.

## Independent operation

After the integrated test, [standalone checks](independence.md) exercise
each of the same archives without the other products installed. This does
not create a second path for satisfying the original handoff.

## Reproduce and roll back

Use the [shared published installation](native-pilot.md#qualification).
Both CI jobs exercise this transfer as well as the ordinary workflow.
The earlier 0.9.4 development build and a source rebuild cannot
substitute for the locked 0.9.5 archive. Only redacted installation and QA
records belong in the CI artifact. Keep private journals local.

Follow the linked build and installation commands, then run
[the transfer controls](../tests/qualify_transfer.py) outside the
source trees with `MANAGER_CLI` set and the venv first on `PATH`.
The tests cover lost acknowledgment, concurrent recovery, changed or
substituted evidence, missing output, a required finding, call counts and
both original QA exports. No live inference is needed. To roll back,
disable new admissions to this profile, retain existing journals and
their matching tools, and use the ordinary profiles for new workflows.
