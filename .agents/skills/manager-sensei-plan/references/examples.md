# Examples for `manager-sensei-plan`

Run these commands from a disposable work directory with `SKILL_DIR` set to the installed `.agents/skills/manager-sensei-plan` folder and only `manager-sensei` + `python3` available. None of these commands create a SQLite journal, a `children/` directory, or any external call.

## 1. One-story repair round-trip (`small-fix-request.json`)

```sh
manager-sensei initiative plan \
  --input "$SKILL_DIR/assets/small-fix-request.json" \
  --trusted-profiles "$SKILL_DIR/assets/trusted-profiles.json" \
  > small-fix.envelope.json
python3 -c 'import json, sys; json.dump(json.load(sys.stdin)["data"]["plan"], sys.stdout)' \
  < small-fix.envelope.json > small-fix.plan.json
manager-sensei initiative validate \
  --plan small-fix.plan.json \
  --trusted-profiles "$SKILL_DIR/assets/trusted-profiles.json" \
  --for-admission > small-fix.validate.json
manager-sensei initiative interview --plan small-fix.plan.json > small-fix.interview.json
```

Expected results:
- All commands exit `0`.
- `small-fix.validate.json`: `data.valid` is `true`, `data.state` is `"awaiting_approval"`, `data.missing_authority` lists `missing_behavior_authority` and `missing_implementation_authority`.
- `small-fix.interview.json`: `data.unresolved_questions` is `[]`.
- Observable writes: only the four redirected JSON files. No `.sqlite` journal or `children/` directory.

## 2. Two-story durable-notes PRD round-trip (`notes-prd-request.json`)

```sh
manager-sensei initiative plan \
  --input "$SKILL_DIR/assets/notes-prd-request.json" \
  --trusted-profiles "$SKILL_DIR/assets/trusted-profiles.json" \
  > notes-prd.envelope.json
python3 -c 'import json, sys; json.dump(json.load(sys.stdin)["data"]["plan"], sys.stdout)' \
  < notes-prd.envelope.json > notes-prd.plan.json
manager-sensei initiative validate \
  --plan notes-prd.plan.json \
  --trusted-profiles "$SKILL_DIR/assets/trusted-profiles.json" \
  --for-admission > notes-prd.validate.json
manager-sensei initiative interview --plan notes-prd.plan.json > notes-prd.interview.json
```

Expected results:
- All commands exit `0`.
- `notes-prd.plan.json` has 2 phases (`P1`, `P2`), 2 stories (`S1` storage, `S2` browser/service depending on `S1`), and integration obligation `OB-F-save-restart-int` (`gate_stage: "integration"`, `criterion_id: "C-restart"`) requiring reopening the saved note after restart even if `S1` and `S2` pass individually.
- Repeating `initiative plan` on the same input produces the exact same `effective_plan_digest`.

## 3. Fixed bounded-workflow plan (`g34-request.json`)

Note the payload extraction difference: fixed `plan` stores the plan directly in `data` (not `data.plan`).

```sh
manager-sensei plan --input "$SKILL_DIR/assets/g34-request.json" > g34.envelope.json
python3 -c 'import json, sys; json.dump(json.load(sys.stdin)["data"], sys.stdout)' \
  < g34.envelope.json > g34.plan.json
manager-sensei validate --plan g34.plan.json > g34.validate.json
manager-sensei interview --plan g34.plan.json > g34.interview.json
```

Expected results:
- All commands exit `0`.
- `g34.interview.json` reports `behavior_digest`, `unavailable_routes` (`["code", "qa", "review"]`), and 5 unresolved items (two approvals, two limits, and `implement.write_paths`).

## 4. Ambiguity, refusals, and criterion-change invalidation

### 4a. Ambiguous request and interview answer preservation

```sh
manager-sensei initiative plan --input "$SKILL_DIR/assets/ambiguous-request.json" > ambig.envelope.json
python3 -c 'import json, sys; json.dump(json.load(sys.stdin)["data"]["plan"], sys.stdout)' \
  < ambig.envelope.json > ambig.plan.json
manager-sensei initiative validate --plan ambig.plan.json --for-admission > ambig.validate.json || rc=$?
manager-sensei initiative interview --plan ambig.plan.json > ambig.interview.json
```

Expected results:
- `initiative plan` and `initiative interview` exit `0`; `initiative validate --for-admission` exits `3` (`data.valid: false`, `data.state: "draft"`, diagnostics include `unresolved_questions` and `missing_oracle`).
- `ambig.interview.json` lists `Q-ambig-1` with its `decision_owner` and `blocked_scope`.
- Passing `--answers answers.json` (JSON object mapping `question_id` to `{"answer": "...", "answer_ref": "..."}`) to `initiative interview --plan ambig.plan.json --answers answers.json` preserves the known answer in `data.answered_preserved` and removes it from `data.unresolved_questions`.

### 4b. Cycles, unbound checks, unavailable profiles, unauthorized deferral, and stale approval

Starting from `notes-prd.plan.json`, each mutation below is validated with `manager-sensei initiative validate --for-admission` and produces zero journal or `children/` writes:

- **Dependency cycle** (`S1` depends on `S2`): exits `2`, diagnostic `dependency_cycle`.
- **Unbound / story-only cross-story check** (moving `OB-F-save-restart-int` to `gate_stage: "story"`): exits `3`, diagnostic `component_check_substitution`. Removing it exits `3` with `uncovered_criterion`.
- **Unavailable profile** (`--trusted-profiles` missing `cli:qa-sensei`): exits `3`, diagnostic `unavailable_route`.
- **Unauthorized deferral of a non-waivable criterion** (deferring `C-restart` while `non_waivable: true`): exits `3`, diagnostic `non_waivable_deferred`.
- **Criterion edit invalidates earlier binding**: editing `C-restart`'s `observable_outcome` without recomputing digests exits `3` with `digest_mismatch`. After recomputing `history.effective_plan_digest` and `history.revision_digest`, the new digest differs from the earlier digest, and any approval bound to the earlier digest fails with `stale_approval` (exit `3`).

Recomputing digests after editing a draft plan (canonical key-sorted UTF-8 JSON):

```sh
python3 -c '
import hashlib, json, sys
def sha(v):
    return hashlib.sha256(json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
p = json.load(sys.stdin)
eff = sha({k: v for k, v in p.items() if k not in ("approvals", "history", "plan_revision", "parent_revision_digest")})
p["history"]["effective_plan_digest"] = eff
p["history"]["revision_digest"] = None
r = dict(p); r["history"] = {k: v for k, v in p["history"].items() if k != "revision_digest"}
p["history"]["revision_digest"] = sha(r)
json.dump(p, sys.stdout, indent=2)
' < edited.plan.json > rebound.plan.json
```

## 5. Later handoff to workflow operations (not run during planning)

Once the owner has reviewed the validated plan, workflow operations can admit and approve it:

```sh
manager-sensei initiative admit --plan notes-prd.plan.json --db initiative.sqlite \
  --command-id admit-1 --expected-seq 0 --expected-digest "$EFFECTIVE_DIGEST"
```

Later scope or criterion changes on an admitted journal are previewed read-only with `manager-sensei initiative supersede --db initiative.sqlite --change change.json` (`committed: false`) and committed separately with `--commit --command-id ... --expected-seq ... --decision-digest <64-hex> --reason "..."`. A malformed `--decision-digest` exits `2` (`invalid_digest`) without mutating the journal.
