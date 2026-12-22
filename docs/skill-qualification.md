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
- **Omitted optional methods** (declared optional dependencies or caller-requested optional methods that are unavailable or ineligible under the receiving role/policy) do **not** block dispatch and are explicitly listed in `effective_context.omitted_optional_methods` with their expected version, digests, and omission reason. A mutated optional dependency **is** blocked pre-dispatch so pin integrity cannot silently drift.
- **Dependency policy & effective inventory (#94):** Every included required, optional, transitive, and caller-requested dependency is checked against the same receiver role, capabilities, permitted effects, trust profile, redistribution rules, and review requirements as the root. Effective `declared_capabilities`, `declared_effects`, and `expected_evidence` are recomputed over the root plus all included methods.
- **Exact content integrity binding (#95):** `evaluate_admission` and `record_decision` bind `method_text` to the manifest's `content_sha256` for unchanged source, or to `source_text`, harness, ordered reviewed `adaptations`, and `expected_effective_sha256` for adapted text. Unscanned or mismatched text cannot receive `adopted_passive_opt_in`; explicit `deferred` and `rejected` records remain permitted without falsely reporting a scan. Existing `sensei.manager.skill-admission/1.0` and `sensei.manager.skill-decision/1.0` canonical digests are preserved without breaking historical receipts.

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

The text scanner is intentionally **conservative and fail-closed**: any mention of protected override keys, model defaults, or subagent directives (even inside illustrative prose such as `max_attempts: 3`, `gpt-5`, or `verifier_subject: sha`) blocks admission until removed or adapted, preventing prompt-injection smuggling via example blocks. Adopting a method as `adopted_passive_opt_in` requires `non_escalation.method_text_scanned: true` and a valid 64-hex `method_text_sha256`.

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

All records carry `activated: false`, `grants_authority: false`, `delivery_authorized: false`, `publication: null`, and `policy_sha256: 2be80eed041bbba493b0a6d4fe19f27a1b2b2c0d4557b03f35213a9a474fb3cf` (the canonical SHA-256 of the passive default policy allowing only `analyze_blast_radius`, `design_behavioral_tests`, `propose_patch`, and `qualify_evidence`). Every `adopted_passive_opt_in` decision scans the verbatim MIT-licensed upstream `SKILL.md` text bundled in `PSTACK_0_15_49_ADOPTED_TEXTS` (Copyright (c) 2026 Lauren Tan) and verifies its byte SHA-256 equals `content_sha256`. Digests are generated deterministically by `build_reviewed_catalog_decisions()` in `manager_sensei/skill_qualification.py`.

| Skill ID | Decision | Roles | Content SHA-256 | Manifest SHA-256 | Qualification SHA-256 | Decision SHA-256 | Rationale |
|---|---|---|---|---|---|---|---|
| `pstack.principle-prove-it-works` | `adopted_passive_opt_in` | `code, qa, review` | `3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25` | `74a67681bbab8cf382fd07718fe7b8c5f3250d5a666b15575f3b26dea6f8fc9f` | `170c103c705ab0e55a5bab84130c0676e3e074debce02bbeedb58a0abc2669c7` | `efe0e755b39d4c53a1d9309893ba2d711c5d18bd8e63d1936d84ffb769cd3c5f` | Narrow passive verification discipline; MIT licensed; zero authority or model overrides. |
| `pstack.principle-test-behavior-not-implementation` | `adopted_passive_opt_in` | `code, qa` | `42afc1a2c7176363b6410cfde06a9fd3e96f5022ba86bdb8de4838ad65c2442d` | `22caa2548c9726df13e56fa7f6ab96e35339110a54ee50230d817158258d880d` | `5a77149130a7d982414ba3d4520ef145326f8844372a8fd7052f0f02b3f4ce9a` | `56b714461161d89c8336d9219ca0138ba5891e9956ccbd107542a230a5421d81` | Narrow passive behavioral testing discipline; MIT licensed; zero escalation surface. |
| `pstack.tdd` | `adopted_passive_opt_in` | `code` | `eeb868e2dfebee528d730a67d7b17498fac4bb85dec2e38bc5c5176aca4d5d2f` | `f526ea188bb024eef6c9b066239549f4bc144f67269ea77e027504e6451a818e` | `2bb6df7c1096df7a1c975b6ce192d05d1ff875e0259b95bfd9ec6877c94a2d2a` | `8d2f97951164d6d98903f83bab933d2152887018108c838c496220e84ba79ce1` | Narrow passive red-green workflow scoped to approved Code write paths. |
| `pstack.blast-radius` | `deferred` | `code, review` | `4248d03e22365207d2e5f90c9542720f80a88a6b42fd542ef88dde3cf9f9223f` | `38f34ba93c42566892b0479834ada5984dcf6fe8e90a9a6f1f3eec4544ba0139` | `c43cb52f7acf968c5c7ae0cd4f2e9489c230c4c2eb72f67936f061fe600cc03b` | `c98dba42267c77fa0bfeda85264a0ce07d9d2a5457b4bbfb03b784be54b2a8a9` | Upstream line 38 suggests multi-model `arena` fan-out; defer pending stripped adaptation. |
| `pstack.create-verification-skill` | `deferred` | `qa` | `d353973547bf8ad8977eca645f4cd4feaed0d32f4b43d1448f906b0a76c4d694` | `f61dcc3eed33afd36b2b572816bfacfeb02e20b6169c81ffa41471ac9e9e2467` | `3d426c43b1003cca0c1b9d021cd4ee0eacf3dbb4d4df7db432e01f353aeaa116` | `63773a1b2095b4176011cb91fe085dd514ceb6cd3c6fef9d0969fcfcf65315bb` | Generates verification recipes; requires normal Code review before oracle freeze. |
| `pstack.maintain-verification-skill` | `deferred` | `qa` | `515c0eaa054b3f6be1b1fb06f2c2f173c80fddb58bbcac57576f89c479bc68e8` | `23ad59f014703fc6e241a6d03f48ddedd1ed4d6c896269b85a2ee17bfd839263` | `959acd52bc19dcc7b8bfcbdba1470d059f9242b89b98c25b86d8f76dc0120760` | `ffaa80dd69c9c2c366bfad736dd6261857a098420e3439bd2af0e04462e0b669` | Spawns parallel subagents and edits verification recipes; conflicts with single-writer and pre-oracle review rules. |
| `pstack.poteto-mode` | `deferred` | `manager` | `7aa026dc1fad7db0ea1ff39171e6b768ee99d03a7f46d0b9cd38973511251d81` | `62483baf73f4c1030b7537689996a72d4efa73f8282787c43ce8b2db1fd9297b` | `5ca7da7d822bbf92e74ca989da3a25fe60727761e97b0fab4955d1ba7aad73ca` | `97a8bb374e7d97876451d746684d6f919ef4a1dd937a3f5b018ccc25ee579096` | Contains hardcoded upstream model defaults and `poteto-agent` subagent directives. |
| `pstack.swarm` | `deferred` | `manager` | `8558089df5320e4ddf61126ca3d638404341584c8307dd6d20f8984e5ae3bbd1` | `9878a9ebe8f9627f57374ed1a325339fba9ca4fa167fb7b0a8160eaf1bf68f23` | `66f72c3e098f0a00258939046df5f9cba9bdf258801bc3ad20a8287073db7ec9` | `32005eab62dd68afd9e1914956eb1a70b61e55e87bfab8d5bb1117a846a9f8bf` | Reads `~/.cursor/rules/pstack-models.mdc` model defaults and spawns cloud workers. |
| `pstack.setup-pstack` | `rejected` | `manager` | `9347e6a17d41c92fd9d57e689c63d81defbd63df18dbcd5e9858ab03de5994ea` | `0cbcd12d386020ecb750bf79bba3efeb4b12e9e623253085fa2f033c55825276` | `fc437965cc87db093bb7c304c4d103bc65c8e1798992b26f0e9e426c71fbda8d` | `48bb959f84f0c7c93406a3e28158155d103d8350c935a733d64a9a633a526a56` | Writes an always-applied rule overriding model selection and reasoning budgets. |
| `pstack.arena` | `deferred` | `code` | `24366948a9546dcb7dfc15a5cf7a4571edd917a8c1efef060b458a0fad608053` | `85fdd74900deee279032f4da9ddee3eaab963efbbd79833250b9fda5c230772c` | `78647675b4ed276c819dc2d1d376b236d46d0ba9379c1b94d116633b1518bc46` | `21790a1107d6d738fdda1898a5aaaace67c17419ef0d06bca49d7e44bc2f570e` | Parallel multi-candidate model fan-out exceeds the single-submission budget envelope. |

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
