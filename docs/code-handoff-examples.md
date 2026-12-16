# A frozen candidate and a later Code decision

These are proposed consumer examples for [Manager #8](https://github.com/malsabbagh/manager-sensei/issues/8),
[Code #83](https://github.com/malsabbagh/code-sensei/issues/83) and
[Manager #9](https://github.com/malsabbagh/manager-sensei/issues/9).
They use a synthetic addition task, one implementation and one local review
obligation. No example authorizes dispatch, publication, acceptance or a live
provider. The current journal rejects both examples as native receipts.

## What the consumer can infer

| Input | Allowed conclusion | Still required |
| --- | --- | --- |
| Acknowledged proposal only | Wait for manual application and checks on the original command. | Freeze the candidate. A lost or uncertain response requires owner reconciliation. |
| [Frozen observation](../examples/code-handoff/frozen.json) | Review and QA may inspect the same read-only candidate. Code remains pending. | Independent review, Code acceptance, QA and continuity. |
| Matching review with complete coverage | Manager has a result to return to Code for the original obligation. | Code must verify the import and its own gate. QA and continuity are independent. |
| [Accepted result](../examples/code-handoff/accepted.json) plus the verified review and Code gate | The original Code operation has settled. | Require QA for the same criterion and candidate, then continuity and a fresh current-source check. |
| Accepted result and independent QA pass | The three product observations agree. | Manager must still check continuity, evidence, outstanding effects and current policy. The hosted App verdict is independent. |

[Observations](../examples/code-handoff/observations.json) stand in for the
retained handoff, patch, developer checks, review, Code gate and QA facts.
An adapter must obtain these facts from trusted policy and verified native
bytes. A result cannot supply its own verifier or replace a missing receipt.
The sample assumes the initial baseline, task authority and route admission
are already established. It never emits a readiness decision.

The identifiers bind the task revision, original handoff, command and Code run
across both snapshots. The task maps native `propose_patch` to `implement`.
The request permits no publication. Code's `file-replacements/1` proposal
rewrites the whole file, while Git retains an unchanged context line. Both
change subtraction to addition. The proposal hash covers the original UTF-8
`proposal` including its final newline. The candidate's `diff_sha256` covers
the separate `git_diff` bytes including their final newline. Comparing these
two hashes for equality would reject the correct application. The test pins
this particular pair independently. It does not verify arbitrary applications:
that needs Code's native verification of the baseline and resulting files.
Commit, tree, path and run identifiers here are illustrative.
The [Code-side frozen sample](https://github.com/malsabbagh/code-sensei/blob/4caa170c76244e4ece12ff97c8fa8788685e2207/docs/examples/code-handoff/frozen.json)
is byte-identical (`6020e63dd7a115152d46f7d39738274542d48cea7221ff77a43175edcdaffe77`).
The [producer control](https://github.com/malsabbagh/code-sensei/blob/4caa170c76244e4ece12ff97c8fa8788685e2207/tests/test_frozen_handoff.py)
is distinct from this consumer example. Only Manager models the later
accepted projection here.

The candidate hash covers all fields of `sensei.candidate/1.0`.
The acceptance links to SHA-256 of the **original file bytes** of
`frozen.json`, including its final newline. Other JSON value hashes use
sorted compact UTF-8 without a trailing newline. The check list is ordered.
The review digest binds the one Manager-owned request. A changed file, task,
run, review, fixture, environment or patch requires new evidence.

## Boundaries and replay

[Code at a3e23515](https://github.com/malsabbagh/code-sensei/blob/a3e23515645df9db767812439cb53c5d4380e831/src/code_sensei/candidate_receipt.py#L129-L164)
can observe a candidate with `independently_accepted=false`.
[Manager at 386edfeb](https://github.com/malsabbagh/manager-sensei/blob/386edfeb46b2a9ef1df0119061b173e30df3c22a/manager_sensei/core.py#L465-L502)
still requires a passed Code result. The fields here describe proposed
adapter projections. They do not extend either native wire format.

Run `python -m unittest discover -s tests -p test_code_handoff.py -v`.
The [test consumer](../tests/code_handoff_example.py) compares the archived
inputs locally, without starting a process. The tests reject an ineligible
review even when the sender recomputes its hash. Re-reading the pair is
deterministic. Crash recovery, single invocation accounting, the qualified
importer and journal transitions require their own integration proofs.
