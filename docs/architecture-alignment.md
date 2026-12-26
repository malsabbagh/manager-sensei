# Project architecture audits

[Manager #141](https://github.com/malsabbagh/manager-sensei/issues/141) coordinates local,
read-only ReviewSensei audits. The default is manual. No daemon, GitHub writes, PR context,
repair, deployment, delivery gate or initiative change is involved. A trusted operator
controls the local files, tools, approval records, time source and private journal.
An approval reference records that decision. It is not a digital signature.

## Run the two-repository example

Use a fresh directory, Git, installed Manager and a Review build exposing
`review-sensei architecture-audit --help`. The synthetic approval below applies
only to this example. Run these commands from the Manager source distribution.

```sh
D=$(mktemp -d)/alignment
python3 examples/architecture/demo.py "$D"
DB="$D/audit.sqlite"
manager-sensei architecture validate --manifest "$D/project.json"
manager-sensei architecture approve --db "$DB" --manifest "$D/project.json" \
  --owner Owner --authority-ref synthetic-example \
  --approved-baseline 6b3bd570b56e909a650a66b33c53458a2eae0554059edfca4fabdd1e49be23da
manager-sensei architecture run-if-due --db "$DB" --run-id first --full
printf 'v2\n' > "$D/peer/public/api.txt"
git -C "$D/peer" -c user.name=Fixture -c user.email=fixture@example.invalid \
  -c commit.gpgsign=false -c core.hooksPath=/dev/null commit -qam "Change producer contract"
manager-sensei architecture run-if-due --db "$DB" --run-id changed --manual
manager-sensei architecture report --db "$DB" --run-id changed --previous first \
  --markdown "$D/drift.md"
```

Expect 3/3 assessed scopes at both snapshots. The two directed contract checks
now show drift. A complete audit with findings exits 0. Exit 3 holds incomplete
evidence, unavailable tools or discovery gaps. Exit 2 indicates invalid input
and 4 indicates local I/O failure. Check the JSON data even on exit 0.
An idle tick can also succeed. The CLI always prints the standard Manager JSON
envelope. The optional Markdown output and exports require new file names.

## Policy and evidence

- The manifest has schema `sensei.manager.architecture/1.0`, `baseline`, `locations`,
  `profile` and optional `cadence`. Locations map logical repo IDs to Git roots
  relative to the manifest or absolute. Use local default branch names or
  `refs/heads/...`. Refresh those branches externally before a tick.
  Uncommitted files are excluded. Use complete local SHA-1 histories.
- See [a complete R1 policy](../examples/architecture/boundary.request.json)
  in the request's `baseline` field. Every rule names its repository, scope globs,
  stable ID, expected behavior and Markdown ADR pinned by repo, commit, path and
  raw SHA-256. This is an independent policy pin. An ADR may live on a
  separate documentation branch and need not be an ancestor of the assessed
  source commit. Manager reads the exact blob at the approved revision.
  Contract rules also name the peer and exact producer path. Include
  a mandatory rule for each assessed repo. Rule-less subjects remain incomplete.
  A module names a group of paths. It does not prove coverage. A scoped
  exception names one literal path, rule, repo, owner, rationale and UTC expiry.
  Issue an explicit new revision for policy, enrollment or cadence changes.
- A proposed planner design carries no authority. Independently review the exact
  manifest, ADR bytes, current enrollment and owner decision before `approve`.
  Supply the trusted SHA-256 of compact key-sorted UTF-8 baseline JSON, preserving
  array order, with no newline. `validate` only previews identity and gaps.
  Review v1 supports `static-v1` and `semantic-v1`. Manager never configures a
  model provider. Import separately authorized native results when required.
- Keep one private architecture SQLite journal per project, separate from all
  delivery and initiative state. Keep its sibling `.runs` directory and any
  Review cache outside the audited trees. No migration or sharing across
  machines is implied. Journal format 14102 binds the full enrollment manifest
  as well as the baseline. Keep any earlier development journal with its original
  build and approve a fresh journal for this version. R1 file exchange is unchanged.
  The journal stores immutable decisions and run snapshots,
  per-repo reservations, original request/report bytes and execution history.
  Manager uses the existing 1 MiB transport limit for each JSON input or
  producer output. Oversize or unsupported evidence cannot establish alignment.
- A run ID identifies its original request, including its UTC evaluation second.
  Reuse it only to recover or inspect that run. A fresh tick needs a fresh ID.
  Frozen subjects are sorted by repo ID. Each native request has the same exact
  commit/tree vector, baseline and evaluation instant. Manager checks current
  Git objects by those IDs during admission, including the inventory, matched
  scopes, stable finding IDs and source/peer blobs and lines. Review alone
  evaluates rules. The report digest excludes only its own field. File hashes
  in the follow-up envelope instead bind the exact exported bytes.
- Only fully covered runs qualify, including completed drift. A scope with
  zero matches remains a gap under its original pattern. It cannot be assessed. Every missing
  required boundary, unavailable repo, unreadable rule, incompatible analyzer
  or invalid receipt remains visible. R1 provides dispositions and no severity
  scale. Manager preserves observations and exceptions without inventing a
  severity. Review emits an `_inventory` row only for a gap such as an
  incomplete snapshot. A partial report can retain every assessed rule while
  that gap keeps the run unqualified. The denominator includes these
  unknown inventory rows so an incomplete inventory never looks fully counted.
  The comparison's `incompatible_fields`
  lists the project, policy or profile fields that changed.
  Without file coverage, the denominator counts each required pattern
  once. Comparisons require the same baseline digest, profile, analyzer and
  assessed rule/path on both sides. Renames and gaps are excluded. A changed
  exception disposition does not count as a fix. At exact UTC expiry a fresh
  audit must ask Review to reapply disposition, even on identical trees.
  Historical reports never consult the current clock or mutable checkout.

## Standalone exchange and restart

```sh
manager-sensei architecture freeze --db "$DB" --run-id external --full
manager-sensei architecture export --db "$DB" --run-id external --repo-id app \
  --kind request --output "$D/request.json"
# Run separately in the trusted Review environment, with the same Git objects.
review-sensei architecture-audit --request "$D/request.json" \
  --repo "app=$D/app" --repo "peer=$D/peer" --approved-baseline "$APPROVED" \
  --format json --full > "$D/report.json"
# Supply the independent report_digest from the trusted producer.
manager-sensei architecture import --db "$DB" --run-id external --repo-id app \
  --receipt "$D/report.json" --report-digest "$REVIEW_REPORT_DIGEST"
```

Repeat for `peer`. While the other repo is outstanding, expect exit 3.
Manager needs no peer package to import. A PR diff or legacy base/head receipt
cannot replace exact architecture evidence. File admission assumes trusted
provenance and an independent pin. A self-computed hash alone proves no origin.

`resume --db "$DB" --run-id external --review /absolute/path/to/review-sensei`
dispatches remaining ready work. `--cache FILE` is optional and owned by Review.
For multiple repositories Manager appends each repo ID to the cache filename.
A native launch first reserves the request and executable identity. Review's
stdout is the R1 report. Its optional `--receipt` is additional execution
metadata, bound separately. Resume reconciles an original captured output or
holds an ambiguous launch for trusted import. Native settlement errors
appear in the command's settlement_errors map by repository. Unexpected
exits stay reserved. Never start competing work to
clear a lost response. Use `--retry-incomplete` only for a settled partial or
invalid result. Completed subjects are never relaunched. A new run is needed
for changed pins or a missing source at freeze.

## External ticks

`{}` means manual only. Add the following to the reviewed manifest before
approval to opt in to a project-wide PR threshold, calendar and full sweep.

```json
{
  "every": 2,
  "since": "2026-01-01T00:00:00Z",
  "github": {"app": "org/application", "peer": "org/producer"},
  "calendar": "weekly",
  "full": "monthly"
}
```

Each schedule is optional. `every` needs a positive integer and an inclusive
UTC enrollment instant. With a GitHub mapping the tick uses read-only
`gh api` pages of closed PRs and rescans for delayed events. Use a trusted
external read-only credential. Alternatively pass `--events FILE` for an
offline per-repository export of all pages. Without a GitHub mapping,
every threshold tick requires this export. Omitting it returns exit 3
with a merge_export_required gap. Set more to false on the final page
even when full, or supply a final empty page. An example for one repository is

```json
{"schema":"sensei.manager.merges/1.0","repositories":{"app":[
  {"page":1,"more":false,"items":[{"number":42,"state":"closed","base":"main",
    "merged_at":"2026-01-03T02:15:00Z","merge_commit_sha":"692413aea6678bddafb0c8cde89234cc2587c002"}]}
]}}
```

The high-water timestamp is diagnostic. Each repo and PR number counts once,
including squash or rebase, only on its enrolled default branch. A merge needs
proven ancestry in that repository's exact pin. Unknown inclusion stays pending.
Lost pages and API failures produce discovery gaps. Rewrites request a full
sweep. Discovery can continue during a run. If A is pinned, B arrives during
the audit and then C arrives, a successful first audit consumes only A. B and
C trigger one subsequent threshold. Partial runs consume nothing.
`due` records discovery only. `ledger` shows cursors, pending and covered IDs,
last qualified run and last full run for the active revision.

Weekly windows start Monday at 00:00 UTC, monthly windows on the last day of
each month at 00:00 UTC. The first scheduled tick is due. Missed periods
coalesce. A full sweep can run without source changes. A manual dispatch may
share an in-flight due run. Opted-in projects also wake on an exception epoch
change. The caller owns the clock. Supply `--at YYYY-MM-DDTHH:MM:SSZ` only
for a trusted historical event or test.

Example step for an **external**, serialized CI job on a persistent private
runner. Enroll and approve once, install both pinned CLIs, refresh the local
default branches before the step, and configure the caller's schedule and
manual dispatch separately. No workflow is installed by Manager.

```yaml
- name: Reconcile architecture audit
  shell: bash
  run: |
    set -eu
    flags=()
    if [[ "$GITHUB_EVENT_NAME" == workflow_dispatch ]]; then flags+=(--manual); fi
    manager-sensei architecture run-if-due --db "$PRIVATE_STATE/project.sqlite" \
      --run-id "ci-$GITHUB_RUN_ID" "${flags[@]}"
```

A wake does not guarantee coverage. The next tick reconciles a missed wake.
Use `--full` to force a manual sweep, or replay the original ID after a lost reply.

## Owner-directed follow-up

Export the subject request and report with `export --kind request` and
`export --kind report`. Select one confirmed finding from a complete audit.

```sh
manager-sensei architecture follow-up --db "$DB" --run-id changed --repo-id app \
  --role qa --finding "$FINDING_ID" --path api.txt --objective "Check the consumer contract" \
  --output "$D/proposal.json"
```

This emits a proposal with null approval. Review the bounded objective and
exact subject. To approve, repeat with a fresh output filename and
`--owner Owner --authority-ref "$DECISION" --approve-sha256 "$PROPOSAL_SHA256"`.
An equivalent `--role code` proposal has a different digest. The owner must
reapprove changed scope. Manager checks the active policy, all default branch
pins and retained evidence at the frozen evaluation time. A new approval
also requires the current exception epoch to match the frozen one. Crossing
expiry requires a fresh audit even when historical replay is still valid.
If exclusive output creation fails the approval transaction rolls back. The recipient
must independently verify and authorize execution. No Code or QA launch
follows automatically. Preserve mandatory QA observations and independently
reaudit the changed vector. Neither the candidate nor a process exit resolves
a finding. See [bounded remediation](remediation.md) for separate delivery work.

## Qualification

```sh
python3 -m unittest discover -s tests -p test_architecture.py -v
ARCHITECTURE_MANAGER=/absolute/bin/manager-sensei \
ARCHITECTURE_REVIEW=/absolute/bin/review-sensei \
python3 -I -m unittest discover -s tests -p qualify_architecture_pair.py -v
```

The first form uses public R1 golden bytes and synthetic event fixtures.
The second requires both executables, reruns the standalone controls and launches
installed artifacts outside the checkout, including
native two-repo partial recovery and before/expiry cache replay. The public
[fixture builder](../examples/architecture/repositories.py) reconstructs
the golden Git objects. Pin builds by source commit and wheel SHA-256 because
version strings alone cannot distinguish development builds. These checks
make no claim about paid inference, live GitHub event delivery, a hosted
schedule or production qualification.

### Four-CLI synthetic pilot replay

[The joint verifier](../tests/qualify_architecture_joint.py) consumes a
relocated, operator-pinned Code candidate and Git bundle with two native
Review pairs and two QA exports. Run
`python3 -I tests/qualify_architecture_joint.py --help` for exact input flags.
Supply absolute installed Manager, Review and QA executable paths, the Code
evidence directory, the Manager approved proposal, the Git bundle and their
independently retained SHA-256 pins. The verifier compares the authorized path
and binary diff, checks both candidate handoffs, invokes Review verification
and QA verification for each vector, checks both mandatory observations and
the unchanged oracle, then replays Manager admission and comparison in a
fresh temporary journal. No agent reruns Code. A missing witness, incompatible
report or changed scope fails the replay.

The qualification used Manager at `cfbc00a00946c11cc73aba1104740b87251ccb8f`
and these exact development wheels. Later Manager builds can replay the same
external artifacts. The pilot used a fixture coding provider and static Review.

| CLI | Version | Wheel SHA-256 |
| --- | --- | --- |
| Manager | 0.1.0a1 | `21042857c6daa889dfdcc32350154977ec4ad09b83e4ca7e11ea08a33f6ad90e` |
| Review | 0.9.11 | `967a478e7301424887066846f31c32763e2c9ff172beddec35110b960d6cc35a` |
| QA | 0.1.0a2 | `10ffa484f5b1e3ad650d998a5df38260939e5b9bbaf216e9f4a93603ba3593cc` |
| Code | 0.1.0a1 | `06295c357ae6c7d0542bd94418a19fc019f2a710b387487564efc14d1c04b9ea` |

This synthetic candidate changed one file. Both required checks observed
`ready=false` on the base and `ready=true` on the candidate under one frozen
oracle. Review found the original drift absent in the candidate. These are
pre-merge observations only. They cannot close the tracker or authorize delivery.
