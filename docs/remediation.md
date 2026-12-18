# A bounded correction after a failed review or QA check

Use this manual procedure for [Manager #20](https://github.com/malsabbagh/manager-sensei/issues/20).
A failed plan stays failed. Manager does not transfer authority, money or unused
attempts between journals. A trusted operator owns one private decision log
for the whole task. If exclusive ownership or the remaining allowance cannot
be established, stop. A new database alone cannot authorize any work.

## Keep the original decision

1. Run `manager-sensei report --db PARENT` and `manager-sensei gate --db PARENT`.
   Expect a nonzero gate. Retain both responses, the approved plan, journal,
   events, component state, checkout and evidence privately. Record the complete
   candidate, workflow, task, revision, attempt, operation, native receipt and
   artifact digests, reasons, policy and unresolved operations. Verify the exact
   Review decision and finding or the QA check ID, expectation and observation
   against the original bytes. Missing or conflicting evidence requires a hold.
2. Inspect every reservation, open obligation and possible provider effect,
   including work outside Manager. Unknown delivery, an unresolved run or a
   pending writer blocks competing work. Reconcile with the original owner and
   original operation. Use `resume` only for the recovery step that owner allows.
   Never substitute a passing check, a new run or a waived finding for this step.
3. Reconcile charges against the **original total**. Include every reservation,
   attempt and uncertain exposure, even if no reply arrived. Manager's
   `usage.status=not_aggregated` cannot establish remaining spend. Require
   separate authorization for new spend, changed policy, route, authority or
   scope. Without it, hold.

## Reserve exactly one successor

Before Code runs, have the decision owner confirm one correction, base commit,
writable paths, check set, role profiles, current authority references, remaining
allowances and expiry. Link the new workflow and `implement` task to the
parent record above. Bind the decision digest into the Code command ID and
approved plan via the [keyed admission](keyed-review.md). The plan needs its
own exact approvals. Do not edit either plan after approval.

Use one durable exclusive entry per parent. Record the entire decision and
reservation before dispatch. On a duplicate or lost reply, compare the saved
entry and read the existing operation only. A conflict, partial entry or unknown
outcome stays held. Recheck the parent revision, checkout, limits and authority
immediately before handing work to the sole Code writer. Manager enforces its
own journal limits. Cross-journal accounting and exclusivity are operator duties.

Start a new [native plan](native-pilot.md#create-the-workflow) at the failed
candidate commit. Qualify the unchanged behavioral oracle against that base.
Only Code may propose the scoped fix. Inspect and apply it separately, then
freeze the new candidate. Review and QA only assess it. Repeat developer
checks, independent Review, QA and continuity for the new identity. Earlier
receipts remain historical. No passing result is reused here. Require the new
`gate` and `gate --require-current` and confirm that the parent's gate and
receipts are unchanged. Hosted review and delivery have their own gates.

## Installed synthetic controls

Run the [transfer setup](keyed-review.md#reproduce-and-roll-back) and, outside
the checkout with its installed environment active, run

```sh
python -I -m unittest discover -s "$MANAGER_SOURCE/tests" -p qualify_remediation.py -v
```

The [two controls](../tests/qualify_remediation.py) use independent disposable
products and no external provider. The single-operator log models the manual
decision. It provides no distributed lock or runtime repair feature.

| Parent | Decision | Total across that case |
| --- | --- | --- |
| Confirmed high Review finding, exit 1 | Retain the finding and both outstanding operations. No successor. | 3 handoffs, 1 synthetic Code proposal, 1 Review, 1 baseline QA |
| Developer check `1 + 4` passes. QA observes `2 + 3 = 4` against 5. | The original uses 4 of 9 handoffs. Reserve the remaining 5 once. The new baseline observes 4 and the repaired candidate returns 5. | 9 handoffs, 2 synthetic Code proposals, 2 Reviews, 4 QA runs including baselines |

The five-handoff allowance covers baseline, Code, Review, QA and continuity.
A total cap of eight, a changed owner, a different write path or a different
route cannot fund or authorize this correction. The fixtures do not measure
live provider charges or grant a real trial.
