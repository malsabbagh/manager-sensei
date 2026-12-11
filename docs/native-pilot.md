# Fixed native CLI pilot

Manager reserves and launches one operator-selected task per `dispatch`.
The fixed sequence is baseline QA, Code, independent Review and candidate QA,
then a fresh Manager process reading all three results. Review and candidate QA
can run in either order. Put the database and its private sibling `DB.runs/`
outside the product checkout. Install the tools into a trusted environment and
put its absolute bin directory on `PATH`. Manager resolves fixed executable
names, retains the path and file digest, and checks the digest on invocation.
The installed distributions and operator are trusted. Keep native captures private.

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

Each `dispatch` takes a closed settings object. Use absolute paths. A repeated
operation ID and identical settings return current retained state, including
the existing native handle. A changed payload conflicts. The task command
can complete successfully while the workflow reports a blocker. Use `gate`
for the acceptance exit code.

```sh
rev=$(manager-sensei status --db workflow.db | jq -r .data.revision)
manager-sensei dispatch --db workflow.db --task-id qualify --operation-id baseline-1 \
  --expected-revision "$rev" --input baseline-settings.json
```

| Task and selected route | Settings and native operation |
| --- | --- |
| `qualify` and `qa`, `cli:qa-sensei` | Supply `plan`, exact file `plan_sha256`, `suite` and `expected_verdict`. Manager freezes the plan, probes the published interface, calls `candidate` then `run` once, and verifies `export` against `gate`. A baseline can expect `failed` only when the check ran and observed the wrong product value. Candidate QA expects `passed`. |
| Retained QA bundle | Supply `bundle`, `export`, exact `export_sha256`, `plan_sha256`, `suite` and `expected_verdict`. Manager reads fixed files under the supplied bundle, verifies the native gate and checks the export against the retained receipt. When the native CLI advertises `verify-export`, its output must match every original byte. Historical ArtifactRef paths remain provenance on the producer host. |
| `implement`, `cli:taskalong` | Supply `state_dir`, existing `run_id`, observed `run_revision`, the original JSON `register-repository` response in `registration` and its `registration_sha256`, `spec`, exact file `spec_sha256`, native `spec_digest` and the absolute `candidate` path. Manager binds the native repository registration, spec and scope before calling `taskalong --state-dir STATE --json start RUN --key OP --expected-revision N` once. This adapter supports one admitted TaskAlong v1 unit, zero publication, and the native v2.2 result view. The TaskAlong operator prepares the run and its existing authority. |
| `review`, `cli:review-sensei:fixture` or `cli:review-sensei:local-ollama` | Supply `config` and `config_sha256`. Only the fixture route also takes `fixture_response` and `fixture_sha256`. Manager reviews the retained binary-diff bytes using ReviewSensei 0.9.0, explicit provider, base/head, JSON output, run outcome and review exit semantics. Every path and hunk in an ordinary text modification must be reviewed. Findings awaiting disposition prevent a clean pass. |
| `continuity`, `cli:manager-sensei` | Supply `{}`. A fresh installed `manager-sensei report` must recover the exact candidate, independent passed results, and only the continuity operation itself outstanding. Its exact stdout is retained. |

For an already authorized Ollama Cloud review, select
`cli:review-sensei:deep-verification` in the reviewed plan and supply `config`
and `config_sha256`. The installed ReviewSensei 0.9.0 named profile selects the
Ollama Cloud endpoint and its configured credential. Manager pins
`deepseek-v4.1-flash:cloud` on invocation and verifies the adapter and model in
the retained result. The operator supplies the allowance and source disclosure
authority for that provider.

A complete native review with exit 1 and active findings records a failed
assessment on the frozen candidate. Unknown dispositions or missing coverage
keep reconciliation open.

After TaskAlong produces its immutable commit, use the designated disposable
QA checkout at that revision. Freeze the candidate QA plan with the original
oracle and fixtures. Write the shared manifest to the reserved `candidate`
path using `qa-sensei candidate --plan PLAN --base-commit BASE --out FILE`.
Run `manager-sensei resume --db workflow.db` to finish recording Code. It
compares native `status`, `result`, `events`, `export` and the Git diff.
The native acceptance, exact operation and developer checks must agree on
the subject. A worker summary, provider proposal or human-authored patch
alone leaves the implementation unverified.

The fixed Code adapter accepts TaskAlong's admitted `start` lifecycle.
The configured `run --provider` proposal route still needs its own
qualification for a durable operation, candidate binding and developer checks.

Dispatch Review and QA against this same candidate, then dispatch continuity.
`status` and `report` read a coherent snapshot. `resume` can record new
native evidence for an open operation. `gate` exits 3 while a mandatory task,
artifact, candidate binding or effect needs attention. Fixture status is
explicit in `proof_scope`. The envelope includes native operation, attempt,
component run reference and normalized input digest. Artifact digests cover
the original bytes including trailing newlines.

## Recovery and local storage

The transaction reserving the handoff commits before the first child invocation.
Only that writer may launch it. TaskAlong's file list may narrow the approved
write scope. Each product criterion must reference a required developer check
that names the same criterion. A lost response leaves the original operation
open. On restart, Manager inspects TaskAlong with read-only status/result and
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

## Qualification

The integration uses the installed wheels from the following sources.

| Component | Qualified source |
| --- | --- |
| QA native runner | `malsabbagh/qa-sensei@83d1d97878b07d700a66c823648a5f0be4040b87` |
| TaskAlong | `malsabbagh/taskalong@7c9ac710a2c26c5c82d2cd21f7efb7f77d6de62e` |
| Independent ReviewSensei | `malsabbagh/review-sensei@6a8bece004b5c4d99da00f324239d93d75c09eab` (0.9.0) |
| TaskAlong's own embedded fixture review | Separately installed ReviewSensei 0.8.8, `a69fb60915f9d3046fcbb1a4b8dc796f2e9e57ea` |

Install the four candidate wheels in one environment and ReviewSensei 0.8.8
in another. Set the following paths and run from the Manager source checkout.

```sh
export PATH="$PILOT_VENV/bin:$PATH"
export MANAGER_CLI="$PILOT_VENV/bin/manager-sensei"
export MANAGER_EMBEDDED_REVIEW="$REVIEW_088_VENV/bin/review-sensei"
export TASKALONG_FIXTURE_SOURCE="$TASKALONG_SOURCE"
python -m unittest discover -s tests -v
```

Set `MANAGER_PILOT_OUT` to a new private absolute directory to preserve the
disposable candidate, native evidence, command counts, final SQLite journal
and `final-report.json`. The installed control kills Manager after real child
dispatch, records lost and recovered Review outcomes in separate journals,
and checks the original attempt count and QA observation log. The fixture worker
applies a supplied correction and the reviewer uses a supplied fixture response.
A production implementation run, independent live review and native App approval
on the shared product PR remain outstanding.
