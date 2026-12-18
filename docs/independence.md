# Running each product without its peers

The [installed pilot](native-pilot.md#qualification) first tests all
four distributions together. The [standalone controls](../tests/qualify_independence.py)
then reuse the same wheel files. Each fresh environment gets one of those
archives and its ordinary dependencies.
The test probes actual import resolution, runs `pip check` and invokes
the installed executable with its own disposable home and work directory.
Neither a source checkout nor another Sensei install is on its search path.

| Owner | Standalone operation | Integration boundary |
| --- | --- | --- |
| Manager | `plan`, `validate`, `init` and `gate` on the G34 example | The operator plan is valid. Without work and receipts the gate exits 3. Manager owns the coordination journal and retained copies. |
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

## Ownership during a transfer

Use the integrated environment from the [keyed example](keyed-review.md).
Set `MANAGER_CLI` to its installed `manager-sensei` on `PATH`. From outside
the source trees, run `python -I -B -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_ownership.py -v`.
The [three controls](../tests/qualify_ownership.py) use real installed
entry points, a disposable local proposal worker and a fixture reviewer.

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
