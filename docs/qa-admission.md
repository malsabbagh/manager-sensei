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

## Keep the baseline checks fixed

On the [keyed route](keyed-review.md), prepare the full QA check list
before qualifying the baseline. Each new candidate reservation, including
a bundle import, must match the retained baseline plan. Manager compares
the ordered specifications, executable and fixture fingerprints, and
environment. The candidate must have the same fixture and environment
digests. Its Git revision and plan timestamp are expected to differ.

An added check can share the original fixtures and leave the candidate
identity unchanged. A new or omitted check, including an optional one,
still changes the plan. `qa_oracle_changed` refuses that request before
reservation. A fresh local candidate run rechecks its baseline after
candidate selection, immediately before executing QA. If that read fails,
Manager holds the existing attempt and starts no check. Keep the original
plan or qualify a new workflow. Previously recorded observations remain
readable.

[Installed controls](../tests/qualify_decision.py) also keep a deliberate
failure outside the passing workflow. The checker reports `failed` with
exit 0 and the expected sum. After a lost QA response, the gate preserves
that failure and the missing independent Review result separately. No
completed QA check runs again.

## A completed check can leave acceptance incomplete

In the [installed decision test](../tests/qualify_decision.py), the same
arithmetic checker runs on the baseline and candidate. Baseline qualification,
Code settlement and fixture Review pass. On the candidate the checker exits
0 and observes the expected sum of 5, but reports the required check as
`skipped`. The [QA contract](https://github.com/malsabbagh/qa-sensei/blob/8e81258c45ecf58872321c43bb0cb746b710c0c6/README.md#L55-L75)
distinguishes completed execution from acceptance.

| Command | Exit | Result |
| --- | --- | --- |
| `qa-sensei report` | 0 | Execution completed, evidence integrity passed and the verdict is `incomplete`. |
| `qa-sensei verify-export` | 0 | The restored bundle reproduces the original export bytes. |
| `qa-sensei gate` | 2 | The required check remains skipped. |
| `manager-sensei gate --decision --require-current` | 3 | The decision is `blocked`. Only the original QA operation needs reconciliation. |

Manager preserves the skipped outcome and records no verified failure.
After moving the source and run directories away, the test restores the
bundle from the journal and compares the retained gate bytes with the
original response. A fresh QA gate names the restored paths and returns
the same verdict. The observation log still contains one candidate check.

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
contains private paths and settings. The native pilot allows baseline
qualification before later decisions. The record grants no additional permission.

Manager compares the admission again before candidate selection, before
executing checks and before exporting the completed bundle, including
during `resume`. A change after reservation leaves the original operation
and charge visible. Preserve the original evidence. Recovery can read a
completed bundle without repeating checks. An incomplete run stays held.

Existing receipts stay readable. Previously recorded imports keep their original
verification rules. Ordinary profiles rely on trusted installed
code. The keyed pilot adds a narrower build check described below. Neither
route provides runtime isolation. External authorization services,
provider disclosure, token limits and monetary caps require separate
qualification. A local check result supplies no evidence of live
inference or spend.

[Installed tests](../tests/qualify_admission.py) exercise both entry points,
record contents, permission checks, input bounds, profile changes, changed
authority at the execution boundary and recovery after export was held.

## QA package for a new keyed pilot

Install the [four qualified wheels](native-pilot.md#qualification) together
using pip and the same POSIX virtual environment. The keyed Code profile
uses the QA wheel built from the approved source checkout. Reproduce the
published evidence with the pinned build tools, file modes and timestamp.

| Checked identity | SHA-256 |
| --- | --- |
| QA 0.1.0a2 archive | `e8d7156748a7abdbc224933de78f3ae9ca98c2551817730ef65f4885f5081976` |
| 23 original members, excluding rewritten RECORD | `d3b72f40b752e3449cec1dfeae6f308b5cf4ae71c2a9297785ede6b1f3f1a86d` |

The [installation check](../manager_sensei/qa_install.py) reads the pip
`archive_info.hashes.sha256` and any legacy `archive_info.hash`,
requires a matching console script in RECORD, verifies the
interpreter and resolves the module and contract package. It hashes each
file and then hashes the compact sorted JSON of member paths to their
hex digests. Generated bytecode caches are outside this comparison.
Python, pip, the private environment and its import settings remain trusted.

New keyed admissions use `sensei.manager.qa-admission/1.1` and require
the exact `installation` field. Missing or changed fields hold the work.
Every keyed local probe selects the required build from the approved
plan. This also applies during recovery and current checks for an earlier
1.0 admission or a reservation that predates admission. A completed bundle
can be verified with the qualified installation. This does not add a
historical installation claim to an earlier journal.

Manager checks the distribution before and after admission probes, before
`verify-export` and around the native gate. After a hold, restore the
original installation and run `resume` to verify the existing bundle
without repeating completed checks. The optional
`gate --require-current` also rechecks it around the candidate probe.
A changed file, origin or launcher holds the operation even when the
capability documents are unchanged. A retained receipt cannot acquire
that evidence retroactively. The ordinary and imported profiles keep their
existing installation requirements. Requalify a different build separately.

### Baseline for the package check

The [merged replay control](https://github.com/malsabbagh/manager-sensei/actions/runs/50286999191) at
[`841fcb993`](https://github.com/malsabbagh/manager-sensei/commit/841fcb993c35734c7a58a1111f2c180abb3917c0)
built this exact QA archive from
[`8e81258c`](https://github.com/malsabbagh/qa-sensei/commit/8e81258c45ecf58872321c43bb0cb746b710c0c6).
The Manager wheel in that run had SHA-256
`a2f6f26fc7f40fc162a8caca22d579200e68307840b5d3eb189f6fc624efe85f`.
The Code and Review archives matched the
[original four-wheel qualification](native-pilot.md#qualification).
Both hosts replayed the ordinary, typed and keyed journals. The synthetic
keyed replay checked the freeze and the independent Review receipt along
with both QA exports.

| Runner | Evidence archive SHA-256 |
| --- | --- |
| [macOS](https://github.com/malsabbagh/manager-sensei/actions/runs/50286999191/artifacts/17223565165) | `873741331afe6d564cb7fbfe05f266768061da9e6c50e459ae90547b2519b105` |
| [Ubuntu](https://github.com/malsabbagh/manager-sensei/actions/runs/50286999191/artifacts/17221667802) | `f6486a85820759bb8a731f764b1b74a3f00e4b55d012d52dd973cc3ac2176bf1` |

That run identifies the input bytes. Run the installed controls on the
current Manager revision to qualify the additional runtime checks. GitHub
artifacts can expire. Preserve approved evidence under the local retention
policy and reproduce the qualification when necessary.
