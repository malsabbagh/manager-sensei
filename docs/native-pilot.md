# Fixed native CLI pilot

Manager reserves and launches one operator-selected task per `dispatch`.
The fixed sequence is baseline QA, Code, independent Review and candidate QA,
then a fresh Manager process reading all three results. Review and candidate QA
can run in either order. Put the database and its private sibling `DB.runs/`
outside the product checkout. Install the tools into a trusted environment and
put its absolute bin directory on `PATH`. Manager resolves fixed executable
names, retains the path and file digest, and checks the digest on invocation.
The installed distributions and operator are trusted. Keep native captures private.
For older journals, read [Retired native journals](#retired-native-journals)
before using the workflow or recovery commands.

For the separate operator-driven, synthetic keyed Code profile, see
[settling the original run with one typed review](keyed-review.md).
Use the same [published installation](#qualification) for that handoff.

For fresh QA, read the [admission checks and limits](qa-admission.md).

## Create the workflow

Start with a `sensei.manager.request/1.0` such as the supplied
[addition request](../examples/addition-request.json). Set the canonical source
checkout path, immutable base commit, actual write scope, existing routes and
handoff limit. Supply each actual product criterion with the corresponding
required native QA check ID. The template gives continuity a separate criterion.
The example starts with every route unavailable. Mark a route available only
after confirming it in the selected environment. An unavailable route blocks
dispatch before it consumes a handoff.
The independent review covers the frozen diff for those product criteria. QA
observes their behavior with the qualified oracle. Both results must pass.
Existing reviewed `sensei.manager.plan/1.0` plans can also be supplied when
they use the same five mandatory stages and dependencies. Task IDs are retained.

```sh
manager-sensei plan --native --input request.json \
  --behavior-authority-ref "$BEHAVIOR_REF" --implementation-authority-ref "$CODE_REF" > envelope.json
jq .data envelope.json > plan.json
manager-sensei init --native --plan plan.json --db workflow.db --operation-id init
manager-sensei status --db workflow.db
```

Each `dispatch` takes a closed settings object. Use absolute paths. On a
supported plan, a repeated operation ID and identical settings return current
retained state, including the existing native handle. A changed payload
conflicts. The task command
can complete successfully while the workflow reports a blocker. Use `gate`
for the acceptance exit code.

```sh
rev=$(manager-sensei status --db workflow.db | jq -r .data.revision)
manager-sensei dispatch --db workflow.db --task-id qualify --operation-id baseline-1 \
  --expected-revision "$rev" --input baseline-settings.json
```

| Task and selected route | Settings and native operation |
| --- | --- |
| `qualify` and `qa`, `cli:qa-sensei` | Supply `plan`, exact file `plan_sha256`, `suite` and `expected_verdict`. Manager freezes the plan, probes the published interface, calls `candidate` then `run` once, and verifies `export` against both `verify-export` and `gate`. A baseline can expect `failed` only when the check ran and observed the wrong product value. Candidate QA expects `passed`. |
| Retained QA bundle | Supply `bundle`, `export`, exact `export_sha256`, `plan_sha256`, `suite` and `expected_verdict`. Manager reads fixed files under the supplied bundle, verifies the native gate and checks the export against the retained receipt. New reservations require `verify-export` and exact original bytes. Historical ArtifactRef paths remain provenance on the producer host. |
| `implement`, `cli:code-sensei` | Supply `state_dir`, existing `run_id`, observed `run_revision`, the original JSON `register-repository` response in `registration` and its `registration_sha256`, `spec`, exact file `spec_sha256`, native `spec_digest` and the absolute `candidate` path. Manager binds the native repository registration, spec and scope before calling `code-sensei --state-dir STATE --json start RUN --key OP --expected-revision N` once. This adapter supports one admitted Code Sensei v1 unit, zero publication, and the native v2.2 result view. The Code Sensei operator prepares the run and its existing authority. |
| `review`, `cli:review-sensei:fixture` or `cli:review-sensei:local-ollama` | Supply `config` and `config_sha256`. Only the fixture route also takes `fixture_response` and `fixture_sha256`. Manager reviews the retained Git diff using the published ReviewSensei 0.9.5 wheel. It binds the selected provider, model, base/head, JSON output, run outcome and review exit semantics. Every path and hunk in an ordinary text modification must be reviewed. Findings awaiting disposition prevent a clean pass. |
| `continuity`, `cli:manager-sensei` | Supply `{}`. A fresh installed `manager-sensei report` must recover the exact candidate, independent passed results, and only the continuity operation itself outstanding. Its exact stdout is retained. |

For an already authorized Ollama Cloud review, select
`cli:review-sensei:deep-verification` in the reviewed plan and supply `config`
and `config_sha256`. The installed ReviewSensei 0.9.5 named profile selects the
Ollama Cloud endpoint and its configured credential. Explicitly configure
`inference.model: deepseek-v4.1-flash:cloud` in the supplied Review config or
select that same eligible model through Review-scoped environment or shared
route settings. Manager binds that selected child route to the qualified
profile and verifies the adapter and model in the retained result. It will not
apply the old wheel's default or accept a different model on this profile.
The operator supplies the allowance and source disclosure authority for that
provider.

Before committing a fresh Review handoff, Manager checks the exact installed
wheel, package bytes, launcher, environment and executable version. It compares
ReviewSensei's local inventory of the retained diff to the requested paths and
hunks, then checks the read-only plan's base/head, coverage, provider and model.
Git headers are LF-delimited; CRLF and Unicode line separators within source
lines keep their original bytes. A converted whole-patch header is refused by
the installed inventory rather than normalized to a different input digest.
A fixture plan stays local and deterministic; local Ollama uses a loopback
endpoint; the named cloud route uses its qualified endpoint and model. A second
decision provider is not qualified by this fixed route. The version/install
preflight can refuse with `unqualified_review_cli` or, for an unavailable
installed inventory interface, `review_inventory_unavailable`. Inventory of
the retained diff can also refuse with the latter code. The final install
probe inside qualification also runs before the dispatch intent commits.
Any of these refusals leaves the journal, attempt budget and event log
unchanged. These probes make no inference requests and do not authorize any
later provider use.

After the commit, a fresh launch rechecks the reserved executable/package
identity and frozen input bytes. Refusal at that boundary keeps the original
dispatch and records a blocked receipt with unknown effects; it does not
start Review or offer another attempt. An older settled Review receipt remains readable without
the installed reviewer. An old captured invocation can only reconcile its
original result and exit, not dispatch again or count as shared-wheel evidence.
After a lost one-shot exit, resume keeps the original operation on hold.

A complete native review with exit 1 and active findings records a failed
assessment on the frozen candidate. Unknown dispositions or missing coverage
keep reconciliation open.

After Code Sensei produces its immutable commit, use the designated disposable
QA checkout at that revision. Freeze the candidate QA plan with the original
oracle and fixtures. Write the shared manifest to the reserved `candidate`
path using `qa-sensei candidate --plan PLAN --base-commit BASE --out FILE`.
Run `manager-sensei resume --db workflow.db` to finish recording Code. It
compares native `status`, `result`, `events`, `export` and the Git diff.
The native acceptance, exact operation and developer checks must agree on
the subject. A worker summary, provider proposal or human-authored patch
alone leaves the implementation unverified.

The fixed Code adapter accepts Code Sensei's admitted `start` lifecycle.
The configured `run --provider` proposal route still needs its own
qualification for a durable operation, candidate binding and developer checks.

Dispatch Review and QA against this same candidate, then dispatch continuity.
`status` and `report` read a coherent snapshot. `resume` can record new
native evidence for an open operation. `gate` exits 3 while a mandatory task,
artifact, candidate binding or effect needs attention. Fixture status is
explicit in `proof_scope`. The envelope includes native operation, attempt,
component run reference and normalized input digest. Artifact digests cover
the original bytes including trailing newlines.

The fixed v1 gate rechecks the initialized plan (including authority
references), task inventory and journal revision. A conflicting snapshot
refuses with `native_snapshot_mismatch`. Settlement and replay bind each
native pass to its original task, dispatch settings, producer, run and
criterion set. A changed binding blocks the task with
`native_obligation_mismatch`. Baseline QA must name the clean base, while
Review, candidate QA and continuity must match the entire Code candidate,
not just its commit. A check's exit code cannot replace its reported result.

Keep the original journal for history. A new policy or task definition
requires its own reviewed plan and journal. These are consistency checks
inside a trusted local journal, not authentication of an untrusted database
or a check for external authority revocation. Use `gate --require-current`
for a fresh source check. Neither gate authorizes publication or merge.

For the experimental Muse route, settlement and the current gate derive the
candidate diff from the admitted checkout. The supported Git store is local,
complete, and canonical: alternate object stores, grafts, shallow history,
and promisor objects are not accepted. A journal-only replay checks retained
evidence; it is not a fresh checkout observation. Both QA stages and Review
must account for every declared product criterion. Only the Muse route reserves
`implementation_provenance` as separate Code-only evidence.

## Recovery and local storage

The transaction reserving the handoff commits before the first child invocation.
Only that writer may launch it. Code Sensei's file list may narrow the approved
write scope. Each product criterion must reference a required developer check
that names the same criterion. A lost response leaves the original operation
open. On restart, Manager inspects Code Sensei with read-only status/result and
its original start event, and QASensei with its recorded bundle. A one-shot
Review has no native status handle. Manager commits its observed exit and
exact result/outcome bytes together before normalizing them. A crash before
that checkpoint leaves the operation indeterminate even if files exist.
SQLite serializes concurrent observers. Identical settlements replay the
original receipt. A conflicting settlement is refused. The continuity adapter
has no dispatch settings. Its fresh process reads the original journal via
`--db`. The per-attempt directory identifies that invocation and labels its
retained stdout. Only the continuity operation may be open at this point.
A missing bundle, incompatible result or unknown check effect likewise keeps
the gate blocked. V1 QA effects with a named kind and a concrete nonnegative
count retain their observations. An uninterpreted trace remains unresolved.

New native QA plans require the original export, gate, manifest and receipt.
Newly collected receipts also retain the exact observed `COMPLETE` marker
as a `qa_complete_marker` reference. The marker is verified against the
reserved plan and is separate from the 66-entry native manifest budget.
The v1 receipt carries the individual check rows and their effects. Older
plans may request the labels `check_receipts`, `effect_trace` or
`qualification_report`. Those labels refer to sections of the same original
receipt, and exporting their digest returns the complete native document.

Default initialization retains SQLite `user_version=0` and the original manual
behavior, including historical profile names. `init --native` creates format 1
only in an empty journal. A guarded workflow view prevents legacy clients from
reading or mutating native workflows through the old workflow interface.
Unknown versions refuse before initialization or mutation. Returning to the
operator workflow requires a separate database. Preserve the original journal,
its private run directory and component stores across interruptions. Completed
receipts, QA manifests and referenced log bytes are content-addressed in SQLite.
Use `export-artifact --db DB --sha256 SHA --output NEW_FILE` for exact bytes.
To reconstruct a completed QA bundle from a new journal, export the original
manifest and completion marker as `manifest.json` and `COMPLETE`. Export every
manifest entry under its validated relative name in the new bundle. Export the
original QA result separately and use the independently retained candidate,
reviewed plan digest, task, suite and export digest with `qa-sensei verify-export`.
The producer paths in references are provenance and need not exist. A historical
receipt without a `qa_complete_marker` can still be used by Manager as before,
but needs its original bundle for portable verification. Do not invent a marker
from the recorded plan digest.
Archive migration and automated evidence pruning remain open work.

### Retired native journals

This pre-release cutover changes the fixed Code route from the TaskAlong CLI
to the Code Sensei CLI. Old native plans (`cli:taskalong`) and native Code
receipts (`taskalong_status`, `taskalong_registration`, `taskalong_events`)
are not rewritten, aliased, or accepted as Code Sensei evidence. The previous
capabilities label `qualified_review_versions.taskalong_fixture` is now
`qualified_review_versions.code_sensei_fixture`. Consumers of `fixed_adapters`
must select `cli:code-sensei`. Only native Code receipts are checked for
the three retired artifact kinds.
Manual journals retain operator attestations, including their original labels.
Those labels cannot confer native acceptance. Independent QA and Review
receipts continue to use their own evidence requirements.

Before upgrading, use the exact originating Manager and TaskAlong versions
to inspect and reconcile any in-flight operations. Preserve the journal,
its private run directory and component state together. If an effect remains
unknown, keep the original operation open and do not redispatch or reset it.

The journal can return a saved operation result when both the operation ID
and payload match. For example, repeating an `observe` command can recover a
lost acknowledgement. A different payload returns `operation_conflict`. Reading
the saved result never reserves work, starts a process or advances the
revision. It cannot establish current acceptance.

The new runtime refuses initialization with the old profile, new mutations,
status, report, resume and gate with `retired_native_code_route`. A repeated
`dispatch` also needs a current report, so the CLI still returns that refusal
without launching a component.

Two archive commands remain available. `manager-sensei events --db DB` reads
the event log, and
`manager-sensei export-artifact --db DB --sha256 SHA --output NEW_FILE` copies
a retained artifact by its digest. Neither command changes the journal,
contacts a component or establishes gate or dispatch eligibility. Use the
exact original Manager and TaskAlong versions for status and reconciliation.
Once the old work is settled, archive it in place. Start new work in a separate
native journal with an independently authorized `cli:code-sensei` plan.
There is no in-place migration or carry-forward of approvals.

## Qualification

The [installed evidence map](installed-evidence.md) links the four wheels
tested after Manager #62 to the acceptance criteria for #7, #8 and #21.
It separates fixture results from checks that need the final builds.

### Reproducible four-wheel snapshot

[Merged pilot #37](https://github.com/malsabbagh/manager-sensei/pull/37)
ran on [main, attempt 1](https://github.com/malsabbagh/manager-sensei/actions/runs/50272687800/attempts/1).
The [Linux qualification](https://github.com/malsabbagh/manager-sensei/actions/runs/50272687800/job/155058768886)
and [macOS qualification](https://github.com/malsabbagh/manager-sensei/actions/runs/50272687800/job/155058768644)
used CPython 3.14.6. The two installation reports agree on these archives.

| Distribution | Source commit | Wheel SHA-256 |
| --- | --- | --- |
| `manager-sensei==0.1.0a1` | [`2834c9d26`](https://github.com/malsabbagh/manager-sensei/commit/2834c9d26de5c5425e52712e0d3e9c4b701f805a) | `ab88c5afd3b9a04b9024449f73b4bf677b29ba724d2bf96876643e363b907c03` |
| `code-sensei==0.1.0a1` | [`f4a47d675`](https://github.com/malsabbagh/code-sensei/commit/f4a47d6753ae105fa1b7b78fcd7e3b9f8a440e4b) | `dd9bdcae587f2b671911bbcf485b414322364795aeb00cdddba9f9f802dee5e8` |
| `qa-sensei==0.1.0a2` | [`b8392d9fe`](https://github.com/malsabbagh/qa-sensei/commit/b8392d9fe8a99eb2f841d75fcfa80b1b7b0a8903) | `e8d7156748a7abdbc224933de78f3ae9ca98c2551817730ef65f4885f5081976` |
| `review-sensei==0.9.5` | [`22f452ee1`](https://github.com/malsabbagh/review-sensei/commit/22f452ee1e934cd95a8ac61278a4f54dbf48da32) | `c3c32333d2b601dc58c45f4123a0400b887cf2e407b8ddca1fa9447bad907e62` |

The [Ubuntu evidence](https://github.com/malsabbagh/manager-sensei/actions/runs/50272687800/artifacts/17215837630)
and [macOS evidence](https://github.com/malsabbagh/manager-sensei/actions/runs/50272687800/artifacts/17214849138)
include the release lock, installation report and ordinary and typed QA
replays. Each recovered the original failing baseline (−1, gate 1) and
passing candidate (5, gate 0) from the journal after removing the original
run directory from service. A pass here concerns the synthetic controls.
Independent live review and delivery still require their own evidence.

Use clean source checkouts with ordinary Git file modes (umask `022`)
in a private parent directory and `SOURCE_DATE_EPOCH=1700000000`.
Wheel ZIP permissions affect the hash even with identical file contents.
The two typed module hashes in `TYPED_MODULES`, the full `PAYLOAD_SHA256`
and `PAYLOAD_MEMBERS` in [review_install.py](../manager_sensei/review_install.py)
are all checked against the same locked archive. Requalify any new build
on its own commit. Actions artifacts expire, so retain the reports and
compare their hashes before relying on a downloaded copy.

| Runner | `installation.json` SHA-256 | Artifact archive SHA-256 |
| --- | --- | --- |
| Linux x86-64 | `7c953fd546b480bb59aa1cd3951952fce29c302419b625c30aecdecb3cbef81e` | `c4635acb83acbf336b1bcfba4b1741a2ae41b3021db092ed92a7b29671930c1c` |
| macOS arm64 | `7bc30ccf2fddf35b26f033bfe7a2af853f0a76e178a9de2b6441c3eeeb37b3c8` | `50e244c56fe22962ecd8a03ac7828366df3fd5b1c0de80f007f168daf3797222` |

### Current workflow

The installed pilot uses one new POSIX Python environment, with all four
console scripts and modules resolved in the same environment, outside the
source checkouts. The [native-pilot CI job](../.github/workflows/ci.yml)
records the Manager commit under test and the exact QA, Code and Review pins:

| Component | Installed source |
| --- | --- |
| Manager Sensei 0.1.0a1 | The exact tested Manager checkout, from its built wheel on top of [the v1 gate controls](https://github.com/malsabbagh/manager-sensei/pull/26). |
| QA Sensei 0.1.0a2 | [Merged QA `8e81258c`](https://github.com/malsabbagh/qa-sensei/commit/8e81258c45ecf58872321c43bb0cb746b710c0c6), including [keyed replay](https://github.com/malsabbagh/qa-sensei/blob/8e81258c45ecf58872321c43bb0cb746b710c0c6/docs/keyed-replay.md). |
| Code Sensei 0.1.0a1 | [Code `0b1306d9`](https://github.com/malsabbagh/code-sensei/commit/0b1306d925cf5dc02472ea70bf454e0acbdf40ef), including [original reservation evidence](https://github.com/malsabbagh/code-sensei/pull/97), [managed owner checks](https://github.com/malsabbagh/code-sensei/pull/96), [settlement preflight](https://github.com/malsabbagh/code-sensei/pull/95), [original handoff binding](https://github.com/malsabbagh/code-sensei/pull/94), [approved keys](https://github.com/malsabbagh/code-sensei/pull/93), [readback](https://github.com/malsabbagh/code-sensei/pull/92) and the published Review pin in `code-sensei[review]`. |
| ReviewSensei 0.9.5 | [Published wheel lock](https://github.com/malsabbagh/review-sensei/blob/12054803528f7e9853c3a06096bffa485bcec90a/docs/validation/review-0.9.5.lock.json) at Review `12054803`. The publisher used [`22f452ee`](https://github.com/malsabbagh/review-sensei/commit/22f452ee1e934cd95a8ac61278a4f54dbf48da32). Only the core is installed. |

Verify the lock SHA-256 `c9af2bb4dbd59167f0922e33833227e7650dbb669c0c08e2e80fb8498cd469a7`
and the wheel SHA-256 `c3c32333d2b601dc58c45f4123a0400b887cf2e407b8ddca1fa9447bad907e62`.
The payload digest is `9d38f3157929d7d3f9d7c6cd582a8d1333d157ee09c3913dd0b4d1f6b1b927d0`
over the sorted compact JSON map of member names to SHA-256, excluding
the installer-rewritten `RECORD`. Both routes use all 179 hashes. Typed
qualification checks the two typed module hashes separately and binds the
launcher SHA-256 into the original request. It describes a capability of
the same archive. Code checks the launcher's installed identity before
import. The retired 0.9.4 archives are only for historical inspection
and refusal checks. Use original tools to read old workflows. A previous
typed capture cannot authorize new settlement.

Install the Review wheel using its verified local archive path. The positional wheel install preserves its archive digest in
`direct_url.json`. Both consumers also check the installed package payload,
so a version string, repacked wheel or locally substituted payload is not
sufficient. Use a short venv path with a standard pip POSIX launcher. The
bytes being attested are the wheel and its installed payload, not the host
interpreter, third-party dependencies or a provider. Legacy 0.8.8 and 0.9.0
fixtures are historical comparisons and are not fresh dispatch options.
A user-site installation or extra files in the verified package (other than
ordinary bytecode caches) are not part of this qualification.
Both capability labels, `independent` and `code_sensei_fixture`, now name the
same Review release, used in different roles. The two supported pip launchers
are generated by the installer (pip 24 and 26 in the qualification runs),
not supplied as a script by the wheel.

Follow the native-pilot CI commands to build wheels, install those four
paths together including Code's Review extra, and run `pip check`. Set
`CODE_SENSEI_FIXTURE_SOURCE` to the pinned Code checkout containing
`tests/fixtures/fake_codex.py`. Use `python -I` for the installed controls
with `MANAGER_CLI` set to the installed entry point and
`MANAGER_REQUIRE_PILOT=1`. The installed job fails on any skip. Ordinary
source-only discovery can skip installed controls. Both routes use the
same installation. Subsequent [standalone checks](independence.md) use
fresh environments to test each archive in isolation.

The [version refusal check](../tests/qualify_review_version.py) freezes
the addition fixture in the qualified environment. For comparison, CI
installs the same Manager, QA and standalone Code wheels alongside the
[published Review 0.9.4 core](https://github.com/malsabbagh/review-sensei/blob/12054803528f7e9853c3a06096bffa485bcec90a/docs/validation/review-0.9.4.lock.json)
in a disposable environment. Only the qualified install selects Code's
`[review]` extra, which requires 0.9.5. Set `MANAGER_COMPARISON_BIN` to
the comparison environment's `bin` directory and keep it off the pilot
`PATH`. Both Review versions can inventory the same frozen patch.
With 0.9.4, keyed preflight, `dispatch` and `submit` must each exit 3
with `unqualified_review_cli`. Each command runs directly and again with
a Python audit hook. The hook must observe the installed script executing
with the original arguments. The supported policy read starts Code once,
emits no additional launch events and changes POSIX resource usage for
children Manager waited for.
The refusals leave those counters unchanged and emit no process launch
events. The Review task stays ready with zero attempts, the journal
stays byte-identical and delivery stays blocked.

The installed [native catalog](native-catalog.md) compares the archived
QA bytes and independent diff inventories. Its public root travels with
the lock. No private journal or producer bundle belongs in that artifact.

Both Linux and macOS run ordinary, typed and keyed transfers and the
[manual correction controls](remediation.md) in one fresh environment per
runner. The installed audit runs outside the source trees. It checks all
four direct archive origins, launcher and module locations, the exact Code
extra and both Review installation checks. Code's actual CLI receipts
supply independent evidence of the same reviewer. The tests compare the
original reviewer executable and wheel digests across consumers.

The audit also runs `qa-sensei schema candidate` and `qa-sensei schema export`
through both the canonical launcher and its
[documented `sensei-qa` alias](https://github.com/malsabbagh/qa-sensei/blob/8e81258c45ecf58872321c43bb0cb746b710c0c6/README.md#L17-L20).
Each pair must emit identical bytes. The parsed JSON must match the
corresponding schema in the QA wheel. Both `qa-sensei capabilities --json`
and `manager-sensei capabilities --json` must list `sensei.candidate/1.0`.
QA also lists its own export contract, `sensei.qa/1.0`. Manager continues
to invoke `qa-sensei` for QA operations.

Each runner must replay three closed journals before staging its installation
record. The `shared-review-qualification-<os>` artifact includes the release
lock, source SHAs, wheel and launcher hashes, versions and three redacted
summaries. The ordinary and typed controls produce `qa-replay.json` and
`qa-replay-typed.json`. The keyed transfer produces `qa-replay-keyed.json`.
The latter requires QA's `--require-keyed` check of the original Code
checkpoint, independent Review receipt, settlement and full QA candidate.
The job compares each replayed journal with its original. No journal or
provider output is uploaded. In the ordinary control each consumer
keeps its own original result. In the keyed control Manager supplies its
single independent result for Code to verify. In the loss control, Manager
does not turn a missing one-shot exit into success or launch another review.

The baseline QA result (expected failure) and candidate QA result (expected
pass) are reconstructed with the installed QA CLI after the disposable
checkout and producer bundle have been moved away. `verify-export` must
return identical original bytes and the native gate must agree. QA also
replays them directly from a copy of the Manager journal. Marker, leaf and
candidate changes are held; the checks are not rerun. A separate 32-check
case exercises all 66 entries. Older retained data keeps its read semantics.
The 16 operator artifact slots are separate from native retention.

Set `MANAGER_PILOT_OUT` to a new absolute path under an existing private
directory to preserve the disposable candidate, native evidence, command
counts and final journal. The typed control adds `-typed` to this path.
The keyed transfer saves only its closed `journal.db` in a new private
sibling ending in `-keyed`. Choose a fresh path for each run to avoid
overwriting evidence. CI creates a private temporary parent for every
attempt and requires all three journals. These are deterministic controls.
Live provider qualification and hosted approval require independent
evidence. Repeat the controls after any build change.

### Compare the installed Review declarations

Export `MANAGER_SOURCE` and the [three fixture roots](native-catalog.md#reproduce)
as absolute paths to their respective checkouts. With the four-wheel
environment active, run these commands outside the source trees.

```sh
review-sensei --version
manager-sensei capabilities --json
code-sensei manager-handoff-policy --json
python -I -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_catalog.py -k test_published_inventory -v
```

Review prints `0.9.5`. In Manager's `data.qualified_review_versions`,
`independent` and `code_sensei_fixture` both match the lock's `core.version`.
Compare `data.review_wheel` and `data.typed_fixture_wheel` with Code's
`data.review`. All three report the same `version`, `wheel_sha256` (the
lock's `core.sha256`) and `payload_sha256`. Both Manager records include
`lock_sha256` over the original lock bytes. Only the typed record adds
`"qualification": "typed-v1-offline"`.

The test checks these declarations and compares the installed inventory
reader's output for the [ordinary text fixture](https://github.com/malsabbagh/review-sensei/blob/12054803528f7e9853c3a06096bffa485bcec90a/tests/fixtures/diff-inventory/ordinary-text.json)
with the locked example. Expect five paths, six hunks and unchanged patch
bytes. The [installation audit](../tests/qualify_installation.py) separately
compares the installed files with the wheel. No provider is called.

### Import a retained experimental Muse proposal

Select `cli:code-sensei:muse-receipt` in a new native workflow and add
`implementation_provenance` to the behavior acceptance map. Manager reserves
a read-only Code handoff with `state_dir`, `run_id`, `candidate`, and
`candidate_sha256`. The referenced Muse proposal must already have completed
and been independently inspected and applied to a disposable checkout.
Use the Code Sensei implementation that supports Muse candidate receipts.

Manager reopens the provider evidence through the installed Code CLI, checks
the exact candidate, verifies the diff against the approved path scope, and
retains the actual receipt and change by hash. Resuming this handoff cannot
call Muse. The code criterion proves provenance only; Review and QA must each
pass their separate full product criteria on the same commit. Current gate
reports `experimental_muse_candidate`, or
`experimental_muse_with_fixture_review` with a scripted reviewer. Neither is
production route qualification, provider accounting, or GitHub App approval.

A complete native review can retain explicitly non-blocking low-severity
advisories. The pinned Review verdict and matched active finding identities must
support that classification. Blocking, uncertain, unmatched, or human-decision
findings still hold or fail the gate. Resume can recheck the original capture;
it does not issue another review request.

A new Muse reservation pins the Code receipt before the handoff can advance.
The pinned Code executable checks the original saved run; no new model call
is made. The proposal patch digest identifies model output. The candidate
diff digest identifies Git's binary diff. They must remain separate.

At new settlement and current gating, Manager reopens the reserved Code run,
recomputes the Git diff from the admitted checkout, and checks the full
binding (repository, base, head, tree, manifest, Code receipt and Git diff).
Reporting and replay of settled work check the journal artifacts without
accessing the checkout. Older Muse receipts without the complete reserved
binding remain readable as `experimental_muse_historical`, but cannot
advance work or qualify the candidate. An obsolete unfinished reservation
cannot settle; start a new verification plan against the same retained Muse
run without another provider call.
