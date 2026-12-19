# Read a native gate decision

Use `manager-sensei gate --db workflow.sqlite3 --decision` for the original
native workflow. To also verify the candidate checkout now, run

```sh
manager-sensei gate --db workflow.sqlite3 --decision --require-current
```

Keep the complete JSON envelope and the exit status with the original
journal. Only a pass exits 0. A held or failed evaluation exits 3. Plain
`gate` and `report` keep their prior output. Operator-only workflows stay
available there and cannot supply native decision evidence.

## How to read the result

The `data` object uses `sensei.manager.decision/1.0`. Its scope is the
local Manager journal. It cannot authorize publication, deployment,
approval or merge. Check `proof_scope` as well as the decision. A
`deterministic_fixture` pass demonstrates the fixture only.

| Decision | Meaning |
| --- | --- |
| `failed` | A native failure is bound to its original task, reservation, receipt and retained evidence. It stays visible even if another task or effect still needs reconciliation. |
| `needs_decision` | An approval or other recorded decision is outstanding and there is no verified failure. |
| `blocked` | Other required proof is incomplete, inconsistent or stale. A missing checkout or changed revision cannot satisfy a current check. |
| `passed` | The full native gate passed and any requested current check succeeded. Without `--require-current`, `current_candidate` is null and the result is historical. |

Manager reads the plan, receipts and acknowledgments in one transaction.
It derives all five mandatory stages from the original plan. No task filter
or caller-supplied result is accepted. Baseline QA qualifies its own subject.
Final Code acceptance, independent Review, candidate QA and continuity
must bind the complete candidate. A waiting Code checkpoint enables
inspection only. Each row names the task, role, purpose, producer and
required criteria. Identical criterion names in different rows are distinct
obligations. Native v1 has one immutable task revision, 1. The journal
revision advances with commands.

`state` and `outcomes` retain observations. An external statement that a
check failed does not establish a verified native failure. Consult
`unresolved_operations` even for `failed` decisions. Its IDs identify the
original work to reconcile. The per-task obligation digests reference
the exact strings in the retained receipt. Missing usage and cost stay
null. Readback performs no implementation, inference, settlement or QA
test. The optional [current probe](../README.md) inspects the original
checkout using that initial snapshot, after releasing the transaction.
It reopens the journal and compares the file identity, plan, report and
proofs before returning. A missing or inconsistent probe result cannot
verify the candidate.

### A failed assertion and an unresolved QA check

When a task expects QA to pass, a verified mismatch on a required task
criterion can coexist with a timeout on another check. In the
[installed invoice tests](../tests/qualify_catalog.py), the invoice checker
exits 0 but reports 325 cents against 725 expected. The other check times
out. In either order, QA records `failed` and `blocked` respectively.
Manager reports `verified_failure: true` and the decision is `failed`
(exit 3). The QA task stays `blocked`, effects stay `unknown` and
`unresolved_operations` retains the original handoff. Delivery stays held.

The decision uses the acknowledged receipt and the retained native gate
and checks. A baseline that explicitly expected the mismatch stays
inconclusive with the timeout. Reading the decision never resolves an
effect or extends the separate [result example](protocol-v1.md#qa-reconciliation-obligation).

## Reproduce the digests

Each digest uses SHA-256 of compact, key-sorted UTF-8 JSON with Unicode
preserved and nonfinite numbers refused. Inspect the original trusted
journal at the recorded revision. Preserve the earlier journal and start
a new approved workflow for a change in policy, authority or acceptance.

- `plan_sha256` covers the entire initialized plan. `behavior_sha256`
  excludes only the approval records.
- `policy_sha256` covers an object with the decision `schema`,
  `behavior_sha256`, original `approvals` and `require_current` boolean.
- `evidence_sha256` covers the ordinary `report` data object. Its receipts
  bind the original artifact digests. `candidate_sha256` covers the whole
  candidate, when present. The timestamp `evaluated_at` is independent of
  these stable digests.
- Each `profile_sha256` covers the role's route. The subject, receipt and
  native operation digests cover the receipt's candidate, the complete
  receipt and the corresponding operation in that report. Missing inputs
  are null. The decision omits free-form receipt messages and file paths.
  Keep IDs and digests private unless verified safe for disclosure.

[CLI controls](../tests/test_gate_decision.py) exercise policy changes,
unknown effects and a complete plan with nondefault task IDs.
[Installed controls](../tests/qualify_decision.py) preserve an exit-zero
behavioral failure while Code is pending, verify a complete pass and
reject an untracked input without losing the historical decision.
This read path uses the existing trusted local journal and adds no
external policy lookup, remote authorization or new durable event.
