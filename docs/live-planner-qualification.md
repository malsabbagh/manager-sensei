# Live Planner Qualification (#119)

Installed-wheel qualification of the three-persona live model planner
([epic #112](https://github.com/malsabbagh/manager-sensei/issues/112),
umbrella [#107](https://github.com/malsabbagh/manager-sensei/issues/107),
qualification [#119](https://github.com/malsabbagh/manager-sensei/issues/119))
against three distinct real model routes and zero-call offline replay.

## Scope and boundaries

- **Planning only:** This qualification proves isolated, sanitized three-stage
  planning (`Product` → `Architect` → `Tech Lead`), deterministic validation,
  targeted single-stage repair, independent grading, and zero-call frozen
  replay from an installed wheel outside the checkout.
- **No execution authority:** Every compiled draft reports
  `delivery_authorized: false`, empty `approvals`, and zero journal/handoff
  side effects.
- **Separate pilot:** Real multi-story four-CLI execution, restart, and landed
  artifact verification remain tracked separately in
  [#106](https://github.com/malsabbagh/manager-sensei/issues/106) and are not
  claimed here.
- **Parallel privacy work:** Draft PR `#127` (`local_sanitizer.py`) was left
  untouched; outbound sanitization used the merged local guard
  (`sensei.manager.local-sanitizer/1.0`, `sanitize-and-continue/1.0`) with an
  optional composition hook when `local_sanitizer.LocalSanitizer` is present.

## Candidate and frozen inputs

- **Base commit on `main`:** `8d348c51f503061bf5879322384e285c3b5670db`
  (after `#122`, `#128`, `#129`, `#130`, `#131`, `#132` merged).
- **Candidate wheel:** `manager_sensei-0.1.0a1-py3-none-any.whl`
- **Wheel SHA-256:**
  `eacaa2bee4c3459af0abbdc6562e0809942ef17c28bc81b36f256499058f7534`
- **Frozen independent expectations**
  ([`expected-behaviors.json`](../examples/initiative/live-qualification/expected-behaviors.json),
  frozen before live generation):
  `c02976074a60bada7fd312c81c0df62b42eba7a63730f3d207b307dba47b1504`
- **Request inputs:**
  - `examples/initiative/live-qualification/review244-prd-request.json`:
    `4947a353aeb3a34c7a63bf6292c7a610dc4a053c6f70daf69e0ec56290703750`
  - `examples/initiative/live-qualification/audit-export-prd-request.json`:
    `ca420176135cb51954d947ccda95d60941b640566b8fa785e972156bfee926cc`
  - `examples/initiative/notes-prd-request.json`:
    `ba2ed8a810b7618f0df5fbbe002fe3ecb9f8ef31abee20f3d01944765edebdde`

## Route configuration

The historical run used one global route and two explicit stage overrides.
The qualification harness no longer supplies provider or model defaults.
Its route flags populate native planner JSON. The installed CLI applies
[normal route precedence](llm-routing.md) in the isolated run directory.
The following local relay routes consume hosted quota.

| Stage | Route kind | Provider | Requested model | Observed model |
| --- | --- | --- | --- | --- |
| `product` | global default | `local-ollama` | `deepseek-v4.1-flash:1214-cloud` | `deepseek-v4.1-flash:1214` |
| `architect` | explicit override | `local-ollama` | `glm-5.2:cloud` | `glm-5.2` |
| `tech_lead` | explicit override | `local-ollama` | `deepseek-v4-pro:cloud` | `deepseek-v4-pro` |

## Commands run (isolated venv outside checkout, `PYTHONPATH` unset)

```sh
python3 -m build --no-isolation --sdist --wheel
python3 -m venv <venv>
<venv>/bin/pip install --quiet dist/manager_sensei-0.1.0a1-py3-none-any.whl

cd <isolated-dir>
env -u PYTHONPATH <venv>/bin/python <repo>/tests/qualify_live_planner.py

env -u PYTHONPATH MANAGER_LIVE_PLANNER_QUALIFY=1 \
  <venv>/bin/python <repo>/tests/qualify_live_planner.py \
  --run-live \
  --cli-bin <venv>/bin/manager-sensei \
  --out-dir <out-dir> \
  --default-provider local-ollama \
  --default-model deepseek-v4.1-flash:1214-cloud \
  --architect-model glm-5.2:cloud \
  --tech-lead-model deepseek-v4-pro:cloud \
  --cases review244,audit_export,notes
```

Note: `audit_export` was re-run individually (`--cases audit_export`) against
the identical installed wheel after its initial run hit one stochastic
`tech_lead` omission (`missing_independent_check` on `S3` after 1 repair
attempt).

## Live results and independent grader verdicts

All three cases passed **14/14** independent grader checks in
[`tests/qualify_live_planner.py`](../tests/qualify_live_planner.py) (which
grades without importing `planner_stages`, `planner_orchestrator`, or
`planner_projections`), with zero clarification holds and zero-write offline
replay parity.

### Summary

| Case | Exit | Calls (live) | Stories / Criteria / Obligations | `effective_plan_digest` | `revision_digest` | Replay calls / status / files | Grader |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `review244` | `0` | `4` (incl. 1 `tech_lead` repair) | `6` / `4` / `25` | `3d19caa29c2236689634680be1d10e3a06438b53e8a12edbdcb3a038f5c9ddb8` | `eaa10302a961b043f6d0fb4744f2715a86046bae14808981bdd2382de8acf152` | `0` / `replayed` / `[]` (exact match) | `14/14 PASS` |
| `audit_export` | `0` | `3` (1 per persona) | `5` / `5` / `26` | `417f47a2d5d1f7ba41dc072c28c5874b3d616faf14bfaf756b2b2c47354bd966` | `03037f1d335fd389e318be508c25215d7a6ea3e8edbf0a25e79ce235885b7f7a` | `0` / `replayed` / `[]` (exact match) | `14/14 PASS` |
| `notes` | `0` | `4` (incl. 1 `tech_lead` repair) | `3` / `6` / `15` | `703f6f947f5f259b2443808596f1afcfd4c97cd7c9de387c82ad64a7a64ca776` | `0bb32a7befc59a4862901ede9881e8794f6d9af5a03228da9431cff3737884dc` | `0` / `replayed` / `[]` (exact match) | `14/14 PASS` |

### Per-stage receipts (final validated call per stage)

| Case | Stage | Observed model | Tokens (prompt+completion=total) | Cost (USD) | Elapsed (s) | Input digest (prefix) | Output digest (prefix) | Sanitizer covered components |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `review244` | `product` | `deepseek-v4.1-flash:1214` | `786+1093=1879` | `unknown` | `3.9004` | `af12fdfea8cb` | `dade61d842bd` | `system_prompt`, `envelope` |
| `review244` | `architect` | `glm-5.2` | `1120+2711=3831` | `unknown` | `10.8645` | `887f4902bb34` | `64e2dad5d536` | `system_prompt`, `envelope` |
| `review244` | `tech_lead` (attempt 2) | `deepseek-v4-pro` | `3128+8739=11867` | `unknown` | `51.7802` | `e938c7dc55d2` | `3bb1bcf93bac` | `system_prompt`, `envelope`, `repair_diagnostics` |
| `audit_export` | `product` | `deepseek-v4.1-flash:1214` | `815+1869=2684` | `unknown` | `7.1053` | `d57a1208a236` | `ac0b8943bb4a` | `system_prompt`, `envelope` |
| `audit_export` | `architect` | `glm-5.2` | `1208+2361=3569` | `unknown` | `12.8006` | `0c5a1b6e1075` | `6b9f22069bf6` | `system_prompt`, `envelope` |
| `audit_export` | `tech_lead` | `deepseek-v4-pro` | `2970+6638=9608` | `unknown` | `28.3114` | `8019f29bbca3` | `7a7b829b6a9d` | `system_prompt`, `envelope` |
| `notes` | `product` | `deepseek-v4.1-flash:1214` | `816+2098=2914` | `unknown` | `7.1844` | `e1aacccb7329` | `e563be4957f7` | `system_prompt`, `envelope` |
| `notes` | `architect` | `glm-5.2` | `1184+2836=4020` | `unknown` | `12.9620` | `4616def00f4b` | `1f4c9b9a01c0` | `system_prompt`, `envelope` |
| `notes` | `tech_lead` (attempt 2) | `deepseek-v4-pro` | `3177+6872=10049` | `unknown` | `58.4184` | `1597594e3872` | `689ab62c86ad` | `system_prompt`, `envelope`, `repair_diagnostics` |

Every sanitizer receipt reported `mode: "local_offline"`, `policy:
"sanitize-and-continue/1.0"`, `sanitizer_version:
"sensei.manager.local-sanitizer/1.0"`, `status: "clean"`, `replacement_count:
0`.

## Defects found and fixed during live qualification

Running live models from the installed wheel uncovered four real integration
defects (plus prompt convergence gaps) that mocked tests missed; all were
fixed with regression tests before the passing run above:

1. **Origin mapping mismatch:** `ProductBrief/v1` emits `origin: "inferred"`
   while native `sensei.manager.initiative.plan/1.0` accepts
   `("supplied", "suggested", "policy", "derived")`. `_compile_initiative_plan`
   now maps `"inferred"` → `"suggested"`.
2. **Multi-feature integration obligation gap & duplicate charges:** Each story
   previously emitted integration obligations only for `feature_ids[0]` and
   double-charged `review`/`qa` obligations. `_compile_initiative_plan` now
   deduplicates per-story `review`/`qa` obligations and guarantees an
   `integration` obligation for every feature and every cross-story criterion.
3. **Invalid replay receipt status:** `run_model_planner` previously reported
   `status: "replayed"` even when the compiled plan failed validation. It now
   reports `status: "invalid"` whenever `valid` is `False`.
4. **Evidence check false positive & prompt convergence:**
   `_FABRICATED_EVIDENCE_RE` was tightened to block claims of *already-completed*
   execution without rejecting future-tense `expected_observation` text. All
   three persona prompts now specify when optional question/conflict lists
   should be `[]` and how to incorporate `payload.owner_decisions` without
   re-asking answered questions. `run_tech_lead_stage` now includes the
   request's `max_handoffs` ceiling.

## Deterministic offline checks (run in CI)

`tests/test_live_planner_qualification.py` executes
`LivePlannerQualificationTests` in normal offline CI (`python3 -m unittest
discover -s tests -v`), proving:

- three-route inheritance from a single global default,
- three distinct model routes via one global default plus two explicit
  overrides,
- unsupported override provider and missing credential refusals with zero
  fallback,
- valid-shaped unrelated-output negative rejection by both the planner
  (`off_domain_output`, halting after 1 call) and the independent grader
  (`no_unrelated_domain_substitution`),
- outbound wire sanitization stripping synthetic secrets and email addresses,
- zero-call frozen replay with zero directory writes and exact
  `effective_plan_digest` parity.

## Known limitations

- **Billing/cost unavailable:** `local-ollama` omits USD billing metadata, so
  `cost_usd` is recorded as `null` / `unknown` with limitation `cost_unknown`.
- **Stochastic single-attempt variance:** Real model outputs can occasionally
  omit a required nested field (observed once on `audit_export` `tech_lead`
  before succeeding cleanly in 3 calls on re-run). Validation fails closed and
  never weakens criteria or falls back silently.
- **Sanitizer detection scope:** Pattern-based local sanitization is
  best-effort; qualification of external detection libraries (Presidio,
  detect-secrets, Gitleaks) remains tracked separately.
- **Execution pilot remains separate:** Issue
  [#106](https://github.com/malsabbagh/manager-sensei/issues/106) (four-CLI
  multi-story implementation, restart, and landed artifact verification) is
  intentionally OPEN and unverified by this planning qualification.

## Tech Lead clarification partial replan & P-Stack live qualification

Base commit on `main`: `351f891cc9bf3f638143709124e307aec44dea7c`.
Candidate wheel: `manager_sensei-0.1.0a1-py3-none-any.whl`
(`sha256: 2150faff541cb8b3240db302d78adfeee12d7a24b7dc1b4b51ae52aff3a75d9a`).
All runs executed outside the checkout with `PYTHONPATH` unset against
`local-ollama` (`deepseek-v4.1-flash:1214-cloud` default, `glm-5.2:cloud`
architect override, `deepseek-v4-pro:cloud` tech_lead override).

### Gap reproduced and fixed (#118 / #119 / #107)

On `351f891`, `project_delivery_input` and `run_tech_lead_stage` omitted
`owner_decisions`, so answering a Tech Lead `integration_conflicts` item left
`tl_env["request_digest"]` unchanged, reused the stale conflicted artifact, and
silently dropped the conflict by ID. The regression test failed on unpatched
`351f891` (`0 != 3: Unrevised conflicted Tech Lead draft must remain held`).

Fixed by:
- projecting allowlisted `owner_decisions` into `DeliveryInput/v1` and
  threading them through `run_tech_lead_stage` / `TECH_LEAD_SYSTEM_PROMPT`;
- removing silent `answered_ids` filtering and keeping holds when answers are
  missing, blank, untargeted, or wrong-stage (while invalidating stale holds if
  the underlying base input changes);
- enforcing closed clarification top-level keys, deduplication, contradiction /
  requirement-drop / override checks before any LLM call;
- recording redacted decision provenance in `decision_references` and
  `source.input_digests.owner_decisions` (only when decisions apply) without
  mutating `supplied_requirements`;
- enforcing `role in ("qa", "review")` on `integration_checks` and
  `release_checks` in `validate_delivery_plan` (repairable inside Stage 3
  instead of failing post-call during plan compilation).

### Installed-wheel live results (wheel `2150faff...`)

| Qualification | Case | Calls | Reused | Executed | Replay | Grader / Check | Effective plan digest |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Qual A (3-input oracle) | `review244` | 4 | `[]` | `product, architect, tech_lead` | `0` calls, `replayed`, empty cwd | 14/14 PASS | `9bfe931b1b7672787970037a866c5c63aa96e7d6f4244ad1ae8cd34f35d8f499` |
| Qual A (3-input oracle) | `audit_export` | 3 | `[]` | `product, architect, tech_lead` | `0` calls, `replayed`, empty cwd | 14/14 PASS | `59977d79134ae77f0103ad7f56328aec4db3c4315815537c6f55136471bf7d99` |
| Qual A (3-input oracle) | `notes` | 3 | `[]` | `product, architect, tech_lead` | `0` calls, `replayed`, empty cwd | 14/14 PASS | `a566963329fa915c586eeff332d85c86c8ecc92cd531fccc92f20371863547ef` |
| Qual B (Tech Lead clarification replan) | `audit_export` (`TL-QUAL-1`) | 1 | `product, architect` | `tech_lead` | `0` calls, `replayed`, empty cwd | 14/14 PASS; `src/audit/verifier_checks.py` added | `342ce8b0acd8acfad3dd4dec046efb45b0bd495fe487d223e8b5b2e66234a0a6` |
| Qual C (Tech Lead P-Stack method) | `review244` (`pstack.principle-prove-it-works` v`0.15.49`) | 4 | `[]` | `product, architect, tech_lead` | `0` calls, `replayed`, empty cwd | PM/Arch `[]`; TL `selected`+`observed` (`3d6c482e...`) | `caa9d9e867a1cc103780d5e281b71680c6e9b93488fe0a0b91c9eddf06e2be15` |

Qual B digest verification:
- `product` and `architect` `input_digest` and `artifact_sha256` remained
  identical across V1 and V2.
- `tech_lead` `input_digest` changed from
  `28b0a61ee128c9ef81b970257f0f494c91c0d8ff7e57d2e295494c16424627a0` to
  `b60b2e295ba89323ad0eacff21ffac4bbbb36e29291ad8b18ef5baad399ba7da`;
  `artifact_sha256` changed from
  `d79161f6a2c8509fe44e211dbc3a00beeda878d2ffe08671f0b47230989f39bf` to
  `68ea82dc81219179f0885dcf6aafa1f3e0cf9e4dc9e8bb7782878e868a8872cb`.
- `decision_references` recorded `DEC-tech_lead-TL-QUAL-1`
  (`kind: "owner_clarification"`, `owner: "compliance-owner"`,
  `scope: "tech_lead"`,
  `authority_ref: "clarification:tech_lead:TL-QUAL-1:be16907af648c73c"`) with
  `source.input_digests.owner_decisions: 5db23ac8464b3e642dfad28baa20e4c232d93dc9e02421787baedb3eaac50234`
  and no raw answer text. `supplied_requirements` remained verbatim unchanged;
  `delivery_authorized: false`.
- Installed-CLI negative hold controls against a held Tech Lead draft (`CF-1`):
  - missing clarifications → exit `3`, `calls_made: 0`, `plan: null`,
    `["needs_owner_clarification"]`;
  - untargeted clarification (`OTHER-99`) → exit `3`, `calls_made: 0`,
    `plan: null`, `["needs_owner_clarification", "untargeted_clarification"]`.
- Qual A `notes` first attempt emitted a `review` profile for
  `release_checks[0]` and was refused by `OB-release` capability validation;
  retry passed 14/14 in 3 calls. Qual C `audit_export` hit stochastic model
  validation refusals (`fabricated_evidence_refused` / missing `write_paths` on
  `S0`); `review244` passed in 4 calls with `pstack.principle-prove-it-works`
  (`content_sha256: 3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25`)
  observed on `tech_lead` only while `product` and `architect` remained empty.
- Privacy scope note: custom-source local input projection is tested, not a
  universal qualification of `#121` across all security-sensitive contexts
  (Daybreak workflow remains authoritative for sanitizer qualification).
