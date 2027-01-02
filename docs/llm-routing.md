# Explicit model routing

A model-backed stage has no built-in provider/model default. The installed
Manager CLI reads the OS process environment and an optional repository-root
`.sensei.yml`; use `python -m pip install .` for a source checkout to install its
YAML dependency. The file nearest the repository's Git root is used, not a home
configuration. Starting the installed CLI in another checkout uses that checkout's
configuration, not the environment used to build the wheel.

| Rank | Source (highest first) | Example |
| ---- | ---------------------- | ------- |
| 1 | Explicit authorized invocation override, where exposed by the caller | `initiative plan --llm-provider ... --llm-model ...`; Review child's qualified arguments |
| 2 | Environment for the exact stage | `SENSEI_MANAGER_ARCHITECT_MODEL` |
| 3 | Environment for the tool | `SENSEI_MANAGER_MODEL` |
| 4 | Global environment | `SENSEI_MODEL` |
| 5 | Shared project file, exact stage | `llm.tools.manager.stages.architect` |
| 6 | Shared project file, tool default | `llm.tools.manager.default` |
| 7 | Shared project file, global default | `llm.default` |
| 8 | Native route configuration | Native planner JSON; `.reviewsensei.yml` for the Review rehearsal child |

The planner's `--llm-provider` and `--llm-model` apply to every model-backed
stage for one invocation; use stage-specific environment or YAML for regular
per-stage selection. In the environment, each example `*_MODEL` has a corresponding `*_PROVIDER`.
Whitespace-only environment values are unset. `.sensei.yml` wins over conflicting
route values in `.reviewsensei.yml`; it does not replace unrelated Review
publication, budget, or policy configuration. A model override may inherit the
same provider; a changed provider must get a compatible model and cannot carry
over the old provider's model, endpoint, or credential alias. Existing adapter
capabilities supply provider-owned endpoints, not provider/model defaults.
Incomplete or incompatible routes and required credentials that are not supplied
hold the live command before any model call. None switches to fixture mode.

## Planner budgets and completion

The following operational fields use the route precedence above. A change to
the provider or model preserves these independent requests. Manager validates
the final adapter before spending. Set a value on the narrowest applicable
scope when the independent Review child cannot use it.

| Field | Planner invocation | Meaning when unset |
| --- | --- | --- |
| `max_output_tokens` | `--llm-max-output-tokens` | Omit the provider wire field. The upstream allowance is unknown. |
| `timeout_seconds` | `--llm-timeout-seconds` | Use the planner stage timeout, 120 seconds by default. |
| `max_calls` | `--llm-max-calls` | Share six attempts across the graph by default. |
| `max_retries` | `--llm-max-retries` | Allow one repair of a correctable stage output within the remaining pool. Zero disables repair. |

For example, use `SENSEI_MANAGER_ARCHITECT_TIMEOUT_SECONDS=75` for one
stage or `SENSEI_MANAGER_MAX_RETRIES=0` for all Manager stages. The same
fields work in `SENSEI_STAGE_ROUTES`, including registered advice stages.
This example augments an existing route configuration.

```yaml
schema: 1
llm:
  tools:
    manager:
      default:
        max_calls: 6
        max_retries: 1
      stages:
        architect:
          timeout_seconds: 75
          max_calls: 1
```

A tool-wide or global call allowance selects the shared pool. A stage can
limit its own attempts within that pool. An explicit native
`limits.max_calls` remains a hard run ceiling. All attempts count, including
answers rejected during validation. Manager reserves the downstream mandatory
stages before offering a slot to optional advice or a repair. For example, a
fresh graph of three required roles and four required specialists holds before
the first call with the default six. An optional specialist with no available
slot records `required_calls_reserved`.

Only a qualified adapter can set an output cap. The first-party Chat profile
maps `max_output_tokens` to `max_completion_tokens`. Conflicting portable and
native values or an unsupported profile hold before dispatch. Manager makes
no assumption about model context length or bytes per token.

### Local planner limits

