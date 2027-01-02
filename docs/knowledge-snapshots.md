# Offline knowledge snapshots

Select `snapshot-preview` to check a local `sensei.knowledge/1` artifact.

```sh
manager-sensei snapshot-preview --snapshot snapshot.json --grant grant.json --roots roots.json
```

Supply the grant and roots from the trusted operator's current configuration.
The grant carries `producer`, `extractor`, `scope_digest`, `policy_digest`,
`repositories`, `paths` and `snapshot_digest`. The repository vector is
sorted by ID and each row has `id`, `commit` and `tree`. The `paths` object
maps every repository ID to its list of permitted literal relative paths.
The roots object maps those same IDs to local Git checkout roots. Updating
the authorization or pin vector requires a matching new projection.

Manager checks scope before accessing source and reads the pinned commit's
tree and regular blobs through local Git. Worktree edits do not change the
pinned view. The reader verifies canonical snapshot and fact digests, file
mode, blob identity, evidence byte hash and line bounds. Local limits are
1 MiB per interchange document, 4 MiB per source blob and 32 MiB of distinct
source blobs per preview. The result omits repository IDs, paths and content.

Source verification checks one shared 30-second budget before and after
each Git command. A command already running has its own 30-second timeout,
so elapsed time can exceed the shared budget. Manager discards late results
and starts no further reads once the budget expires.

| Status | Meaning |
| --- | --- |
| `verified` | Complete scoped snapshot with verified source bindings |
| `incomplete` | Missing input or source, incomplete coverage, or a local read limit |
| `stale` | Repository vector, source pin or evidence differs |
| `incompatible` | Unsupported protocol, extractor or required fact kind |
| `denied` | Current producer trust, policy, scope or redaction check failed |
| `invalid` | Malformed artifact or digest mismatch |

The preview exits 0 for `verified`, 2 for invalid input and 3 for other
holds. Automation can also call
`manager_sensei.core_snapshot.verify_snapshot(raw, grant=grant, roots=roots)`.
The preview checks the identity and provenance class of declarations and
generated suggestions. Approvals remain the responsibility of the native
Manager contracts. To disable the preview for new work, omit the explicit
command. Admitted workflows retain their original evidence and authority.

## Impact and selective replanning

Generate an offline Manager proposal from a verified snapshot and a trusted
story scope.

```sh
manager-sensei initiative impact --input impact.json
```

The bundle has four fields. The paths are relative to the bundle directory
or absolute. The inline request uses `sensei.manager.impact-request/1.0`.

```json
{
  "snapshot": "snapshot.json",
  "grant": "grant.json",
  "roots": "roots.json",
  "request": {
    "schema": "sensei.manager.impact-request/1.0",
    "subject": {"repo_id": "example", "repository": "operator/example"},
    "stories": [{
      "story_id": "S1",
      "edits": [{"repo": "example", "path": "orchard.py"}],
      "interfaces": ["orchard.pick"],
      "obligations": ["C-R1"],
      "policies": [],
      "assumptions": {},
      "predecessors": [],
      "retry_repair": false
    }],
    "policies": {},
    "observations": {},
    "prior": {},
    "admitted": []
  }
}
```

Each story has 1–64 concrete edits to paths with verified scoped evidence.
A granted edit without observed evidence holds the story out of
`parallel_batches`, including when the snapshot supplies only generated hints.
`interfaces` identifies changed symbolic interfaces and `obligations`
identifies acceptance criteria. The preview follows reverse callers,
imports and test links, flags unresolved targets without naming them, and
shows relevant approved ADR references. The `advisories` list contains
generated hints. They do not satisfy evidence coverage.

The preview flags competing writes, shared interface migrations and
incompatible assumptions. Explicit predecessor relationships can supply
ordering for overlapping scopes. `parallel_batches` shows compatible
pending proposals and creates no schedule. A report can show independent
ready work alongside a hold.

For reassessment, copy the trusted previous `binding.stories` map into
`prior`, and list story IDs already admitted by the native owner in
`admitted`. Retained entries bind both the original proposal and snapshot
digests. Affected pending proposals receive new identities, including
dependents of changed predecessor proposals. Unaffected or admitted
bindings carry forward. Removed pending proposals are marked for retirement.
The preview cannot modify a journal or supersede an admitted operation.

### Independent policies and retry evidence

The operator supplies `policies` as a map from policy ID to a closed object
with `revision` (a lowercase SHA-256 digest), `adr_fact` (an independently
approved rule fact ID or null) and `retry` (a native architecture retry
policy object or null). The snapshot's policy digest must equal the SHA-256
of that policy map serialized with sorted keys, compact separators and
UTF-8 JSON. A snapshot rule becomes an ADR reference only when the trusted
policy binds its exact fact ID and the rule's subject matches the policy ID.

Each step in a retry path must have a distinct layer ID. The retry owner
must name one of those layers. Both the planner and `project_retry_scope`
reject a path that would collapse two steps into one attempt count.

For retry policies, each native path step specifies an `entry` that names
the exact observed fact symbol for the step. Provide independently observed
attempt counts in `observations`, keyed by verified symbol fact ID. Each
observation has `attempts` (including the initial attempt), `backoff` and
`jitter` (booleans or null for unknown). Snapshot facts anchor these
observations to committed evidence. The preview does not measure runtime
attempts.

