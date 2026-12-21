# Progress

December 16, 2026. The native pilot and the original operator workflow are alpha source capabilities.

## Implemented

- Fixed five-stage plan construction and validation with explicit unresolved decisions.
- Operator-driven handoff reservations, normalized receipts and blocked observations.
- Transactional SQLite state, revision fencing and idempotent operation replay.
- Retained exact evidence bytes, candidate identity checks, events and artifact export.
- Fresh-process resume/report and a fail-closed acceptance gate.
- Portable source, deterministic controls, MIT packaging and initial CI configuration.

## Mixed invoice replay

The [installed Manager checks](docs/native-catalog.md#mixed-invoice-replay)
recover an original two-check QA export from the journal. A passing cart
calculation stays visible alongside either a failed or a blocked invoice.
Neither case passes the workflow gate.
The [result example](docs/protocol-v1.md#qa-reconciliation-obligation)
keeps both criteria even for a cart-only task. An incomplete invoice
retains unknown effects and the `qa.resolve_evidence_or_effects` obligation.

The [native decision](docs/gate-decision.md#a-failed-assertion-and-an-unresolved-qa-check)
also retains a verified invoice failure when a separate required check
times out. The original QA operation stays open for reconciliation.
The native receipt keeps the original text and operation ID.
The [invoice reader checks](docs/native-catalog.md#comparing-invoice-readers)
compare Code's local candidate observation with the subject retained by
Manager. A separate reader compares the per-check outcomes from QA's
native receipt. Code has no documented QA export intake at this pin.

## Keyed Code installation

[Manager #17](https://github.com/malsabbagh/manager-sensei/issues/17)
checks the [installed Code owner](docs/keyed-review.md#code-installation-for-a-keyed-freeze)
before consuming a handoff and around each freeze or settlement. The
[installed controls](tests/qualify_code_install.py) cover changed launchers,
changed modules and recovery of an already accepted native operation.

## Authority for independent typed Review

[Manager #17](https://github.com/malsabbagh/manager-sensei/issues/17)
now binds [read-only fixture authority](docs/typed-review.md#review-authority)
to the original typed invocation. A revoked approval before analysis and
a lost response after execution retain distinct effects and the same
one-shot limit. Live provider admission remains open.

## Admission for local QA

[Manager #17](https://github.com/malsabbagh/manager-sensei/issues/17)
checks the [QA public interface, authority and limits](docs/qa-admission.md)
before a fresh reservation, then again before selecting the candidate,
running checks and exporting the result. Changed evidence leaves the
original reservation visible. Provider qualification remains separate.

The [keyed QA package check](docs/qa-admission.md#qa-package-for-a-new-keyed-pilot)
also binds the prepared wheel and launcher. It rechecks the installation
on a fresh run, export and current candidate probe. Prior evidence keeps
its original qualification scope.

The [keyed transfer](docs/keyed-review.md#move-the-existing-run-forward)
binds both approved digests before launch and recovers the original Code
proposal by lookup after losing the reply. Replayed keys leave the
synthetic submission count at one.

[Installed keyed policy](docs/keyed-review.md#read-the-installed-settlement-policy)
compares the pinned peers with the Code settlement reader before any workflow.
The current reader supports synthetic fixtures only. A live requirement
returns a refusal without opening State or launching a provider.

The [configured proposal check](docs/proposal-admission.md) reads a
specifically approved synthetic profile, an existing Code State, the
baseline and the current settlement policy without claiming work.

[Manager-owned fixture proposals](docs/proposal-admission.md#reserve-one-original-operation)
use the configured Code CLI once. A lost launch or reply keeps the original
attempt. Readback can move that same operation to manual application and
freeze. Independent Review, QA and continuity remain mandatory. This
opt-in path does not establish a live route.

## Proposed protocol projections

[Manager #8](https://github.com/malsabbagh/manager-sensei/issues/8)
includes [six projections and the two existing Review envelopes](docs/protocol-v1.md).
Installed checks rebuild the examples from the native catalog. Separate
policy, execution, outcome, effects and recovery keep both the unaccepted
Code example and the failed QA observation visible. No runtime command
accepts a proposed document as delivery evidence.

The [QA observation after restart](docs/protocol-v1.md#qa-observation-after-restart)
rebuilds the addition baseline's `observe` projection from the journal
with the source and QA bundle offline. The projected request digest
recovers the original settings bytes. Replaying the command preserves
the event history and leaves the QA observation count at one.

The [installed checkpoint round trip](docs/protocol-v1.md#code-checkpoint-round-trip)
checks all three effect values and recovers the original Code fixture from
an operator journal. After restart, the `record` projection keeps Manager's
command ID distinct from the Code submission while preserving the original
request digest, handoff and run. The confirmed checkpoint still leaves
assessment pending.

The [QA evidence round trip](docs/protocol-v1.md#qa-evidence-round-trip)
restores both invoice bundles from the published references and retained
bytes. The installed QA CLI reproduces both original exports and verdicts.
An additional 32-check fixture fills the QA index and the 1 MiB combined
log allowance per check. After removing the original bundle, the installed
test restores 32 MiB of logs and verifies all 69 result references.

The [Review evidence round trip](docs/protocol-v1.md#review-evidence-round-trip)
recovers both historical examples from separate Manager journals. The
installed Review CLI reproduces the original inventory from each exported
patch. Only the advisory retains an unresolved finding.

Offline follow-up and common-subject gate projections
([Manager #8](https://github.com/malsabbagh/manager-sensei/issues/8),
[Manager #18](https://github.com/malsabbagh/manager-sensei/issues/18))
add `followup_operation` (`observe`, `cancel`, `reconcile` from
`sensei.manager.followup/1.0` to `sensei.operation/1.0`) and `gate_projection`
(passing `sensei.gate/1.0` for one common candidate subject across Code,
Review, QA and continuity, plus checkout-drift blocking and tampering refusals)
in `tests/protocol_examples.py`, `tests/test_protocol_projections.py` and
`tests/qualify_catalog.py`. `cancellation_unsupported`, `cancellation_confirmed: false`,
`not_sent` and `unknown` are preserved without manufacturing confirmation, and
`delivery_authorized` remains `false`. Live-route replay across interruption
windows remains open in [Manager #10](https://github.com/malsabbagh/manager-sensei/issues/10).

The [empty Review comparison](docs/native-catalog.md#empty-review-results)
uses the installed 0.9.5 fixture CLI on the same patch with two stages
tested separately. Manager's legacy reader accepts the complete assessment
and refuses the summary-only result despite zero comments in both.
Both operator journals remain blocked.

## Native compatibility catalog

The [offline catalog](docs/native-catalog.md) for
[Manager #8](https://github.com/malsabbagh/manager-sensei/issues/8)
checks the original Code handoff, both archived QA exports and the two
Review envelopes in the installed pilot. The [invoice comparison](docs/native-catalog.md#reproduce-the-invoice-diff)
rebuilds both Git commits and compares fresh QA candidates with the archived
subjects. Manager and installed Review check the committed diff against QA's
digest without executing the invoice check. Publication and delivery remain
outside these controls. See the proposed projections above for the schema checks.

## Shared published Review wheel

See the [installed evidence after #62](docs/installed-evidence.md) for
the exact builds, test results and remaining gaps in #7, #8 and #21.

The [installed pilot](docs/native-pilot.md#qualification) uses the
provenance-verified published ReviewSensei 0.9.5 archive for ordinary and
typed operations, including the original keyed Code handoff. The same
environment now requires three journal-only QA replays. The [keyed
replay](https://github.com/malsabbagh/qa-sensei/pull/15) checks the
original Code freeze, independent Review and final settlement alongside
the two QA exports after removal of the producer workspace. Earlier
milestones below describe historical builds. This proof uses synthetic
inputs and grants no live trial or delivery authority.

The [installed inventory check](docs/native-pilot.md#compare-the-installed-review-declarations)
compares both Manager capability labels and wheel records with Code's
declared Review build, the installed Review version and the published lock.

The [installed version refusal](tests/qualify_review_version.py) for
[Manager #7](https://github.com/malsabbagh/manager-sensei/issues/7)
checks that the published Review 0.9.4 wheel can inventory a frozen patch
while Manager leaves the pending Review handoff untouched on both
`dispatch` and `submit`. The qualified install still uses 0.9.5 throughout.

The [shared installation audit](docs/native-pilot.md#qualification) for
[Manager #7](https://github.com/malsabbagh/manager-sensei/issues/7) checks
the candidate and export schemas through both QA launchers against the QA
wheel. It also compares the candidate schema ID advertised by QA and Manager.

The [installed QA replay](docs/qa-admission.md#a-completed-check-can-leave-acceptance-incomplete)
for [Manager #7](https://github.com/malsabbagh/manager-sensei/issues/7) and
[Manager #19](https://github.com/malsabbagh/manager-sensei/issues/19)
keeps a skipped required check visible after Code and fixture Review pass.
The journal reproduces the incomplete QA verdict and Manager remains blocked.

## Original keyed Code run and typed Review (offline)

The [installed transfer control](docs/keyed-review.md) exercises the
Manager #9 and #7 boundary with Code #74/#83. On December 16, four controls
passed on each macOS Python 3.11.15 and 3.14.6 environment with Code
`b06b5346c3e3`, QA `b8392d9fe8a9` and Review `40916777ed71`. Manager
holds the observed candidate until Code consumes the exact independently
captured review. Lost acknowledgment and concurrent recovery reuse the
original run. Missing evidence and a required finding remain blocked.
All 120 ordinary tests passed in the separate installed environment with
the published Review wheel on Python 3.14.6. These are synthetic results
only. Live qualification, publication and hosted approvals remain separate.

A [QA-first control](docs/keyed-review.md#settle-code-while-qa-is-incomplete)
now checks that Code's accepted receipt identifies the original Review
capture. Manager can recover all three Review documents while the skipped
candidate check still holds the workflow.

## Native CLI qualification

On macOS with Python 3.14.6 the installed Manager, Code Sensei, ReviewSensei and
QASensei exercised a bounded arithmetic regression. The required QA check
records the observed sum. The published synthetic Code Sensei worker corrects
the generated function, and the separate ReviewSensei fixture reviews its
entire diff. Manager retains all five receipts and reports the exact common
candidate with `proof_scope=deterministic_fixture`.

On December 13, 2026, all 58 controls passed locally with the installed
Manager wheel and the merged [Code Sensei cutover](https://github.com/malsabbagh/code-sensei/commit/184be3c5570a197015482951bee1c5c954fd3080).
The required pilot ran without skips. It verified the Code route, producer,
registration digest and retained evidence. Separate controls covered retired
native journals, manual attestations and independent QA evidence.
The source distribution, wheel integrity and fresh CLI smoke check passed.

The installed entry-point control killed Manager after Code Sensei start and after
QA execution. Native events showed one implementation attempt. The QA ledger
contained one candidate observation after repeated resume. A captured review exit
and both documents remained usable after removing the review output directory.
Losing the one-shot exit before capture left that operation unresolved.
Copied QA bundles round-trip with the original export and native receipt digests.
[Source pins and commands](docs/native-pilot.md#qualification)

The [#19 gate controls](https://github.com/malsabbagh/manager-sensei/issues/19)
now recheck the originally committed plan, native handoffs and settlements
before reusing a pass. The [Code handoff example](docs/code-handoff-examples.md)
distinguishes the provider proposal from Git's diff. It is a synthetic
compatibility check, not a new dispatch route or a live delivery result.

The [shared Review wheel control](docs/native-pilot.md#qualification) replaces
the split Review environments for the installed pilot. A fresh Review claim
requires the released wheel, exact candidate inventory and resolved provider
policy. Both QA exports must be reproducible from the journal alone. The
control remains deterministic and must run again on the final merged pins.

## Opt-in typed Review proof

The [separate fixture-only lane](docs/typed-review.md) captures original
Review result, outcome, typed candidate collection and observed exit under
one operation. An interrupted invocation with only a typed sidecar stays
blocked. A committed full capture recovers in another Manager process
without the producer files or another Review invocation. Only complete
coverage plus an explicitly empty collection qualifies this offline step.
The merged Review producer (40916777) rebuilt byte-for-byte against both
experimental pins on macOS. The earlier hosted ordinary pilot used published
Review 0.9.4. Neither proof qualifies external import by Code, a live
provider or App approval.

## Manual correction after rejection

On December 18, 2026 the [installed controls](docs/remediation.md) for
[Manager #20](https://github.com/malsabbagh/manager-sensei/issues/20)
exercised two synthetic decisions on macOS with Python 3.14.6. A confirmed
high Review finding retained both open operations. A separate failed QA
observation led to one linked correction within nine total handoffs. The
original gate still failed after the successor passed. One trusted operator
owns cross-journal reservations. No live charge or retry policy was tested.

## Commands on one original handoff

[Manager #18](https://github.com/malsabbagh/manager-sensei/issues/18)
records [targeted follow-ups](docs/native-handoff.md) without another
submission. An unsupported cancellation returns exit 3 and preserves
uncertainty. Only a new reconciliation request may read back pending work.

## One reservation across submission retries

[Manager #18](https://github.com/malsabbagh/manager-sensei/issues/18)
adds [native submission receipts](docs/native-submit.md). An exact retry
returns the original reservation after a lost response. The new operation
shares the regular fixed CLI dispatch boundary. A durable claim alone
cannot authorize a second launch or establish that an effect stopped.

## Reproducible local gate decisions

[Manager #19](https://github.com/malsabbagh/manager-sensei/issues/19)
adds [`gate --decision`](docs/gate-decision.md) for the full native plan.
Installed controls cover a verified behavioral failure with an open Code
operation and a complete candidate invalidated by later source drift.
The command records no new journal event and grants no delivery authority.

[Manager #17](https://github.com/malsabbagh/manager-sensei/issues/17) and
[QA #6](https://github.com/malsabbagh/qa-sensei/issues/6) have an installed
[keyed QA control](docs/qa-admission.md#keep-the-baseline-checks-fixed)
for added checks and an explicit zero-exit failure after response loss.
This control uses an isolated synthetic candidate.

## Standalone CLI boundaries

[Manager #21](https://github.com/malsabbagh/manager-sensei/issues/21)
now has [installed controls](docs/independence.md) for four standalone
workflows, the opt-in Code to Manager read API and rejection of direct
private imports. The test uses the same four wheel files as the keyed
fixture transfer and installs them separately for this check only.
The [adapter inventory](docs/independence.md#public-adapter-interfaces)
lists the commands and data formats for every advertised profile. The
standalone check compares the installed profile names with that table and
matches Review's two paths and three hunks to its completed coverage.
With Manager installed alone, the test checks help and compares `--version`
and `capabilities` with the installed package metadata. A missing subcommand
must return a JSON error and exit 2.
The [G34 draft](docs/independence.md#inspect-a-blocked-g34-draft) checks
that a refused QA claim leaves the standalone Manager journal at revision 1
with no handoffs. The incomplete gate still returns a readable report.
For routes offered by the plan, the [submission check](docs/independence.md#ownership-during-a-transfer)
requires Manager alone to name the missing peer before reservation. After
the shared installation reserves the same request, Manager alone can
return the original receipt for Code, Review and QA.
The [ownership controls](docs/independence.md#ownership-during-a-transfer)
also check verifier isolation on the frozen checkout, peer state, the
single-writer plan, refused output redirection and the current gate after
an unexpected file appears. These are local fixture boundaries.
The [direct verifier comparison](docs/independence.md#compare-verifier-outputs-on-one-commit)
checks the exact files left by installed Review and QA on one synthetic
commit. It compares the checkout and six unversioned inputs after each
command and checks that reading the passing QA bundle preserves both sets
of outputs.

## External review inventory

On December 18, 2026 the [fixture inventory](docs/typed-review.md#what-is-checked)
for [#9](https://github.com/malsabbagh/manager-sensei/issues/9) matched the
installed Review CLI on an external Git change. Coverage includes a deleted
file. Its bytes are absent from the postimage set. A separate typed fixture
run verified the captured result after removing its output directory from
the original path. Neither control authorizes new Code paths or live work.

## Original operator workflow validation

Local macOS / Python 3.14.6: 20 deterministic controls passed (10.458 seconds).
The local source distribution and wheel build passed. A fresh installed wheel
passed CLI smoke checks. The tracked source, fresh Git history and both archive
formats passed credential-pattern, private-path/link and entropy screening; wheel
RECORD digests and MIT notices were verified. These checks are not an exhaustive
guarantee for arbitrary future evidence.
Hosted Linux CI on Python 3.11 and 3.14 passed controls, source/wheel builds and
installed-wheel checks for the initial publication ([verified run](https://github.com/malsabbagh/manager-sensei/actions/runs/42575202854)).
The workflow reruns on every push. No package-registry release is claimed.

## Initiative planning, execution, and notes rehearsal

- **#79 Initiative planning** (PR [#82](https://github.com/malsabbagh/manager-sensei/pull/82), merged `ac35cbd03e63b2994e53d70e237565bc93367f7e`):
  added the closed `sensei.manager.initiative.plan/1.0` schema, deterministic
  validator/planner, opt-in v2 coordinator journal (`PRAGMA user_version = 2`),
  and `manager-sensei initiative` planning CLI ([guide](docs/initiative-planning.md)).
- **#80 Initiative execution and recovery** (PR [#83](https://github.com/malsabbagh/manager-sensei/pull/83), merged `ab6a8e9011f3ea11013a774d685de6453da22f5a`):
  added two-file execution (v2 coordinator + v1 native child journals),
  requirement-driven Code (#101) and QA adapter profiles, build provenance
  separation, five crash-window recovery, scoped gate evaluation (`delivery_authorized: false`),
  and `initiative supersede` ([guide](docs/initiative-execution.md)).
- **#81 Notes persistence rehearsal — Stage 1 vs Stage 2** ([guide](docs/notes-rehearsal.md)):
  - **Stage 1 (fixture-backed orchestration):**
    - PR [#84](https://github.com/malsabbagh/manager-sensei/pull/84) (merged `a7e802cd56b9999e1eaa31a080374052ddb56c49`):
      implemented deterministic fixture runner, standalone `qa_oracle.py` (no
      `manager_sensei` import), and Stage 2 prerequisite probe covering
      `O`/`B`/`B_bad`/`B_landed`, three Reviews (including Review 3 with
      `settlement_target: null`), negative/tampering controls, release
      separation, uncertain cleanup, build provenance lineage states, authorized
      deferral (`C-search`), `supersede` to `S2.rev2.sqlite`, all five crash
      windows, and offline readback.
    - PR [#85](https://github.com/malsabbagh/manager-sensei/pull/85) (merged `7dc03496c6c6beba5d5faa6ac16b371863b6f337`):
      wired dynamic `qa-sensei` v2 capability probing (`sensei.qa.capabilities/2.0`)
      with v1 fallback into the Stage 2 probe.
    - Synthetic fixture results prove only the orchestration branch;
      `delivery_authorized: false`, `fabricated_passes: 0`.
  - **Stage 2 (requirement-driven execution):**
    - PR [#86](https://github.com/malsabbagh/manager-sensei/pull/86) (merged `44ca28de5db6028c5caeddfc1fa16e349f5e115f`):
      wired `examples/notes-rehearsal/stage2_driver.py` and the CI
      `stage2-rehearsal` job over all four installed Sensei wheels with real
      Docker + Playwright Chromium (`linux/amd64`), Code `#100` build receipts,
      Code `#101` requirement-driven handoffs (`preselected_hashes: false`),
      Review `#681` closed envelopes, and bounded live `cloud-ollama`
      (`glm-5.3-flash:cloud`, `max_provider_calls: 64`) review/remediation.
      Locally without peer routes installed, `--stage 2` still fails closed
      with exit `3` (`held_missing_external_prerequisites`,
      `fabricated_passes: 0`).
    - **Deterministic `--no-live-llm` CI results** (runs
      [`50660514826`](https://github.com/malsabbagh/manager-sensei/actions/runs/50660514826) / job
      `156322007082`, and
      [`50660510171`](https://github.com/malsabbagh/manager-sensei/actions/runs/50660510171) / job
      `156329943428`): `stage2_status: "passed"`, `provider_calls: 0`,
      `qa_ok: true`, `regressions_caught: 1`, `all_stories_settled: true`,
      `all_reviews_approved: true`, `delivery_authorized: false`,
      `fabricated_passes: 0`.
    - **Live `actual` (`cloud-ollama` / `glm-5.3-flash:cloud`) CI results**
      (reported separately from deterministic offline results):
      - PR [#86](https://github.com/malsabbagh/manager-sensei/pull/86) run
        [`50660514826`](https://github.com/malsabbagh/manager-sensei/actions/runs/50660514826)
        (job `156322007082`): `stage2_status: "completed_with_findings"`,
        `provider_calls: 7`, `qa_ok: true`, `regressions_caught: 1`,
        `all_stories_settled: true` (`R-S1` approved in 1 round, `R-S2` approved
        in 2 rounds), `all_reviews_approved: false`. Combined `R-int-OB` raised
        2 blocking findings: a `:memory:` example docstring in
        `src/service/app.py:62` vs the durable store contract, and `save()`
        upsert `created_at` semantics in `src/storage/sqlite_store.py:107`.
      - Push rerun
        [`50660510171`](https://github.com/malsabbagh/manager-sensei/actions/runs/50660510171)
        (job `156329943428`): `stage2_status: "completed_with_findings"`,
        `provider_calls: 13`, `qa_ok: true`, `regressions_caught: 1`,
        `all_stories_settled: false` (`R-S1` approved in 3 rounds; `R-S2`
        finished `changes_requested` / `unsettled_review_not_approved` after 3
        rounds), `all_reviews_approved: false`. `R-S2` and `R-int-OB` both
        flagged `unittest`/`tempfile` test scaffolding placed inside production
        `src/service/app.py`.
    - **Stage 2 prompt hardening & doc sync (`feat/81-stage2-hardening-and-docs`):**
      tightens requirement/interface prompts in `stage2_driver.py` (without
      preselected hashes or answer patches) to require non-`:memory:` durable
      docstrings/validation, explicit `created_at` preservation / `updated_at`
      update upsert semantics, production-only module output (no embedded
      `unittest`/`tempfile` runners), and bounded remediation guidance (plus
      wider 600-character redacted blocking-finding feedback). Live
      qualification, Review `#682` native App approval separation, and delivery
      authority remain open (`delivery_authorized: false`,
      `fabricated_passes: 0`).

## Not implemented or not qualified

The provider-driven four-tool pilot, native App approval, provider accounting,
authenticated cross-host receipts and a general retention/migration policy remain
open. The integration control uses local synthetic component state. Manager
supports the fixed Code Sensei lifecycle and the listed Review and QA profiles.
Delivery, repair and provider budgets remain component or operator decisions.

## M2 live lock and live keyed adapter (`#7`, `#9`, `#17`, `#18`, `#19`, `#21`, `code-sensei#74/#75/#83`)

Added additively on branch `feat/m2-live-lock-and-adapters` without modifying
`code_install.py`, `qa_install.py`, `keyed_policy.py`, `native-pilot`,
`keyed-typed-transfer`, or `stage2-rehearsal`:

- `manager_sensei/live_keyed_policy.py`: `inspect_live_pair(...)`,
  `freeze_and_settle_live_candidate(...)`, `read_live_handoff(...)`, and
  `evaluate_live_gate_readiness(...)` wiring `code-sensei` PR #105
  (`0accfa7c723167389df5c41b228ef47b8d9132b2`) CLI surfaces with
  `delivery_authorized: false`, `publication: null`, and `fabricated_passes: 0`.
- `tests/test_live_keyed_policy.py`: stdlib-only unit coverage across Python
  3.11 and 3.14 (no peer wheels required).
- `tests/qualify_m2_live_lock.py` and CI job `m2-live-lock`: unified four-wheel
  qualification (zero skips) pinning `code-sensei`
  `0accfa7c723167389df5c41b228ef47b8d9132b2`, `qa-sensei`
  `b65715fe9338a498900d151f26ec6fb379d71a48`, published `review-sensei==0.9.5`
  (`c3c32333d2b601dc58c45f4123a0400b887cf2e407b8ddca1fa9447bad907e62`), and
  isolated `review-sensei` `2bc7239bef3fa5afedfb739827a35fda8127ab7a`
  (`#772`/`#773`).
- Standalone CI evidence across all four products (`#21`) recorded in
  [installed-evidence.md](docs/installed-evidence.md#unified-m2-live-lock-m2-live-lock-ci-job)
  and [independence.md](docs/independence.md#public-adapter-interfaces).
- Live provider pilot across four restart windows and native App approval
  remain open in [Manager #10](https://github.com/malsabbagh/manager-sensei/issues/10).

## Recording future progress

Use a milestone issue for each bounded roadmap item. Record its acceptance
criteria, owner, exact candidate commit, checks, outcome and remaining blockers.
Close it only when the stated acceptance evidence exists; keep this file current.
