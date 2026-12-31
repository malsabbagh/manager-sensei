# Initiative planning and authorization (Issue #79)

Initiative planning is the offline, opt-in planning and authorization layer for
multi-story and multi-phase initiatives in Manager Sensei. It converts a
structured intake request into a closed, validated initiative plan before any
implementation, review, QA execution, or child workflow journal is created.

This layer plans and authorizes work only. It performs no live inference,
writes no source code, submits no native CLI handoffs, and grants no merge,
release, or pull-request approval.

## Scope and intake forms

Planning accepts three structured intake kinds (`input_kind`) and three slice
modes (`slice_mode`):

| Intake kind | Typical scope | Example fixture |
| --- | --- | --- |
| `feature_request` | Bounded single-story fix or small enhancement (`single_story`) | [small-fix-request.json](../examples/initiative/small-fix-request.json) |
| `prd` | Multi-story user-facing capability with story, feature, and release criteria (`multi_story`) | [notes-prd-request.json](../examples/initiative/notes-prd-request.json) |
| `business_requirement` | Multi-phase initiative with explicit, authorized deferrals (`multi_phase`) | [notes-bizreq-request.json](../examples/initiative/notes-bizreq-request.json) |

Ambiguous requests (for example, [ambiguous-request.json](../examples/initiative/ambiguous-request.json))
surface targeted unresolved interview questions rather than guessing criteria
or binding unverified checks.

## Mapping a different multi-story requirement

The built-in `deterministic` and `alternate` sources support a single
outcome and the reviewed Notes examples. For other multi-story intakes,
`initiative plan` exits 3 with `requirement_mapping_required`,
`data.valid=false`, `data.plan=null` and an editable `data.interview`.
Save the interview separately. Each supplied line has an ordered identifier.
Missing, conflicting or duplicate requirements need an owner decision first.
Use one of `requirements`, `requirement_text` or `supplied_requirements`.
A single-story request can use a single string. If a request supplies more
than one of these fields, select a single source before planning. The
single-story planner can use a title as the goal. Supply an explicit goal
for the worksheet.

For one feature with two to eight mandatory outcomes, complete the
[offline worksheet](../.agents/skills/manager-sensei-plan/references/intake.md).
Specify the scope, trusted profiles, independent oracle, baseline and
handoff limits in the intake. For each line, preserve its original text,
give an observable outcome and identify the responsible module, allowed
writes, named output, independent check and at most one earlier output it
requires. Supply a combined check. If `release_check_required` is `true`, the
worksheet needs a separate `release_check` and the plan records a release
obligation. When it is `false`, leave the worksheet's `release_check` as `null`.

The following example uses synthetic profiles and a synthetic oracle.
Run it from the repository root.

```sh
assets=.agents/skills/manager-sensei-plan/assets
manager-sensei initiative plan --input "$assets/handoff-request.json" \
  --mapping "$assets/handoff-mapping.json" \
  --trusted-profiles "$assets/trusted-profiles.json" --json
```

The result retains the request and worksheet digests. Verify each
`R1` → `C-R1` → `S1` relationship, including the combined obligations.
Validation checks structure and bindings. The owner still evaluates the
meaning and adequacy of the proposed checks. Revalidate the saved
`data.plan` with the same registry. The route makes no provider calls,
creates no journal and grants no authority. Use a separately authored
plan for deferrals, baseline exemptions or more complex dependencies.
The CLI refuses combining `--mapping` with `--proposal-source`.
An incomplete, invalid or stale worksheet returns a JSON `error` with a
code and message. Regenerate the worksheet when the saved request changes.

## Planning roles and early QA check binding

Each initiative separates three planning responsibilities:

- **Product** defines `problem_statement`, `desired_outcome`, `non_goals`,
  `decision_owner`, user-facing acceptance statements, and any authorized
  criterion deferrals (with `authority_ref` and target phase).
- **Architect** decomposes the initiative into ordered phases, stories,
  feature groupings, acyclic `depends_on` edges, and integration criteria
  (such as restart or cross-story checks).
- **Tech Lead** binds concrete `write_paths`, trusted adapter profile
  references, execution limits (`max_handoffs`, `repair_limit`), and early QA
  check bindings.

