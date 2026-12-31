# ManagerSensei bootstrap
Part of the four-CLI Sensei family: CodeSensei implements, ReviewSensei reviews,
ManagerSensei coordinates, and QASensei independently verifies. Code Sensei (`code-sensei`) is the implementation CLI for bounded coding tasks.


For independent project audits, see the [architecture quickstart](docs/architecture-alignment.md).
`manager-sensei architecture` freezes an owner-approved policy and Git vector,
runs ReviewSensei or imports exact receipts, and compares covered scopes.
Manual by default. Advisory results grant no delivery or repair authority.

Manager coordinates one fixed five-task pilot in a local SQLite journal. A trusted
operator supplies the plan, existing authority references and installed component
CLIs. Native workflows reserve each handoff before launching it, bind independent
review and QA to the complete Code candidate, and reconcile lost acknowledgements.
The installed-CLI arithmetic control uses a synthetic Code Sensei worker and ReviewSensei
fixture backend. Live provider qualification remains open.

Use `plan --native` and `init --native` for the bounded bug workflow. The
[installed CLI guide](docs/native-pilot.md) covers inputs, proof, journal
compatibility and recovery. The original `claim` and `record` workflow is
available with the default `init`. Python 3.11+ is required. For standalone
agent skill folders (`manager-sensei-plan` and `manager-sensei-operate`), see
[standalone agent skills](docs/skills.md).

