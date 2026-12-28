# Configurable Manager Planning Personas (`#134`–`#139`)

ManagerSensei preserves the packaged three-persona planning recipe
(`manager.planning/1`: `product` → `architect` → `tech_lead`) with zero
overlay setup and zero network calls by default. Operators can optionally pass
one closed `sensei.manager.persona-overlay/1` file (`--persona-overlay`) to:

- Override built-in stage `prompt` (config-relative UTF-8 file),
  `prompt_version`, `route`, or `qualified_skills` without weakening stage
  contracts, authority boundaries, or deterministic validation.
- Insert read-only `advice/v1` specialist stages strictly before `architect`
  or `tech_lead`, reading only strictly earlier declared typed ports and
  delivering solely to a downstream `<consumer>.advice` port.

## Schema & Contracts

Overlay file: `sensei.manager.persona-overlay/1` (closed, max 64 KiB, regular
non-symlink file):

- `schema`: `"sensei.manager.persona-overlay/1"`
- `recipe`: `"manager.planning/1"`
- `overrides` (optional object): keyed by built-in stage (`product`,
  `architect`, `tech_lead`); allowed keys `prompt`, `prompt_version`, `route`,
  `qualified_skills`.
- `add` (optional list): specialist entries with required `id`, `before`
  (`architect` or `tech_lead`), `kind` (`"advice/v1"`), `reads` (non-empty list
  of unique named ports), `deliver_to` (`architect.advice` or
  `tech_lead.advice`), and optional `role`, `prompt`, `prompt_version`,
  `route` and `optional` (boolean). Omit `qualified_skills` on a custom
  advisory stage or set it to `[]`.

Allowed typed ports (`PRODUCED_PORTS`):

- `request.*`: `requirements`, `goal`, `constraints`, `non_goals`,
  `owner_decisions`, `pinned_evidence`
- `product.*`: `outcomes`, `criteria`, `assumptions`, `questions`
  (`ProductBrief.unresolved_questions`)
- `architect.*`: `modules`, `interfaces`, `dependencies`,
  `integration_obligations`, `tradeoffs` (`ArchitectureProposal.trade_offs`),
  `questions` (`ArchitectureProposal.behavior_impact_questions`)

Projection digests on `upstream` references aggregate **all** selected ports
for each upstream artifact (`product_brief`, `architecture_proposal`).
Undeclared upstream fields are omitted from the outbound envelope.

## Ordering, Precedence, and Security Boundaries

- **Deterministic ordering:** `product` → `before:architect` → `architect` →
  `before:tech_lead` → `tech_lead`.
- Within native JSON, the overlay (`overrides.<stage>.route` or
  `add[].route`) overrides `planner.stages.<stage>`, which overrides
  `planner.default`. [Shared routing](llm-routing.md) takes precedence over
  all three. From highest to lowest, Manager uses explicit invocation
  flags, the environment, repository `.sensei.yml`, then native settings.
  A registered specialist uses the route ID `advice-<registered-id>`.
- **File boundaries:** rejects symlinks (including intermediate directory
  components), `..` traversal, absolute prompt paths, non-regular files, and
  files over 64 KiB. Public receipts and explain output record only
  config-relative `prompt_source` and SHA-256 digests — never raw prompt text
  or absolute host paths.
- **Non-skippable refusals on `optional: true`:** optional advice stages may
  skip non-security malformed failures after bounded repair, but never skip
  `authority_escalation`, `invented_approval`, `code_generation_refused`,
  `fabricated_evidence_refused`, `budget_exceeded`, `missing_credentials`,
  `sanitization_unavailable`, `unavailable_route`, `invalid_persona_overlay`,
  `invalid_persona_graph`, or `unauthorized_persona_skill`.
- **Clarification & selective invalidation:** open questions emitted by an
  `advice/v1` stage hold before downstream execution. Targeted owner
  clarifications route to that stage and are recorded in
  `decision_references`. Overriding a stage's prompt, route, or skills
  changes the saved profile. Inspect the change with `plan-explain`, then
  pass `--replan-changed-stages` with the prior draft to run the affected stage
  and its dependents. Unaffected stages replay with zero calls.

### Optional guidance for a planning role

Use `--method-pack examples/skill-methods/pack` with this overlay on either
`initiative plan-explain` or `initiative plan --proposal-source model`.

```json
{
  "schema": "sensei.manager.persona-overlay/1",
  "recipe": "manager.planning/1",
  "overrides": {
    "tech_lead": {"qualified_skills": ["pstack.principle-prove-it-works"]}
  }
}
```

Only Tech Lead has this [reviewed method](planner-methods.md). Product,
Architect and advice specialists cannot inherit it. Earlier versions
accepted skill names on custom `advice/v1` stages without sending the
method body. A nonempty `add[].qualified_skills` now stops before any
call with `unauthorized_persona_skill` (exit 3). Remove the list or use
`[]`. To send the example method to Tech Lead, put it under
`overrides.tech_lead.qualified_skills` as shown above and supply the pack.

The optional `--persona-methods` JSON object accepts a built-in stage or its persona name
(for example `tech_lead` or `planner_tech_lead`) once per role. Each value
is a list of objects with `skill_id` and an optional boolean `required`.
Unknown keys, including specialist names and debug fields, are rejected
before transport. If an overlay retains a skill named as both required and
optional, the required request takes precedence in either order.