The native planner JSON `limits` object also accepts the following fields.

| Field | Default | Enforcement |
| --- | --- | --- |
| `max_request_bytes` | 131072 | Full serialized provider body after sanitization, including wrapper and method guidance |
| `context_headroom_bytes` | 0 | Local space kept free inside the request ceiling |
| `max_response_bytes` | 131072 | Reserved per send for the full provider envelope, including usage and reasoning metadata |
| `max_total_bytes` | 524288 | Cumulative request and response bytes across attempts |
| `stage_timeout_seconds` | 120 | Default per-call deadline in seconds |
| `max_total_seconds` | 300 | Elapsed run time, including time awaiting workspace resume |

Before dispatch the remaining run bytes must cover the measured request and
the entire response reservation. Each response consumes only its measured
bytes. A read stops at the limit plus one detection byte. The receipt marks a
prefix digest separately from a complete response digest. The transport uses
the lesser of the per-call timeout and the remaining run time. Manager
starts the per-call clock before writing the pre-send marker and carries
the same absolute deadline through request setup, name resolution and
every candidate address. Numeric endpoints need no lookup. For a hostname,
a short-lived isolated resolver receives only the host and port. Manager
stops and reaps it if the window expires. A timeout before any connection
is established consumes no call or byte allowance. After a connection
opens, a timeout while writing headers or the body can leave delivery
uncertain. Manager keeps that charge and holds for reconciliation.

Optional advice can yield a call slot before dispatch when mandatory stages
need the remaining capacity. After dispatch, an oversized or late response
holds the plan with `budget_exceeded` even for optional advice. Manager
records the observed bytes and completion evidence before raising the hold.

Each socket read uses the time still available, including reads within a
single header line, chunk size or trailer. A stream of small fragments
cannot renew the wait. Manager checks the deadline again after recording
the response evidence. The measured transport time excludes the journal
write. A late write holds the run and preserves the measured usage.

The deadline governs dispatch and acceptance. OS scheduling, process
startup, socket cleanup or a local write can delay the command's return.
An interrupted body retains its observed byte count and prefix digest.
Until the stage outcome is durable, recovery holds the attempt as
`possibly_sent` and will not dispatch it again.

Explicit truncation, incomplete bodies, empty output and invalid provider
envelopes hold without automatic resubmission. A provider that omits its stop
reason is recorded as `not_reported`. Normal schema and evidence checks still
apply. An uncertain send stays held for reconciliation. Keep its journal.

