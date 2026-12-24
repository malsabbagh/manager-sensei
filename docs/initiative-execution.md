# Initiative execution, recovery, and scoped gates (Issue #80)

Initiative execution coordinates multi-story and multi-phase work over the
opt-in **v2 coordinator journal** (`initiative.sqlite`) while running each story
revision inside a standard **v1 native child journal** (`children/<story_id>.rev<N>.sqlite`).
It preserves append-only history, enforces single-writer safety, verifies build
provenance, recovers across five crash windows, and never grants merge, release,
or PR approval (`delivery_authorized` is always `false`).

## Two-file journal layout

| File | Schema / version | Role |
| --- | --- | --- |
| `initiative.sqlite` | v2 (`PRAGMA user_version = 2`) | Coordinator plan revisions, approvals, handoffs, evidence, budget ledger, writer lock, and child bindings. |
| `children/<story_id>.rev<N>.sqlite` | v1 (`PRAGMA user_version = 1`) | Per-story native workflow journal (`sensei.manager.plan/1.0`) pinned by regular-file checks, `(dev, ino)`, and behavior digest. |

Guards:
- Symlinks and byte-identical replacement copies of bound child journals are rejected.
- Only one active Code writer lock may be held across the initiative at a time.
- Disposable child or producer directories may be deleted after receipts are retained;
  content-addressed artifacts and events stay readable offline from `initiative.sqlite`.

## CLI commands and exit codes

All execution commands live under `manager-sensei initiative`:

| Command | Purpose |
| --- | --- |
| `initiative status --db <v2>` | Read-only status summary, allowances, holds, and next actions. |
| `initiative advance --db <v2> ...` | Prepare and optionally dispatch the next role handoff (baseline, story, integration, or release). |
| `initiative record --db <v2> ...` | Record and validate a role receipt, bound evidence, and child snapshot. |
| `initiative handoff --db <v2> --action observe\|cancel\|reconcile ...` | Inspect, refuse unsupported cancel (`cancellation_unsupported`, exit `3`), or reconcile a handoff. |
| `initiative resume --db <v2>` | Idempotently reconcile interrupted handoffs without double-charging allowances. |
| `initiative gate --db <v2> --scope <scope> [--require-current]` | Evaluate scoped readiness (`story:ID`, `feature:ID`, `phase:ID`, `pre-merge`, `release`, `initiative`). |
| `initiative supersede --db <v2> --commit ...` | Commit a superseding revision (e.g., `S2.rev2.sqlite`) while preserving prior revisions and deduplicating on `(parent_revision_digest, decision_digest)`. |

Story advancement verifies the selected commit in the initiative's local Git
checkout. The Git launcher receives an absolute search path and standard host
paths. Manager selects the checkout and reads local objects with Git overrides
from the calling environment excluded. A `base_commit` rule derives authority
at the approved parent base.
A `deterministic_predecessor_output` rule derives authority at the confirmed Code
candidate of the designated predecessor's current story revision. The candidate
must descend from the predecessor's bound base. When recording the authentic
Code result, the operator supplies `candidate_commit` or
`outputs[output_name].commit`. Pass the exact candidate as `--resolved-base-commit`.
The `--predecessor-receipts` option remains part of command replay. Source
authority comes from the journal's retained Code evidence. A legacy receipt
without an exact candidate stays available for readback. Advancing its successor
requires explicit child approval. The Python `derive_story_native_plan` helper
takes the plan, story ID, and source commit. Use `initiative advance` to derive
authority from retained receipts.

For an intentional override, record both `child_behavior` and
`child_implementation` decisions against the derived child plan digest and the
exact selected base. An existing child binding pins the source commit and the
child behavior digest. Supersede the story before changing either value.

Exit codes follow the Manager CLI contract: `0` passed/ok, `2` malformed input
or scope violation, `3` refused/held/disabled/unsupported, `4` local I/O or
SQLite failure.

### Top-level v2 read-only dispatch

Existing v1 callers (`manager_sensei.core.Journal`) still reject v2 databases
with `unsupported_journal` (exit `3`). Top-level CLI read-only commands
(`events`, `report`, and `status`) dispatch on `PRAGMA user_version == 2` and
return `retained_readback` evidence from `initiative.sqlite` without mutating state.

## Profiles, freeze checks, and evidence bounds

