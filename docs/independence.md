# Running each product without its peers

The [installed pilot](native-pilot.md#qualification) first tests all
four distributions together. The [standalone controls](../tests/qualify_independence.py)
then reuse the same wheel files. Each fresh environment gets one of those
archives and its ordinary dependencies.
The environments link the host interpreter so portable macOS builds can
find their Python library. Each environment has its own installed packages.
The test probes actual import resolution, runs `pip check` and invokes
the installed executable with its own disposable home and work directory.
Neither a source checkout nor another Sensei install is on its search path.

| Owner | Standalone operation | Integration boundary |
| --- | --- | --- |
| Manager | [Inspect a blocked G34 draft](#inspect-a-blocked-g34-draft) with Manager installed alone | The operator plan is valid. A refused QA claim consumes no handoff. Manager can still report the incomplete workflow from its journal. |
| Code | `guide` and `providers` with empty state | The optional `manager-handoff freeze` must report `manager_exchange_unavailable` and `not_sent` without creating a peer database. Code owns implementation runs and settlements. |
| Review | `plan --diff-inventory-only` and a read-only fixture review | Require the original input bytes and local fixture profile. Planning reports zero calls. Review records one fixture response and owns its result and outcome. The inventory must reject an unsupported diff with exit 2. No provider account or hosted publication participates. |
| QA | `verify-export` and `gate` on both public invoice exports | Candidate passes, baseline fails and all original bundle files remain byte-identical. Withholding the completion marker must block even a previously passing result. QA owns the check and verdict. |

Manager calls the other products by their documented CLI contracts.
The only approved cross-product Python import in this matrix is
`manager_sensei.review_exchange.read_handoff_v1` in the opt-in
[Code handoff](keyed-review.md). That read API belongs to Manager. Code
must not import its journal or engine to obtain the same information.

The static check reads Python sources from the exact wheel archives. It
identifies ordinary imports and direct literal uses of `__import__` and
`import_module`. A private journal import, an undeclared peer, an extra
symbol on the exception and an import outside the allowed module must
all fail. This is a dependency regression test. It cannot exclude arbitrary
runtime loading or prove that a process never writes another owner's files.

For local reproduction, set `SENSEI_QUALIFICATION_WHEELS` to the shared pilot
wheel directory and `QA_SENSEI_FIXTURE_SOURCE` to the pinned QA checkout.
The script requires one ordinary wheel per product and checks the QA vector
digest before copying either fixture. The host pip installs directly into
each separate environment with `--python`. The child environments have no
bundled pip.
From outside the sources, use a Python environment with pip supporting
`--python` and run `python -I "$MANAGER_SOURCE/tests/qualify_independence.py"`.
To run offline, set `PIP_NO_INDEX=1` and point `PIP_FIND_LINKS` to a
wheelhouse containing the ordinary dependencies. The [CI workflow](../.github/workflows/ci.yml)
records the source and archive identities in the matching `installation.json` from
the same CI run. The current fixture reviewer cannot qualify a live route
or select a production provider.

## Inspect a blocked G34 draft

Install only the Manager wheel in a fresh Python 3.11+ environment.
Activate it so `manager-sensei` and `python3` are on `PATH`. Set
`MANAGER_SOURCE` to the absolute path of the checkout containing the
[public request](../examples/g34-request.json).
This example creates a temporary work directory. Save the plan from the
command envelope's `data` field. After initialization the journal is enough.

```sh
(
  set -eu
  work=$(mktemp -d)
  cd "$work"
  manager-sensei plan --input "$MANAGER_SOURCE/examples/g34-request.json" > envelope.json
  python3 -c 'import json, sys; json.dump(json.load(sys.stdin)["data"], sys.stdout)' \
    < envelope.json > plan.json
  manager-sensei validate --plan plan.json
  manager-sensei interview --plan plan.json
  manager-sensei init --plan plan.json --db draft.db --operation-id init
  mv plan.json saved-plan.json
  manager-sensei status --db draft.db
  claim_exit=0
  manager-sensei claim --db draft.db --task-id qualify --operation-id try-qa \
    --expected-revision 1 || claim_exit=$?
  test "$claim_exit" -eq 3
  manager-sensei resume --db draft.db
  manager-sensei report --db draft.db
  gate_exit=0
  manager-sensei gate --db draft.db || gate_exit=$?
  test "$gate_exit" -eq 3
  manager-sensei events --db draft.db --after-seq 1
)
```

The request declares Code, QA and Review unavailable. The interview lists
those routes, two missing approvals, two unset limits and the missing
implementation write scope. These observations come from the plan.

Both `claim` and `gate` exit 3. Check the JSON envelope to tell them apart.

| Command | Expected result |
| --- | --- |
| `claim` | `ok: false`, error `task_blocked`. The QA route and required capability are unavailable and limits are unresolved. |
| `gate` | `ok: true`, `data.complete: false`. Its report matches `status`, `resume` and `report` at revision 1 with zero handoffs. |

The last command returns an empty `data.events` list. Initialization is
still the only event. No QA command runs.

## Ownership during a transfer

Use the integrated environment from the [keyed example](keyed-review.md).
Set `MANAGER_CLI` to its installed `manager-sensei` on `PATH`. From outside
the source trees, run `python -I -B -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_ownership.py -v`.
The [ownership suite](../tests/qualify_ownership.py) uses installed entry
points. The transfer exercises a disposable local proposal worker. A
[direct comparison](#compare-verifier-outputs-on-one-commit) runs Review
and QA without starting the worker or opening a Manager journal.

| Boundary | Accepted | Rejected |
| --- | --- | --- |
| Source | Code supplies a proposal, the operator applies it and both verifiers inspect the frozen commit. The QA check writes its observation to a separate temporary directory. | `validate` rejects a second Code writer on the same file and refuses a write grant to either verifier. |
| State | Review and QA each get a fresh run directory. Their checks preserve Code state, previous run files, the original QA bundle, input fixtures and the proposal count. | Redirecting the run directory through a link to a second owner stops QA before reservation. No observation or output is created there. |
| Freshness | `gate --require-current` checks the original candidate again after Code settlement and continuity. | A simulated verifier leaves an untracked file. The current gate exits 3, while the original decision stays readable. |

These comparisons cover file bytes, modes and names, including ignored
and untracked checkout files. They use the commit, tree and index for
Git metadata. They provide before-and-after evidence for this fixture.
They cannot detect a transient write that is undone, prevent concurrent
writes from another process or provide an operating system sandbox.

## Compare verifier outputs on one commit

From the same installed environment, run just the successful case with

```sh
python -I -B -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_ownership.py \
  -k test_installed_verifiers_write_only_their_outputs_on_one_candidate -v
```

The test commits a correction to `add` in a disposable Git checkout.
QA requires a clean candidate, so the six unversioned inputs live beside
the checkout. They are the QA spec, plan and candidate manifest, the Git
diff, the Review config and the fixture response. The diff must match the
digest in QA's candidate manifest. Both tools run from that checkout.

| Command | Expected result | New files in the fixture |
| --- | --- | --- |
| `review-sensei --diff` | The local fixture reviews the exact base and head with full coverage of `arithmetic.py`. | Only `result.json` and `outcome.json` under `review-output/`. The QA directory stays empty. |
| `qa-sensei run` | The same commit and tree pass. The check observes `2 + 3 = 5` once. | Under `qa-output/`, the check writes `sum`. QA writes the plan, receipt, manifest, `COMPLETE` and two evidence logs in `bundle/`. The Review files stay unchanged. |
| `qa-sensei gate` | The saved bundle passes. | None. Both output directories stay unchanged. |

After each command the test compares HEAD, tree, index, checkout files
outside `.git` and all six input files with the frozen snapshots. It checks
names, modes and file bytes. These observations cover the disposable fixture
at command boundaries. System scratch space and transient writes are outside
the comparison.
