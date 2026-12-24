---
name: manager-sensei-plan
description: Turn a feature request, PRD, business requirement, or bounded bug request into a validated, editable ManagerSensei plan with phases, stories, interfaces, write scopes, observable acceptance criteria, and early QA check bindings using `manager-sensei plan` or `manager-sensei initiative plan`. Use for planning, validation, and surfacing unresolved owner decisions without running implementation, review, QA, or journal admission. Not for inspecting or resuming an existing workflow journal, recording receipts, evaluating gates, writing code, running code reviews, or running QA suites.
---

# ManagerSensei Plan

Produce a validated, editable plan draft and surface the exact unresolved owner decisions before any journal admission, approval, dispatch, or implementation.

## 1. When to use / when not to use

Use this skill when the user wants a structured ManagerSensei plan from requirements or wants to validate and interview a plan draft.

Example prompts that should select this skill:
- "Turn this PRD into a ManagerSensei plan with phases, stories, and acceptance criteria, and show me the decisions I still need to make."
- "Build a single-story initiative plan for trimming whitespace on note titles and verify every criterion binds a trusted QA profile."
- "Validate this ManagerSensei plan draft, list unresolved interview questions, and check whether editing criterion C-restart invalidates its digests."

Example prompts that should NOT select this skill:
- "Where did this initiative stop, and can we ship?" (workflow operations: inspect an existing journal and evaluate gates)
- "Resume the interrupted handoff in `initiative.sqlite` and check the pre-merge gate." (workflow operations and recovery)
- "Implement story S1 and run a code review on the diff." (implementation and code review)
- "Run the QA suite against our local fixture and export a bundle." (behavioral QA execution)

## 2. Before you start

Run these read-only checks first:

```sh
manager-sensei --version
manager-sensei capabilities --json
manager-sensei plan --help
manager-sensei initiative plan --help
```

Check `data.operations` includes `plan`, `validate`, `interview`, and `initiative`, and `data.initiative_starts_enabled` is `true` for initiative planning.

If something is missing, stop with zero unintended writes:
- `manager-sensei` not found: install `manager-sensei` (Python 3.11+) in the active environment, then re-run `manager-sensei --version`.
- `initiative` absent from `data.operations`: upgrade `manager-sensei` to a build with initiative planning, or use the fixed `plan` route only if the user asked for a bounded fixed-plan workflow.
- `data.initiative_starts_enabled` is `false`: `MANAGER_INITIATIVE_DISABLED` is set; `initiative plan` will refuse with `initiative_disabled` (exit `3`), while `initiative validate` and `initiative interview` still work on existing drafts.

## 3. Effects and permissions

| Operation | Reads | Writes | Network / inference / external effect | Explicit permission needed |
| --- | --- | --- | --- | --- |
| `--version`, `capabilities --json`, `--help` | Installed CLI | None | None | No |
| `plan --input`, `validate --plan`, `interview --plan` | Input/plan JSON | Stdout only (redirected file if caller saves it) | None | No |
| `initiative plan`, `initiative validate`, `initiative interview` | Request or plan, optional `--mapping`, `--trusted-profiles` or `--answers` | Stdout by default. `--render-out PATH` writes one new Markdown file and refuses overwrite. | None | Confirm the target before writing outside scratch. |
| `init`, `initiative admit`, `initiative approve`, `initiative supersede --commit`, `claim`, `dispatch`, `submit`, `advance` | Plan/journal | Creates/mutates SQLite journal (`*.sqlite`, `children/`) | Local journal mutation (and optional peer CLI dispatch) | Out of scope for planning; require explicit user authorization and hand off to workflow operations |

This skill never invents approval references, tool availability, budgets, or deferrals; never picks a new account, provider, model, or budget; and never admits, approves, dispatches, implements, merges, or deploys.

## 4. Workflow

1. **Choose the route**:
   - Use `manager-sensei initiative plan` for a `feature_request` (`single_story`), `prd` (`multi_story`/`multi_phase`), or `business_requirement` (`multi_phase` with authorized deferrals).
   - Use `manager-sensei plan --input ...` (or `--native` for the 5-stage native bug template) only when the user specifically wants the fixed `sensei.manager.plan/1.0` workflow.
2. **Collect material inputs without guessing**:
   - Confirm goal, desired outcome, non-goals, decision owner, repository, immutable base commit, constraints, and observable acceptance criteria.
   - Both offline proposal sources cover a bounded single-story job and the reviewed Notes examples. For another multi-story request, preserve the exact requirements and use the [intake interview](references/intake.md) to draft a design. Compare all proposed outcomes, dependencies and checks to the request even if an older CLI reports a valid example.
   - If an outcome, oracle, or deferral decision is missing, record it explicitly in `ambiguous_outcomes` / `missing_oracle: true` or ask only for the material missing decision. Never fabricate `authority_ref`, `oracle_sha256`, or `qualified: true`.
