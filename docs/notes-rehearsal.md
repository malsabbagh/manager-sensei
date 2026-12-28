# Notes Persistence Rehearsal (Issue #81)

Reproducible fixture-backed rehearsal of multi-phase delivery and acceptance
verification for **“Save a note, see confirmation, and reopen it after reload
and application restart.”**

> This rehearsal cannot satisfy
> [Manager #10](https://github.com/malsabbagh/manager-sensei/issues/10),
> activate a live provider route, or establish merge/release authority. Every
> gate and runner report records `delivery_authorized: false`.

## Stage 1 vs Stage 2 separation

| Stage | Scope | Status / exit | What it proves |
| --- | --- | --- | --- |
| Stage 1 · Fixture-backed orchestration | Installed Manager + disposable Git repo (`O`, `A`, `B`, `B_bad`, `B_landed`) + standalone `qa_oracle.py` + controlled producer responses | Implemented, exit `0` | Deterministic schema, approvals, two v1 child journals, three Reviews (Review 3 with `settlement_target: null`), negative/tampering controls, `supersede`, crash windows, cleanup, and offline readback. |
| Stage 2 · Requirement-driven execution | Live [Code #101](https://github.com/malsabbagh/code-sensei/issues/101), actual [Code #100](https://github.com/malsabbagh/code-sensei/issues/100) build receipts, independent Review [#681](https://github.com/malsabbagh/review-sensei/issues/681) (plus live `cloud-ollama` CLI when `OLLAMA_API_KEY` is configured), real Docker + Playwright QA ([#19](https://github.com/malsabbagh/qa-sensei/issues/19)–[#23](https://github.com/malsabbagh/qa-sensei/issues/23)) | Dynamically probed; exits `3` (`held_missing_external_prerequisites`, `fabricated_passes: 0`) when prerequisites are absent, or runs end-to-end via `stage2_driver.py` on qualified `linux/amd64` | Exercises proposal and review routes and a controlled browser and datastore fixture. See the evidence limits below. |

## Evidence limits

The Stage 2 driver builds a QA fixture image before generating the stories.
It varies the fixture mode and reuses that archive for candidate and landing
checks. Different receipt IDs cannot prove that either generated tree produced
the image. Keep these results separate from acceptance of the generated
application. [Pilot #106](https://github.com/malsabbagh/manager-sensei/issues/106)
requires independent builds and checks of the actual candidate and landing,
a settled integrated review and a native Manager decision. Manager CI runs
Stage 2 with zero provider calls. A local live rehearsal can finish with
unresolved findings. Inspect the report itself.

## Prerequisites

For Stage 2, check `qa-sensei capabilities --profiles --json` on the
execution host. Both `container-service/1` and `browser-journey/1` must
report `installed`, `qualified` and `available` as `true`, with an empty
`missing_prerequisites` list. A held preflight exits 3
before the driver or any provider starts.


- Python `3.11+` (stdlib only; zero peer imports required for Stage 1 or `qa_oracle.py`).
- `git` available on `PATH` for generating the disposable rehearsal repository.
- Installed `manager-sensei` CLI (or `python3 -m manager_sensei`).

## Setup, execution, and teardown

Run Stage 1 end to end:

```bash
WORK=$(mktemp -d)
python3 examples/notes-rehearsal/run_rehearsal.py --stage 1 --work-dir "$WORK" --output "$WORK/stage1.json"
```

Run the same deterministic Stage 2 mode as CI. The runner checks peer
prerequisites and exits with code `3` if any are missing.

```bash
python3 examples/notes-rehearsal/run_rehearsal.py --stage 2 --work-dir "$WORK" --no-live-llm --output "$WORK/stage2-offline.json"
```

For a separately authorized local live run, choose the routes in YAML or
the environment and confirm available quota first. This mode can incur
provider charges and never falls back to fixtures.

```bash
python3 examples/notes-rehearsal/run_rehearsal.py --stage 2 --live-llm --work-dir "$WORK" --max-provider-calls 64 --output "$WORK/stage2.json"
```

Run the standalone QA oracle **without Manager installed**:

```bash
python3 -I examples/notes-rehearsal/qa_oracle.py \
  --criterion C-restart \
  --repo "$WORK/repo" \
  --commit "$COMMIT_B" \
  --work-dir "$WORK/oracle-run"
```

`qa_oracle.py` exits `0` (`passed`), `1` (`failed`), or `3` (`blocked`).

Run the Issue #81 test suite:

```bash
python3 -m unittest tests.test_notes_rehearsal
```

Teardown (removes only the disposable rehearsal directory):

```bash
rm -rf "$WORK"
```

## Required controls matrix

| Control | What is exercised | Expected result |
| --- | --- | --- |
| Schema allowance | `settlement_target: null` on non-story (`integration`) vs `story` obligations, plus `""` | Allowed on `integration`; refused on `story`; `""` refused everywhere. |
| Baseline witness (`O`) | `qa_oracle.py --criterion C-restart --commit <O>` | `failed` (exit `1`) with healthy `404` after restart. |
| Good assembly (`B`, `B_landed`) | `C-store`, `C-save`, `C-restart`, then `C-landed` with distinct `datastore_id` | All `passed` (exit `0`); `pre-merge` passes before landing while `release`/`initiative` stay held. |
| Memory-wired control (`B_bad`) | `C-store`/`C-save` pass, `C-restart` fails; `initiative supersede --commit` to `S2.rev2.sqlite` | Regression caught; held successor when remaining budget is insufficient. |
| Unverified checkpoints | `--fault missing-replacement`, `changed-datastore`, `unavailable-browser`, `readiness-timeout`, missing required evidence | Always `blocked` (exit `3`), never `passed` or `failed`. |
| Mismatched claims | Wrong image, altered input, swapped receipt, partial Review, stale base/head, mixed story heads | Refused/blocked while preserving original accepted receipts. |
| Release separation | Copied `pre-merge` receipt at `release`; failed `release` assertion | Release refuses/fails while earlier `pre-merge` pass remains preserved. |
| Uncertain cleanup | `B_bad` `C-restart` with `--fault uncertain-cleanup` | Preserves both `outcome: "failed"` and `cleanup.status: "uncertain"`. |
| Build provenance | Matching output digest with missing lineage (`unverified`) vs conflicting origin (`mismatch`) | `artifact_match: true`, `source_qualified: false`, `behavioral_outcome` preserved. |
| Authorized deferral (`C-search`) | `notes-bizreq-request.json` plan; unapproved removal of required criterion | `feature:F-save` exits `0`; default `initiative` exits `3` showing `C-search` and `product-director`; unapproved removal refused. |
| Crash windows `1a`, `1b`, `2`, `3`, `4`, `5` | Restart across all five windows, concurrent dual resume on `4`, exact replay + mutated-bytes refusal on `5` | Converges with `0` replanning, `0` duplicate submissions, and `0` repeated checks. |
| Offline readback | Producer/child workspace removed after receipt retention | `offline_readback` passes; `--require-current` refuses missing source. |

## Redacted metrics

Each Stage 1 report separates execution counts and timing under `metrics`:

- `scope_counts`: passed, failed, and unverified required criteria per scope.
- `deferrals`, `regressions_caught`, `false_blocks`.
- `active_seconds`, `wall_seconds`, `usage`, `cost` (or `null` when unavailable).
- `duplicate_work`, `avoided_work`.
- `cli_invocations`, `provider_calls` (`0` in Stage 1), and `qa_executions`, reported separately from per-producer `producer_profiles` modes.

## Stage 2 external gaps and owners

| Owner / issue | Missing capability keeping Stage 2 held |
| --- | --- |
| `malsabbagh/code-sensei#100` | Signed/verifiable build receipt binding source commit, tree, recipe, inputs, builder, and output digest. |
| `malsabbagh/code-sensei#101` | Requirement-driven Code admission without preselected final file hashes. |
| `malsabbagh/qa-sensei#19` | Real QA artifact observation digest and build-to-deployment lineage check. |
| `malsabbagh/qa-sensei#20` | Qualified browser journey profile (`cli:qa-sensei:browser-v1`). |
| `malsabbagh/qa-sensei#21` | Qualified container service profile (`cli:qa-sensei:container-v1`). |
| `malsabbagh/qa-sensei#23` | Separate datastore lifecycle and teardown verification. |
| `malsabbagh/review-sensei#681` | Independent complete-coverage assessment per required diff. |
| `malsabbagh/review-sensei#682` | Native App approval obligation alignment (non-waivable for hosted delivery). |
