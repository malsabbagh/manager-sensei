# Check the QA route before a local run

[Manager #17](https://github.com/malsabbagh/manager-sensei/issues/17)
covers several routes. This control applies to fresh local QA in
`dispatch` and `submit`. Continue to use the [native pilot](native-pilot.md)
commands in a trusted installation with a trusted operator. Only the
approved local checks and inputs belong in this environment.

## Before reservation

The task must permit both `read_source` and `local_test` with no write
scope. The adapter freezes the exact plan bytes, checks the SHA-256 and
required criteria, and probes `qa-sensei capabilities --json`, `schema
export` and `schema candidate`. The adapter validates the entire canonical
documents against [the installed profile](../manager_sensei/qa_adapter.py).
The pinned controls use QA 0.1.0a2, a clean Git source and the
`python-json-check/1` runner. No check runs during the probe.

| Refusal | Meaning |
| --- | --- |
| `qa_scope` | Missing read or test permission, or excessive authority. |
| `qa_capabilities_unknown` | The CLI failed to supply a readable inventory or schema. |
| `qa_unsupported` | A required operation is absent. |
| `qa_unqualified` | The profile, limits, inventory or schema differs from the tested one. |

An invalid input or exceeded plan bound also refuses. No failed admission
reserves a handoff or commits a submission. Correct the inputs or qualify
the route separately. The adapter never selects another executable to
recover a failed probe.

## Limits and evidence

The QA profile allows at most 262,144 plan bytes, 32 checks and 1–60
seconds per check. QA enforces 1,048,576 combined output bytes and
16,384 observation bytes per check. Manager bounds native output and
artifact reads at 1 MiB, gives the QA run process 2,010 seconds, and
retains the original task and handoff limits. Check execution belongs
to QA. Process supervision alone cannot attest to downstream activity.

The private journal stores `native.qa_admission` in the result of the
`dispatch.v1` operation. This redacted record binds the operation, runner,
local destination and limits. It includes digests for the launcher, plan,
policy, profile, approvals and contracts. The dispatch event itself
contains private paths and settings. The baseline exception in the native pilot allows local qualification before
later decisions. The record grants no additional permission.

Manager compares the admission again before candidate selection, before
executing checks and before exporting the completed bundle, including
during `resume`. A change after reservation leaves the original operation
and charge visible. Preserve the original evidence. Recovery can read a
completed bundle without repeating checks. An incomplete run stays held.

Existing journal observations and retained bundle import keep their
original verification rules. The launcher and CLI document checks rely
on trusted installed code. They do not establish package provenance or
runtime isolation. External authorization services, provider disclosure,
token limits and monetary caps require separate qualification. A local
check result supplies no evidence of live inference or spend.

[Installed tests](../tests/qualify_admission.py) exercise both entry points,
record contents, permission checks, input bounds, profile changes, changed
authority at the execution boundary and recovery after export was held.
