# Failure handling and recovery for `manager-sensei-plan`

## Exit codes

| Exit code | Meaning | Next action |
| --- | --- | --- |
| `0` | Command succeeded (`ok: true`, and `data.valid: true` for `validate`). | Review digests, unresolved questions, and bound checks. |
| `2` | Malformed CLI, invalid JSON, duplicate keys, non-finite numbers, closed-schema violation, dependency cycle, unsafe path, or M4 count/size limit exceeded. | Fix the exact `field_or_id` reported in `data.diagnostics` or `error.message` and re-run `validate`. |
| `3` | Policy or admission refusal (`unresolved_questions`, `missing_oracle`, `unavailable_route`, `profile_digest_mismatch`, `non_waivable_deferred`, `omitted_criteria`, `component_check_substitution`, `unenforceable_budget_cap`, `stale_approval`, `digest_mismatch`, `initiative_disabled`, `output_exists`). | Resolve the missing owner decision, oracle, or profile; never invent approvals or waive mandatory checks. |
| `4` | Local I/O error (missing input file or unreadable path). | Verify the path exists and is readable; preserve existing files. |

## Common diagnostic codes

- `requirement_mapping_required` means there is no usable draft. Save `data.interview`, review each question and follow the [worksheet example](intake.md). Do not pass the interview to `admit`.
- `incomplete_mapping` or `missing_mapping_input` means a decision is missing. Ask for the named fields. For `stale_mapping` or `fixture_requirement_mismatch`, start from the original request and verify the exact source, requirement text and design before regenerating the proposal. Keep prior evidence separate.

- `unresolved_questions` / `missing_oracle`: draft is incomplete for `--for-admission`. Run `initiative interview --plan PLAN` and ask the `decision_owner` only for the listed material gaps.
- `unavailable_route` / `profile_digest_mismatch`: the plan binds a profile absent from or mismatched with `--trusted-profiles`. Update the plan to use a qualified trusted profile or hold until the profile is qualified.
- `component_check_substitution` / `missing_integration_check`: a cross-story criterion (such as restart durability across `S1` and `S2`) is only covered at `gate_stage: "story"`. Bind an `integration` obligation on the integrated candidate.
- `non_waivable_deferred` / `omitted_criteria`: an original criterion was silently dropped or deferred despite `non_waivable: true`. Keep it in `selected_criterion_ids` or obtain an explicit owner decision on a waivable criterion with `reason`, `scope`, `decision_ref`, and `owner`.
- `digest_mismatch` / `stale_approval`: a draft was edited after digests or approvals were bound. Recompute `history.effective_plan_digest` and `history.revision_digest`, and clear any stale approval so the owner re-approves the exact new digest.
- `initiative_disabled`: `MANAGER_INITIATIVE_DISABLED=1` is active. `initiative plan` refuses (exit `3`); `initiative validate` and `initiative interview` remain available for existing drafts.

## Restart and repeat

All planning commands are stateless. Re-running `plan`, `validate`, or `interview` is safe and idempotent:
- `effective_plan_digest` is deterministic for identical inputs.
- `--render-out PATH` refuses to overwrite an existing file (`output_exists`, exit `3`); choose a new path rather than deleting an existing summary without checking it.
- Keep the input request JSON, trusted-profiles JSON, saved plan JSON, validation output, and interview output as planning evidence.
