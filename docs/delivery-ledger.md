# Criterion-to-Evidence Delivery Ledger

ManagerSensei's final delivery gate reconciles owner-approved requirements,
outcomes, allowed write paths, excluded scope, and check obligations against
independent Code, Review, and QA receipts using
[manager_sensei/delivery_ledger.py](../manager_sensei/delivery_ledger.py)
([Manager #120](https://github.com/malsabbagh/manager-sensei/issues/120)).

It reuses the existing v2 `InitiativeJournal`, Git lineage bindings (`#111`),
and `evaluate_initiative_gate(...)` without creating a second journal or
authority system.

## Contract Snapshot and Join Axes

Every gate evaluation emits `delivery_ledger` (`schema: "sensei.manager.delivery-ledger/1.0"`):

- **`contract_snapshot`:** frozen `initiative_id`, `plan_revision`,
  `effective_plan_digest`, `revision_digest`, `repository`, `base_commit`,
  `supplied_requirements`, `mandatory_criteria`, `obligations` (id, role,
  owning_scope, gate_stage, criterion_id, purpose), `obligations_count`, and
  per-story `write_paths`, `excluded_scope`, `permitted_effects`, and
  `criterion_ids`.
- **`obligations` / `criteria`:** joins each criterion → obligation →
  expected subject → actual peer receipt, enforcing:
  1. Exact `plan_revision`, `effective_plan_digest`, and `repository` match.
  2. Observed file inventory (`changed_paths`, `observed_paths`,
     `untracked_paths`, `touched_paths`, `file_inventory`) stays strictly
     within approved `write_paths` and never touches `excluded_scope`.
  3. Out-of-scope runtime behavior changes (`runtime_out_of_scope_changes`)
     hold the gate.
  4. Independent QA `verify_export` check (`verified: true`) when reported.
  5. Per-criterion behavioral check observations (`checks` / `criteria_results`)
     so structurally valid all-green metadata with an omitted, failed, or
     skipped mandatory criterion fails the join.
  6. Cross-receipt exact subject consistency within each story bucket (or
     `(owning_scope, gate_stage)` bucket for feature/integration/baseline/release
     obligations): `candidate_commit` and `tree` mismatches always block;
     `base_commit` mismatches are always reported in `cross_receipt_blockers`
     and promote to blocking `ledger_blockers` when `require_current=True`
     (preserving historical `current=False` readback compatibility).
  7. No substitution of producer self-attestation (`implemented`/`tested`/`all_green`)
     for independent QA or Review verification.
- **`role_summary`:** separately reports `verified`, `failed`, `held`, and
  `unverified_obligations` for `code`, `review`, `qa`, and `manager`.
- **`delivery_authorized: false`:** the gate never authorizes merge or release.

## Outcomes and Limitations

Each criterion and obligation is classified as `verified`, `failed`, `held`, or
`not_observable`. Any `ledger_blockers` in the requested scope propagate into
`selected["blockers"]`, holding the gate with exit code `3`.

Replaying `evaluate_initiative_gate(...)` over frozen receipts is read-only and
produces an identical `ledger_sha256` with zero dispatches or journal writes.

- `runtime_out_of_scope_changes` (list of strings or `true`) is accepted on
  any peer obligation receipt (`code`, `review`, `qa`, `manager`) because
  `record_initiative_receipt` validates envelope bindings without rejecting
  supplemental observation fields.

Limitations: the ledger can only detect out-of-scope paths, runtime mutations,
or skipped checks that are present in independent peer receipts or verified by
`--require-current`. It does not claim total detection of unobservable actions.

## Strict Native Receipt Adapters (`--require-native-evidence`)

[manager_sensei/native_receipt_adapters.py](../manager_sensei/native_receipt_adapters.py)
adds fail-closed importers for native peer CLI outputs:

- **`import_native_review_receipt`** (`sensei.manager.native-review-import/1.0`):
  requires explicit `review_status == "complete"`, affirmative
  `CoverageManifest` (`enumeration_complete: true`, `fully_reviewed: true`,
  every file/hunk `outcome == "reviewed"`), and explicit native completion or
  verdict (`--outcome` `RunOutcome.status == "reviewed"` or digest-matched
  `sensei.review/1.0` envelope). `exit_code == 0` with absent verdict or
  coverage fails closed as `incomplete`; covered paths/hunks are never inferred
  from a diff inventory.
- **`import_native_qa_export`** (`sensei.manager.native-qa-import/1.0`):
  requires `sensei.qa/2.0` (or `1.0`) export, independent
  `verify_export.verified == true`, `cleanup_status == "clean"`, valid 64-hex
  `export_sha256`/`plan_sha256`/`oracle_sha256`, exact subject match, passing
  per-criterion observations, and (when required) verified integration/formal
  evidence.
- **`import_native_code_receipt`** (`sensei.manager.native-code-import/1.0`):
  requires `sensei.code.integrity-receipt/1.0` (`status == "verified_pass"`),
  rejects producer self-claims (`implemented`/`tested`/`all_green`), checks
  changed/untracked paths against allowed/excluded scope, and verifies build
  receipt lineage when supplied.

Passing `--require-native-evidence` to `manager-sensei initiative gate` (or
`require_native_evidence=True` to `evaluate_initiative_gate` /
`build_delivery_ledger`) rejects missing, unverifiable, fabricated, or
`harness_constructed` receipts, missing subjects or digests, missing native
review verdicts or coverage, missing QA export/criterion/integration/formal
evidence, unclean cleanup, missing Code integrity, and duplicate
pre-merge/landed build receipt identities. Existing `require_native_evidence=False`
callers retain identical output and `ledger_sha256`.
