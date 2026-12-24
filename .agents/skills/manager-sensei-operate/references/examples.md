# Examples for `manager-sensei-operate`

Run these commands from a disposable work directory with `SKILL_DIR` set to the installed `.agents/skills/manager-sensei-operate` folder. The examples use `manager-sensei`, `python3`, and Git.

## 1. Blocked G34 draft control (read-only repeat and two exit-3 outcomes)

Create a disposable v0 draft journal from the bundled request, then inspect it without consuming any handoff:

```sh
manager-sensei plan --input "$SKILL_DIR/assets/g34-request.json" > g34.envelope.json
python3 -c 'import json, sys; json.dump(json.load(sys.stdin)["data"], sys.stdout)' \
  < g34.envelope.json > g34.plan.json
manager-sensei init --plan g34.plan.json --db draft.db --operation-id init > g34.init.json
manager-sensei status --db draft.db > g34.status1.json
manager-sensei status --db draft.db > g34.status2.json
claim_exit=0
manager-sensei claim --db draft.db --task-id qualify --operation-id try-qa \
  --expected-revision 1 > g34.claim.json || claim_exit=$?
test "$claim_exit" -eq 3
manager-sensei resume --db draft.db > g34.resume.json
manager-sensei report --db draft.db > g34.report.json
gate_exit=0
manager-sensei gate --db draft.db > g34.gate.json || gate_exit=$?
test "$gate_exit" -eq 3
manager-sensei events --db draft.db --after-seq 1 > g34.events.json
```

Expected results:
- `g34.status1.json` and `g34.status2.json` are identical, and `draft.db` bytes are unchanged across both reads, the refused `claim`, `resume`, `report`, `gate`, and `events`.
- `claim` exits `3` with `ok: false`, `error.code: "task_blocked"` (unavailable QA route/capability and unresolved limits).
- `gate` exits `3` with `ok: true`, `data.complete: false`, `data.handoffs_used: 0`, `data.revision: 1`.
- `g34.events.json` has `data.events: []` (initialization remains the only event; zero handoffs consumed).

## 2. Initiative v2 recovery, replay refusal, stale evidence, and scoped gates

### 2a. Admit, complete baseline, and record approvals on a disposable v2 journal

```sh
git init -q notes-fixture
git -C notes-fixture -c user.name='Notes Fixture' -c user.email=fixture@example.invalid \
  -c commit.gpgsign=false -c core.hooksPath=/dev/null commit -q --allow-empty -m 'Fixture base'
COMMIT=$(git -C notes-fixture rev-parse HEAD)
python3 - "$SKILL_DIR/assets/notes-initiative-plan.json" "$(pwd -P)/notes-fixture" "$COMMIT" <<'PY'
import hashlib
import json
import sys

with open(sys.argv[1], encoding="utf-8") as source:
    plan = json.load(source)
plan["source"].update(repository=sys.argv[2], base_commit=sys.argv[3])
excluded = {"approvals", "history", "plan_revision", "parent_revision_digest"}
effective = {key: value for key, value in plan.items() if key not in excluded}
raw = json.dumps(effective, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
plan["history"].update(effective_plan_digest=hashlib.sha256(raw).hexdigest(), revision_digest=None)
with open("notes-fixture.plan.json", "w", encoding="utf-8") as target:
    json.dump(plan, target)
PY
manager-sensei initiative admit \
  --plan notes-fixture.plan.json \
  --db initiative.sqlite --command-id admit-1 --expected-seq 0 > admit.json
EFF=$(python3 -c 'import json; print(json.load(open("admit.json"))["data"]["effective_plan_digest"])')

manager-sensei initiative advance --db initiative.sqlite \
  --command-id adv-base --expected-seq 1 --handoff-id H-base \
  --step baseline --resolved-base-commit "$COMMIT" > adv-base.json
SEQ=$(python3 -c 'import json; print(json.load(open("adv-base.json"))["data"]["seq"])')
python3 -c '
import hashlib, json
h = hashlib.sha256(b"baseline-ok").hexdigest()
json.dump({
  "schema": "sensei.manager.initiative.receipt/1.0",
  "handoff_id": "H-base", "role": "qa", "purpose": "qualify_route",
  "obligation_id": "OB-baseline", "gate_stage": "baseline",
  "outcome": "passed", "state": "passed", "effects": "confirmed",
  "artifacts": [{"kind": "native_receipt", "sha256": h, "bytes": 11}]
}, open("base.receipt.json", "w"))
'
manager-sensei initiative record --db initiative.sqlite \
  --command-id rec-base --expected-seq "$SEQ" --handoff-id H-base \
  --receipt base.receipt.json > rec-base.json
BSHA=$(python3 -c 'import json; print(json.load(open("rec-base.json"))["data"]["receipt_sha256"])')
SEQ=$(python3 -c 'import json; print(json.load(open("rec-base.json"))["data"]["seq"])')

manager-sensei initiative approve --db initiative.sqlite \
  --command-id app-base --expected-seq "$SEQ" --kind baseline \
  --authority-ref SYNTHETIC-base --owner product-owner \
  --digest "$EFF" --baseline-digest "$BSHA" > app-base.json
SEQ=$(python3 -c 'import json; print(json.load(open("app-base.json"))["data"]["seq"])')
manager-sensei initiative approve --db initiative.sqlite \
  --command-id app-beh --expected-seq "$SEQ" --kind behavior \
  --authority-ref SYNTHETIC-beh --owner product-owner \
  --digest "$EFF" --baseline-digest "$BSHA" --allow-deterministic-derivation > app-beh.json
SEQ=$(python3 -c 'import json; print(json.load(open("app-beh.json"))["data"]["seq"])')
manager-sensei initiative approve --db initiative.sqlite \
  --command-id app-imp --expected-seq "$SEQ" --kind implementation \
  --authority-ref SYNTHETIC-imp --owner product-owner \
  --digest "$EFF" --baseline-digest "$BSHA" --allow-deterministic-derivation > app-imp.json
```

