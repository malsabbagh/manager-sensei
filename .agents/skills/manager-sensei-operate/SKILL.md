---
name: manager-sensei-operate
description: Inspect ManagerSensei workflow status, run explicitly authorized handoff transitions, reconcile interrupted or unknown-effect operations, and evaluate fixed or scoped initiative gates (`story:ID`, `feature:ID`, `phase:ID`, `pre-merge`, `release`, `initiative`) using `manager-sensei`. Use when an operator asks where a workflow stopped, whether a scope can ship, or how to recover a journal without double-charging allowances. Not for creating or editing a new plan from a PRD or feature request, writing code, running code reviews, or running QA suites.
---

# ManagerSensei Operate

Inspect an existing ManagerSensei journal, report an exact decision with supporting facts and holds, and—only when explicitly authorized—execute controlled transitions or recovery without duplicating work or charges.

## 1. When to use / when not to use

Use this skill when the user has an existing ManagerSensei journal (fixed v0 operator, native v1 fixed-CLI, or v2 initiative coordinator) and wants status, gate decisions, authorized handoffs, or crash/response-loss recovery.

Example prompts that should select this skill:
- "Where did this initiative stop, and can we ship?"
- "Check the pre-merge and release gates on `initiative.sqlite` and tell me every hold."
- "Reconcile the interrupted handoff in `initiative.sqlite` without double-charging allowances, and explain the next safe step."

Example prompts that should NOT select this skill:
- "Turn this PRD into a ManagerSensei plan and show me the decisions I still need to make." (planning: create/validate a new plan draft)
- "Validate this new initiative plan draft and list unresolved interview questions." (planning: draft validation and interview)
- "Implement story S1 and commit the patch." (implementation)
- "Review this local diff with ReviewSensei." (code review)

## 2. Before you start

Run these read-only checks first:

```sh
manager-sensei --version
manager-sensei capabilities --json
manager-sensei gate --help
manager-sensei initiative --help
```

Detect the journal type before mutating anything:
- Read-only `manager-sensei report --db DB` and `manager-sensei events --db DB` work on v0, v1, and v2 (`history_mode: "retained_readback"` on v2).
- `manager-sensei status --db DB` and `manager-sensei gate --db DB` work on v0/v1 journals and refuse v2 journals with `unsupported_journal` (exit `3`).
- `manager-sensei initiative status --db DB` and `manager-sensei initiative gate --db DB --scope SCOPE` work on v2 coordinator journals (`PRAGMA user_version = 2`) and refuse v0/v1 journals with `unsupported_journal` (exit `3`).
- Check `data.dispatch` on v0/v1 reports (`operator_driven_only` vs `fixed_native_cli`) and `children/<story_id>.rev<N>.sqlite` for v1 story journals owned by a v2 coordinator.

If something is missing, stop with zero unintended writes:
- `manager-sensei` not found: install `manager-sensei` (Python 3.11+) in the active environment and re-run `manager-sensei --version`.
- Journal file missing: `status`/`report`/`initiative status` exit `2` (`workflow_missing` or `initiative_missing`) without creating a file. Confirm the exact path; never create a blank database when asked to inspect.
- Missing peer CLI (`qa-sensei`, `code-sensei`, `review-sensei`) during a native dispatch/submit: Manager refuses before reservation with `native_evidence` (exit `3`) and leaves the journal unchanged. Report the hold.

## 3. Effects and permissions

| Operation | Reads | Writes | Network / inference / external effect | Explicit permission needed |
| --- | --- | --- | --- | --- |
| `--version`, `capabilities --json`, `--help` | Installed CLI | None | None | No |
| `status`, `report`, `events`, `gate` (without `--require-current`), `initiative status`, `initiative gate` (without `--require-current`), `initiative supersede` (without `--commit`) | SQLite journal | None | None | No |
| `gate --require-current`, `initiative gate --require-current` | Journal + local checkout (and retained QA executable on v1 native) | None | Local read-only checkout/QA probe only | No (read-only) |
| `export-artifact --db DB --sha256 HASH --output NEW_FILE` | Journal blob | One new file (refuses overwrite) | None | Confirm output path |
| `init`, `claim`, `record`, `observe`, `submit`, `dispatch`, `handoff`, `resume`, `initiative admit|approve|advance|record|handoff|resume|supersede --commit` | Journal + inputs | Mutates SQLite journal (and `children/` or `*.runs/` for native/story steps) | Local journal mutation; `dispatch`/`submit` invoke configured peer CLI | **Yes** — require explicit user authorization before any mutating command |

Never replace a live journal with a copy, never edit SQLite tables directly, and never treat a passed gate (`delivery_authorized: false`) as permission to merge, approve a PR, publish, or deploy.

## 4. Workflow

1. **Inspect first (read-only)**:
   - For a status or ship-readiness question, run read-only inspection only (`report`, `events`, `status`/`gate` for v0/v1, or `initiative status` / `initiative gate --scope ...` for v2) and **finish after inspection**. Do not run `resume`, `advance`, `claim`, or `record` unless explicitly asked.
   - Report the exact journal type, revision/sequence, `effective_plan_digest` or `behavior_digest`, decision, all holds/blockers, unresolved operations, usage/allowances, and one safe next step.
