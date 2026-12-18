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
   synthetic Code owner once (`run --provider codex --request REQUEST
   --key addition-proposal`). Inspect and apply its exact proposal in the
   disposable checkout, commit it and freeze the QASensei candidate.
   A proposal is not acceptance. Manager does not call the provider.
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

## Independent operation

After the integrated test, [standalone checks](independence.md) exercise
each of the same archives without the other products installed. This does
not create a second path for satisfying the original handoff.

## Reproduce and roll back

The `keyed-typed-transfer` job in [CI](../.github/workflows/ci.yml) builds
four wheels from pinned sources into a new environment. Both consumers
use **one** unpublished typed Review wheel from `40916777ed71`, SHA-256
`22cdce4c28e4ba2a0b8bf092cd08908b5a39a935cda9b68972005a254df9d377`.
The ordinary published wheel has the same version but is not a substitute.
The job checks origin, payload and dependencies and saves a redacted
installation record; do not upload the private journals.

Follow that job's build and installation commands, then run
[the four installed controls](../tests/qualify_transfer.py) outside the
source trees with `MANAGER_CLI` set and the venv first on `PATH`.
The tests cover lost acknowledgment, concurrent recovery, changed or
substituted evidence, missing output, a required finding, call counts and
both original QA exports. No live inference is needed. To roll back,
disable new admissions to this profile, retain existing journals and
their matching tools, and use the ordinary profiles for new workflows.
