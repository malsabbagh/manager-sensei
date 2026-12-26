# Native Four-CLI Delivery Acceptance (Round 2)

This record documents the redacted live acceptance evidence for running the
four independently installed Sensei CLIs end-to-end against real
`malsabbagh/manager-sensei` backlog tasks without harness-generated receipt
substitutes. All delivery decisions remain `delivery_authorized: false`; no
package release, deployment, or merge approval is implied.

## Pinned Installed CLIs

Each CLI was built as a wheel from its exact source commit and installed into
an isolated Python 3.14 virtual environment (`darwin/arm64`):

| Product | Wheel | Source Commit | Wheel SHA-256 |
| --- | --- | --- | --- |
| `manager-sensei` | `manager_sensei-0.1.0a1-py3-none-any.whl` | `bf444d22dac74f83a34a508fdc402a7f556b340e` (post-rebase base) | `e68bfb4f21d36570f41664f56963dc4f781ba33d62dd7d56c3a3e5c72cb386a9` |
| `code-sensei` | `code_sensei-0.1.0a1-py3-none-any.whl` | `f4319e7e332a2cabc41ab536eb7187065f48743c` | `b3c9cd776dc133a0affc0d1e97315b0007d84a5963136340c8a51b02f5bd4ee9` |
| `qa-sensei` | `qa_sensei-0.1.0a2-py3-none-any.whl` | `60b5f0c2ea7472ed5a7d6ff82d26ba133d1c3696` | `b388e9781e8a6085f56793c504041a0cac769f3018aca5ac827e3a99688c37ba` |
| `review-sensei` | `review_sensei-0.9.11-py3-none-any.whl` | `b4022ccec490b02c5121a54494347cf75bc074f6` | `7b25b8428f200cc89461fe7680043f0b1e87965a1bb21b80971d77177bbfd6ab` |

## Real-Schema Adapter Fixes

Live execution surfaced two producer-shape mismatches that were fixed in
`manager_sensei/native_receipt_adapters.py` without relaxing fail-closed checks:

1. **QA-Sensei v2 export shape:** `import_native_qa_export` now parses
   `report_doc["criteria"]` (`{criterion_id, result}`), fails closed on
   conflicting criterion statuses (`criteria_status_conflict:<cid>`), accepts
   an external 64-hex `expected_export_sha256` pin when bound to
   `verify_export_result["export_sha256"]` (no self-hash fallback), reads
   `observed_artifact_sha256`, and binds source identity from
   `build_receipt_doc` only when `export_doc["lineage_verified"] is True`,
   `build_receipt_doc["schema"] == "sensei.code.build-receipt/1.0"`, and both
   64-hex `output_sha256` and `observed_artifact_sha256` match.
2. **Code-Sensei `f4319e7e` receipt/handoff shape:**
   `import_native_code_receipt` now reads `git_inventory.touched_paths` (plus
   `old_path`/`new_path` rename entries) and
   `working_inventory.untracked_product_files`, and extracts subject fields from
   `subject` (`repository_id`/`repo`, `base_commit`/`base`, `commit`/`head`,
   `tree`, `diff_sha256`) alongside the existing `candidate` shape.

Regression tests are in `tests/test_native_receipt_adapters.py` (`14/14` pass).

## Case 1 — `manager-sensei initiative adapters --json` (Passed)

Disposable clone of `malsabbagh/manager-sensei` at base commit
`6675cbba6ca5f0cc251e59eecd638ab139d38cd6` (tree
`f10331d225f485a7d161cda5c669aee3042189ad`).

### 1. Manager planning, clarification replan, replay, and admission

- **Initial live 3-persona run:** `3` calls, `valid: true`,
  `effective_plan_digest: e38aa6daaf20159b5cc737eb198a21892677109b5deb5bf15210a88859090d32`,
  `delivery_authorized: false`.
  - `product`: requested `deepseek-v4.1-flash:1214-cloud`, observed `deepseek-v4.1-flash:1214` (`1` call, cost `unknown`).
  - `architect`: requested `glm-5.2:cloud`, observed `glm-5.2` (`1` call, cost `unknown`).
  - `tech_lead`: requested `deepseek-v4-pro:cloud`, observed `deepseek-v4-pro` (`1` call, cost `unknown`).
- **Targeted clarification replan:** `1` call (`reused_stages: ["product", "architect"]`,
  `executed_stages: ["tech_lead"]`),
  `effective_plan_digest: 87fdf131080863fa338e4beaac2c7d59aae80fba175bf3f0865c5f229aaee17d`,
  `delivery_authorized: false`.
