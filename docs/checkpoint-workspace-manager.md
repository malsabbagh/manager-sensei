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

Use `workspace inspect` to read the checkpoint’s `native_operation_id` and
`subject_ref`. A story implementation has stage `initiative:story`. Review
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
plan input and subject. Supply the current run manifest's subject to
guard against changes since inspection.

Each supplied selector narrows recovery in the original journal. Select
one pending operation with `--handoff-id` if several match. An unknown or
mismatched selector stops before a probe. A settled handoff is a no-op.
An unobserved effect stays on hold (exit 3). Omitting all stage, story,
revision and handoff selectors keeps journal-wide reconciliation.

## Unsupported Lanes
- Mid-provider-call resume
- Cross-tool peer dispatch
- Read-only replica acting as a writer
- GitHub Actions cache or writable shared network SQLite as authority
- Relocated/copied child DB replacing a bound live child journal
- Unobservable hosted job resume without a qualified private durable backend