3. **Generate the draft and extract the handoff payload**:
   - Every subcommand returns a `sensei.manager.command/1.0` JSON envelope on stdout.
   - Save **`data`** for a fixed plan and **`data.plan`** for an initiative when a plan exists. On `requirement_mapping_required` (exit 3), return **`data.interview`** with the proposed mapping, open decisions and source digest. It cannot be used as a plan.
   - For one feature with two to eight mandatory outcomes, complete the [worksheet](references/intake.md) with the owner. Run `manager-sensei initiative plan --input REQUEST --mapping WORKSHEET --trusted-profiles PROFILES --json`. Compare each `R1`, `R2`, … to the exact criterion text, dependency, allowed paths and independent check. Use an explicit plan for wider graphs or deferrals.
   - Preserve `diagnostics`, `effective_plan_digest`, and `revision_digest` from the envelope.
4. **Validate and interview**:
   - Fixed plan: run `manager-sensei validate --plan PLAN` and `manager-sensei interview --plan PLAN`.
   - Initiative plan: run `manager-sensei initiative validate --plan PLAN --trusted-profiles PROFILES --for-admission` and `manager-sensei initiative interview --plan PLAN [--answers ANSWERS]`.
   - Verify every non-deferred criterion binds an observable check and a trusted, qualified profile; multi-story features require an `integration` gate check (story-level checks cannot substitute for cross-story criteria such as reopening a saved note after restart).
   - Verify every deferred criterion is waivable (`non_waivable: false`) and carries `reason`, `scope`, `decision_ref`, and `owner`.
   - After editing a draft plan, recompute `history.effective_plan_digest` and `history.revision_digest` (see `references/examples.md`) and re-run `validate --for-admission`; changing any criterion, scope, limit, or binding invalidates earlier digests and any bound approvals (`stale_approval`).
5. **Report and stop**:
   - Return the saved plan path, digests, phases/stories/interfaces/write scopes, bound checks and profiles, unresolved questions, and the next safe action (for example, how the owner can later admit and approve the reviewed plan using `initiative admit` and `initiative approve`, or preview/commit a later change with `initiative supersede` / `initiative supersede --commit`).

## 5. Stop conditions

Stop and report instead of continuing when:
- Required CLI or subcommand is missing, or `MANAGER_INITIATIVE_DISABLED=1` blocks `initiative plan`.
- A generated example conflicts with a supplied outcome or `fixture_requirement_mismatch` holds validation. Stop, preserve the original text and ask for the missing design. Recomputing hashes cannot fix a wrong design.
- `validate` returns exit `2` (malformed contract, unknown field, cycle, invalid path, limit exceeded) or exit `3` (policy refusal, `unresolved_questions`, `missing_oracle`, `unavailable_route`, `non_waivable_deferred`, `omitted_criteria`, `component_check_substitution`, `unenforceable_budget_cap`, `stale_approval`, `digest_mismatch`).
- The user asks to admit a journal, record approvals, dispatch work, or inspect an existing run: stop planning and hand off to workflow operations.
- A requested `--render-out` path already exists or is a protected path (CLI refuses with `output_exists` or `protected_path`, exit `3`).

## 6. Failure handling and recovery

- **Restart / repeat**: `plan`, `validate`, `interview`, and `initiative plan|validate|interview` are stateless and deterministic; re-running them produces the same `effective_plan_digest` and does not create journals or child directories.
- **Preserving answers**: pass `--answers ANSWERS.json` to `initiative interview` to preserve previously answered questions while listing only remaining open questions.
- **Evidence to keep**: keep the input request JSON, trusted-profiles JSON, saved plan JSON, validation diagnostics, interview output, and `effective_plan_digest` / `revision_digest`.
- See `references/recovery.md` for error codes, exit-code mapping (`0`/`2`/`3`/`4`), and digest invalidation rules.

## 7. Examples

Bundled synthetic inputs live in `assets/` and runnable commands live in `references/examples.md`:
- One-story repair (`assets/small-fix-request.json`): exit `0`, valid draft in `awaiting_approval`, no journal or `children/` created.
- Two-story durable-notes PRD (`assets/notes-prd-request.json`): exit `0`, two phases (`P1`/`P2`), two stories (`S1`/`S2`), and an integration restart obligation (`OB-F-save-restart-int` for `C-restart`) required even when both stories pass individually.
- [Two-worker handoff](references/intake.md) returns the intake worksheet on exit `3`. The completed example maps two supplied lines to a validated, unapproved draft on exit `0`.
- Ambiguity, cycles, unbound checks, unavailable profiles, unauthorized deferral, and criterion-edit invalidation: exit `2` or `3` with specific diagnostic codes and zero journal writes.
- Fixed bounded-workflow plan (`assets/g34-request.json`): exit `0` for `plan`, `validate`, and `interview`, saving `data` (not `data.plan`).

## 8. Install, update, remove

See `references/install.md` for copying only `.agents/skills/manager-sensei-plan/` from a reviewed commit SHA into a target project, detecting and preserving custom copies, updating, and removing without global changes.
