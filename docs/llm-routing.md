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
credentials in this file or in a GitHub repository variable. Rehearsal callers
explicitly map non-secret GitHub `vars` into the matching environment names; they
do not export the Variables or Secrets contexts wholesale. `SENSEI_STAGE_ROUTES`
is an optional bounded JSON object for hosted environments that cannot export
dynamic stage variable names (for example
`{"manager":{"advice-storage":{"model":"your-model"}}}`). This is the same
priority as named stage environment variables; contradictory same-tier values
are an error. Live qualification and runtime credential availability are
separate from this configuration contract.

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
reasoning model needs qualification on those children separately. The older, separately pinned 0.9.5 owned Review verifier in the
native execution bridge is governed by its existing qualification policy and
is not changed by these rehearsal overrides.