### 2b. Reconcile an interrupted handoff twice, reject mutated replay, and refuse stale evidence

Advance `S1`, replay the exact command, reject a mutated replay, reconcile twice with `initiative resume`, and refuse a stale-base receipt:

```sh
COMMIT=$(python3 -c 'import json; print(json.load(open("notes-fixture.plan.json"))["source"]["base_commit"])')
SEQ=$(manager-sensei initiative status --db initiative.sqlite | python3 -c 'import json, sys; print(json.load(sys.stdin)["data"]["journal_sequence"])')
manager-sensei initiative advance --db initiative.sqlite \
  --command-id adv-S1 --expected-seq "$SEQ" --handoff-id H-S1 \
  --step story --story-id S1 --resolved-base-commit "$COMMIT" > adv-s1.json

# Exact replay returns replayed: true with zero extra charge or DB mutation
manager-sensei initiative advance --db initiative.sqlite \
  --command-id adv-S1 --expected-seq "$SEQ" --handoff-id H-S1 \
  --step story --story-id S1 --resolved-base-commit "$COMMIT" > adv-s1-replay.json

# Mutated payload under the same command-id exits 3 (idempotency_conflict)
mut_exit=0
manager-sensei initiative advance --db initiative.sqlite \
  --command-id adv-S1 --expected-seq "$SEQ" --handoff-id H-S1-OTHER \
  --step story --story-id S1 --resolved-base-commit "$COMMIT" > adv-s1-mut.json || mut_exit=$?
test "$mut_exit" -eq 3

# Reconcile interrupted handoff twice: first marks H-S1 unknown, second is a no-op; one charge preserved
manager-sensei initiative resume --db initiative.sqlite > resume1.json
manager-sensei initiative resume --db initiative.sqlite > resume2.json

# Stale-base receipt is refused (exit 3, receipt_mismatch)
SEQ=$(manager-sensei initiative status --db initiative.sqlite | python3 -c 'import json, sys; print(json.load(sys.stdin)["data"]["journal_sequence"])')
python3 -c '
import hashlib, json
h = hashlib.sha256(b"stale-s1").hexdigest()
json.dump({
  "schema": "sensei.manager.initiative.receipt/1.0",
  "handoff_id": "H-S1", "role": "code", "purpose": "propose_patch",
  "story_id": "S1", "subject": {"base_commit": "f"*40, "story_id": "S1"},
  "outcome": "passed", "state": "passed", "effects": "confirmed",
  "artifacts": [{"kind": "native_receipt", "sha256": h, "bytes": 8}]
}, open("s1-stale.receipt.json", "w"))
'
stale_exit=0
manager-sensei initiative record --db initiative.sqlite \
  --command-id rec-s1-stale --expected-seq "$SEQ" --handoff-id H-S1 \
  --receipt s1-stale.receipt.json > rec-s1-stale.json || stale_exit=$?
test "$stale_exit" -eq 3
```

