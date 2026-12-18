# Opt-in Review evidence: offline qualification

Use the explicit native plan profile `cli:review-sensei:typed-v1:fixture`
for a single independent review of a frozen candidate. Manager and Code share
the [published 0.9.5 wheel and lock](native-pilot.md#qualification).
The [keyed handoff](keyed-review.md) returns the original evidence to
Code. No second invocation supplies that decision. The original typed
development build is ineligible for fresh dispatch or settlement.

Before dispatch, Manager checks its executable, full payload and origin, the native
inventory and provider plan. Manager reads bounded postimages from the
admitted Git commit (not working files), and pins the request under the
original workflow, operation, candidate, policy and plan. The CLI sends its
separate typed evidence to a private path; its claimed exit is not evidence
of a process exit.

The trusted runner commits the actual exit, original result, outcome and
evidence together before settlement. Without that capture, including after
a crash with files present, resume holds and must not start another review.
Missing any output leaves the original intent unresolved; there is no
partial v2 checkpoint to settle. Never overwrite a reserved request.
With a complete capture, fresh processes verify it from the journal even when
run directories are gone. Exact coverage and explicit empty findings can
satisfy this synthetic review step. Omitted or ambiguous data and unresolved
findings never pass. No automatic migration, re-dispatch, provider calls on
replay, or live delivery approval. Roll back by disabling new admissions;
preserve existing journals.

## Review authority

For a new typed fixture handoff, the approved Review task must allow
`read_source`. It may also allow `local_test`. Any write authority refuses
the request before the first reviewer probe, without a handoff charge.
Both `dispatch` and `submit` use the same checks. The other Review profiles
retain their existing policies.

Manager records `sensei.manager.review-authority/1.0` in the private
handoff and includes it in the invocation ID. It binds the original approvals,
task, profile, candidate, wheel, launcher, configuration, fixture and policy
by digest. It compares the complete decision again before reading the
request inputs. The plan's `max_handoffs` spans all roles and `repair_limit`
is zero. Neither grants provider calls. This one-shot task
has a separate ceiling of one CLI review, one fixture response and zero
model submissions. Cost is unknown (`null`). The earlier read-only
inventory and plan calls do not run analysis.

If the installed runner changes after commit, the original operation
remains blocked with unknown effects under the [installation rules](native-pilot.md).
With the trusted runner in place, Manager rechecks the committed handoff,
current approvals, frozen candidate and any keyed Code freeze. If the typed request or
authorization fails here, the task blocks as `not_sent`. Loss of the result after launch
leaves effects `unknown`. Both outcomes keep the attempt and the handoff
charge. Neither permits automatic resubmission. Older captured evidence
keeps its original invocation ID on replay.

## What is checked

Use `plan --native`, select `routes.review.profile_ref` above and keep
the usual independent Review fixture settings. The fixture is a UTF-8
JSON object such as `{"summary":"Checked the arithmetic.","candidates":[]}`
and the config bytes are `schema: 1\n` with one LF. The plan requires an
extra `typed_evidence` artifact. Keep the full authorized diff and all
postimages within the existing transport limits. A changed working file
cannot supply or replace the committed Git blob.

For independent fixture review, additions, modifications and whole-file
deletions use the original Git path and global hunk order. Spaces and
Git's octal quoting of non-ASCII UTF-8 bytes are supported. Other Git
escapes, including controls, backslashes, quotes and ASCII octals, are
outside this path profile and cause a refusal. Only LF separates Git
records, so a Unicode line separator inside source text remains data.
A deleted file counts toward coverage and has no postimage. A missing
retained file or a failed read of a required Git blob still blocks review.

The [external Git control](../tests/qualify_transfer.py) exercises the
installed typed CLI without granting Code a write or issuing a Code
acceptance. The [keyed route](keyed-review.md) requires an approved
postimage for every changed path and refuses deletions before reservation.
Live routes retain their existing ordinary-modification scope. Rename,
copy, mode-only, binary and ambiguous records are unsupported.

The new capture uses `native_capture.v2`; ordinary journals retain their
v1 format. The runner checks the installed wheel, launcher, complete
inventory, config, fixture, single stage and policy. On recovery it compares:

- the original workflow, operation and candidate with the typed admission;
- the retained diff's independently enumerated ordered paths and hunks
  against the original result, producer inventory and coverage;
- policy, model, one completed stage, one fixture interaction, no retry,
  original response and stage digests, verdict and verifier decisions;
- all three file digests, observed exit and the reserved receipt references.

The sidecar's intended exit never substitutes for Manager's own observation.
Passing the fixture requires exactly zero candidates. Even a verified
advisory stays held for separate disposition. Do not share run directories,
journals or captures: they can contain source. A trusted local journal is a
prerequisite, not a signature or a cross-host trust mechanism.

## Reproduce the installed proof

Use the [published pilot setup](native-pilot.md#qualification). Run both
`test_candidate_across_installed_components` and
`test_typed_candidate_across_installed_components` in that environment.
The test harness saves the typed journal in a sibling directory named by
appending `-typed` to `MANAGER_PILOT_OUT`. Both directories must be new.

The same Review launcher and archive digest must appear in Code's receipt
and Manager's original reservation. Changing the typed module while
retaining the version fails preflight. Missing output and a lost exit
remain held. A complete capture can be recovered from the journal without
producer files or a reviewer on `PATH`. QA must replay both baseline and
candidate exports for both journals. The final report remains
`deterministic_fixture`. Keep the original tools for historical journals
and never relabel an old capture with a new wheel digest.
