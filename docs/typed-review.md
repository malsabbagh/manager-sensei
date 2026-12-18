# Opt-in Review evidence: offline qualification

Use the explicit native plan profile `cli:review-sensei:typed-v1:fixture`
for a single independent review of a frozen candidate. Keep the ordinary
fixture, local and cloud profiles on the exact published Review wheel. A
feature build is not interchangeable with that wheel even at the same
version. Code's own Reviewer stays on its existing published pin. The
[separate keyed handoff](keyed-review.md) uses the same typed build as
Manager for independent evidence instead of invoking another reviewer.

The new profile uses a separately pinned build of ReviewSensei. Before
dispatch Manager checks its executable, full payload and origin, the native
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

1. Use the [published pilot setup](native-pilot.md#qualification) with
   the Manager wheel from this branch, the exact published Review wheel,
   Code at `0a6f86d4ee2e5d01a1ce08742dbc5737f1bce1b0` and QA at
   `b8392d9fe8a99eb2f841d75fcfa80b1b7b0a8903`. Confirm that the
   ordinary installed suite passes first. Do not replace its Review wheel.
2. Build the independent wheel from the clean [merged Review source at
   40916777](https://github.com/malsabbagh/review-sensei/commit/40916777ed718767f8afc06a51efb42d455f888a).
   [Review #765](https://github.com/malsabbagh/review-sensei/pull/765)
   was approved on [aace9cee](https://github.com/malsabbagh/review-sensei/commit/aace9cee7cd76dce67917d90157bff95342f0a20).
   Both commits have tree `8183c1cb4e46187095793fdf7bc451365fef8388`.
   The clean rebuild from the merged commit matched the approved wheel.
   The qualification build used macOS arm64, CPython 3.14.6, build 1.6.1,
   setuptools 84.0.0, wheel 0.48.0 and packaging 26.4. With a fresh output
   directory and those tools installed:

   ```sh
   SOURCE_DATE_EPOCH=1700000000 python -m build --no-isolation --wheel \
       --outdir "$OUTPUT" "$REVIEW_SOURCE"
   ```

   The archive SHA-256 must equal
   `22cdce4c28e4ba2a0b8bf092cd08908b5a39a935cda9b68972005a254df9d377`.
   Manager separately checks the installed payload SHA-256
   `bf93beffd39c7885beee6f26236c4802716c9c0e33952f9f0f7709ab89249252`
   (canonical map of member names to SHA-256 except RECORD). Different
   build/compression settings may produce different bytes; a mismatch
   is a refusal, not a reason to widen the published allowlist.
3. Create a second fresh venv `TYPED` using the same Python version as the
   ordinary `PILOT` runtime. Install the same Manager wheel there, plus
   the independent Review wheel and its approved runtime dependencies.
   Install using pip with direct local wheel paths to preserve origin.
   Do not use editable packages. Run outside both checkouts using
   absolute directories:

   ```sh
   export PATH="$PILOT/bin:$PATH"
   export MANAGER_CLI="$PILOT/bin/manager-sensei"
   export CODE_SENSEI_FIXTURE_SOURCE="$CODE_SOURCE"
   export MANAGER_REQUIRE_PILOT=1
   export MANAGER_TYPED_PYTHON="$TYPED/bin/python"
   "$PILOT/bin/python" -I -m unittest discover -s "$MANAGER_SOURCE/tests" -v
   ```

   No skips are expected. This test-only environment variable changes
   the test plan, **not** Manager defaults. The test switches to the
   second installed environment only for independent Review, then switches
   back for resume. Code's own internal Review retains its published pin.
   The missing-output, interrupted and complete examples run against
   separate journal copies. Neither incomplete case is retried. Only the
   full capture settles after its producer files are removed.
   A QA pass and a separate continuity check are still required. The final
   report remains `deterministic_fixture`, never live acceptance.