An overlay's `qualified_skills` replaces the role's optional list, including
`[]` to clear it. Omitting the field keeps the named list. A required request
must remain present and pass verification before the first call. With no
pack, optional requests report `pack_not_provided` and use the base prompt.
Only selected IDs appear in the effective profile's `qualified_skills`.
In `plan-explain`, inspect `methods.<stage>` for the selected byte count
and context limit. The stage's `method_guidance` lists selected references
and omissions. If no methods were requested, explain omits these entries.
An executed stage still records empty `selected`, `observed` and `omitted`
lists in its receipt. Only the receipt reports guidance observed in the
outbound request. Neither output includes method text.

Replay compares each role's ordered method references and sorted omission
IDs and reasons. Explanatory prose does not affect the comparison. A v1
method digest is compatible only when the references match and there are
no current omissions. The planner also checks the stage profile, route,
budget, effective intake limits, input and response evidence. Missing or
changed evidence stops replay with `planner_replay_context_changed` before
any call. Inspect the settings and the original draft first. Use
`--replan-changed-stages` only when you intend to fund new calls for
affected stages and their dependents.

The [v1 digests](../fixtures/planner/default-v1.json) and
[original named draft](../fixtures/planner/named-v1.json) preserve the
old scripted run. The draft has matching method references but lacks
the execution evidence required for replay. The
[current fixtures](../fixtures/planner/runtime-v2.json) pin the messages,
drafts and complete receipts for both default and named profiles using a
fixed clock. Both complete drafts replay unchanged with zero calls.

## Zero-Call Inspection

```sh
manager-sensei initiative plan-explain \
  --planner-config planner.json \
  --persona-overlay overlay.json \
  --json
```

Returns `sensei.manager.effective-planning-workflow/1.0` with `calls_made: 0`,
`delivery_authorized: false`, resolved `ordered_stages`, `dependency_edges`,
`routes`, and redacted `prompt_source` / `profile_sha256` metadata.

## Installed Standalone Live Qualification (`#135`)

Qualified on a clean Python venv installing only
`manager_sensei-0.1.0a1-py3-none-any.whl` (no peer Sensei CLIs installed),
exercising live `local-ollama` routes (`cost_usd: null` — not reported by
Ollama endpoint; no raw transcripts or host paths retained):

| Check | Result | Route(s) / Details |
| --- | --- | --- |
| `plan-explain` (default 3-persona) | `calls_made: 0` | `product`, `architect`, `tech_lead` |
| `plan-explain` (4-persona overlay) | `calls_made: 0` | `overlay_sha256: 03a7654b79918a9be5174db710f79460baa20ac9788d8e88b16a954130c939f7`; no prompt text or host path leaked |
| Negative controls (4/4) | Refused pre-call | `forward_read` (`invalid_persona_graph`, exit `2`), `traversal_prompt` (`invalid_persona_overlay`, exit `2`), `symlink_prompt` (`invalid_persona_overlay`, exit `2`), `unauthorized_skill` (`unauthorized_persona_skill`, exit `3`) |
| Live 3-persona baseline | `ok` (exit `0`, `4` calls) | `product` → `deepseek-v4.1-flash:1214`, `architect` → `glm-5.2`, `tech_lead` → `deepseek-v4-pro`; `has_overlay_keys: false`; `effective_plan_digest: 78b8300fff7d7ea937117410bb2a4eb0a42433af675d8b238e2e0e1a4b938d8a`; `delivery_authorized: false` |
| Live 4-persona (`integration_specialist`) | `ok` (exit `0`, `4` calls) | `product` → `deepseek-v4.1-flash:1214`, `architect` → `glm-5.2`, `integration_specialist` → `kimi-k3` (`prompts/integration_specialist.md`, `projected_fields: ["criteria", "integration_obligations", "interfaces", "tradeoffs"]`), `tech_lead` → `deepseek-v4-pro` (received `upstream_advice`); `effective_plan_digest: ce4771ea7a88aca6d6a8e55600ad6b4558fcc82c3aaac210c6f1a287ade2dc9f`; `delivery_authorized: false` |
| Frozen 4-persona replay | `replayed` (exit `0`, `0` calls) | All 4 stages reused; exact `effective_plan_digest` match |
| Live `tech_lead` route + prompt override | `ok` (exit `0`, `1` call) | Reused `product`, `architect`, `integration_specialist`; executed `tech_lead` → `glm-5.2` (`prompts/tech_lead_override.md`); `effective_plan_digest: 1943e29962e706f0bbb2bf153562c8f1eff59001686e3ff86a0d9ab5e72385f4`; `delivery_authorized: false` |

### Honest Non-Passing Live Catches Observed During Qualification

Before completing the clean passing sequence above, deterministic gates
honestly refused intermediate live attempts without fabricating passes:

1. `budget_exceeded` (`Planned handoffs (20) exceed limits.max_handoffs (16)` and
   `33 > 32`) before raising the synthetic request budget to `64`.
2. `malformed_stage_output` (`DeliveryPlan.risks must be strings`) when a
   minimal custom override prompt omitted the `list of str` field constraint.
3. `unavailable_route` (`Profile 'cli:manager-sensei' has role 'manager', expected 'code'`)
   when `deepseek-v4-pro` assigned a manager profile to a code story.
4. `fabricated_evidence_refused` when a live model phrased planned checks as
   already-passed evidence.
5. `provider_http_error` (`HTTP 410`) for retired cloud model tag
   `deepseek-v4-flash:0731-cloud` (replaced with `kimi-k3:cloud`).

## Limitations

- Only read-only `advice/v1` extensions are supported; arbitrary mutating stage
  kinds and dynamic Python plugins are not supported.
- Live qualification verifies standalone Manager planning (`delivery_authorized: false`);
  it does not substitute for full four-CLI delivery acceptance (`#106`) or
  Daybreak sanitizer qualification (`#121`).
