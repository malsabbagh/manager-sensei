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
`false`. Existing Code passive adoptions carry `reviewed_passive_opt_in`. QA and
Review eligibility records are explicitly marked `pending_human_review` until a
human reviewer records role-specific adoption.

| Method | Code | QA | Review | Manager |
| --- | --- | --- | --- | --- |
| `pstack.principle-prove-it-works` (`prove-it-works`) | Eligible (`adopted_passive_opt_in`) | Eligible (`pending_human_review`) | Eligible (`pending_human_review`) | Block (`blocked_by_policy`) |
| `pstack.principle-test-behavior-not-implementation` (`test-behavior-not-implementation`) | Eligible (`adopted_passive_opt_in`) | Eligible (`pending_human_review`) | Block (`blocked_by_policy`) | Block (`blocked_by_policy`) |
| `pstack.tdd` (`tdd-bug-fix`) | Eligible (`adopted_passive_opt_in`) | Block (`blocked_by_policy`) | Block (`blocked_by_policy`) | Block (`blocked_by_policy`) |

## Regenerate and Offline Selection

```bash
python3 examples/skill-methods/generate_pack.py --output examples/skill-methods/pack
python3 examples/skill-methods/generate_pack.py --select pstack.principle-prove-it-works --role qa
python3 examples/skill-methods/generate_pack.py --select pstack.tdd --role qa --required
python3 examples/skill-methods/generate_pack.py --without-pack --role review
```

## Install, Update, and Remove (Manual Copy Only)

1. Choose and record a reviewed commit SHA from `malsabbagh/manager-sensei`.
2. Copy **one** method folder (`examples/skill-methods/pack/methods/<slug>/`)
   into your target project. Do not overwrite an existing custom copy: compare
   first and preserve local edits.
3. Update or remove by comparing against the recorded revision and replacing or
   removing only that single folder. No global install or settings changes.