Use `manager-sensei initiative plan-explain --input request.json --json`
with the intended route flags and files to inspect requested values, effective
limits, sources, method selections and minimum fresh calls without dispatch.
The [planning guide](initiative-planning.md) covers intake limits and replay.
The [rehearsal guide](notes-rehearsal.md#live-dispatch-and-feedback-limits)
describes independent coder and child accounting.

## Manager stage names

| Role | Stable route ID | Environment stage suffix |
| ---- | --------------- | ------------------------ |
| Product Manager | `pm` | `PM` |
| System Architect | `architect` | `ARCHITECT` |
| Tech Lead | `tech-lead` | `TECH_LEAD` |
| Model-backed advice added by a planner persona overlay | `advice-<registered-id>` | `ADVICE_<NORMALIZED_ID>` |
| Stage 2 rehearsal coding | `stage2-coder` | `STAGE2_CODER` |
| #106 pilot coding | `pilot-106-coder` | `PILOT_106_CODER` |

Changing the prompt persona without adding a distinct model-backed advice stage
does not create a new route. Stage IDs use uppercased, underscore-normalized
environment names; collisions and unknown registered planner stage overrides
fail before calls. A stage override applies to the initial call and its repairs.
The planner uses its existing route/workflow journal binding for recorded
attempts, and sealed publication replays the saved payload without rerouting.
`manager-sensei initiative plan-explain` shows selected routes and sources
without calling any provider or requiring credentials. Model-backed planning
does not need `--planner-config` when other configured sources supply the route.

## Manager's checked-in default and historical comparison

The repository's economical Manager default is
`cloud-ollama/deepseek-v4.1-flash:1214`, the [model ID Ollama documents
for direct API requests](https://ollama.com/library/deepseek-v4.1-flash:1214-cloud).
It is hosted inference, not a quota-free local model. The [accepted #106 live
run](pilot-106.md#accepted-live-run) reported the historical `:1214-cloud`
spelling for the direct coder; Ollama uses that spelling in its local CLI
relay example. The current direct spelling and expanded stage coverage are
**candidates**, not new live qualifications. All newly registered advice stages inherit the tool default
unless their registered ID is separately configured.

| Entry point | Previous qualification or legacy route | New configuration |
| ----------- | -------------------------------------- | ----------------- |
| Product Manager | `local-ollama/deepseek-v4.1-flash:1214-cloud` (local relay) | Direct DeepSeek Flash candidate; vendor direct spelling and different adapter |
| Architect | `local-ollama/glm-5.2:cloud` (hosted GLM via local relay) | Direct DeepSeek Flash candidate |
| Tech Lead | `local-ollama/deepseek-v4-pro:cloud` (hosted Pro via local relay) | Direct DeepSeek Flash candidate |
| Custom registered advice | Optional Kimi integration specialist used in qualification | Inherits direct DeepSeek Flash candidate unless configured |
| Stage 2 coding | `cloud-ollama/glm-5.3-flash:cloud` (direct hosted GLM) | Direct DeepSeek Flash candidate |
| #106 pilot coding | `cloud-ollama/deepseek-v4.1-flash:1214-cloud` | Same model family; vendor direct `:1214` spelling, no new receipt |
| Independent rehearsal Review child | Repo-native `.reviewsensei.yml` selects `cloud-ollama/deepseek-v4.1-flash:cloud` | Native Review remains independent of Manager's inherited default |

The previous PM, Architect, and Tech Lead route evidence is in the [installed
planner qualification](live-planner-qualification.md#route-configuration).
Stage 2's GLM 5.3 and Architect's GLM 5.2 are no longer selected by the Manager's
checked-in default. Their historical routes, and the Tech Lead Pro route,
are available in an explicitly activated
[benchmark config](../examples/initiative/historical-qualification.sensei.yml).
Copy those settings into a disposable checkout's root `.sensei.yml` only
when intentionally reproducing the corresponding prior run. GLM 5.2 **can
consume hosted quota despite using localhost as a relay**; GLM 5.3 consumes it
directly. The [optional integration specialist](configurable-personas.md#installed-standalone-live-qualification-135)
can be overridden with `SENSEI_MANAGER_ADVICE_INTEGRATION_SPECIALIST_MODEL`
only when registered; changing providers also requires choosing a model for
that provider. Selecting or explaining any of these routes does not execute it.

To inspect a temporary **Manager-only** OpenAI override without consuming quota:

```sh
SENSEI_MANAGER_PROVIDER=openai-compatible SENSEI_MANAGER_MODEL=gpt-4.1-mini \
  manager-sensei initiative plan-explain --json
```

The model shown is illustrative. A separately authorized local live run
requires the existing `OPENAI_API_KEY` environment binding. The zero-call
explain command needs no key. A project-wide provider+model pair uses `SENSEI_PROVIDER`
and `SENSEI_MODEL` instead, but only where the consuming adapter is qualified.

## Example configuration

```yaml
schema: 1
llm:
  default:
    provider: openai-compatible
    model: gpt-4.1-mini
  tools:
    manager:
      stages:
        architect:
          model: gpt-4.1
    review:
      stages:
        primary:
          provider: cloud-ollama
          model: your-qualified-ollama-model:cloud
```

Use existing provider credential environment bindings separately. Never set
credentials in this file or in a GitHub repository variable. `SENSEI_STAGE_ROUTES`
is an optional bounded JSON object for hosted environments that cannot export
dynamic stage variable names (for example
`{"manager":{"advice-storage":{"model":"your-model"}}}`). This is the same
priority as named stage environment variables; contradictory same-tier values
are an error. Live qualification and runtime credential availability are
separate from this configuration contract.

The route settings alone never start inference. Stage 2 requires an explicit
`--live-llm` or `--no-live-llm` choice. Pilot #106 requires `--live` or
`--offline-dry-run`. Stage 1 always stays deterministic.

The rehearsal scripts freeze the coder route and the Review child's independent
`review/primary` route before generating code. Legacy
`REVIEWSENSEI_CLOUD_MODEL` (Stage 2 coder) and `PILOT_106_MODEL` (#106 coder) are
model-only aliases for those stages. `REVIEWSENSEI_PROVIDER` and
`REVIEWSENSEI_MODEL`, when present, are scoped to the Review child, not the coder.
Rehearsal receipts distinguish the selected child route from coder usage. The
pinned child command's actual upstream usage is unknown when its native output
does not report it; a child CLI invocation is not a measured upstream token or
call count. Manager's own first-party OpenAI transport omits a temperature
override; its existing response-byte budget is not an API token budget. The
older rehearsal Review children still own their request parameters, including
their pinned implementation's legacy completion limit field; a configured
reasoning model needs qualification on those children separately.

### Independent Review 0.9.5

The native execution bridge also verifies a separately pinned Review 0.9.5
installation. Its live child requires an explicit model from the Review
namespace. The local profile accepts an explicitly selected local model.
The deep-verification profile checks its configured model against the
pinned capability. An unsupported model or reasoning setting stops before
inference. Manager-only overrides cannot select this child's route.

Use block mappings in the native Review configuration. The 0.9.5 parser
rejects inline YAML mappings. For example, the repository's current
native configuration includes this hosted pair.

```yaml
schema: 1
inference:
  backend: cloud-ollama
  model: deepseek-v4.1-flash:cloud
```

A successful `review-sensei plan` verifies zero-call configuration only.
The child still needs separate live qualification for the proposed use.

## Rehearsal events and live evidence

[CLI controls](../.github/workflows/ci.yml) run on pushes and pull requests.
The `stage2-offline` job runs Docker and Playwright with `--no-live-llm`.
It checks settlement and zero provider calls before uploading
`stage2-offline-report`. The test suite also runs the [#106 pilot](pilot-106.md)
in offline dry-run mode, including its negative controls.

Manager CI has no automatic or manually dispatched live LLM rehearsals.
Live provider qualification is **not run**. A passing offline report proves
only the deterministic checks. The separate [ReviewSensei workflow](../.github/workflows/review-sensei-review.yml)
continues to review pull requests.

Live runs require a separate local decision about cost, quota and the
configured routes. The [Stage 2 runner](notes-rehearsal.md#setup-execution-and-teardown)
accepts `--live-llm`. The [#106 runner](../examples/pilot-106/run_pilot_106.py)
accepts `--live`. Inspect the resulting report for provider usage, coverage
and unsettled findings. Neither a rehearsal nor a historical receipt grants
delivery or approval on a new head.

## Reasoning and provider-native settings

Add a portable `reasoning` value where you would configure the model. Local
environment variables use the parallel names
`SENSEI_REASONING`, `SENSEI_MANAGER_REASONING`, and
`SENSEI_MANAGER_<STAGE>_REASONING`. Planner callers can pass
`--llm-reasoning`. Unset makes no reasoning request; explicit `off` only
works if the selected adapter/model has a real off setting. In YAML, unquoted
`off` remains text; boolean `false` is not a reasoning setting. Levels use exact
capability mappings, not fuzzy model names or a fallback tier.

Manager consumes the same versioned, non-selecting provider capability
metadata as the other Sensei CLIs. For Manager's first-party Chat Completions
profile it explicitly admits [`gpt-6.2-sol`](https://developers.openai.com/api/docs/models/gpt-6.2-sol)
at `medium` (shared minimum); [`gpt-6.3-astra`](https://developers.openai.com/api/docs/models/gpt-6.3-astra)
at `low`, `medium`, `high`, or native `xhigh` but not `max`; and legacy
[`gpt-5.1`](https://developers.openai.com/api/docs/models/gpt-5.1) at `off`
(mapped to `none`), `low`, `medium`, or `high`. This transport does not use
Responses or persistent reasoning. A model-only route does not acquire
capability controls merely because its name is supplied. An unqualified
reasoning option fails before a provider call; this metadata does not attest
account access or a live provider result.

Native settings are available in YAML or the invocation API only. At the
selected scope, name only its provider and only adapter-declared settings:

```yaml
schema: 1
llm:
  tools:
    manager:
      stages:
        architect:
          provider: openai-compatible
          model: gpt-5.1
          reasoning: medium
          provider_options:
            openai:
              max_completion_tokens: 4096
```

The first-party adapter also accepts native `reasoning_effort` when supported by
the exact model; it must agree with a simultaneously configured portable
`reasoning` intent. A higher scope can replace the native option block.
Changing provider, endpoint, or model clears lower tuple-bound options; explain
and reports identify discarded sources. A standalone portable reasoning intent
applies to the final selected route, including its first provider binding.
An unsupported intent fails before dispatch. Explain and run evidence retain the actual profile and catalog digest
for qualified settings. Effective options participate in the planner's frozen
workflow identity. Existing pinned Review rehearsal child versions fail closed
if asked to forward these settings; prefer a Manager-scoped override instead
of a global reasoning setting in those rehearsals. Direct Manager planner/coder
transport is separate from those children.

### First-party OpenAI and native Codex planner routes

Select `openai` in planner JSON, an overlay, `.sensei.yml`, route environment
variables, or `--llm-provider openai` when you mean the first-party OpenAI
Chat Completions API. It stays `openai` in explain and requested route receipts,
uses `OPENAI_API_KEY`, and is bound to
`https://api.openai.com/v1/chat/completions`. It rejects an alternate credential,
endpoint, or Responses protocol. Legacy `openai-compatible` portable
configurations without a URL keep the existing first-party Chat default;
native compatible configurations still require a URL. Existing legacy
configurations do not silently change their provider identity.

Use `codex` for the native account-backed planner CLI. This example uses
synthetic model and version values. Configure the model that your account
supports and the local executable version qualified for the adapter.

```json
{
  "default": {
    "provider": "codex",
    "model": "fixture-codex-primary",
    "reasoning": "high",
    "provider_options": {
      "codex": {
        "executable": "/absolute/path/to/codex",
        "protocol": "codex-exec-jsonl/1",
        "version": "41.2.3",
        "reasoning_efforts": ["medium", "high"],
        "account_home": "/absolute/path/to/dedicated-existing-codex-home"
      }
    }
  }
}
```

The POSIX adapter requires an explicit `protocol` and compatible CLI `version`
in the profile. Set `reasoning_efforts` to the supported levels for that model
and executable when requesting `reasoning` or `reasoning_effort`. Each entry in
`stages` or a persona overlay can select its own provider, model and profile.
When a stage changes models, give that stage its provider options as well so
it has its own compatibility declaration. Explain checks the declaration
locally. It cannot establish account access to the model.

The executable resolves on `PATH` if omitted. Set `account_home` or
`CODEX_HOME` explicitly. The account home must already have a ChatGPT login and be dedicated
to this work (no global planning instructions or operator-installed skills).
`plan-explain --planner-config config.json --json` launches nothing and
reports the exact selected adapter/binary digest and expected version.
Native attempt receipts record the profile and selected reasoning effort.
The [planner output schema](../schemas/planner-v1.schema.json) covers the
workflow, run receipts, and individual stage receipts.
`--check-credentials` also checks the local account-home prerequisites, not
online entitlement. Actual planning verifies binary, version and login status
before reserving the first inference dispatch. It uses a fresh working
directory, ephemeral one-turn process, bounded stdin/JSONL capture and the
same validated stage outputs, usage, restart and replay journal as HTTP.
A missing native profile, unsupported version/model/effort, unexpected tool
event, incomplete turn, or uncertain response holds; it cannot fall back to
HTTP. The pinned event stream does not attest served model identity, so
observed identity stays unknown when the protocol does not report it.

To reproduce the native transport, API codec, zero-call replay and cold
restart controls offline, run `python -m unittest discover -s tests -p
test_native_planning_routes.py` from the source root. Set
`MANAGER_SENSEI_CLI=/absolute/path/to/venv/bin/manager-sensei` to exercise the
installed wheel. These tests never sign in or invoke real inference. Live
qualification, account availability, and Muse native planning remain separate
from the fixture evidence in this slice.


### Native Gemini CLI planner profile (offline candidate)

Set `provider` to `gemini-cli` and `model` to the explicit model ID on the
stage that needs Gemini CLI. This headless adapter runs on POSIX. The profile
is fixture-only. Production execution and
`plan-explain --check-credentials` refuse with
`provider_route_qualification_required` before any process launch, even if
`GEMINI_CLI_API_KEY` is set. An API key alone cannot qualify the native route.
Declare `provider_options.gemini-cli.protocol` as `gemini-headless-json/1` and
set `provider_options.gemini-cli.version` to the expected compatible CLI
version. Set `provider_options.gemini-cli.executable` to the absolute executable
or leave it unset to locate Gemini on PATH. After fixture admission, Manager
checks for the configured fixture binding, then runs `--version` without
credentials and compares its plain version output with the declared version.
In fixture transport,
the synthetic `GEMINI_CLI_API_KEY` is independent of the native HTTP
`GEMINI_API_KEY`. Explain is zero-call and does not assert model access.
The adapter supports Gemini's own reasoning and output-token defaults.

The adapter opens a fresh Gemini home for each written stage input, uses
a single-model availability chain with one attempt and no tool use, and
requires one clean headless JSON result with zero tools. Any warning in the
response envelope holds the stage with `invalid_cli_envelope`. Manager also
holds the stage when single-model statistics report multiple requests,
including retries, and records the spent dispatch in the attempt receipt.
The offline evidence includes Gemini CLI 0.74.1 with a synthetic localhost
provider for successful output and quota failure. Counted fixtures vary the configured model
ID for a selected stage. Changing only Tech Lead's model preserves the
upstream stage records and requires explicit selective replanning.

Gemini's headless statistics report aggregate usage, and utility calls can
use additional models. Manager sums the reported token fields across model
rows. The receipt records `gemini-cli` in `requested_route` and leaves
`observed_route` unknown when the response has aggregate statistics alone.
The synthetic CLI fixture can report the producing model using
`fixture_primary_model`. In multi-model statistics, Manager requires exactly
one request in the identified primary row. An identity mismatch, a missing
primary row or a primary retry holds the stage and retains aggregate usage.
Live admission needs an independently qualified source for the served model.
[Gemini headless output](https://geminicli.com/docs/cli/headless/), [Gemini model routing](https://geminicli.com/docs/cli/model-routing/)

### Held native Muse profile

For a `muse` stage, specify its model ID, `reasoning: high`, and
`provider_options.muse.protocol: muse.cli.staged-jsonl.v1`. Declare the
expected CLI release in `provider_options.muse.version` using
`major.minor.patch`. The model and release are configuration values. Copy
the capability options into a stage override when selecting a different
model for that stage. `plan-explain` reports the selected model, declared
version, fixture dialect and `live_admission: held` without finding,
reading or running a CLI. This profile accepts no executable or account
binding.
The production entry point and credential check stop before any process launch
with `provider_context_exclusion_unsupported`. No account or provider fallback
is attempted. The test-only codec requires a session/run link at sequence 1
and one matching terminal JSON result at sequence 2. A counted synthetic
process exercises four typed planning roles, zero-call replay and a model
change that dispatches only the affected stage. Serving identity, token use
and cost stay unknown because the fixture cannot attest them.

### Optional provider capability confirmation

An embedding host can select `manager_sensei.planner_provider.provider_integration`
inside an explicit outbound privacy scope. Supply a local `ProviderCapabilities`
implementation and an `authorize(RouteRequest)` callback. Supply the SHA-256
identities of the task and policy. The adapter confirms the closed
`sensei.manager.provider-resolution/1` request by returning its digest, or
refuses the whole request. The request identifies the selected provider, model,
adapter, origin, endpoint profile, effective options, provenance and required
capabilities. It carries no credential values. Manager rechecks the exact
route and authorization at its own transport boundary.

The planner budget still owns the call and byte limits. The workspace attempt
journal durably records the sanitized request and route digests before it
permits a send. Each intent authorizes one transmission. An adapter refusal
before I/O releases the attempt. A missing acknowledgement retains the
uncertain attempt in the original journal. A product-managed repair after
a settled response uses a fresh intent and receives a separate usage receipt.
Use the recorded policy and task identities on resume. To disable the adapter
for new tasks, start them outside the provider integration scope.

Usage receipts retain inclusive input, output and total tokens. Cached input
and reasoning units are overlapping subsets. A derived total is labeled
estimated. A provider-reported USD amount is retained as a decimal string.
Hosts can supply a versioned `Price` for a separate local estimate when the
measured token data supports it. Unknown provider cost stays unknown.
`usage_totals` deduplicates identical occurrence receipts and refuses
conflicting copies. It returns `reported_cost_usd` only when at least one
receipt has usage and every counted receipt has a provider-reported cost.
Otherwise the total is null, even if individual receipts have known costs.
Use `unknown_cost_receipts` to identify a partial set. Keep local estimates
separate from reported charges.

The adapter supports Manager's screened planner HTTP
routes and the bounded Gemini fixture. Live Gemini admission and opaque
native routes require separate qualification.

### Protected planner binding and supported-route table (`EN-M3`)

Use `manager_sensei.protected_planner.protected_planner_scope` with a
`ProtectedPlannerBinding` and `ApprovedRoute` entries to bind `outbound_privacy`
and `provider_integration` together around `run_model_planner` or
`resume_manager_run` for one exact `(initiative_id, task_id, workflow,
planner_roles, provider, model, destination, policy_sha256, grant_sha256)`.
Credentials remain in Manager's established `api_key_env` environment lookup
and are never stored in the binding, route table, or receipts.

| Route class | Providers / protocols | Status under protection | Notes |
| --- | --- | --- | --- |
| `loopback_http_fixture` | `local-ollama` (`ollama`), `openai-compatible` (`openai`) on `http://127.0.0.1`, `localhost`, or `[::1]` | Supported fixture | Unpatched stdlib `urllib` over real loopback TCP; final bytes verified pre-send. |
| `injected_opener` | HTTP routes using a patched `urllib.request.build_opener` | Test double only | Explicitly distinguished from `loopback_http_fixture`; refused when `require_unpatched_loopback=True`. |
| `live_http_route` | `openai`, `openai-compatible`, `deepseek`, `openrouter`, `cloud-ollama` over `https://` | Supported with explicit approval | Offline/loopback fixtures never authorize live sends; requires exact approved destination and credentials. |
| `native_cli_fixture` | `gemini-cli` (`live_admission == "admitted"`) | Fixture only | Isolated home and executable SHA-256 pin; live use requires separate qualification. |
| `unsupported_native_cli` | `codex`, `muse`, held `gemini-cli` | Refused before dispatch | No substitute route, fallback, or credential lookup. |
| `injected_transport` | Custom `StageTransport` / opaque callback | Refused before dispatch | Cannot attest exact final serialized transport bytes. |
| `unsupported_http` | Non-loopback `http://`, userinfo/query/fragment URLs | Refused before dispatch | Unverifiable destination; no fallback. |

**Rollback:** To return new work to standalone planning, run outside
`protected_planner_scope` (no Core dependency required; user-configured routes
remain unchanged). Previously admitted drafts, attempt journals, reservations,
and receipts stay bound to their original policy and grant and cannot be
silently downgraded to standalone.
