# When the offline planner needs an authored design

In a fresh scratch directory, point `SKILL_DIR` at the copied planning skill.
This synthetic PRD concerns two workers. It needs no worker, account or model.

```sh
rc=0
manager-sensei initiative plan --input "$SKILL_DIR/assets/handoff-request.json" \
  --json > handoff.envelope.json || rc=$?
test "$rc" = 3 || exit 1
python3 -c '
import json, sys
data = json.load(sys.stdin)["data"]
if data["valid"] or data["plan"] is not None or data["diagnostics"][0]["code"] != "requirement_mapping_required":
    raise SystemExit("Stop. The installed CLI did not hold the unmapped request.")
json.dump(data["interview"], sys.stdout, indent=2)
' < handoff.envelope.json > handoff.interview.json
```

The two redirected files are the entire output. Keep the original request and
its digest with the interview. A hold has no valid plan or approval digest.
On older CLI versions, inspect any proposed criteria against the original
text and reject an unrelated example even if the command exits successfully.

## Turn the interview into a proposal

Preserve each line verbatim. Keep supplied facts separate from proposed
decisions. Here is one possible design for the example.

| Input | Proposed story and dependency | Independent evidence |
| --- | --- | --- |
| R1 | S1 records an immutable checkpoint and checks the received digest before transfer. | Accept matching bytes. Change one byte and show zero submissions. |
| R2 | S2 depends on S1's checkpoint format and queries the original operation by ID before retry. | Drop the reply after acceptance, restart and observe one submission and one charge. |

Propose a combined test that drops the reply and then replaces the artifact.
The replacement must never reach the second worker. Retain the original
operation and its receipt. Ask which modules own the checkpoint and lookup,
which files may change, and which independent profile and oracle the owner trusts.
Use only decisions and evidence supplied for this project.

For a real request, map each R line to a criterion, its observable result,
story IDs, allowed paths, interfaces, dependencies and independent checks.
Identify combined and landed checks separately. If a decision is missing,
return the editable mapping and that question. Do not invent an oracle digest,
an approval, a search deferral or a provider route.

## Complete the draft offline

Check `manager-sensei initiative plan --help` for `--mapping`. The completed
[example worksheet](../assets/handoff-mapping.json) fills in the two outcomes,
the dependency, the allowed paths and the independent checks for this exact
intake. Its [oracle](../assets/handoff-checks.json) and profiles are synthetic.
Run the following block in the same scratch directory.

```sh
set -eu
manager-sensei initiative plan --input "$SKILL_DIR/assets/handoff-request.json" \
  --mapping "$SKILL_DIR/assets/handoff-mapping.json" \
  --trusted-profiles "$SKILL_DIR/assets/trusted-profiles.json" --json > handoff.proposal.json
python3 -c '
import json, sys
d = json.load(sys.stdin)["data"]
if not d["valid"] or not d["plan"]:
    raise SystemExit("Stop and inspect the proposal diagnostics.")
json.dump(d["plan"], sys.stdout, indent=2)
' < handoff.proposal.json > handoff.plan.json
manager-sensei initiative validate --plan handoff.plan.json --for-admission \
  --trusted-profiles "$SKILL_DIR/assets/trusted-profiles.json" --json > handoff.validate.json
manager-sensei initiative interview --plan handoff.plan.json --json > handoff.questions.json
```

The four new JSON files contain a proposal, its editable plan, the validation
report and outstanding questions. Verify the exact supplied lines, the
`S1:checkpoint-v1` input to S2, the two separate write scopes, the combined
check and the landed check. Expect `valid=true` and missing authority.
No worker, journal or verification run is created.

For another request use the same intake fields with the project's actual
constraints, profile choices, oracle reference and verified file digest.
Keep the returned request digest, requirement IDs, order and text intact.
Fill the proposed fields in a copy of the worksheet. Use zero or one earlier
requirement ID in each `depends_on` list. Keep paths within the supplied
roots. Record a named output, independent check and measurable outcome for
every story. Complete the design rationale, trade-off, integration check
and any required release check. Recreate the worksheet if the input changes.

This route covers two to eight mandatory stories in one feature with a
baseline. For more complex graphs, waivers or deferrals, use an explicit
reviewed plan and the [validation and digest examples](examples.md). A
structural pass cannot judge whether the design meets the original intent.
Compare it with the request and stop before admission.