- **Requirement-driven Code (#101):** admission rejects preselected answer hashes;
  freeze verification requires `proposal_sha256 != diff_sha256` and `publication: null`.
- **QA adapters:** browser (`cli:qa-sensei:browser-v1`) and container
  (`cli:qa-sensei:container-v1`) profiles qualify required capabilities up front;
  missing capabilities produce a hold with explicit `missing_capabilities`.
- **Evidence bounds:** receipts enforce `MAX_BYTES` (1 MiB per artifact) and
  `MAX_ARTIFACTS` (16 per receipt).
- **Tampering checks:** cross-role, wrong-story, stale-base, and copied
  pre-merge-at-release receipts are refused.

## Build provenance

`verify_build_provenance(build_receipt, qa_observation)` separates artifact
identity from lineage and behavior:

| Field | Values | Meaning |
| --- | --- | --- |
| `artifact_match` | `true` / `false` | Whether the observed artifact digest matches the built artifact digest. |
| `lineage_status` | `verified` / `unverified` / `mismatch` | Commit-to-artifact provenance status (never conflated with `artifact_match`). |
| `behavioral_outcome` | string | Standalone QA behavioral result preserved independently of lineage status. |

## Crash windows and recovery

Five crash windows are modeled via `InjectedCrash` and `fault_hook`:

| Window | Boundary | Recovery guarantee |
| --- | --- | --- |
| `1a` | Before intent commit | Safe to retry; no charge or child mutation exists. |
| `1b` | After intent commit, before launch | `resume` reconciles pending intent with zero duplicate charge. |
| `2` | After launch, before receipt record | `resume` probes producer/retained state and advances once. |
| `3` | After child snapshot, before parent evidence | `resume` completes parent recording without re-running producer. |
| `4` | Concurrent dual `resume` race | Single DB transaction promotes exactly once; 0 extra charges, 0 repeated checks. |
| `5` | After commit, before caller ack | Exact `command_id` replay returns saved ack (`replayed: true`); mutated payload refuses. |

Failures with unresolved cleanup retain both the failure outcome and an open
cleanup hold.

## Scoped gate precedence and rollback

Supported scopes: `story:ID`, `feature:ID`, `phase:ID`, `pre-merge`, `release`,
and `initiative`. Malformed scopes exit `2`. Precedence is strictly:

`failed` > `needs_decision` > `blocked` > `passed`

- `delivery_authorized` is always `false`.
- `pre-merge` can pass (`0`) while `release` and `initiative` remain held (`3`).
- Authorized deferred criteria allow scoped feature passes (`0`) while holding
  `initiative` (`3`) with the deferred ID and decision owner surfaced.

### Checking the current checkout

Without `--require-current` a gate reports retained evidence. With it, the
requested scope also needs a matching clean Git worktree. Use the admitted
`source.repository` root. Relative paths resolve from the invocation directory.
Use an absolute path to invoke the gate from different directories. If a
relative path has no checkout in that invocation directory, the probe reports
`missing_checkout`. A subdirectory of the checkout cannot establish currentness.
The other scopes in the response still describe their historical evidence.

- Story checks bind the candidate assessed by the story obligations. A Code
  handoff starts at the story base. Its receipt must name the resulting
  `candidate_commit` or `candidate.commit`. Every claim must agree with those checks.
- Feature, phase and pre-merge checks use the selected scope's pre-merge or
  integration obligations. If only story evidence exists, it must name one
  candidate. Supply an explicit `subject.base_commit` on each check receipt
  matching its handoff's `--resolved-base-commit`. Missing, conflicting or
  unverifiable bindings hold the current gate.
- Release and initiatives with a required landing also need correspondence
  from that integrated candidate to the landed commit and a separately
  verified build and QA observation. The landed tree must match the build, and
  any tree pinned by the assessed candidate evidence must match the landed
  build tree. If no release check applies, initiative scope uses the assessed
  pre-merge or integration candidate.

Manager checks the request, receipt and journal revision. The admitted
`source.base_commit` must exist in the verified commit's local history.
Manager checks the commit and tree and repeats the worktree inspection
to detect staged, tracked or non-ignored untracked changes.
It disables interactive Git, transports, lazy fetching, hooks, optional index
writes and filesystem monitoring. Shallow, partial or alternate object
stores, clean filters, submodules and hidden index entries cannot be qualified
by this probe. A missing prerequisite, failed probe or observed change results
in exit 3 with `current_candidate.status=not_verified`. A currentness hold
preserves a higher-priority `failed` or `needs_decision` outcome. Inspect its `reason`
and the selected scope's blockers before taking further action. Use a complete
checkout or obtain the missing evidence through the normal workflow. Never
repair a historical receipt by editing SQLite. No checkout is fetched, changed,
approved or delivered by this command.

Setting `MANAGER_INITIATIVE_DISABLED=1` blocks fresh `advance` and
`supersede --commit` mutations (`initiative_disabled`, exit `3`) while keeping
`status`, `resume`, `record`, `gate`, and top-level read-only `events`/`report`
operational.
