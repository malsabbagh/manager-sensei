# Installed offline evidence after Manager #62

[Main run 50442056373](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373), attempt 1 on 19 December 2026, tested
one four-wheel environment per runner on CPython 3.14.6. Both
[Ubuntu x86-64](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500) and [macOS arm64](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438480)
ran the same installed suites. Test links in the acceptance tables use
the Ubuntu log. The [workflow](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/.github/workflows/ci.yml#L64-L162)
rejects skipped installed tests and archives the reports.

**Verified** means the named checks exercised that criterion on these fixtures.
**Partial** identifies a narrower result. **Unverified** means this run
supplies no direct evidence. Row numbers follow each issue's acceptance list.

## Which builds ran

| Installed product | Source revision | Wheel SHA-256 in both reports | Product CI |
| --- | --- | --- | --- |
| Manager `0.1.0a1` | [`5ccada2d196f9ea5bad9811936d6d06b2adf2a81`](https://github.com/malsabbagh/manager-sensei/commit/5ccada2d196f9ea5bad9811936d6d06b2adf2a81) | `30356806f1a1d5c6695a97e6aee4af7b32a864d33bffa98b95dc1f16ea4d6cd6` | [Installed pilot](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373) |
| Code `0.1.0a1` | [`30d7135a44ae4e0defed54b1ef718d32aa18b8fc`](https://github.com/malsabbagh/code-sensei/commit/30d7135a44ae4e0defed54b1ef718d32aa18b8fc) | `c91ee0ecfab58495bfe66c30d8e48894712d150fcdeffbceb9bb80458ab219b7` | [Frozen example](https://github.com/malsabbagh/code-sensei/actions/runs/50315426060/job/155204135977#step:9:626) |
| QA `0.1.0a2` | [`8e81258c45ecf58872321c43bb0cb746b710c0c6`](https://github.com/malsabbagh/qa-sensei/commit/8e81258c45ecf58872321c43bb0cb746b710c0c6) | `e8d7156748a7abdbc224933de78f3ae9ca98c2551817730ef65f4885f5081976` | [Native vectors](https://github.com/malsabbagh/qa-sensei/actions/runs/50280813704/job/155086360621#step:6:64) |
| Review `0.9.5` | [`22f452ee1e934cd95a8ac61278a4f54dbf48da32`](https://github.com/malsabbagh/review-sensei/commit/22f452ee1e934cd95a8ac61278a4f54dbf48da32) | `c3c32333d2b601dc58c45f4123a0400b887cf2e407b8ddca1fa9447bad907e62` | [Source build](https://github.com/malsabbagh/review-sensei/actions/runs/50096370334/job/154456047169#step:7:14) |

Use `installation.json` in the [Ubuntu archive](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/artifacts/17292065222)
or [macOS archive](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/artifacts/17290784459) for the installed identities.
The Review source build produced a different wheel (`bed6261f…`). The
shared installation used the **published core wheel** from the [release lock](https://github.com/malsabbagh/review-sensei/blob/12054803528f7e9853c3a06096bffa485bcec90a/docs/validation/review-0.9.5.lock.json)
at `12054803528f7e9853c3a06096bffa485bcec90a` ([lock revision CI](https://github.com/malsabbagh/review-sensei/actions/runs/50250962853)).
Use product CI for the individual revisions and Manager CI for the combination.

## [#7](https://github.com/malsabbagh/manager-sensei/issues/7) · Shared install and QA replay

| Criterion | Status | Evidence and limit |
| --- | --- | --- |
| 1. Pins and provenance | Verified | Both reports above agree on versions, source commits and wheels. The [build steps](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/.github/workflows/ci.yml#L46-L99) pin the Review lock checkout separately from the wheel source. |
| 2. One installation | Verified | [`pip check`](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:205) passed. The [audit](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/tests/qualify_installation.py#L64-L120) and [consumer comparison](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:348) cover four launchers and modules outside the sources, Code’s Review extra and the same Review payload for both consumers. |
| 3. Review preflight | Partial | The [pilots](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:314) check the fixture model, route and inventory. [Wheel and inventory refusals](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/tests/test_pilot.py#L325-L369) leave the journal unchanged before reservation. Later drift holds the reserved handoff. The [version mismatch case](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/tests/test_review_preflight.py#L49-L62) uses a test double. An installed version mismatch with unchanged claims, attempts and events remains unverified. |
| 4. Journal-only QA | Verified | [CI](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/.github/workflows/ci.yml#L127-L143) moved each producer aside and replayed ordinary, typed and keyed journals. [QA](https://github.com/malsabbagh/qa-sensei/blob/8e81258c45ecf58872321c43bb0cb746b710c0c6/tests/qualify_manager.py#L50-L110) required `verify-export` to return the original bytes and checked verdicts. A [missing verifier](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:279) blocks settlement. [Manager](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/tests/test_pilot.py#L615-L632) checked the call log for reruns. |
| 5. Loss and recovery | Partial | [Marker](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:273), [changed export](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:271), [missing leaf](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:345), [source drift](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:385) and [lost fixture reply](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:497) cover local failures. Effects stay `unknown` after resume without a second review. Real provider uncertainty and final-build recovery remain unverified. |

The QA runner executed a local addition check. In all six replay reports
the baseline observed −1 and failed (gate 1), while the candidate observed
5 and passed (gate 0). A separate [skipped required QA check](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:389)
remained incomplete (gate 2). The [ordinary pilot plans](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/tests/test_native.py#L31-L60)
used only synthetic inputs and `fixture:existing` authority. The [keyed workflow](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/tests/qualify_transfer.py#L106-L152)
used `fixture:owner` for behavior and implementation. The QA tasks allowed
only `read_source` and `local_test`. The [Review decision](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:500) allowed one fixture response
and zero model submissions. None of these approvals covers real product work.

## [#8](https://github.com/malsabbagh/manager-sensei/issues/8) · Native bytes and protocol examples

| Criterion | Status | Evidence and limit |
| --- | --- | --- |
| 1. Producers and readers | Verified | The [catalog](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/examples/protocol-v1/catalog.json) pins historical producers and fixture revisions separately from the installed readers. [Code checkpoint](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:344), [QA](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:345) and [Review](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:346) round trips preserve native bytes. Compare raw pins separately from [normalized record hashes](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/examples/protocol-v1/projection-lock.json). |
| 2. Eight shapes | Verified | [Six Manager record types](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:347) plus Review’s historical request and assessment have Draft 2020-12 schemas and [documented mappings](protocol-v1.md#mapping-and-support). Review 0.9.5 reproduces the inventory for 0.9.4 examples. |
| 3. State mapping | Verified | The scoped Code example maps `propose_patch` to `implement`. [Effects](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:351) retain `not_sent`, `unknown` and `confirmed`. Assessment `pending` and publication `not_requested` stay separate. |
| 4. Retained artifacts | Partial | [Invoice readback](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:345) restores seven files per case by producer, length and digest. Both exports verify. The 325-cent baseline fails and the 725-cent candidate passes. [Clean 40-hex identities](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:349) and [66 indexed entries](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:508) have separate checks. The 66-entry test covers native import. Maximum-size protocol reconstruction remains unverified. |
| 5. Corpus and refusals | Partial | [Ordered inventory](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:318) covers additions, deletion, spaces, Unicode and U+2028. [Refusals](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:319) cover malformed diffs. [Catalog checks](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:350) reject conflicting roles, partial evidence, duplicate keys, nonfinite values and unknown versions or outcomes. Build and capability checks have the limits in #7 row 3. |
| 6. Gate provenance | Verified (offline) | [Example adapters](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/tests/protocol_examples.py#L31-L83) derive a blocked gate from the checkpoint and fixture policy. In addition, [`gate_projection`](../tests/protocol_examples.py) (exercised in [`tests/test_protocol_projections.py`](../tests/test_protocol_projections.py) and `InstalledGateProjection` in [`tests/qualify_catalog.py`](../tests/qualify_catalog.py)) derives a passing `sensei.gate/1.0` for one common candidate subject across Code, Review, QA and continuity, turns checkout drift into `blocked`, and keeps `delivery_authorized: false`. |

### Operation coverage

The [schema](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/schemas/protocol-v1.schema.json#L69-L78)
lists five commands. The [checkpoint test](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/tests/qualify_catalog.py#L270-L301)
rebuilds the pinned `submit` example and serializes `record` after restart
from the retained event and status. Only the command and its ID change.
The test sends no work to Code.

`observe`, `cancel` and `reconcile` are now verified offline as
`sensei.operation/1.0` projections via `followup_operation` in
[`tests/protocol_examples.py`](../tests/protocol_examples.py),
[`tests/test_protocol_projections.py`](../tests/test_protocol_projections.py),
`InstalledFollowupProjections` and `InstalledKeyedFollowupProjections` in
[`tests/qualify_catalog.py`](../tests/qualify_catalog.py). [Native follow-ups](native-handoff.md)
use `sensei.manager.followup/1.0`, preserving `cancellation_unsupported`,
`cancellation_confirmed: false`, `not_sent` and `unknown` without manufacturing
confirmation. Cancellation exits 3 with no confirmation that work stopped.
Live-route replay across all four interruption windows remains open in
[#10](https://github.com/malsabbagh/manager-sensei/issues/10) (tracked alongside
[#18](https://github.com/malsabbagh/manager-sensei/issues/18)).

## [#21](https://github.com/malsabbagh/manager-sensei/issues/21) · Independent products and ownership

| Criterion | Status | Evidence and limit |
| --- | --- | --- |
| 1. Standalone interfaces | Partial | [Four isolated installs](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:8:22) exercise the [standalone cases](independence.md). Manager can report a blocked draft, Code refuses the absent integration, Review uses a fixture and QA verifies invoices. The complete adapter inventory remains unverified. |
| 2. Dependency check | Verified | The [wheel scan and isolated examples](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/tests/qualify_independence.py#L61-L98) allow the public handoff reader and [reject a private journal import](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:8:16). The allowed cross-product import is `manager_sensei.review_exchange.read_handoff_v1`. The scan covers static and direct literal imports. |
| 3. Peer state | Partial | [Transfer snapshots](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:376) compare Code state, prior runs and inputs. The [direct test](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:377) leaves only Review’s two files and QA’s bundle plus the check’s observation. These snapshots cannot rule out transient writes or cover every peer lease and ledger. |
| 4. Frozen checkout | Verified | [Review, QA and gate](independence.md#compare-verifier-outputs-on-one-commit) preserve HEAD, tree, index, tracked bytes and six unversioned inputs kept beside the clean checkout. The suite also checks [conflicting writers](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:378) and [refused output redirection](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:379). |
| 5. Cross-product evidence | Partial | The product runs above identify the tested revisions. [Positive and refused standalone cases](https://github.com/malsabbagh/manager-sensei/blob/5ccada2d196f9ea5bad9811936d6d06b2adf2a81/tests/qualify_independence.py#L156-L273) ran in Manager CI. Independent coverage of every boundary in each product’s own CI remains unverified. |

## What needs requalification

The [installed policy](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:471) reports synthetic settlement only.
[Requiring a live pair](https://github.com/malsabbagh/manager-sensei/actions/runs/50442056373/job/155640438500#step:7:469) returns `keyed_live_unsupported` (exit 3).
[Code #74](https://github.com/malsabbagh/code-sensei/issues/74) and [Manager #9](https://github.com/malsabbagh/manager-sensei/issues/9)
need a Code settlement reader that accepts the selected live Review profile
and a Manager adapter that passes the original result to that reader.
Rerun the [installed suite](native-pilot.md#current-workflow) on the final
merged builds and after any build change. [Manager #10](https://github.com/malsabbagh/manager-sensei/issues/10)
separately requires a real authorized candidate, four restart windows and
native approval for that candidate. CI on these fixtures grants no live authority.

## Unified M2 live lock (`m2-live-lock` CI job)

The automatic workflow runs `native-pilot`, `keyed-typed-transfer`,
`stage2-offline` and the unified four-wheel `m2-live-lock` job. These checks
use fixtures for model responses. [Live LLM rehearsals](llm-routing.md#rehearsal-events-and-live-evidence)
run only when separately requested outside CI. The M2 job runs `tests/qualify_m2_live_lock.py`
with zero skips:

| Product | Pinned revision | Role in `m2-live-lock` | Standalone CI run (`#21`) |
| --- | --- | --- | --- |
| `manager-sensei` | PR HEAD (`feat/m2-live-lock-and-adapters`) | Live admission (`manager_sensei/live_keyed_policy.py`), freeze/settle orchestration, `sensei.gate/1.0` readiness | [`50702251601`](https://github.com/malsabbagh/manager-sensei/actions/runs/50702251601) (`ea48d3e`) |
| `code-sensei` | [`0a18620f9b5dcffddb264bfffdb640d381318c1b`](https://github.com/malsabbagh/code-sensei/commit/0a18620f9b5dcffddb264bfffdb640d381318c1b) (PRs #105, #106, #107) | `manager-handoff-policy --live-profile`, `manager-handoff-live`, `protocol-projection`, `review-envelope-import` (`#74`, `#75`, `#83`), `not_requested + none` symmetry, and Ollama backend alias matching | [PR #98 / `50536855159`](https://github.com/malsabbagh/code-sensei/actions/runs/50536855159) (`4f14b3d`) |
| `qa-sensei` | [`b65715fe9338a498900d151f26ec6fb379d71a48`](https://github.com/malsabbagh/qa-sensei/commit/b65715fe9338a498900d151f26ec6fb379d71a48) (PR #36) | `capabilities --json`, read-only `gate`, format-0 refusal bounds | [`50699530588`](https://github.com/malsabbagh/qa-sensei/actions/runs/50699530588) (`b65715f`) |
| `review-sensei` (published lock) | `0.9.5` wheel SHA-256 `c3c32333d2b601dc58c45f4123a0400b887cf2e407b8ddca1fa9447bad907e62` | Exact published archive verified by `code-sensei` and `manager-sensei` inside the main 4-wheel env | [PR #770 / `50554214925`](https://github.com/malsabbagh/review-sensei/actions/runs/50554214925) (`796a589`) |
| `review-sensei` (source check venv) | [`33910cc7f89343ee42fded3c74496d59e56150ad`](https://github.com/malsabbagh/review-sensei/commit/33910cc7f89343ee42fded3c74496d59e56150ad) (PRs #772, #773, #775) | Isolated venv (`M2_REVIEW_SOURCE_BIN`) validating `#772` `review-sensei envelope` CLI & `#773`/`#775` live correspondence without clobbering `0.9.5` | [`50701448589`](https://github.com/malsabbagh/review-sensei/actions/runs/50701448589) (`2bc7239`) |

All checks preserve `delivery_authorized: false`, `publication: null`, and
`fabricated_passes: 0`. Live provider execution and native App approval remain
open in [Manager #10](https://github.com/malsabbagh/manager-sensei/issues/10).

> **Resolved cross-package `#772` envelope symmetry & Ollama backend aliases:**
> `code-sensei` PR #106 (`a7f02f92`), `code-sensei` PR #107 (`0a18620f`),
> `review-sensei` PR #775 (`33910cc7`), and `manager_sensei/live_keyed_policy.py`
> align all three packages on the closed pair symmetry
> (`publication_status: "not_requested"` + `effect_certainty: "none"`, or
> `publication_status: "unpublished"` + `effect_certainty: "confirmed"`) and
> canonical Ollama backend aliases (`local-ollama`/`cloud-ollama` -> `ollama`).
> `m2-live-lock` verifies both valid closed pairs against the pinned source and
> published `0.9.5` wheels.