**Early QA check binding:** every non-deferred criterion binds a concrete
check ID and a trusted profile reference (for example `cli:qa-sensei`,
`cli:qa-sensei:browser-v1`, or `cli:qa-sensei:container-v1`) during planning.
Binding checks up front guarantees that ambiguity or missing execution
capability blocks admission instead of surfacing after code is written. See
[trusted-profiles.json](../examples/initiative/trusted-profiles.json) for the
synthetic planning fixture registry covering all eight profile references.

## Coordinator storage layout (v2 vs v1)

Initiative coordination uses an opt-in **v2 coordinator database** stored
separately from per-story **v1 child journals**:

- `initiative.sqlite` — v2 coordinator state storing admitted initiative plan
  revisions, interview state, approval records, deferral records, and derived
  child journal references.
- `children/<story_id>.rev<N>.sqlite` — standard v1 per-story journals
  (`sensei.manager.plan/1.0`) derived only after admission, baseline
  qualification, and owner authority are satisfied.

## Closed schemas

All serialized initiative records use closed Draft 2020-12-style schemas
(unknown properties are rejected):

| Schema | Purpose |
| --- | --- |
| `sensei.manager.initiative.plan/1.0` | Immutable initiative plan revision binding source, phases, stories, features, criteria, deferrals, profile refs, and limits. |
| `sensei.manager.initiative.status/1.0` | Read-only status projection covering lifecycle state, unresolved interview questions, obligation summary, and child journal references. |
| `sensei.manager.initiative.decision/1.0` | Gate/authorization decision record binding the evaluated digests, outcome, proof scope, and any blocking obligations or deferrals. |

## Digests

All digests are lowercase SHA-256 hex digests computed over canonical,
key-sorted UTF-8 JSON (matching `core.canonical` conventions):

| Digest | What it covers | Stability |
| --- | --- | --- |
| `effective_plan_digest` | The normalized behavioral and structural plan content (source, phases, stories, features, criteria, deferrals, limits, and bound checks), excluding approval records and revision timestamps. | Stable across approval attachment; changes if scope, criteria, deferrals, or bindings change. |
| `revision_digest` | The complete immutable initiative revision envelope, including `effective_plan_digest`, parent revision reference (for superseding revisions), and attached authority/approval records. | Unique per admitted or approved revision. |
| `profile_digest` | The pinned trusted profile registry entry selected for each role/check binding (`qa`, `code`, `review`, `manager`). | Changes when the selected profile definition or capabilities change. |
| child `behavior_digest` | The existing v1 `sensei.manager.plan/1.0` behavior digest computed for each derived story journal `children/<story_id>.rev<N>.sqlite` (excluding story approval records). | Matches `core.behavior_digest` in v1 workflows. |

Approvals bind exact digests. Changing scope, criteria, deferrals, or profile
bindings requires a new revision via `supersede`; existing approvals never
carry over automatically.

## Operator commands and exit codes

All initiative commands are exposed under `manager-sensei initiative`:

| Command | Purpose |
| --- | --- |
| `manager-sensei initiative plan` | Build an offline initiative plan draft from an intake request JSON and trusted profile registry. Supports `--render-out` to write a human-readable summary artifact. |
| `manager-sensei initiative validate` | Validate closed-schema conformance, acyclic dependencies, criterion/check bindings, deferral metadata, profile availability, and M4 bounds. |
| `manager-sensei initiative interview` | Emit targeted unresolved questions for ambiguous outcomes, missing non-goals, unbound checks, or unauthorized deferrals. |
| `manager-sensei initiative admit` | Persist an immutable validated revision into the opt-in `initiative.sqlite` coordinator journal. |
| `manager-sensei initiative approve` | Record an owner authority reference bound to the exact `effective_plan_digest` / `revision_digest`. |
| `manager-sensei initiative supersede` | Preview the impact of a change request against the active revision (`committed: false`, read-only). To atomically commit a superseding revision, pass `--commit` with `--command-id`, `--expected-seq`, `--decision-digest` (lowercase 64-hex SHA-256), and `--reason`. Omitting those flags with `--commit` exits `2` (`invalid_cli`), and a malformed `--decision-digest` exits `2` (`invalid_digest`). Committing refuses with `supersede_held` (exit `3`) while a writer lock, running/unknown handoff, or unknown handoff usage is open, and refuses with `initiative_disabled` (exit `3`) when `MANAGER_INITIATIVE_DISABLED=1`. |

