# Live #106 Multi-Story Four-CLI Delivery Acceptance

[Manager #106](https://github.com/malsabbagh/manager-sensei/issues/106)
exercises an end-to-end, real multi-story delivery (`notes-edit-restart-106`)
across all four independently installed Sensei CLIs on `ubuntu-latest`
(`linux/x86_64`) without mocking peer CLIs, Docker, Playwright, or LLM
calls.

See [dispatch accounting and complete feedback](notes-rehearsal.md#live-dispatch-and-feedback-limits)
for the pilot's limits and opt-in continuation controls.

## Accepted live run

- **Candidate commit:** `bd4d51dfa571da552449e456b1b243d996ca98a3` (PR #147,
  branch `feat/pilot-106-notes-edit-restart`)
- **CI job (passed):**
  [CLI controls / pilot-106 (run `51852499414`, job `160308398933`)](https://github.com/malsabbagh/manager-sensei/actions/runs/51852499414/job/160308398933)
- **Recorded at:** `2026-12-25T21:49:37.821209Z`
- **Status:** `pilot_status: "passed"`, `mode: "live"`,
  `delivery_authorized: false`, `fabricated_passes: 0`
- **Wall time & provider usage:** `243.094s` harness wall time (`4m46s` job),
  `5` provider calls (`code: 2`, `review: 3`, cap `64`), requested/observed
  model `deepseek-v4.1-flash:1214-cloud` (`cost_usd: unknown` — not reported
  by endpoint).

> **Note on live variance:** On the same commit, the companion push run
> ([run `51852493499`, job `160308379851`](https://github.com/malsabbagh/manager-sensei/actions/runs/51852493499/job/160308379851),
> `11` calls: `code: 5`, `review: 6`, `186.509s`) also achieved
> `integrity_status: "verified_pass"` on `S1`/`S2` and `approved` on `R-S2`
> and `R-int-OB`, while `R-S1-r4` returned `changes_requested` flagging
> `_next_updated_at` sleeping inside `NoteStore._lock` and using `==` instead
> of `<=` on backward clock drift. The harness refused to build `B_landed`
> rather than suppressing the live finding.

## Installed tool versions & peer pins

| Component | Version | Pinned commit |
| --- | --- | --- |
| `manager-sensei` | `0.1.0a1` | `bd4d51dfa571da552449e456b1b243d996ca98a3` |
| `code-sensei` | `0.1.0a1` | `9e7f11b41ffe99c23bbbb4e59e31aed4317860be` |
| `qa-sensei` | `0.1.0a2` | `2ed28da76a78c07f0bb88273e0767fb19d637f41` |
| `review-sensei` | `0.9.11` | `58c815098713f0ecbf036161a006f882d4f2b937` |
| `playwright` / Chromium | `1.66.1` | Runner image (`linux/x86_64`) |
| Python | `3.12.16` | Runner image (`ubuntu-latest`) |

## Disposable repository lineage & build receipts

| Label | Commit | Tree |
| --- | --- | --- |
| `O` (baseline) | `f18debf7d1c682e75fbdc2aba2798530f16b30fb` | `dc04465ac4e9d13be24f555c9207e414cd47be1a` |
| `A` (`S1` storage) | `2badf59645acaf554b748484df3798b07218f042` | `3eed6c39a8e463bd733e3208082f866171f07b79` |
| `B` (`S2` service) | `a550d2242c6a9d77b94ea04bddf86b393cbf1c78` | `0d6b1ad041adec0836e645befaad7064c8883825` |
| `B_bad` (fault control) | `491d560ee37e0da199705112414ff848cc00b83d` | `0196975fb104809f01656acfdabf0398338d236c` |
| `B_landed` (landed tree = `B`) | `656fa8e968e8e0d1c82d122c7578726818cb71d6` | `0d6b1ad041adec0836e645befaad7064c8883825` |

All OCI image archives were built independently from `git archive <commit>`
(`built_from_git_archive: true`) with distinct build receipt identities
(`distinct_identities: true`):

- **`pre_merge` (`B`):** receipt `br-ed86de0459265f55`, operation
  `p106-build-pre-merge`, `lineage_status: "verified"`, app archive SHA-256
  `c5452dfe70a62e954ac664f56dbc475fb1d5e74f65fa085b4a04744e514d458a`.
- **`landed` (`B_landed`, Code stage `landed` / scope `release`):** receipt
  `br-50b0815fb47b811a`, operation `p106-build-landed`,
  `lineage_status: "verified"`, app archive SHA-256
  `8725e869472303c59c914364518f91ad32e60b53ec0a01bc4a7d87db98d8bbfb`.

## Stories, delivery integrity & live reviews

| Story / Review | Scope | Integrity / Exit | Verdict | Key digest |
| --- | --- | --- | --- | --- |
| `S1` | `src/storage/store.py` | `verified_pass` | `approved` (`verified: true`) | `07f251d50d34c0e17c799d6cff2314d80b20667a7669424a6d689597ea2b3f9c` |
| `S2` | `src/service/app.py` | `verified_pass` | `approved` (`verified: true`) | `a098a8dbf820bfd1d47df418b89972b3cb59ba6772040cb0fc51aa2d693a6de0` |
| `R-S1` | `src/storage/store.py` (`3` hunks) | exit `0`, `0` blocking | `approved` | `83fa0481d37000f31294585c5707060ea544e32f6c32289505f408ee84979d31` |
| `R-S2` | `src/service/app.py` (`1` hunk) | exit `0`, `0` blocking | `approved` | `f7f05212174b549a8acee927ca444f7b209f1e9bd161a4822bb54b4fae2f43ff` |
| `R-int-OB` | `src/service/app.py`, `src/storage/store.py` (`4` hunks) | exit `0`, `0` blocking | `approved` | `7b97c741b6e3f820158cdc16c068d7909dab0ad0d590281096f82614727a1a9d` |

`review-sensei` `0.9.11` ran with trusted base-snapshot symbol context
(`--context-root`, `--enable-symbol-context`,
`--symbol-context-allowed-path src/**`) and the factual caller/scope contract
via `--instructions`, plus closed request/result envelope validation.

## Real Docker + Playwright Chromium QA matrix

| Case | Stage | Verdict | Cleanup | Captures | Key failing check (if any) |
| --- | --- | --- | --- | --- | --- |
| `O` | `baseline` | `failed` | `clean` | 3 PNGs | `restart_persists_edit_and_timestamps: false`, `restart_preserves_unrelated_note: false` |
| `B` | `pre_merge` | `passed` | `clean` | 3 PNGs | — (all 6 checks passed across app restart on same datastore) |
| `B_bad` | `pre_merge` | `failed` | `clean` | 3 PNGs | `restart_persists_edit_and_timestamps: false` (memory-only edit caching caught) |
| `B_landed` | `post_merge` | `passed` | `clean` | 3 PNGs | — (all 6 checks passed across app restart on same datastore) |

## Manager #120 delivery ledger, negative controls & readback

- **Ledger schema:** `sensei.manager.delivery-ledger/1.0`
- **Effective plan digest:**
  `5393d159e2edfd3f8458d09226cc8b88bde7ae79449feebadfba0909e5e05c70`
- **Ledger SHA-256:**
  `cc3d4dfb1f279b4a77f73978cd83c477e54ab8d2fb1ca94d8c4ad6073ed89841`
- **Gate decisions:** `pre_merge_decision: "passed"`,
  `initiative_decision: "passed"`, `initiative_blockers: []`,
  `delivery_authorized: false`
- **Idempotent resume & offline readback:** `resume_identical_ledger: true`,
  `offline_readback_ok: true`, `cleanup.disposable_repo_deleted: true`
- **Negative controls (4/4 blocked):**
  - `missing_qa` → `refused`:
    `Release step requires pre-merge obligation OB-S1-integrated to pass first.`
  - `self_claim_for_qa` → `refused`:
    `Receipt role 'code' != handoff role 'qa'.`
  - `swapped_commit` → `blocked`:
    `ledger_cross_receipt_commit_mismatch:S2|pre-release`,
    `ledger_cross_receipt_tree_mismatch:S2|pre-release`
  - `unapproved_review` → `refused`:
    `Release step requires pre-merge obligation OB-S1-review to pass first.`

## Scope limits and open interop notes

1. **Owned `review-sensei` version pin mismatch:** Both
   `manager_sensei/review_install.py` and `code-sensei` `9e7f11b4`
   (`code_sensei.integrations.review_install`) still pin
   `review-sensei==0.9.5`
   (`WHEEL_SHA256 = c3c32333d2b601dc58c45f4123a0400b887cf2e407b8ddca1fa9447bad907e62`),
   whereas `review-sensei` `origin/main` is `0.9.11` (`58c8150987`). Story
   verification in `#106` therefore uses `code-sensei` `#135`
   `delivery-integrity reconcile` (`verified_pass`) rather than loose-blob
   `requirement-handoff settle`, which `9e7f11b4` rejects with
   `review_import_unobserved` without an owned `0.9.5` Review import.
2. **Sanitizer qualification boundary:** This run does not claim universal
   `#121` Daybreak local sanitizer qualification; Daybreak owns that security
   qualification separately.
3. **Excluded epics:** Shared checkpoint workspace epic `#123` and
   `#124`–`#126` are out of scope.
4. **Authority boundary:** `delivery_authorized` remains `false` throughout;
   no merge, release, or deployment authority is inferred from pilot success.
