# Optional P-Stack Guidance Qualification per Planning Persona

Implemented in [manager_sensei/planner_methods.py](../manager_sensei/planner_methods.py)
for [Manager #117](https://github.com/malsabbagh/manager-sensei/issues/117).

## Non-Inheritance from `#98`

Existing `code`, `qa`, `review`, and `manager` cells in
[examples/skill-methods/pack/role-matrix.json](../examples/skill-methods/pack/role-matrix.json)
are **unchanged**. Every existing `manager` cell remains `blocked_by_policy`.
Planning persona qualification uses dedicated receiver policies
(`planner_product`, `planner_architect`, `planner_tech_lead`) with a
`4096`-byte context cap, zero network access, zero `workspace_write`, zero
`local_test`, and zero authority expansion. No persona may inherit an approval
recorded for `code`, `qa`, `review`, or `manager`.

## Stage Need & `pstack 0.15.49` Inventory

| Candidate Method | `planner_product` | `planner_architect` | `planner_tech_lead` |
| --- | --- | --- | --- |
| `pstack.principle-prove-it-works` | Blocked (`capability_not_allowed:qualify_evidence`) | Blocked (`capability_not_allowed:qualify_evidence`) | **Eligible & adopted** (passive read-only evidence checklist, `owner-review:manager-sensei#117:2026-12-25`) |
| `pstack.principle-test-behavior-not-implementation` | Blocked (`local_test`, capability) | Blocked (`local_test`, capability) | Blocked (`effect_not_permitted:local_test`, `capability_not_allowed:design_behavioral_tests`) |
| `pstack.tdd` | Blocked (`local_test`, `workspace_write`, capability) | Blocked (`local_test`, `workspace_write`, capability) | Blocked (`local_test`, `workspace_write`, capability) |
| `pstack.blast-radius` | Blocked (`deferred`) | Blocked (`deferred` — arena fan-out strip not adopted) | Blocked (`deferred`) |
| `pstack.arena` | Blocked (`deferred`) | Blocked (`deferred`) | Blocked (`deferred`) |
| `pstack.create-verification-skill` | Blocked (`deferred`, `modify_verification_recipe`) | Blocked (`deferred`, `modify_verification_recipe`) | Blocked (`deferred`, `modify_verification_recipe`) |
| `pstack.maintain-verification-skill` | Blocked (`deferred`, `modify_verification_recipe`) | Blocked (`deferred`, `modify_verification_recipe`) | Blocked (`deferred`, `modify_verification_recipe`) |
| `pstack.poteto-mode` | Blocked (`deferred`, `delegate_authority`) | Blocked (`deferred`, `delegate_authority`) | Blocked (`deferred`, `delegate_authority`) |
| `pstack.swarm` | Blocked (`deferred`, `network_egress`) | Blocked (`deferred`, `network_egress`) | Blocked (`deferred`, `network_egress`) |
| `pstack.setup-pstack` | Blocked (`rejected`, `change_budget`) | Blocked (`rejected`, `change_budget`) | Blocked (`rejected`, `change_budget`) |

Summary:
- `planner_product`: valid **`no_eligible_method`**
- `planner_architect`: valid **`no_eligible_method`**
- `planner_tech_lead`: `pstack.principle-prove-it-works` (`content_sha256` = `effective_text_sha256` = `3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25`)

## Optional vs Required Behavior and `selected` vs `observed`

- **Standalone without pack:** works cleanly (`pack_dir=None` omits optional requests with `pack_not_provided`).
- **Optional missing/blocked/unqualified:** omitted with explicit reason; planning proceeds with the base persona prompt.
- **Required missing/blocked/unqualified/over-budget:** refuses with exit code `3` before that stage's model call.
- **Selected vs observed:** `select_planner_persona_methods(...)` always returns `observed: []`. `mark_observed_methods(...)` records `observed` strictly from the exact transmitted request bytes for that persona only.