2. **Controlled transitions (only when explicitly authorized)**:
   - Before writing, show the user: admission/approval references, expected revision (`--expected-revision`) or sequence (`--expected-seq`), command/operation/handoff IDs, remaining allowance, owner, and affected paths.
   - **Fixed v0/v1**: use `claim` + `record` (v0 operator) or `submit` + `handoff` + `status` (v1 native, keeping exact input bytes for replay).
   - **Initiative v2**: use `initiative admit`, `initiative approve`, `initiative advance`, `initiative record`, `initiative handoff`, and `initiative supersede` (preview first, `--commit` only with explicit `--command-id`, `--expected-seq`, `--decision-digest`, and `--reason`).
   - Clearly distinguish what was prepared, dispatched, observed, and accepted.
3. **Recovery and reconciliation**:
   - Reconcile the **original** handoff before any successor. Never start a fresh attempt after a lost response, timeout, `cancellation_unsupported`, unknown effect, or `writer_busy`.
   - On response loss, repeat the exact same `command_id` and payload (`replayed: true`, zero extra charge). A changed payload under the same `command_id` is refused (`idempotency_conflict` / `operation_conflict`, exit `3`).
   - Use `initiative resume --db DB` (v2) or `resume --db DB` / `handoff --action reconcile` (v1) to reconcile pending/unknown handoffs idempotently. Note: on v2, `initiative resume` can transition an unverified `launch_claimed` handoff to `unknown` (one journal write); repeating `initiative resume` after that makes zero additional writes and preserves the single charge.
4. **Gate evaluation**:
   - Fixed v0/v1: `manager-sensei gate --db DB [--decision] [--require-current]`.
   - Initiative v2: `manager-sensei initiative gate --db DB --scope SCOPE [--require-current]` where `SCOPE` is `story:<ID>`, `feature:<ID>`, `phase:<ID>`, `pre-merge`, `release`, or `initiative`.
   - For current v2 readiness, check Git availability and run from the directory that resolves the admitted repository path. Verify `current_candidate.status` for the requested scope. Story checks use the assessed head, integration checks use the combined candidate, and release checks use the corresponding landed build. Report other scopes as historical.
   - A `not_verified` result holds readiness. Report the reason and the missing evidence or clean checkout needed. Do not fetch, check out a commit, stash changes, alter the journal or retry a handoff to make a gate pass.
   - Always report: historical vs `--require-current`, `delivery_authorized: false`, build lineage, independent Review/QA, unresolved cleanup, deferred criteria, and every hold even when a failure is already present (`failed` > `needs_decision` > `blocked` > `passed`).

## 5. Stop conditions

Stop and report instead of mutating or retrying when:
- The user only asked for status or ship readiness: stop after read-only inspection.
- `handoff --action cancel` returns `cancellation_unsupported` (exit `3`): no remote cancel exists; do not redispatch.
- Any handoff has `effects: "unknown"` / `dispatch_state: "unknown"`, `unknown_usage: true`, or `writer_busy`: reconcile the original handoff before any successor or `supersede --commit`.
- A receipt is rejected (`receipt_mismatch`, `stale_candidate`, `stale_approval`, `idempotency_conflict`, `operation_conflict`, `child_identity_mismatch`): preserve the journal and report the exact mismatch.
- `MANAGER_INITIATIVE_DISABLED=1` blocks fresh mutations (`initiative_disabled`, exit `3`): read-only `status`/`gate`/`events`/`report`, `resume`, `record`, and exact replays remain usable.

## 6. Failure handling and recovery

- **Restart / repeat**: read-only commands (`status`, `report`, `events`, `gate`) are repeatable with zero writes. Exact command replays return the original acknowledgment (`replayed: true`) with zero extra handoff charges. `initiative resume` is idempotent once a handoff is held `unknown` or promoted.
- **Evidence to keep**: preserve the original SQLite journal (`initiative.sqlite` / `*.db`), `children/` bindings, `events` output, decision JSON envelopes, and exact receipt/settings files.
- See `references/recovery.md` for exit codes, refusal codes, and crash-window recovery rules.

## 7. Examples

Bundled synthetic inputs live in `assets/` and runnable commands live in `references/examples.md`:
- Blocked G34 draft control (`assets/g34-request.json`): repeat read-only `status` with zero writes; show two distinct exit-`3` outcomes (`claim` -> `ok: false`, `task_blocked`; `gate` -> `ok: true`, `data.complete: false`) with zero handoffs consumed and zero new events.
- Initiative v2 recovery and scoped gates (`assets/notes-initiative-plan.json`): reconcile an interrupted handoff twice (`initiative resume`) preserving one charge, reject a mutated replay payload (`idempotency_conflict`, exit `3`), refuse stale-base evidence (`receipt_mismatch`, exit `3`), distinguish a passed `pre-merge` scope (exit `0`, `delivery_authorized: false`) from a held `release` scope (exit `3`), and show a `failed` gate alongside an `unknown` unresolved operation.

## 8. Install, update, remove

See `references/install.md` for copying only `.agents/skills/manager-sensei-operate/` from a reviewed commit SHA into a target project, detecting and preserving custom copies, updating, and removing without global changes.