- **Zero-call replay:** `status: "replayed"`, `calls_made: 0`,
  `digest_matches: true`.
- **Journal admission:** `ok: true`, `seq: 1`.

### 2. Pre-candidate QA v2 oracle freeze

- Frozen before implementation on `manager-sensei initiative adapters --json`
  using clean `argv` execution (no shell).
- `oracle_sha256: 0e0b767bc63757f9fa54f86267fce3cd4fa1e03cb9dd367ad92ae1072214c213`
  (design digest `7a8fd23edd0914a67d2026f9ad148fba692cf327e7d4f802620b16d305d3f618`).

### 3. Native CodeSensei staged execution (`claude-code`)

- `run_id: 3529adc5-58b8-4842-8eb0-ff1df962d2ba`, `status: "verified_pass"`,
  `verified_pass: true`, `total_model_calls: 3`, `repairs_performed: 0`.
- Observed route: `claude-code` / `claude-cli` / `claude-sonnet-5`:
  - `ImplementationPlanner`: `1` call, `$0.16977115`
  - `Coder`: `1` call, `$0.5439698`
  - `SelfReviewer`: `1` call, `$0.0827058`
  - Total reported cost: `$0.79644675`
- Candidate commit: `22e9be1d2d12840fd6376438fb7eaf9b09e60deb`
  (tree `7c95ecbf6a1151d40ea08fa8a97cc6f0baaa1b26`,
  `diff_sha256: 5697c49c701d9384251bd683a1ec16e7e10a9377230681ab59b2cb0811e36230`).
- `integrity_receipt` digest:
  `54822c75f179a1d28e9f853b3be03779cb38c20ccf962597f4f1f8b8f18fd045`.
- `handoff` digest:
  `3e3f260f1d8687828144748dff07aacbf1313f9bdf18ca082455d45c5bd6be03`
  (outer run `handoff_digest`:
  `bbe8383c660a6a5fbccaf69bb0643a99fdf9462a10094627891f6df42782a8e8`).
- Zero-call replay: `replayed: true`, `new_model_calls: 0`.
- `import_native_code_receipt` outcome: `passed` (`reasons: []`).

### 4. Independent ReviewSensei `0.9.11`

- **`cloud-ollama` / `deepseek-v4.1-flash:1214-cloud` (cost `unknown`):**
  `exit_code: 0`, `verdict: "approved"`, `outcome: "passed"`,
  `coverage_complete: true`, `covered_paths: ["manager_sensei/initiative_cli.py"]`,
  `covered_hunks: 4`, `unresolved_blocking: 0`, `reasons: []`.
- **`local-ollama` / `qwen2.5-coder:14b` (cost `unknown`):**
  `exit_code: 0`, `coverage_complete: true`, `covered_hunks: 4`,
  `verdict: "changes_requested"`, `outcome: "failed"`, `unresolved_blocking: 1`
  (false-positive blocking comment claiming public schema ID strings were
  sensitive secrets). Retained honestly as the real `unapproved_review`
  negative control input.

### 5. Independent QA-Sensei `0.1.0a2` v2 `installed-package/1` matrix

All four wheels were built offline from their respective worktrees with
`build-receipt.json` `platform: "darwin/arm64"` matching `report.artifact.os_arch`.
Every export passed `qa-sensei verify-export --format 2` (`verify_ok: true`,
`cleanup_status: "clean"`, `lineage_status: "verified"`, `artifact_match: true`).
Distinct build receipts were used for `pre_merge` (`br-B-b842efd7ae91`) and
`landed` (`br-B_landed-bc8048fec349`).

| Case | Stage | Wheel SHA-256 | Export SHA-256 | Verdict | Lineage | `verify-export` |
| --- | --- | --- | --- | --- | --- | --- |
| `O` | `baseline` | `425877a07b14d2fe01765f79c03cf8c6364434ce1bbb27485a9d20d2580fed55` | `4cba2836d8dc11f0f9886be7165985a1246d5348ba0f2295f4417b1424dbe3a6` | `failed` | `verified` | `true` |
| `B` | `pre_merge` | `b842efd7ae91742fdd6fc8985d6b7b867def7a5e5b124124e2d1f9573abf9fc7` | `101d35f2d801e6027168aea7a63f0187ee0b49b3f543a22801a074c747809f6a` | `passed` | `verified` | `true` |
| `B_bad` | `pre_merge` | `f042141ab42f2600558cf20a232ada91eaeb45bd2e2698d5f90efc613491de59` | `5690e10d248864a6f15b41de48938bf1452ea7f7b8a52530b523dc8553799c33` | `failed` | `verified` | `true` |
| `B_landed` | `landed` | `bc8048fec349873f7ae6086fa7adc26023ac137021810bd114b8852236d8ac73` | `841a6884620ef31da68110c7e47e5ad8c57603fb9d253a898213729093bffc3e` | `passed` | `verified` | `true` |