Each observed `attempts` value is an integer from 1 through 1,000,001.
An observation can exceed the policy's `max_total_attempts` ceiling of
1,000,000 so that the preview can report a violation. The `before` and
`projected` fields multiply the factors across up to 64 layers. The
largest product has 385 decimal digits. Use a JSON parser that preserves
arbitrary-precision integers when reading these fields. Converting a
product to a JavaScript `Number` can lose precision or yield `Infinity`.
For the policy decision, use the returned `status` and `violations`.

When a story explicitly selects `retry_repair`, Manager projects a reduction
to one attempt for non-owners whose exact path appears in its edit set. It
checks the residual multiplicative bound, owner and other retry obligations
against the approved native policy. Backoff and jitter apply only to
layers still retrying after the projection. A layer reduced to its
initial attempt has no remaining retry delay. Missing attempt observations,
or unknown required delay evidence on layers still retrying, leave the
corresponding result or obligation unknown. Manager can suggest separate
work for a remaining out-of-scope non-owner. The suggestion carries no
scheduling or authorization. A compliant retry control reports `no_change`.

### Model planner preflight

```sh
manager-sensei initiative plan --input initiative.json --proposal-source model --impact-input impact.json
```

The standalone model planner checks the bundle and native source and scope
before route resolution. The current planner can generate only single-repository
drafts. The offline impact preview can compare multiple repositories.
The model route receives selected operator-supplied criterion IDs, story
structure and concrete edit paths through the normal sanitizer. Snapshot
facts, observations and hints stay local. Manager checks the resulting
delivery against the selected stories, criteria, edit sets and ordering.
A failed or no-change impact preflight makes zero planner calls.
An `impact_hold` exits with code 3 and returns `ok: true` on stdout,
with the receipt in `data.receipt` and `data.plan` set to null.
Manager writes a receipt file only when `--plan-receipt-out` is supplied.
If the exclusive writer fails with a local I/O error, the CLI exits with
code 4 and returns `ok: false` with `error.code: local_operation_failed`.
The same hold and receipt remain in `data` for inspection.

The planner keeps the impact binding in the draft and rechecks it on replay.
Changed persona projections require the existing explicit replan switch
before fresh calls. Omit `--impact-input` for a new standalone draft that
does not use impact evidence. Native approval and admission still apply.

## Optional Sensei Core activation modes (`EN-M1` / `EN-M2`)

Sensei Core is strictly optional. Unchanged invocations stay in `standalone`
mode and never import `sensei_core`. Operator activation uses the explicit
`sensei.activation/1` profile contract (`--core-profile PATH`), per-invocation
override (`--core-mode standalone|preview|enabled`), and read-only diagnostic
(`--core-explain [--json]`).

### Runnable synthetic examples per mode

```sh
# 1. Explain readiness without opening credentials or performing effects (JSON or human)
manager-sensei --core-explain --json --core-profile profile.json --core-workflow initiative
manager-sensei --core-explain --core-profile profile.json --core-workflow initiative

# 2. Standalone (default; works identically with Core absent or installed)
manager-sensei initiative impact --input impact.json
manager-sensei initiative plan --input initiative.json

# 3. Preview (read-only verified impact, story table, batches, estimated work; zero writes/dispatches)
manager-sensei initiative impact --input impact.json --core-mode preview
manager-sensei initiative plan --input initiative.json --proposal-source model \
  --impact-input impact.json --core-mode preview

# 4. Enabled (requires compatible pinned sensei-core; consumes managed projection before routing)
manager-sensei initiative plan --input initiative.json --proposal-source model \
  --impact-input impact.json --planner-config planner.json --core-mode enabled
```

### Diagnostic fields and exit behavior

`--core-explain --json` emits `sensei.activation-explain/1` (and human
`--core-explain` renders the exact matching fields) including `product`,
`workflow`, `route_class`, `requested_mode`, `effective_mode`, `core_version`,
`capability_digest`, `adapter_compatibility`, `capabilities`, `config_origins`,
`effective_limits`, `allowed_effects`, `coverage`, `cache_decision`,
`budget_state`, `status`, `reason_code`, `next_action`,
`authorization_granted: false`, and `effects_occurred: false`.

| Condition | Exit code | Behavior |
| --- | ---: | --- |
| Standalone unchanged / preview ready / enabled ready | `0` | Normal result or read-only preview |
| Activation hold (`core_absent`, `incompatible_build`, `unsupported_capability`, `stale_grant`, `admitted_downgrade_forbidden`) | `1` | Structured refusal before route resolution, credentials, or writes |
| Malformed profile / duplicate key / invalid mode / invalid CLI | `2` | Refused before effects |
| Native impact hold (stale pin, missing peer, retry residual violation) | `3` | Advisory hold with `delivery_authorized: false`, `calls_made: 0` |

### Native fallback, explicit refresh, and per-workflow rollback

- **Native fallback:** Standalone `initiative impact --input ...` and
  `initiative plan` run entirely without `sensei_core`.
- **Explicit refresh:** Managed projections refresh changed pins only when
  explicitly authorized (`allow_refresh=True`), invalidating only affected
  pending stories while preserving already admitted story identities and
  receipts. Missing mandatory peers hold without fetching peers or inferring
  coverage.
- **Per-workflow rollback:** To return one workflow (e.g. `backlog`) to
  `standalone` while keeping another (`initiative`) in `preview` or `enabled`,
  set `"mode": "standalone"` for that workflow in the operator profile or omit
  activation flags for new work. Previously admitted enabled drafts and
  attempt journals remain bound to their original protection and cannot be
  downgraded to `standalone`; if the required Core adapter is missing, resume
  holds with `core_absent` or `incompatible_build` until the compatible build
  is restored.
