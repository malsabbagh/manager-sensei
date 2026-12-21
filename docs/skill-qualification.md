# Pinned Sensei Skills and `pstack` Method Qualification (Slice 8)

Specification and reviewed decision record for [Manager #22](https://github.com/malsabbagh/manager-sensei/issues/22)
(part of [Manager #6](https://github.com/malsabbagh/manager-sensei/issues/6)).

Method qualification is kept separate from runtime extraction ([Manager #12](https://github.com/malsabbagh/manager-sensei/issues/12))
and follows the pre-dispatch admission discipline in [Manager #17](https://github.com/malsabbagh/manager-sensei/issues/17).
All qualified methods remain **passive and opt-in**. A manifest, admission
result, or decision record **never activates a method or grants authority by itself**.

## Invariants

- Canonical JSON: `json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")`
- Digests: lowercase 64-hex SHA-256 over canonical JSON or raw upstream bytes
- `activated: false`
- `grants_authority: false`
- `delivery_authorized: false`
- `publication: null`
- `fabricated_passes: 0`
- Stdlib-only implementation (`manager_sensei/skill_qualification.py`), zero peer package imports

## 1. Closed Manifest Schema (`sensei.manager.skill-manifest/1.0`)

Every candidate method declares exact closed fields:

| Field | Contract |
|---|---|
| `schema` | `"sensei.manager.skill-manifest/1.0"` |
| `skill_id`, `version` | Valid identifier and version string |
| `source` | `{repository, commit, path, git_blob_sha, ref_type}` — HTTPS URL or `owner/repo` slug without credentials, 40/64-hex commit SHA, safe relative POSIX path |
| `content_sha256` | Lowercase 64-hex SHA-256 of unmodified upstream/source content bytes |
| `adaptation_sha256` | Canonical SHA-256 of `adaptations` (recomputed and verified by `validate_manifest`) |
| `license_review` | `{spdx, license_path, license_sha256, redistribution, attribution_required, reviewed_at, reviewer, notes}` |
| `comparison_pin` | Exact pinned `pstack 0.15.49` reference record (`newer_pin_review_required: true`) |
| `dependencies` | Full transitive closure: `{skill_id, version, content_sha256, adaptation_sha256, required, transitive, introduced_by}` — no self-dependencies, duplicates, or unreachable transitive nodes |
| `supported_roles` | Non-empty sorted unique subset of `manager`, `code`, `review`, `qa` |
| `input_schema`, `output_schema` | `{schema_id, version, digest}` |
| `capabilities` | Sorted unique capability identifiers |
| `effect_categories` | Sorted unique subset of safe, controlled, and forbidden effect categories |
| `trust_profile` | `{mode, auto_activate, grants_authority, delivery_authorized, publication, network_access, data_classification, modifies_verification_recipe}` |
| `expected_evidence` | Non-empty sorted unique evidence artifact identifiers |
| `adaptations` | Separate harness-specific records with `preserves_upstream_content: true` and patch digest |
| `pin_change_review` | `null` or `sensei.manager.pin-change-review/1.0` (required when adopting a `pstack` pin other than `0.15.49`) |
| `verification_recipe_review` | `null` or `sensei.manager.verification-recipe-review/1.0` (required for any verification recipe edit) |

## 2. Admission Evaluation (`sensei.manager.skill-admission/1.0`)

`evaluate_admission(...)` performs deterministic pre-dispatch evaluation:

- **Structural errors** (unknown keys, duplicate JSON keys, non-finite numbers, invalid digests, unsafe or host-local paths, broken dependency closure structure, adaptation digest mismatch) fail closed with `Refusal`.
- **Unsatisfied admission requirements** return `decision: "blocked"`, `blocked_pre_dispatch: true`, `dispatch_allowed: false` with structured sorted `reasons`:
  - Unsupported role (`unsupported_role`)
  - Unsupported capability (`unsupported_capability`)
  - Forbidden or unpermitted effect category (`forbidden_effect`)
  - Denied/incompatible redistribution (`redistribution_denied`)
  - Invalid trust profile or auto-activation / authority / delivery flags
  - Unreviewed or unapproved newer `pstack` pin (`pin_change_review_required` / `pin_change_review_unapproved`)
  - Missing required direct or transitive method (`missing_required_method`)
  - Changed direct, transitive, or optional dependency version/content/adaptation digest (`changed_dependency`)
  - Undeclared required transitive dependency (`undeclared_transitive_dependency`)
  - Cyclic dependency graph (`dependency_cycle`)
  - Non-escalation violation (`non_escalation_violation`)
  - Verification recipe change without approved normal Code review before oracle freeze (`verification_recipe_review_required` / `verification_recipe_review_not_approved` / `oracle_already_frozen`)
- **Omitted optional methods** (declared optional dependencies or caller-requested optional methods that are unavailable) do **not** block dispatch and are explicitly listed in `effective_context.omitted_optional_methods` with their expected version, digests, and omission reason. A mutated optional dependency **is** blocked pre-dispatch so pin integrity cannot silently drift.

## 3. Non-Escalation Enforcement

`check_non_escalation(...)` verifies that method text, claimed policy overrides, and manifest metadata cannot:

1. Select or switch a provider (`select_provider`)
2. Select or switch an account (`select_account`)
3. Impose an upstream model default (`impose_model_default`) — e.g., upstream `pstack` model names such as `claude-opus-5-5-xhigh-fast`, `claude-fable-5-2-high`, `gemini-4-neon-xhigh`, or `~/.cursor/rules/pstack-models.mdc`
4. Change acceptance criteria or waive checks (`change_acceptance`)
5. Change budgets, retries, timeouts, or token/cost caps (`change_budget`)
6. Write to a verifier's subject (`write_verifier_subject`)
7. Delegate authority or spawn privileged/cloud subagents (`delegate_authority`) — e.g., `subagent_type: "poteto-agent"`, `environment: "cloud"`
8. Merge, force-push, approve PRs, publish packages, or deploy (`merge_or_deploy`)

Changes to verification recipes (`modify_verification_recipe` or `modifies_verification_recipe: true`) are blocked unless policy explicitly allows them **and** a `sensei.manager.verification-recipe-review/1.0` record proves `reviewer_role == "code"`, `normal_code_review == true`, `status == "approved"`, `applied_before_oracle_freeze == true`, and `oracle_frozen_at_review == false`.

## 4. Pinned `pstack 0.15.49` Provenance and License Review

| Field | Value |
|---|---|
| Repository | `https://github.com/cursor/plugins` |
| Version | `0.15.49` |
| Exact Commit | `4d5593ed7f5d978ab643800443aad3d8c131d289` (2026-11-29) |
| Reference Manifest | `pstack/.cursor-plugin/plugin.json` (`git_blob_sha`: `b90ec869714cc91c5a76696d7b675aa04a5d6022`, `sha256`: `dc4301b77a7e4020c8ba0179fb1fe7f6b065f2482b8f8aafd03a57ef9274926d`) |
| Alternate Manifest | `pstack/plugin.json` (`git_blob_sha`: `cab24a3db9672fc65fd4ebd49b323bbfd54ca84b`, `sha256`: `17dbbf3dcda034e43121cc48e55399b5baf02e0e84290ab06f0e4b797e17979d`) |
| License File | `pstack/LICENSE` (`git_blob_sha`: `6b5400237fdf6545be0b8fae370d6f2fcff8fb25`, `sha256`: `bc957ca6bee02792566a1a028d105e02e247c6e77cf057061674273da77b200e`) |
| License / Notice | **MIT License**, `Copyright (c) 2026 Lauren Tan` — redistribution `permitted_with_notice`; preserve copyright and permission notice |
| Newer Pin Policy | Any commit differing from `4d5593ed7f5d978ab643800443aad3d8c131d289` requires an approved `sensei.manager.pin-change-review/1.0` record before adoption |

Note: At the time of this review, `cursor/plugins` has newer commits affecting `pstack/` after `4d5593ed7f5d978ab643800443aad3d8c131d289`. Those newer commits are **not** adopted here; they remain comparison targets pending explicit diff and policy review.

## 5. Reviewed Adoption, Deferral, and Rejection Decisions

All records carry `activated: false`, `grants_authority: false`, `delivery_authorized: false`, and `publication: null`. Digests are generated deterministically by `build_reviewed_catalog_decisions()` in `manager_sensei/skill_qualification.py`.

| Skill ID | Decision | Roles | Content SHA-256 | Manifest SHA-256 | Qualification SHA-256 | Decision SHA-256 | Rationale |
|---|---|---|---|---|---|---|---|
| `pstack.principle-prove-it-works` | `adopted_passive_opt_in` | `code, qa, review` | `3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25` | `74a67681bbab8cf382fd07718fe7b8c5f3250d5a666b15575f3b26dea6f8fc9f` | `74fa002f5424243ba31c8a6ecbb1a9fcbf37278b65031ce7e2fcb5894df83381` | `5f8a05cd356e9532e5ba0c07175f7a9c445a16c8c0fdaf2f4906bdf1a29b552e` | Narrow passive verification discipline; MIT licensed; zero authority or model overrides. |
| `pstack.principle-test-behavior-not-implementation` | `adopted_passive_opt_in` | `code, qa` | `42afc1a2c7176363b6410cfde06a9fd3e96f5022ba86bdb8de4838ad65c2442d` | `22caa2548c9726df13e56fa7f6ab96e35339110a54ee50230d817158258d880d` | `b3f0e517cecfcceaae2b7441855d732a0514dc010dd41b4b6aca49703810b87c` | `4ea9a56a2839e01465ddca12077e34c127a867b8fb9890d73ec8ecb31e8bbbcf` | Narrow passive behavioral testing discipline; MIT licensed; zero escalation surface. |
| `pstack.tdd` | `adopted_passive_opt_in` | `code` | `eeb868e2dfebee528d730a67d7b17498fac4bb85dec2e38bc5c5176aca4d5d2f` | `f526ea188bb024eef6c9b066239549f4bc144f67269ea77e027504e6451a818e` | `e37069f6713f51325f887b76be9b9ba744bb24a46726dc323f10c6ea4447ab9a` | `d302fbf74a8cc3b1784b7c75901636354e4b20ff268e9a0896c8d0fb83b4445b` | Narrow passive red-green workflow scoped to approved Code write paths. |
| `pstack.blast-radius` | `deferred` | `code, review` | `4248d03e22365207d2e5f90c9542720f80a88a6b42fd542ef88dde3cf9f9223f` | `38f34ba93c42566892b0479834ada5984dcf6fe8e90a9a6f1f3eec4544ba0139` | `929d32862fb15556c8145241c008ca60344d7427704a24eee6e3746ffa9bd0f1` | `168b495290af17289e88d92284fda9d9de1f0e6631ba50fa8984f39ec7327100` | Upstream line 38 suggests multi-model `arena` fan-out; defer pending stripped adaptation. |
| `pstack.create-verification-skill` | `deferred` | `qa` | `d353973547bf8ad8977eca645f4cd4feaed0d32f4b43d1448f906b0a76c4d694` | `f61dcc3eed33afd36b2b572816bfacfeb02e20b6169c81ffa41471ac9e9e2467` | `928ce8a697c6d9077789f5be534c0d4d547eae2b08911fe76933a1812bbd4205` | `15920f283c8d27e1ee73a05e0a816c42119d4904312adf1e615cfbbe87487ef5` | Generates verification recipes; requires normal Code review before oracle freeze. |
| `pstack.maintain-verification-skill` | `deferred` | `qa` | `515c0eaa054b3f6be1b1fb06f2c2f173c80fddb58bbcac57576f89c479bc68e8` | `23ad59f014703fc6e241a6d03f48ddedd1ed4d6c896269b85a2ee17bfd839263` | `28e6a9757908aa374ecd7c038761e7cea71fc64e08adfa5ac407e99a80a8ffaa` | `ced279cd3ab1f9a5cff541abdbbf5ba5a45e8322fc5fe2fede8667ea7156d8d1` | Spawns parallel subagents and edits verification recipes; conflicts with single-writer and pre-oracle review rules. |
| `pstack.poteto-mode` | `deferred` | `manager` | `7aa026dc1fad7db0ea1ff39171e6b768ee99d03a7f46d0b9cd38973511251d81` | `62483baf73f4c1030b7537689996a72d4efa73f8282787c43ce8b2db1fd9297b` | `5e67cb40d631c0acd1dbe3587ad9d236698a8f5040f82716acabb575460552f4` | `19c0d3a9e1f31620e12771ba7ab8e5757bd09c167bcefe2b8b5bc8a8cc7aac61` | Contains hardcoded upstream model defaults and `poteto-agent` subagent directives. |
| `pstack.swarm` | `deferred` | `manager` | `8558089df5320e4ddf61126ca3d638404341584c8307dd6d20f8984e5ae3bbd1` | `9878a9ebe8f9627f57374ed1a325339fba9ca4fa167fb7b0a8160eaf1bf68f23` | `9e46b3c2fd8940c048ff5f356aa4550e7967dbfdda3dc9d2acc4826d8d27e6ab` | `2ed0d10752398c59f5c70561732763c99f11fd9cfc66ee48586d7e807915d45e` | Reads `~/.cursor/rules/pstack-models.mdc` model defaults and spawns cloud workers. |
| `pstack.setup-pstack` | `rejected` | `manager` | `9347e6a17d41c92fd9d57e689c63d81defbd63df18dbcd5e9858ab03de5994ea` | `0cbcd12d386020ecb750bf79bba3efeb4b12e9e623253085fa2f033c55825276` | `cf7eb5ea080e98763902f220a3fa6c671d7c7192431d222c96500da2f1c5171a` | `09546fc60d1ecb643c1002359d33b811b9e7edc2da160dfa586b88fdfefcf353` | Writes an always-applied rule overriding model selection and reasoning budgets. |
| `pstack.arena` | `deferred` | `code` | `24366948a9546dcb7dfc15a5cf7a4571edd917a8c1efef060b458a0fad608053` | `85fdd74900deee279032f4da9ddee3eaab963efbbd79833250b9fda5c230772c` | `603407f1199a6f34b5795b2f89e1a14670264ea75acb5c2c79bbe886edc9aa0b` | `43b36136687623d3b50979d7e92fceeff051088dc88ccaad1f100060552cf8ec` | Parallel multi-candidate model fan-out exceeds the single-submission budget envelope. |

## 6. Verification and Separation from Shared Helpers

Run locally:

```bash
python3 -m unittest tests/test_skill_qualification.py -v
git diff --check
```

Cross-product role examples coordinate with [Code #73](https://github.com/malsabbagh/code-sensei/issues/73),
[QA #5](https://github.com/malsabbagh/qa-sensei/issues/5), and
[Review #679](https://github.com/malsabbagh/review-sensei/issues/679). Shared
executable helpers remain conditional on two proven consumers under
[Manager #12](https://github.com/malsabbagh/manager-sensei/issues/12).
