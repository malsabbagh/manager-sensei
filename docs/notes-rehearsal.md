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

## Live dispatch and feedback limits

Stage 2 and the [#106 pilot](pilot-106.md) share the same Manager accounting.
The default `--max-provider-calls 64` limits Manager dispatches. Each direct
coder attempt and each Review launch consumes one slot. Additional upstream
calls reported by the child reduce the remaining allowance. Before starting
another attempt Manager reserves the next mandatory story and combined
reviews. The minimum for two fresh stories is five dispatches. Each
driver checks that minimum before preparing its disposable repository.
An insufficient allowance returns `held` with `budget_exceeded` and exit
code 3. The initial reservation consumes no calls.

| Live graph | Story rounds | Coder attempts per round | Integrated rework rounds | Most dispatches before limits |
| --- | ---: | ---: | ---: | ---: |
| Stage 2 | 3 | 3 | 0 | 25 |
| #106 | 4 | 2 | 2 | 39 |

Use `--max-story-rounds` to change the number of rounds including the first.
The pilot also accepts `--max-integrated-reworks`, including zero. A coder's
`max_retries` changes its additional attempts within one round. The overall
call allowance and independent role ceilings still apply. Each new candidate
requires a fresh Review. The direct coder has a 180-second response
acceptance deadline and a 1 MiB response boundary. A synchronous HTTP
operation can return late as described in [LLM routing](llm-routing.md).
The Review subprocess has a 300-second timeout. Routes can shorten both.
If a story still needs changes after its final round, Manager returns
`held` (exit 3) before continuing to combined review or delivery QA.
The report identifies the unsettled story, round, commit and verdict.
Manager removes its own temporary checkout. An explicit `--work-dir`
retains evidence for inspection and does not authorize delivery.
Manager reads the final Review result and outcome. Explicit finish metadata
must describe a completed answer. A tool request, truncation or content
filter at that boundary leaves the review incomplete, even with no findings.
Intermediate provider events do not establish the final verdict.

The live report retains `metrics.provider_calls` in Manager dispatch units.
Read `direct_attempts`, `direct_responses`, `child_launches` and
`child_upstream_calls` separately. `known_upstream_calls` counts responses
and measured child usage. `upstream_calls` is null when any usage is unknown.
The pinned Review CLI cannot enforce an upstream spending cap through its
live arguments. Each request envelope records its own allowance within the
protocol limit. The report lists these in `child_allowances`. Reported
extra calls reduce both Review and Manager capacity. Exceeding the launch
allowance stops further work even when the shared pool has space. Manager
never infers a single upstream call from a launch.

Each Review history entry records `usage_status` as `reported`, `unknown`
or `exceeded`. A hold with unreported usage also shows
`children_with_unknown_usage` at the top of the report. Timeouts and
accounting refusals after reconciliation expose the redacted entry on
`ReviewEvidenceHold.review_evidence`. An overrun raises its subclass
`ReviewUsageHold` with the same redacted `review_evidence` held in
`metrics.review_history`. The record includes the allowance, reported calls,
coverage, verdict, reasons and feedback. A launch can settle only once,
including when the child did not report its upstream usage.

Each required comment retains its complete redacted text and occurrence ID.
Each launch uses fresh result and outcome paths, including when a work
directory and review ID are reused. The review history records each
artifact’s filename and parse status. For each readable file up to 64 MiB,
Manager records the exact byte count and digest, even for malformed JSON.
Missing and unreadable files have no digest. Files above 1 MiB are
`oversized` and leave the review incomplete. Manager never parses a prefix.
Above 64 MiB it stops reading, records `hash_limit_bytes` and `bytes_at_least`,
and leaves the digest and exact byte count unset. These limits apply to each
file separately. A readable outcome can still supply measured usage when the result
is oversized. An oversized outcome leaves upstream usage unknown.
If Review times out, Manager records the available
files and any reported usage with `timed_out: true` and no exit code.
It retains complete redacted blocking comments for diagnosis, including
repeated occurrences. Even complete files from that launch cannot authorize
continuation.
Missing or partial output holds even after a zero
process exit. An explicit empty list can pass only with complete matching
coverage and the required verdict.

Use `--max-coder-request-bytes` to bound the serialized request locally. By
default Manager sends a single complete packet and sets no extra request
ceiling. With a configured limit, an oversized packet holds unless
`--allow-feedback-batches` explicitly permits whole-comment continuation.
Sizing uses a separate copy of the current task session for each candidate.
Only an admitted dispatch advances the session, and it sends the exact
messages measured for that candidate. Rejected probes consume no calls.
Each batch carries the previous candidate and records coverage IDs and the
next position. Remaining attempts must cover the batches and subsequent
reviews. A single finding that cannot fit with its required context holds
intact. Partial files never count as a completed candidate.
`pending_feedback` identifies findings that still need a replacement.
Its `dispatches` count starts at zero, including on a preflight refusal,
and advances when the caller spends a coder slot. An intermediate candidate
moves the continuation to the next whole finding. Only a verified final
candidate clears the pending record.

Hosted jobs retain their existing variable bridge. Use checked-in route
settings or the existing structured `SENSEI_STAGE_ROUTES` input for operational
fields. Local named operational environment variables are not automatically
exported by Actions. The separate pinned native Review adapter rejects
operational settings it cannot apply.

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