Optional output flag:

- `--render-out <path>` writes a deterministic rendered Markdown view of the
  plan or interview alongside the standard JSON command envelope.

Exit codes match the existing Manager CLI contract:

| Exit code | Meaning |
| --- | --- |
| `0` | Success (valid plan, admitted/approved revision, or no blocking obligations). |
| `2` | Invalid contract, malformed CLI/JSON input, closed-schema violation, or M4 limit breach. |
| `3` | Refused or held policy/gate state (unresolved interview questions, missing approval, rollback disabled, or `unsupported_journal`). |
| `4` | Local I/O or SQLite error; preserve existing state and inspect before retrying. |

### Rollback kill switch

Setting `MANAGER_INITIATIVE_DISABLED=1` disables new initiative planning and
fresh coordinator mutations (`plan`, new `admit`, and fresh `approve`) without
affecting existing v0 or v1 workflows. Exact command replays on existing
journals remain allowed so callers can recover lost acknowledgments, while
fresh mutations refuse cleanly with `initiative_disabled` (exit code `3`).
`initiative.sqlite` and any child journals remain intact for read-only
inspection.

## Lifecycle

An initiative progresses through four distinct stages before story execution:

1. **Admission** — Validate the draft plan against closed schemas, trusted
   profiles, acyclic dependencies, early QA check bindings, and M4 limits;
   record the immutable revision in `initiative.sqlite`.
2. **Baseline Qualification** — Verify that bound QA/code/review/manager
   profiles are available and capable of checking each required criterion
   (for example browser reload or container restart checks) prior to
   implementation.
3. **Owner Authority** — Attach explicit approval authority references bound
   to the exact `effective_plan_digest` and any authorized criterion deferral
   (such as `C-search` in `notes-bizreq-request.json`).
4. **Concrete Story Derivation** — Derive immutable v1 child journals at
   `children/<story_id>.rev<N>.sqlite` using the pinned source, write paths,
   story criteria, and profile bindings. Each child journal computes its own
   v1 `behavior_digest` and executes under standard v1 coordinator rules.

## M4 configurable defaults and validation rules

Runtime validation enforces bounded resource defaults (configurable in the
initiative validator):

| Bound | Default |
| --- | --- |
| `max_handoffs` | `16` |
| `per_task_attempts` | `1` |
| `max_phases` | `8` |
| `max_stories` | `16` |
| `max_features` | `16` |
| `max_criteria` | `64` |
| `max_profiles` | `16` |
| `max_obligations` | `64` |
| `MAX_BYTES` | `1048576` (1 MiB per input/artifact) |
| `MAX_ARTIFACTS` | `16` (per receipt) |

Supply positive overrides in the intake's `limits` object. The original
top-level `max_handoffs` and `per_task_attempts` spellings remain valid.
Conflicting values are refused. Planning counts such as `max_handoffs`
and `max_obligations` have positive integer defaults and no separate
protocol maximum. Set `max_handoffs` to JSON `null` for an unbounded
handoff count. Raising a count does not reserve space for a larger plan.
The intake can tighten `input_bytes`,
`artifact_bytes` and `artifacts_per_receipt` within their protocol maxima.
The intake and the resulting plan must each fit `input_bytes`, measured
as canonical UTF-8 JSON. Manager checks the intake before a provider
call. The file transport also enforces its separate 1 MiB read bound.

Receipt validation uses the plan revision that issued the request. For
older handoffs without a revision field, Manager looks up the last plan
revision event before the handoff. Required artifacts claim the available
slots first and must fit. Valid optional captures fill the remaining slots
in receipt order. Missing, malformed, oversized and excess captures appear
in `dropped_optional`.

Model-based `single_story` planning accepts multiple requirements for one
story. Explicit mapping worksheets retain their multi-story contract.
`plan-explain --input request.json --json` shows the minimum handoffs,
profiles, criteria and obligations, with the source of each bound. Each
criterion needs its own independent check. Even one criterion requires
both Review and QA. Manager checks the minimum before dispatch and again
after a completed product brief adds criteria. A larger generated plan
must still pass final validation and independent approval.

Core validation rules:

- Closed schemas reject unknown fields and non-finite JSON numbers.
- Story, feature, phase, and criterion IDs must be unique within the plan.
- Story `depends_on` edges must reference existing stories and form a DAG (no
  cycles or self-dependencies).
