# Optional Sensei Methods Pack (#98)

Versioned, passive, opt-in guidance derived from the pinned `pstack 0.15.49`
comparison reference (`cursor/plugins@4d5593ed7f5d978ab643800443aad3d8c131d289`).
Every Sensei CLI and product skill remains independently usable when this pack
is absent. No automatic loading, background installation, cross-product runtime,
or package registry is introduced.

## Pack Contents (`examples/skill-methods/pack/`)

- `index.json` (`sensei.manager.method-pack-index/1.0`): deterministic versioned
  index listing the 3 usable methods, exact source revisions/paths, content and
  adaptation digests, dependency closures, roles, input/output contracts,
  capabilities, effects, expected evidence, redistribution notices, and the 7
  explicitly excluded deferred/rejected catalog entries.
- `role-matrix.json` (`sensei.manager.method-pack-role-matrix/1.0`): all 12
  `(method x role)` offline evaluations retaining role, receiving policy digest,
  method/effective text digests, version, result, reasons, and review status.
- `methods/<slug>/`: separately consumable self-contained folders
  (`prove-it-works`, `test-behavior-not-implementation`, `tdd-bug-fix`), each
  containing `METHOD.md`, `manifest.json`, `role-evidence.json`, and
  `LICENSE.upstream.txt` (MIT License, Copyright (c) 2026 Lauren Tan).

## 12-Combination Role Matrix

Offline evaluation establishes policy eligibility only; `agent_loaded` is always
`false`. All 6 eligible cells carry `reviewed_passive_opt_in`
(`adopted_passive_opt_in`): the 3 existing Code passive adoptions plus the 3
owner-reviewed QA/Review decisions recorded on `2026-12-22T04:51:01Z` by
`malsabbagh` (`owner-review:manager-sensei#98:2026-12-22`). All 6 ineligible
cells remain `blocked_by_policy`.

| Method | Code | QA | Review | Manager |
| --- | --- | --- | --- | --- |
| `pstack.principle-prove-it-works` (`prove-it-works`) | Eligible (`adopted_passive_opt_in`) | Eligible (`adopted_passive_opt_in`, `owner-review:manager-sensei#98:2026-12-22`) | Eligible (`adopted_passive_opt_in`, `owner-review:manager-sensei#98:2026-12-22`) | Block (`blocked_by_policy`) |
| `pstack.principle-test-behavior-not-implementation` (`test-behavior-not-implementation`) | Eligible (`adopted_passive_opt_in`) | Eligible (`adopted_passive_opt_in`, `owner-review:manager-sensei#98:2026-12-22`) | Block (`blocked_by_policy`) | Block (`blocked_by_policy`) |
| `pstack.tdd` (`tdd-bug-fix`) | Eligible (`adopted_passive_opt_in`) | Block (`blocked_by_policy`) | Block (`blocked_by_policy`) | Block (`blocked_by_policy`) |

## Regenerate and Offline Selection

```bash
python3 examples/skill-methods/generate_pack.py --output examples/skill-methods/pack
python3 examples/skill-methods/generate_pack.py --pack-dir examples/skill-methods/pack --select pstack.principle-prove-it-works --role qa
python3 examples/skill-methods/generate_pack.py --select pstack.principle-prove-it-works --role qa
python3 examples/skill-methods/generate_pack.py --select pstack.tdd --role qa --required
python3 examples/skill-methods/generate_pack.py --without-pack --role review
```

Use `evaluate_admission` to ask whether a method could meet a receiver's policy.
To select guidance, pass `catalog`, `texts` and `role_matrix` from the same
`load_opt_in_method_pack` result as `pack_catalog`, `pack_texts` and
`pack_role_matrix` to `select_opt_in_method`. The CLI does this for each pack.
Selection verifies the UTF-8 bytes, pins, non-escalation checks, actual receiver
policy and reviewed adoption of the root and each included dependency.

- A missing, pending, deferred or rejected review cannot select a method.
  If this affects the root or a required dependency, an optional request
  returns `base_job_usable` with an omission (exit 0). A required request
  returns `refused` before dispatch (exit 2). An unadopted optional dependency
  drops out of the effective context. The selection records why.
- A caller supplying a method and its text needs the matching role matrix.
  If it is absent, `role_matrix_required` explains why selection was withheld.
  `--without-pack` runs the base job for an optional request and refuses a
  required method with `missing_required_method`.
- Duplicate or inconsistent decisions and mismatched evidence fail verification.
  The three original Code adoptions retain their historical review format.
  Use a trusted export. A digest by itself does not attest who reviewed it.

- Missing required dependency text refuses pre-dispatch (`missing_required_method`).
- Missing optional dependency text is explicitly listed in `omitted` with reason
  `optional_method_unavailable`, and its capabilities and effects are excluded
  from the admitted effective context.
- Tampered text bytes, non-escalation violations, or drifted dependency pins
  refuse pre-dispatch (`content_digest_mismatch`, `non_escalation_violation`,
  `changed_dependency`).
- `included` records the root plus every accepted required and optional node in
  deterministic order, each carrying `skill_id`, `version`, `content_sha256`,
  `adaptation_sha256`, and `qualification_sha256`. `observed` is always `[]`.
- `--pack-dir <dir>` loads and cross-verifies `index.json`, `role-matrix.json`,
  and every `methods/<slug>/{manifest.json,METHOD.md,role-evidence.json,LICENSE.upstream.txt}`
  file directly from disk without consulting bundled source catalogs.

If an older or hand-authored export lacks `result`, `review_decision`,
`review_status`, or `qualification_sha256` on an evaluation row, the loader
reports `invalid_role_matrix` and asks you to regenerate it
with `generate_pack.py --output` into a fresh directory. For a custom pack,
use `build_opt_in_method_pack` with the original reviewed decisions and export
the result. Obtain the receiver's review if the retained decision cannot be
bound to the current method and policy. Complete exports written by the
original builder already carry these fields.

## Recording Genuine Per-Role Human Decisions

The checked-in default pack applies the 3 owner-reviewed QA/Review decisions
from `PSTACK_0_15_49_ROLE_DECISIONS` (reviewer `malsabbagh`, ref
`owner-review:manager-sensei#98:2026-12-22`, decided `2026-12-22T04:51:01Z`)
through the strict digest-binding ingestion path. Pass `role_decisions=()` to
`evaluate_opt_in_role_matrix(role_decisions=())` or
`build_opt_in_method_pack(role_decisions=())` to inspect the pre-decision
baseline where those 3 cells are `pending_human_review`. Callers supplying custom
human review records pass them via
`evaluate_opt_in_role_matrix(role_decisions=...)` or
`build_opt_in_method_pack(role_decisions=...)`. Each record binds `reviewer`,
`decision_ref`, `decided_at`, `skill_id`, `role`, `content_sha256`,
`policy_sha256`, `qualification_sha256`, and `decision`
(`adopted_passive_opt_in`, `deferred`, or `rejected`); stale, wrong-role,
blocked-adoption, or mismatched-digest records are refused loudly.

## Install, Update, and Remove (Manual Copy Only)

1. Choose and record a reviewed commit SHA from `malsabbagh/manager-sensei`.
2. Copy **one** method folder (`examples/skill-methods/pack/methods/<slug>/`)
   into your target project. Do not overwrite an existing custom copy: compare
   first and preserve local edits.
3. Update or remove by comparing against the recorded revision and replacing or
   removing only that single folder. No global install or settings changes.