For the separate [offline typed Review experiment](docs/typed-review.md),
select `cli:review-sensei:typed-v1:fixture` when creating a new native plan.
Install the [published ReviewSensei 0.9.5 wheel](docs/native-pilot.md#qualification)
once for Code and Manager. Ordinary, typed and keyed controls share that
installation. Typed evidence remains fixture-only.

Model-backed planning and the live rehearsals use [explicit LLM routing](docs/llm-routing.md).

## Run from the source checkout

From this directory, install the declared dependencies once with `python3 -m pip install .` if you use repository YAML routing:

```sh
python3 -m manager_sensei capabilities --json
python3 -m manager_sensei plan --input examples/g34-request.json > /tmp/g34-plan-envelope.json
python3 -c 'import json; p=json.load(open("/tmp/g34-plan-envelope.json")); json.dump(p["data"],open("/tmp/g34-plan.json","w"))'
python3 -m manager_sensei interview --plan /tmp/g34-plan.json
python3 -m manager_sensei init --plan /tmp/g34-plan.json --db /tmp/g34-manager.sqlite3 --operation-id g34-init
python3 -m manager_sensei status --db /tmp/g34-manager.sqlite3
python3 -m manager_sensei resume --db /tmp/g34-manager.sqlite3
python3 -m manager_sensei gate --db /tmp/g34-manager.sqlite3
```

The G34 example deliberately reports missing qualified routes/limits and an
unapproved exact G34 contract. Existing authorization to **build this bootstrap**
is distinct from approval of an as-yet-unqualified G34 product behavior. Its
`max_attempts=1` template ceiling is a conservative local handoff limit, not an
inference or spending grant. The example makes no provider calls.

`manager-sensei --help` and `manager-sensei --version` print plain text and
exit 0. Subcommands emit one JSON envelope on stdout even without `--json`.
For example, `manager-sensei capabilities` reports the installed version in
`data.version`. Running `manager-sensei` without a subcommand or flags returns
the JSON error `invalid_cli` and exits 2.

When saving a plan for another command, write only the envelope's `data`
object to the plan file. Exit 0 means the operation succeeded, including
reports of failed tasks. Exit 2 means invalid input, 3 means policy or
state refusal and 4 means local I/O failed.
`gate` is the explicit CI mapping: exit 3 until every mandatory declared task is
passed, retained evidence is intact, and no operation/effect obligation remains.

Use `manager-sensei gate --db workflow.sqlite3 --require-current` when the
caller also needs the original candidate checkout to match the retained
evidence now. The opt-in result adds `current_candidate`; it exits 0 only
when the complete native candidate is verified in place. Missing source,
source edits, untracked files, an unavailable retained QA executable or plan,
and a journal change during the check cannot return current-ready. It runs
only local QA candidate inspection, not QA checks or provider work. Plain
`gate` and `report` keep their historical semantics, and `resume` still
reconciles only the original handoffs. Use a complete local checkout:
partial/promisor Git configuration is refused, not used to fetch missing
objects.

To retain a [native decision record](docs/gate-decision.md), add
`--decision` to either gate command. This read-only option reports a
failure alongside unresolved operations, binds the plan and evidence
digests, and distinguishes a historical result from a current evaluation.

## Public commands and contracts

Use the [offline knowledge snapshot preview](docs/knowledge-snapshots.md)
with an explicit local snapshot, current trusted grant and Git checkout map.

`plan --input request.json` emits a fixed dependency graph:

```text
qualify (QA) -> implement (Code Sensei) -> review (ReviewSensei) --+
                                    -> verify (QA) ----------+-> continuity (Manager)
```

`validate --plan` checks source, task criteria, approval digests, known
capabilities, graph cycles, dependencies, effect scopes and conflicting writers.
It allows unresolved decisions to remain explicit. `interview --plan` lists only
the missing authority/limit decisions and unavailable route observations.

The invoking trusted operator can record **already-existing** authority with
`plan --behavior-authority-ref REF --implementation-authority-ref REF`.
References assert provenance; they do not authenticate a human, grant privileges,
or bypass the receiving component's policy. Never use this to invent a missing
decision. Every effective plan field except the approval records contributes to
the approval digest; source, budget, criteria, graph or route changes invalidate
those records. There is no in-place plan editing: start a new workflow for a
changed contract, retaining the previous database and unresolved operations.

```sh
python3 -m manager_sensei claim --db workflow.sqlite3 --task-id qualify \
  --operation-id qualify-handoff-1 --expected-revision 1
python3 -m manager_sensei record --db workflow.sqlite3 --receipt receipt.json \
  --operation-id retain-qualify-1 --expected-revision 2
```

`claim` atomically reserves one handoff, marks the task running and returns its
stable attempt/operation identity and permitted scope. It dispatches nothing.
The role's profile must be explicitly available and capable. Handoff counts are
hard local reservations; model tokens, costs and time remain component-owned.
No allowance is assumed when limits are null. Cancellation with an unknown
effect retains an unresolved operation; a new claim is refused. Reconcile by
recording a confirmed receipt for the **original** handoff, never by creating
another execution. Passed/failed tasks cannot be reopened as fresh attempts.
Local baseline QA qualification does not wait for the later G34 product-behavior
decision: that evidence is needed to make the decision. It still requires an
available local route and a resolved handoff limit. Product implementation and
candidate assessment require the exact behavior and implementation references.
For a failed Review or QA decision, follow the
[manual correction procedure](docs/remediation.md). It keeps the failed
journal, reconciles open operations and requires explicit remaining allowance
before a successor plan. Manager never issues an automatic repair.

`record` takes `sensei.manager.receipt/1.0`. It includes workflow/task/handoff
identity, the native `component_run_ref`, state, full `candidate`, effect
certainty, obligations, per-criterion results, artifact records and a reason.
Keep original native receipts as artifacts: normalized criteria never replace
them. `passed` is canonical; legacy `pass` is accepted **without rewriting the
original receipt**. Missing, skipped, flaky, blocked and not-run criteria cannot
become a passed task. An uncertain effect or outstanding obligation cannot pass.

`observe --db DB --receipt RECEIPT --operation-id ID --expected-revision N`
imports a pre-existing native operation or a known pre-dispatch blocker for an
unclaimed task, or a task whose previous observation is confirmed `not_sent`
with zero attempts and no obligations. It only admits `blocked`/`needs_decision`, preserves exact native
artifacts and cannot authorize dispatch or establish acceptance. A `not_sent`
observation consumes no handoff; an existing submitted operation preserves one
prior attempt in aggregate accounting. Existing uncertain operations cannot be replaced.
Use `record` to reconcile that same operation later. Events explicitly distinguish
`observe_external` from Manager's own `claim`; importing history never means that
Manager drove an earlier execution.

In an operator journal, a trusted operator attests to the component verdict
and records accounting uncertainty in `obligations`. In a native journal,
the fixed adapters derive the receipt from component evidence. A passing
native task needs both the plan's `required_evidence` and the adapter's
fixed role-specific receipts. Native Code settlement also requires its
`code_sensei_status`, `code_sensei_registration`, and `code_sensei_events` records.
The report marks synthetic Code Sensei or Review inputs with
`proof_scope=deterministic_fixture`.

`sensei.candidate/1.0` contains `repository`, `base_commit`, `commit`, `tree`,
`diff_sha256`, `dirty`, `untracked_sha256`, `fixture_sha256` and
`environment_sha256`. The last field identifies the candidate's dependency/tool
manifest; each component may additionally retain its own execution environment.
Code's retained `candidate_manifest` artifact must equal this candidate object.
Post-Code Review and QA bind the entire same object; changed dirty/untracked
content or environment fingerprints refuse acceptance even when commit is equal.
The invoking component computes these fingerprints. The native Code Sensei
adapter also checks the Git diff between the two frozen commits.

Artifact records contain `kind`, local `path`, `sha256`, `bytes`, `media_type`,
`producer` and `created_at`. Paths are explicit local transport details only.
Manager reads only operator-supplied paths, never fetches model-returned URLs,
executes artifact content or uses it as authority. Bytes are verified and copied
into the journal's content-addressed blob table. Original paths may disappear
after import. `export-artifact --db DB --sha256 HASH --output NEW_FILE` retrieves
the verified retained bytes without overwriting an existing file. SHA-256 covers
exact bytes, not parsed JSON. Native artifacts stay byte-for-byte unchanged.

For operator journals, `status`, `resume` and `report` return the same coherent read snapshot, including
criteria/evidence per task, exact candidate, unresolved operations and next
actions. Usage remains explicitly `not_aggregated`/null; no zero-cost inference
claim is made. Publication, release and live recovery are separate, unmanaged
statuses. `events --after-seq N` exports committed sequenced events.

Use [`submit`](docs/native-submit.md) for an exact request and a separate
command ID when reserving a new native handoff. Its response acknowledges
the original reservation even on replay. Read `status` for the latest state.

## Persistence, bounds and trust

One SQLite transaction commits the task, operation receipt, reserved handoff,
event and imported artifacts. SQLite serializes writers; every mutation has an
expected revision. The operation ledger returns the stored result for an
identical ID and payload even after restart or removal of original artifact
files. Reusing an ID with a changed payload fails. Events have append-only
database triggers. Replay can recover a lost local response. External effects
still require reconciliation with the original component. Commands that need
a current report, including `dispatch`, require a supported native plan.
See [retired native journals](docs/native-pilot.md#retired-native-journals)
for read-only recovery and upgrade instructions.

Limits: 1 MiB per request and artifact, 16 artifacts per receipt, 32 tasks per
workflow. JSON rejects duplicate keys and nonfinite numbers. Canonical digests
use sorted object keys, compact separators, UTF-8, preserved array order and
unescaped Unicode. Bounded manifests reference retained artifacts. Structural
JSON Schemas are in `schemas/contracts.schema.json`; the runtime additionally
enforces graph, digest, scope, candidate and evidence invariants. The schema is
local bootstrap `sensei.manager.*`; it does not claim complete implementation of
the proposed cross-component `sensei.task/1.0` or `sensei.result/1.0` protocol.

The database and input files are operator-trusted local state. This is not a
multi-tenant service, distributed lease system, hostile-local-user sandbox or
credential store. Keep it private and exclude secrets/unrelated captures. Native CLI invocations use the operator-selected environment. Journal format 1 is opt-in at initialization. Full archive migration, pruning and authenticated receipts remain future work.

## Validation and integration

```sh
PYTHONPATH=. python3 -m unittest discover -s tests -v
```

The deterministic tests exercise a five-task fixture journey in fresh
processes, gate behavior, unknown-effect cancellation/reconciliation, duplicate
operation replay, removed original artifacts, concurrent revision fencing,
corrupt evidence/dependencies, legacy outcome compatibility, changed dirty and
environment identities, malformed JSON, cycles and overlapping writers. They
prove bootstrap behavior, not hosted G34 reachability or live provider routing.

## Development status

This standalone package is an early bootstrap, not a release or hosted-service
qualification. See [PROGRESS.md](PROGRESS.md) for completed capabilities and
[ROADMAP.md](ROADMAP.md) for the next tracked increments. The included G34 input is
a synthetic, intentionally unresolved example. It contains no account settings,
provider profile or authorization.

The native pilot preserves each component’s original run records. Its current scope, exact source pins and outstanding live proof are in the [installed CLI guide](docs/native-pilot.md).

## License

MIT. See [LICENSE](LICENSE).