Note: `source_qualified` was `false` on the QA exports because the test
`subject.json` declared `source_qualified: false` (no external CI attestation).

### 6. Manager `#120` strict native delivery ledger & negative controls

- Positive join (`require_native_evidence: true`): `positive_decision: "passed"`,
  `positive_criterion_status: "verified"`, `positive_blockers: []`,
  `delivery_authorized: false`,
  `ledger_sha256: 478826e84d232e40c950c1c00622764e1d5ae9af288da02ce2642d00bd6f8efa`.
- Replay check: `replay_identical_ledger_sha256: true`.
- Negative controls (`8/8` blocked with specific reasons):

| Negative Control | Criterion Status | Blocked | Primary Reasons |
| --- | --- | --- | --- |
| `missing_qa` | `held` | `true` | `missing_evidence:OBL-QA-S1` |
| `stale_swapped_commit_tree` | `verified` | `true` | `ledger_cross_receipt_commit_mismatch:S1\|pre-release`, `ledger_cross_receipt_tree_mismatch:S1\|pre-release` |
| `omitted_required_behavior` | `failed` | `true` | `ledger_behavioral_check_failed:OBL-QA-S1:C-adapters-schema`, `ledger_qa_verdict_not_passed:OBL-QA-S1`, `ledger_qa_export_digest_mismatch:OBL-QA-S1` |
| `wrong_receipt` | `held` | `true` | `ledger_qa_export_digest_mismatch:OBL-QA-S1` |
| `false_producer_claim` | `held` | `true` | `ledger_unverifiable_producer:OBL-QA-S1` |
| `missing_review_verdict` | `held` | `true` | `ledger_missing_native_review_verdict:OBL-REV-S1` |
| `missing_coverage` | `held` | `true` | `ledger_missing_native_review_coverage:OBL-REV-S1` |
| `unapproved_review` | `held` | `true` | `ledger_unapproved_native_review:OBL-REV-S1` |

## Case 2 — `capabilities --native-adapters` (Authentic Hold)

A companion run targeting `manager_sensei/cli.py`
(`run_id: f4f21149-cdc2-4e1a-b393-1fe9d3172113`, candidate
`52137db72ce597d372804586b0e0d8236bb2b627`, tree
`4a245fa3605b59706f4daece2294e6810d874d47`,
`diff_sha256: 65684c207f804882da294eef8473ddc3c74b054185079ae15f6b0ad4a0692821`)
was honestly held by `code-sensei`'s own `SelfReviewer`
(`status: "held"`, `verified_pass: false`, `reason: "repair_exhausted"`,
`total_model_calls: 5`, `attempts: 2`, `repairs_performed: 1`).

Root cause identified in `code-sensei` `f4319e7e` `src/code_sensei/process.py:282`:
`redact()` runs `re.sub(rb"(?:sk-[A-Za-z0-9_-]{8,}|...)", b"[REDACTED]", ...)`
without a word boundary, corrupting `--task-revision` into `--ta[REDACTED]` in
captured stdout. That run was not retried or smoothed over.

## Limits and Exclusions

- **`review-sensei` version pin lag:** `manager_sensei/review_install.py`
  (`VERSION = "0.9.5"`) and `code-sensei`'s optional `review` extra still pin
  `0.9.5`, behind `review-sensei` `0.9.11` used in this acceptance run.
- **`code-sensei` stdout redaction bug:** Tracked against `code-sensei`
  `f4319e7e` `src/code_sensei/process.py:282` (word-boundary bug affecting
  `--task-revision`).
- **QA `source_qualified`:** Remained `false` in this local run because no
  external CI provenance attestation was attached.
- **Privacy / `#121`:** Universal local sanitizer qualification remains owned
  by Daybreak and is not claimed here.
- **Excluded scopes:** Shared checkpoint/workspace epic (`#123`, `#124`–`#126`)
  and end-to-end architecture alignment (`#141`, `#142`–`#146`) were excluded.
- **Authority:** `delivery_authorized: false`; CI and acceptance runs do not
  imply merge approval, package release, or deployment.
