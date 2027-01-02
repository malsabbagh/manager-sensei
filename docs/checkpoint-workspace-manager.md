# ManagerSensei Durable Workspace Binding (#125)

Binds ManagerSensei's existing authoritative journals and planner stages into the
normative [`sensei.workspace/1.0` contract](checkpoint-workspace-v1.md) without
replacing native authority, single-writer locks, child inode/lineage fences, or
approval gates.

## Authoritative Boundaries
- **Authoritative native store:** `initiative.sqlite` (v2) + bound child `*.sqlite` (v1), or standalone workflow v1 journals.
- **Immutable redacted exports:** `manifest.json`, `artifacts/sha256/<digest>`, `checkpoints/*.checkpoint.json`, `events/events.jsonl`, `design/`, `stories/`, `tickets/`.
- **Disposable derived views:** `status/derived-status.json` and `status/timeline.md` (`authoritative: false`, `disposable: true`, `dispatch_authority: false`).
- **Unset workspace root:** All existing `manager-sensei` CLI subcommands retain standalone defaults unchanged.

## CLI Entrypoints (`manager-sensei workspace`)
- `resolve` — verify `--sensei-dir` > `SENSEI_DIR` > config `workspace.root` precedence (read-only)
- `init` — initialize/verify `<sensei-root>/workspace.v1.json`
- `capabilities` — emit `sensei.workspace.capabilities/1.0` matrix
- `verify-fixtures` — verify `fixtures/workspace-v1/MANIFEST.json` digests and contract outcomes
- `bind` — bind a new or non-destructively adopted (`--adopt`) native journal or `#118` planner draft
- `sync` — read native store read-only and refresh immutable exports and derived status
- `inspect` — read-only inspection by run/story/stage/revision (zero DB writes, zero dispatches)
- `resume` — reconcile and resume ONLY the eligible original native operation; holds unknown effects
- `timeline` — rebuild read-only causal timeline across all products (`--rebuild` refreshes `status/`)
- `backup` — quiescent M5 archive of main DB + bound child DBs + immutable exports (refuses live `-wal`)
- `restore` — `read_only` (`inspect_only`, default) or `writer_qualified` (explicit `--authority-ref`, fenced)
- `rollback-adoption` — remove only the workspace projection for an adopted/incomplete adoption run

## Select an initiative handoff

Use the top-level `subject_ref` from `workspace inspect` as the expected
run subject. Select the checkpoint’s `native_operation_id` as the
`--handoff-id` for initiative stages only. A story implementation has stage `initiative:story`. Review
and QA obligations belong to `initiative:obligation` even when they share
that story and revision. After upgrading, run `workspace sync` on the
original owner to refresh older projections.

```sh
manager-sensei workspace inspect --sensei-dir "$ROOT" --run-namespace "$RUN" \
  --stage-id initiative:obligation --story-id S1 --revision 1 --json
manager-sensei workspace resume --sensei-dir "$ROOT" --run-namespace "$RUN" \
  --stage-id initiative:obligation --story-id S1 --revision 1 \
  --handoff-id "$HANDOFF" --expected-subject-ref "$SUBJECT" --json
```

A story uses its story revision. A handoff without one uses the plan
revision at the time of its original request. Later approvals cannot
move a baseline to a new revision. The checkpoint retains the original
plan input and subject. The top-level subject describes the last sync.
Omitting `--expected-subject-ref` on a scoped resume means trusting the
last successful sync. Manager checks its subject against the native
plan and rechecks the digest and revision before each write. Another
operator may have synced a newer subject since your inspection. Supply
the top-level subject you inspected to require that exact value in both
the manifest and the journal. After a plan change, sync and inspect
again before choosing a handoff.

Inspection leaves the last export unchanged. For a readable initiative
journal, `subject_stale` compares the last synced subject with the
active native digest. When they differ, inspection reports
`last_seen_export` and `hold`. A null value means this inspection
could not compare initiative subjects. Sync on the original owner to
refresh the projection.

Each supplied selector narrows recovery in the original journal. Select
one pending operation with `--handoff-id` if several match. An unknown or
mismatched selector stops before a probe. A settled handoff is a no-op
whose ID appears in `native_resume.already_settled`. A missing or
misdirected creation event returns `stale_subject_ref` and exit 3.
An unobserved effect stays on hold (exit 3). Omitting all stage, story,
revision and handoff selectors keeps journal-wide reconciliation.
Without selectors or an explicit expected subject, that operation uses
the native journal directly. Add `--expected-subject-ref` to check
the inspected subject and guard each write against plan changes.