Expected results:
- `adv-s1-replay.json`: exit `0`, `data.replayed: true`.
- `adv-s1-mut.json`: exit `3`, `error.code: "idempotency_conflict"`.
- `resume1.json` and `resume2.json`: exit `0`, `data.held_unknown: ["H-S1"]`, `data.status.allowances.unknown_usage: true`; `resume2` makes zero DB writes (`journal_sequence` unchanged) and preserves the single handoff charge.
- `rec-s1-stale.json`: exit `3`, `error.code: "receipt_mismatch"`.

### 2c. Scoped gates: passed `pre-merge` vs held `release`, and `failed` alongside `unknown`

- Record the exact `candidate_commit` in the confirmed S1 Code receipt and pass that commit as `--resolved-base-commit` when advancing S2. For the empty fixture checkout, both can use the fixture base.
- When `S1`, `S2`, and all story/integration obligations (`OB-S1-*`, `OB-S2-*`, `OB-F-save-save-int`, `OB-F-save-restart-int`) are recorded as `passed`, `manager-sensei initiative gate --db initiative.sqlite --scope pre-merge` exits `0` (`decision: "passed"`, `delivery_authorized: false`), while `--scope release` and `--scope initiative` exit `3` (`decision: "blocked"`, missing `OB-release-landed`).
- When an obligation fails (`OB-S1-qa` recorded `failed`) while another handoff (`H-rev` for `OB-S1-review`) is `unknown`, `manager-sensei initiative gate --db initiative.sqlite --scope story:S1` exits `3` with `decision: "failed"`, `blockers` listing both `failed_obligation:OB-S1-qa` and `unresolved_operation:H-rev`, and `unresolved_operations` retaining `H-rev` (`effects: "unknown"`).

### 2d. Additional contract checks

- **Journal version detection**: `report` and `events` read both v0/v1 and v2 (`history_mode: "retained_readback"`); `status`/`gate` refuse v2 with `unsupported_journal` (exit `3`), and `initiative status`/`initiative gate` refuse v0/v1 with `unsupported_journal` (exit `3`).
- **Historical and current evidence**. Use `initiative gate --db init.sqlite --scope pre-merge` to read retained evidence. Add `--require-current` to verify the scoped candidate in a clean local Git checkout. Exit `3` with `current_candidate.status: "not_verified"` means the current check is held. Report `current_candidate.reason` and the matching blocker.
  - `missing_checkout` or `checkout_root_mismatch` requires the admitted root. Resolve relative paths from the invocation directory.
  - `missing_candidate_binding` or `ambiguous_candidate` requires consistent recorded handoff and receipt subjects. A directory name cannot supply this evidence.
  - A story needs a recorded Code output (`candidate_commit` or `candidate.commit`) and independent checks on that output. For `checkout_source_mismatch`, check that local history contains the admitted base as an ancestor of the assessed commit.
  - `checkout_commit_mismatch`, `checkout_tree_mismatch` or `dirty_worktree` requires a clean checkout of the assessed commit, including a clean index and no non-ignored untracked files. Preserve the operator's changes.
  - An inaccessible or incomplete store, unsupported filter or unverifiable index needs a complete local checkout with visible files. Do not fetch or alter Git settings.
  - For a release, reconcile landing source, landed commit, separate build tree and QA evidence. `landing_tree_mismatch` means the landed build tree differs from the assessed candidate's recorded tree. A pre-merge result cannot satisfy the release check.
- **Writer lock & unsupported cancellation**: advancing a second Code handoff on `S1` (or another ready story) while `H-S1` holds writer exclusivity exits `3` (`writer_busy`). Calling `initiative handoff --action cancel` exits `3` with `outcome: "cancellation_unsupported"` and leaves the handoff unresolved.
- **Missing peer CLI before reservation**: calling `dispatch` or `submit` on a v1 native journal without the target peer CLI on `PATH` refuses with `native_evidence` (exit `3`) before reserving a handoff.
