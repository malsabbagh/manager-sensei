# Offline compatibility catalog

[Manager #8](https://github.com/malsabbagh/manager-sensei/issues/8) starts with
[these native fixtures](../examples/protocol-v1/catalog.json). The SHA-256
of that file is `b28b8686af4e6a72ea0c2da32138b6dd5d49cd02c162f0cca478598816bd7f2a`.
The [installed controls](../tests/qualify_catalog.py) pin this root before
reading its child digests. Only fixture data and schemas cross repositories.
These samples describe **three distinct candidates**. No reader can combine
them into one delivery.

## Producers and readers

| Input | Checked by Manager and an independent reader | Meaning |
| --- | --- | --- |
| [Code checkpoint](https://github.com/malsabbagh/code-sensei/blob/6fed53af34399e035937297629edb52eb0a8decb/tests/fixtures/code-handoff/frozen.json) and [Manager observations](../examples/code-handoff/observations.json) | The Code fixture and the [Manager comparison](code-handoff-examples.md) agree byte for byte on `frozen.json`. The approved proposal and committed Git patch have different SHA-256 values. | This is a proposed projection. `propose_patch` represents `implement` for this scoped task. The checkpoint permits inspection. A verified independent receipt and a matching Code settlement still leave separate QA and continuity requirements. |
| [QA vectors](https://github.com/malsabbagh/qa-sensei/blob/976dbd95b3963a77de3453be0dc24b854b9c8b9d/fixtures/manager-m1/v1/vectors.json) | Manager reads `sensei.qa/1.0` with the original `sensei.candidate/1.0`. The installed QA CLI must return identical bytes from `verify-export` and a consistent native `gate`. | Both checks exit 0. The invoice baseline prints 325 cents and fails its gate (1). The fixed candidate prints 725 and passes (0). An intact failed export remains a failure. No product executes during readback. |
| [Review request and assessment](https://github.com/malsabbagh/review-sensei/tree/86cc3295595fbba37d18b9fd8a12204860c15f36/docs/protocol/review/v1) | Manager validates `sensei.review.request/1.0` and `sensei.review/1.0` against both pinned Draft 2020-12 schemas. Manager and `review-sensei plan --diff-inventory-only` independently recompute the ordered paths, global hunk IDs and raw patch digest. | The original 0.9.4 example stays a qualification record. One finding with exit 0 still has an obligation. A consistent clean example grants no approval. Running the 0.9.5 inventory reader does not change the historical producer. |

`producer_revisions` identifies the original product builds or the commit
that supplied the example. `fixture_revisions` identifies later publications
of the QA vectors and Review envelopes. The [installed pilot](native-pilot.md#qualification)
and its `installation.json` identify the exact **reader** revisions, release
lock, wheels and launchers for a given run. The Review checkout used for
schemas and fixtures is [12054803](https://github.com/malsabbagh/review-sensei/commit/12054803528f7e9853c3a06096bffa485bcec90a).

## Byte and identity rules

- Hash raw bytes first, including whitespace and the final newline if present.
  Verify the original file before parsing. Manager's normalized JSON is UTF-8
  with sorted keys, compact separators and literal Unicode. Review's normalized
  JSON uses ASCII escapes. Neither representation replaces native bytes.
- Keep the full clean candidate. Match the exact repository identity, base,
  head, tree, diff, untracked, fixture and environment digests. V1 here uses
  40-hex Git IDs. Reject mixed identities even when head commits match.
- Treat historical absolute paths as labels only. Resolve copied evidence
  within its own bundle. The QA profile permits 32 checks, 66 indexed entries,
  1 MiB per indexed file and per check's combined streams, and a 256 KiB plan.
  Count the original export, manifest and `COMPLETE` separately. The Manager
  receipt limit of 16 direct references does not reduce the QA leaf budget.
- For Review, retain LF framing, including U+2028 as source content. Require
  the exact positions of additions, modifications, deleted files, spaces and
  quoted UTF-8 paths. [Scope and refusals](typed-review.md#what-is-checked)
  also apply to the historical corpus.

[Proposed protocol projections](protocol-v1.md) bind each supported
example to the original bytes. Their independent lock covers the Draft
2020-12 schema, examples and normalized digests.

## Empty Review results

The [installed catalog](../tests/qualify_catalog.py) runs the published
[0.9.5 wheel](https://github.com/malsabbagh/review-sensei/blob/12054803528f7e9853c3a06096bffa485bcec90a/docs/validation/review-0.9.5.md)
twice on the same [public patch](https://github.com/malsabbagh/review-sensei/blob/12054803528f7e9853c3a06096bffa485bcec90a/tests/fixtures/review-correspondence/v1/candidate.patch).
Both runs use the pinned base, head and configuration, the fixture response
`{"summary": "No findings", "comments": []}` and `--exit-semantics review`.
The second adds Review's [summary-only stage](https://github.com/malsabbagh/review-sensei/blob/12054803528f7e9853c3a06096bffa485bcec90a/tests/cli/test_local_cli_contract.py#L230-L256).
Both finish their stage and select zero comments.

| Stage | CLI exit | Result / outcome | Three files and three hunks | Manager legacy reader |
| --- | --- | --- | --- | --- |
| Default | 0 | `complete` / `reviewed` | All reviewed | Fixture assessment passes |
| Summary only | 2 | `summary-only` / `partial` | All enumerated, none reviewed | Refuses incomplete coverage |

The test deletes each run directory, then uses `manager-sensei observe`,
`resume` and `export-artifact` to round-trip the captured patch, result and
outcome bytes. The test supplies the measured process exit and exported
bytes to the installed adapter through a read-only capture fixture. It
does not issue a native handoff. Each operator journal remains blocked
with gate exit 3. Neither legacy result establishes typed candidate intake
or independent approval for [Review #681](https://github.com/malsabbagh/review-sensei/issues/681).

With the [pilot environment](#reproduce) active outside the checkouts, run

```sh
python -I -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_catalog.py -k test_installed_empty_review_requires_complete_coverage -v
```

## Mixed invoice replay

The installed `InstalledMixedInvoice` tests recreate the
[QA #16 case](https://github.com/malsabbagh/qa-sensei/blob/a8d961cbe2cfd7d5b235b0330f6d197bcce1b952/tests/test_handoff.py#L91-L162)
with the existing QA wheel from `8e81258c`. A separate checkout supplies
only [QA's public cart checker](https://github.com/malsabbagh/qa-sensei/blob/a8d961cbe2cfd7d5b235b0330f6d197bcce1b952/fixtures/invoice-v1/check_cart.py).
The test checks its revision and file digest before copying it into the
disposable product. The two checkers and cart determine the shared fixture
digest. The product manifest and Git commit identify each version of `invoice.py`.

QA runs each pair of checks once. The cart totals 725 cents in both cases.
The original invoice prints and stores 325 cents. In
[QA's incomplete case](https://github.com/malsabbagh/qa-sensei/blob/a8d961cbe2cfd7d5b235b0330f6d197bcce1b952/tests/test_handoff.py#L164-L188)
the invoice command exits 5. Its checker exits 0 and reports `blocked`
with the diagnostic `invoice command exited 5` and no ledger append. Manager
expects ordinary success, so a witnessed failure cannot
count as successful baseline qualification.

| Native QA verdict and gate exit | Manager QA task | Native invoice / cart | Effects | Verified failure |
| --- | --- | --- | --- | --- |
| `failed`, 1 | `failed` | `failed` / `passed` | `confirmed` | yes |
| `incomplete`, 2 | `blocked` | `blocked` / `passed` | `unknown` | no |

The original checkout disappears before Manager imports the retained bundle.
After the transfer and run directory disappear, `report`, `gate` and
`export-artifact` read the journal. The installed QA verifier returns the
exact export bytes from the rebuilt bundle with exit 0 in both cases.
Manager's gate exits 3 in both. With this fixture's unapproved later stages,
the workflow decisions are `failed` and `needs_decision`, respectively.
For the unresolved case, `resume` needs the original transfer to reconcile
the observation. Journal-only reconstruction keeps the operation unresolved.

In the [installed pilot environment](#reproduce), point
`QA_INVOICE_FIXTURE_SOURCE` at a local QA checkout of
`a8d961cbe2cfd7d5b235b0330f6d197bcce1b952`. Keep `QA_SENSEI_FIXTURE_SOURCE`
at the pilot revision. Run the four tests outside the checkouts.

```sh
python -I -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_catalog.py -k InstalledMixedInvoice -v
```

## Comparing invoice readers

The mixed tests give Code the exact `candidate.json` written by
`qa-sensei candidate` while the disposable checkout still exists. They use
[Code's local reference mode](https://github.com/malsabbagh/code-sensei/blob/0b1306d925cf5dc02472ea70bf454e0acbdf40ef/docs/handoff-campaign.md#L255-L281)
before QA runs either check. With no implementation run, `candidate-receipt`
exits 3 with `implementation_run_not_observed` and
`independently_accepted: false`. Code checks the Git subject and carries
the fixture and environment digests supplied by QA. The test compares the
whole candidate and checks the digest and length of Code's receipt payload.

At this revision Code accepts the candidate manifest. Its
[documented command inputs](https://github.com/malsabbagh/code-sensei/blob/0b1306d925cf5dc02472ea70bf454e0acbdf40ef/src/code_sensei/cli.py#L93-L104)
provide no intake for a `sensei.qa/1.0` export or its per-check outcomes.
Manager reads the verified export after the checkout is gone. Its fresh
`report` must agree on the full candidate and preserve each task criterion.
Both cases also run with a task that names only the passing cart check.
The [result projection](protocol-v1.md#mixed-invoice-results) keeps both
QA outcomes. The incomplete case keeps its
[reconciliation obligation](protocol-v1.md#qa-reconciliation-obligation).
Delivery remains blocked.

The [independent fixture reader](../tests/read_invoice.py) uses only
`candidate.json` and `bundle/receipt.json`. It reads QA's final `status`
for every check, including the failed invoice whose checker reported
`passed`. It retains the native `incomplete` verdict and the blocked row
even when the cart passes. It does not open the export or import any
Sensei package. Use it only on the trusted fixtures. The catalog compares
the raw file digests, normalized candidate digest, verdict and criterion
rows against separate pins and observations. The installed QA verifier
and gate remain responsible for evidence verification and the verdict.

Use the [pilot checkouts](#reproduce) to compare the two archived cases.
Their checkout paths are historical, so Code only observes the fresh
mixed candidates. The archive test uses Manager's QA adapter and the
installed QA CLI. The mixed tests exercise all three installed CLIs.

```sh
for fixture in baseline candidate
do
  python -I -S "$MANAGER_SOURCE/tests/read_invoice.py" "$QA_SENSEI_FIXTURE_SOURCE/fixtures/manager-m1/v1/$fixture"
done
python -I -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_catalog.py \
  -k InstalledMixedInvoice -k test_installed_qa_verification_and_manager_observation -v
```

## Reproduce the invoice diff

Before it opens either archived plan or candidate, the test rebuilds
the [two invoice commits](https://github.com/malsabbagh/qa-sensei/tree/976dbd95b3963a77de3453be0dc24b854b9c8b9d/fixtures/manager-m1/v1)
in a temporary Git repository. The catalog pins all five baseline files,
including the archived checker, separately from the plans. The test applies
the pinned [quantity.patch](https://github.com/malsabbagh/qa-sensei/blob/976dbd95b3963a77de3453be0dc24b854b9c8b9d/fixtures/invoice-v1/quantity.patch)
to `invoice.py` and commits that edit alone.

At each revision, the test compares the staged tree from `git write-tree`
with the tree of the new commit. It then reads the file modes and blob
IDs from `git ls-tree -r HEAD`,
retrieves each blob by ID with `git cat-file` and rebuilds the sorted
manifest, including the final newline in QA's digest. The working files
and the installed `qa-sensei plan` must match those committed bytes.
The test builds a fresh 725-cent specification from the Git commit and
the public invoice example.

After the independent run, `qa-sensei verify-export` must return both
archived exports byte for byte. The test compares the complete specifications
after substituting the local repository and interpreter. Git's commits,
trees and manifests must match the archives. The test also checks each
field of the shared candidate from `qa-sensei candidate`, including the
fixture and diff digests. Only the local repository path and environment
digest may differ in the candidate. The fresh candidates have distinct
normalized digests and inherit no verdict. Neither the product nor the
checker runs.

For a second comparison, the test checks out each archived commit in its
own local clone. Before calling QA, it reads each clone's Git commit,
tree and blobs again and compares them with the archived candidate and
plan. It runs `qa-sensei plan` with the archived specification's original
commit and local paths. It also runs `qa-sensei candidate` on a
copy of the verified plan using the freshly measured Git subject. Only
the two repository labels may differ from the original plan.
The archived environment remains metadata. Restoring the original repository
label in the returned candidate must reproduce every byte of the published
`candidate.json`, including its final newline. The original plans and
exports stay untouched. The relocated copies are never used for a gate.

The edit file and the committed Git diff have different bytes. The test
checks the hunk header, the two additional blank context lines and the
entire original edit body. It also checks the raw diff against
`INVOICE_DIFF_SHA256` and passes it to
`review-sensei plan --diff-inventory-only`. Review and Manager must agree
with QA's candidate on the diff SHA-256 and with each other on a single
hunk in `invoice.py`.

The digest covers the Git headers as well as the edit. The comparison
uses seven-character blob IDs, the `a/` and `b/` prefixes, the Myers algorithm
and three lines of context. A Git version that emits different bytes for
the same edit cannot reproduce this archived candidate. Record
`git --version` when investigating a mismatch.

Use Python 3.11 or newer in the [POSIX pilot](native-pilot.md#current-workflow).
Set the [fixture roots](#reproduce) and export `MANAGER_SOURCE` as the
absolute Manager source root. Put the pilot's `bin` directory first on
`PATH`. The test finds Git and the installed CLIs through absolute `PATH`
entries. Python's `-I` excludes user site packages. Run the comparison
and its readback from outside the checkouts.

```sh
python -I -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_catalog.py -k test_installed_qa_verification_and_manager_observation -v
```

## Reproduce

The catalog intentionally pins Manager's own examples alongside the
other three producers. To refresh it, review the changed source revision
and input bytes first. Update the affected entries, then run
`shasum -a 256 examples/protocol-v1/catalog.json` from the repository root.
Update `CATALOG_SHA256` and the digest above together. The installed
control checks both. A new digest alone cannot qualify changed examples.

Use the four-wheel pilot environment outside the checkouts. Set
`CODE_SENSEI_FIXTURE_SOURCE`, `QA_SENSEI_FIXTURE_SOURCE` and
`REVIEW_SENSEI_FIXTURE_SOURCE` to the corresponding pinned source roots.
Set [`QA_INVOICE_FIXTURE_SOURCE`](#mixed-invoice-replay) for the cart checker.
This explicit suite fails if a required checkout is missing. Default
`test*.py` discovery excludes it. Both invoice subjects are evaluated
against the same delivery requirement. Using an expected failure instead
would test whether the baseline was qualified by a witnessed mismatch.

Run `python -I -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_catalog.py -v`.
The schema validator comes from the installed products. Manager gains no
runtime dependency or dispatch command. Re-run after any reader or corpus
change.