## Select or recover a bound planner stage

Use the bound draft's current revision and subject from `workspace inspect`.
`planner:<persona_id>` runs only that persona, including its already approved
bounded repair path. Other stages can only supply verified saved artifacts.
Missing predecessors hold without dispatch. A completed stage is reused and
does not dispatch a sibling or a downstream role. `planner:compile` only
compiles retained, eligible stages and makes no provider calls. A planner
draft has no admitted story or initiative handoff; those selectors and
nonexistent stages or stale revisions are refused. Omit the stage selector to
continue the normal ordered planner run.

```sh
manager-sensei workspace resume --sensei-dir "$ROOT" --run-namespace "$RUN" \
  --stage-id planner:architect --revision 2 --expected-subject-ref "$SUBJECT" \
  --planner-config "$CONFIG" --json
```

A changed prompt or route can require new provider calls. Ordinary resume
reports `planner_replay_context_changed` before spending on a changed profile.
Inspect the settings first. To replan the changed stages and their dependents,
repeat the same planner resume command with `--replan-changed-stages`. Include
the same flag when recovering that operation after interruption. The flag
cannot release an uncertain attempt or change the bound subject. An unchanged
completed revision replays without the flag and makes zero calls.

After a dispatch, `workspace resume --json` includes the hold receipt in
`error.receipt` when planning stops. A response received before a crash
can have a known digest and byte count while the attempt remains
`possibly_sent`. These measurements do not settle the attempt.

Bound planner resume fences one Manager writer on its original local
filesystem. Use a v1 workspace whose bound backend declares
`single_writer_fenced: true` (the default for a local private workspace).
Unknown or unfenced backends are inspect-only for this recovery lane.
An exact repeat of a completed bind can read back the existing draft;
bind cannot replace the draft, receipt or input from a prior revision.
The Manager-owned attempt journal is separate from derived
workspace status. It records an attempt as prepared before local work, then
durably records the potential send before calling the transport. It saves
only a validated stage result and receipt, or a received stage rejection,
before moving to a dependent call or a repair. A fresh process can continue
the same attempt when definitely unsent and reuse a committed result.
A possibly sent attempt with no durable result holds, even on repeated resume;
a timeout is not evidence of non-delivery. A separately approved provider
readback must establish the original effect before it can be reconciled.
There is no generic provider resubmission or provider idempotency assumption.

Resume an interrupted run on its original owner with the same approved
subject, selectors, configuration, overlay and answers. Keep the attempt
journal intact; do not delete it, rebind over it, or turn a read-only backup
into a writer. A projection interrupted after terminal commit can be
reconstructed from the retained result without any provider calls.
A held draft remains held after projection recovery. A successful selected
stage updates a draft checkpoint (not a compiled or admitted initiative);
only a scope that compiles all mandatory artifacts can return a plan.
`calls_made` counts new local transport calls in this resume;
`total_attempt_calls` and `recovered_attempts` distinguish the retained
operation's evidence from new work. These are local adapter counters, not
counts of upstream provider retries. None of these records grant an approval
or authorize delivery. This does not claim cross-host ownership transfer or
recovery of effects created before the native attempt journal existed.

## Unsupported Lanes
- Mid-provider-call resume
- Cross-tool peer dispatch
- Read-only replica acting as a writer
- GitHub Actions cache or writable shared network SQLite as authority
- Relocated/copied child DB replacing a bound live child journal
- Unobservable hosted job resume without a qualified private durable backend

### Existing initiative journals

No migration rewrites native history. On the original owner, sync an
older export to refresh the projection. A journal without handoffs
needs no historical plan lookup. For a handoff, the original creation
event and its admitted plan revision must be available. Superseded
plans remain usable for historical inspection. A later approval cannot
supply an earlier missing binding.

Planning-only v2 journals predate handoffs. The first native handoff
writer (commit `ab6a8e9`) recorded an `initiative.advance.intent.v1`
event in the same transaction as the handoff. A row without that intent
has no verifiable origin. Sync refuses to publish an unverified
checkpoint and leaves the last successful projection inspectable.
The refusal distinguishes a missing or invalid sequence, duplicate
sequences, a missing event and an event for a different operation.