- Every non-deferred criterion must reference an existing story, feature, or
  the initiative ID and bind a trusted, available profile with the required
  capability.
- Every deferred criterion must carry explicit deferral metadata including
  `target_phase`, `authority_ref`, and `reason`; silent omission is rejected.
- `effective_plan_digest`, `revision_digest`, and `profile_digest` must match
  canonical recomputation from the stored payload.
- Superseding a revision requires referencing the prior revision digest and
  never deletes or mutates prior history.

## Compatibility with v0 and v1

Existing v0 operator journals and v1 fixed-CLI journals remain unchanged. The
v1 journal reader (`manager_sensei.core.Journal`) explicitly detects a v2
coordinator database (`initiative.sqlite`) and refuses to open it with error
code `unsupported_journal` and exit code `3`. This prevents older commands
from misinterpreting coordinator tables or mutating initiative state.

## Opt-in live three-persona model planner (`--proposal-source model`)

Hosts can require an additional local privacy policy by calling the CLI in
an [outbound privacy scope](privacy-sanitization.md#require-an-additional-local-privacy-backend).
Use the original policy identity when resuming a scoped draft or attempt.

Alongside the offline `deterministic`, `alternate`, and `--mapping` paths,
ManagerSensei supports opt-in model-driven planning. Its default recipe
has three stages.

1. **Product Manager** (`sensei.manager.product-input/1.0` -> `sensei.manager.product-brief/1.0`)
2. **Architect** (`sensei.manager.architecture-input/1.0` -> `sensei.manager.architecture-proposal/1.0`)
3. **Technical Lead** (`sensei.manager.delivery-input/1.0` -> `sensei.manager.delivery-plan/1.0`)

Each call receives only its allowlisted projection, passes through local
per-call sanitize-and-continue (`manager_sensei/privacy_sanitizer.py`, plus
optional `local_sanitizer` composition when installed), and requires an
[explicit provider and model](llm-routing.md). A registered
[advice stage](configurable-personas.md) or a bounded repair can add calls.
Planning grants no approvals.

Use `manager-sensei initiative plan-explain --json` to inspect the selected
routes and [operational limits](llm-routing.md#planner-budgets-and-completion)
without making calls. Pass the same planner config, overlay and
route flags you intend to use for the plan. The native JSON configuration
is optional when the other sources supply all routes. Its `default`,
`stages`, individual stage entries and `limits` must be objects when
present. A malformed stage map stops planning even with environment overrides.
Only request model-backed proposals when you intend to run them.

```sh
manager-sensei initiative plan \
  --input request.json \
  --proposal-source model \
  --planner-config planner.json \
  --trusted-profiles profiles.json \
  --plan-receipt-out receipt.json \
  --json
```

Pass `--clarifications answers.json` to supply owner answers after a hold, and
`--prior-draft draft.json` to reuse unaffected stage artifacts or replay a
frozen valid draft with zero model calls and an identical
`effective_plan_digest`. A changed effective route, prompt profile, method
selection, budget, effective intake limit or incomplete replay record holds
for inspection. Each completed dispatch needs a positive integer attempt,
the selected route and prompt, a valid completion state and SHA-256 digests
for the projected input, request, response, projected fields and artifact.
Recomputing the record checksum cannot replace missing evidence. An optional
skip records its reason separately. Moving an unchanged limit between
supported spellings preserves replay. Pass `--replan-changed-stages` with
the draft only when a new call is intended.
An answer to a recorded open question can resume the affected stage with
its saved settings. Changing those settings still requires explicit replanning.
A partial draft lists the stages still pending. A missing stage can run
without a new opt-in only if it is pending and no retained result or hold
depends on it. Older drafts without that list require explicit replanning
for missing stages. A compiled draft must account for every stage.

`--plan-receipt-out` retains accounting for a dispatch hold as well as for a
successful run. The receipt contains measured bytes, finish state and
available usage without the raw provider answer. Non-finite durations
and totals derived from them appear as `null`. An existing directory
entry, including a dangling symlink, stops the command before dispatch.
If the exclusive write fails later,
the CLI retains the original hold in `error`, with `error.receipt` and
`error.receipt_write_error`. For an already returned planner result,
the CLI reports the write failure and keeps the result in `data`.
Preserve that response before considering any further calls.
