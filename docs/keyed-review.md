# One frozen Code run, one independent Review

Use this **offline fixture** to exercise the installed four-tool handoff.
It does not qualify a live provider, authorize publication, infer a hosted
approval or change how ordinary workflows review a patch. The operator and
the co-installed packages, executable directories and private local stores
are trusted. The exchange authenticates an operation against those local
stores, not against a detached JSON file or a remote signer. Keep journals,
state, fixtures, checkouts and captures private.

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

1. Dispatch baseline QA. Only after qualification, use the configured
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

## Code installation for a keyed freeze

Install the selected [Code revision](native-pilot.md#current-workflow)
from its local pip wheel in the shared virtual environment. The archive
SHA-256 is `bcf2cd29d8060b41024bec133a8c98a896c67914c50c7834d1fc197148eb986a`.
For the 218 original wheel members other than `RECORD`, the digest of the
canonical path-to-SHA-256 map is
`3832dc68a8916129a19c6ea0387f900bdf1a8ddc156bb555da4b7d935c09fb26`.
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