Malformed history, a missing original request, or a mismatched plan
digest stops the affected sync or recovery with exit 3. The last synced
checkpoints remain available for inspection. Retain the native journal
and reconcile it with the original owner before attempting recovery.
Do not substitute the active revision or edit past events.

An origin error during export says `Workspace export held`. During
`workspace resume`, native recovery can commit before the subsequent
sync encounters a problem, including a missing event for another
handoff. In that case the error also reports the number of receipts
promoted by this call. A later count of zero does not undo earlier
promotions. Check the native journal and refresh the export after
reconciliation. Do not dispatch the work again based on an old checkpoint.
If post-resume sync returns issues or holds the writer, `workspace resume`
returns `next_safe_action: "hold"` and exit 3 rather than recommending replay.

### Bind required planner evidence

An embedding host can scope a planner or planner workspace resume with
`manager_sensei.planner_evidence.planner_evidence(load_snapshot, load_grant,
selection=...)` inside an explicit outbound privacy scope. The first loader
returns immutable snapshot bytes. The second returns the current native grant
and its local checkout map. The selection is the trusted local input accepted
by `initiative impact`. Supply the loaders again on restart.

Manager independently verifies the current grant and exact Git objects and
binds the verified projection to the snapshot, selection, scope, policy and
repository-vector digests. The native attempt record binds those inputs, the
stage role and the sanitized request before dispatch. A recorded attempt or
draft reuses the frozen projection after checking the original evidence.
The workspace v1 contracts retain their existing closed schemas. Source text,
privacy mappings and checkout locators are outside the exported binding.

Evict derived indexes separately from immutable snapshots and Manager's native
records. Preserve those records and use the original grants on recovery.
A changed grant, a damaged snapshot or an unsettled attempt holds. Terminal
replay of the scoped workspace is read-only. To roll back, start new jobs
outside the scope and keep the compatible reader for existing jobs.

### Per-workflow Core activation recovery and rollback (`EN-M5`)

`manager-sensei workspace resume` accepts `--core-profile`, `--core-mode`,
`--core-explain`, and `--core-workflow` (and typed `core_options` in
`resume_manager_run`). Drafts created in `enabled` mode record
`activation_mode: "enabled"` and their verified `core_capability_digest`.

- **No silent downgrade:** Resuming an `enabled` draft with
  `--core-mode standalone` refuses with `admitted_downgrade_forbidden` before
  dispatch or journal mutation.
- **Missing or incompatible adapter on recovery:** If the required `sensei-core`
  package is removed or replaced with a same-version incompatible build, resume
  holds with `core_absent` or `incompatible_build` while preserving the native
  `planner-attempts.json` journal and pending reservations untouched.
- **Per-workflow rollback:** Setting a separate workflow to `standalone` (or
  starting new work outside activation) lets new standalone work proceed
  normally while existing enabled workflows retain their original protection,
  journal ownership, reservations, and receipts. Purge only disposable derived
  indexes, never the authoritative native journal or receipts.
disposable indexes independently of the stored evidence.

### Offline wheel qualification

Run `tests/qualify_sensei_core_install.py` from a temporary directory using the
fresh install's interpreter with `-I -B`. Use the `standalone` and `fixture`
modes in an environment containing Manager and its normal dependencies. Use
`integrated` in a separate environment with explicitly supplied compatible
local wheels. The integrated probe uses the installed task-bound privacy
verifier, provider registry and cold/warm index. It calls Manager's installed
CLI for the impact and workspace cases using a synthetic API opener. All
socket operations are refused.

In integrated mode the host evicts the Core index once between completing the
workspace and replaying it. The fixture mode checks read-only terminal replay
with no eviction. Both modes retain the snapshot and native workspace files.

The probe emits revision-independent observations to stdout. Pin the
executed Manager and optional Core source revisions and the exact installed
wheel digests alongside those observations. Record the actual interpreter and
platform and leave unobserved cross-product and provider cells unsupported.
The retry controls count 27 → 9 (scope conflict), 9 → 3 (feasible), and 3 → 3
(no change). Gateway follow-up work is advisory. The Manager probe does not
qualify a live provider, native transport deployment, or another product.
