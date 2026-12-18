"""Read-only native gate explanation derived from the same snapshot as report."""
from .core import canonical, now, require, sha
from .current_gate import current_gate


def _failed(journal, report, task, row):
    """Do not promote a free-form observation or a damaged projection into a native failure."""
    receipt, op = row["receipt"], row.get("native_operation")
    if (row["state"] != "failed" or row["blockers"] or not op or not receipt
            or receipt["state"] != "failed" or receipt["workflow_id"] != report["workflow_id"]
            or receipt["task_id"] != task["task_id"] or receipt["handoff_operation_id"] != op["operation_id"]
            or receipt["component_run_ref"] != op["component_run_ref"]
            or set(receipt["criteria"]) != set(task["acceptance"])):
        return False
    if "candidate" in task["inputs"] and (not report["candidate"] or receipt["candidate"] != report["candidate"]):
        return False
    intent = journal.operation(op["operation_id"], kind="dispatch.v1")
    if (not intent or intent.get("task_id") != task["task_id"]
            or intent.get("workflow_id") != report["workflow_id"]
            or intent.get("operation_id") != op["operation_id"]
            or canonical(intent.get("task")) != canonical(task)
            or intent.get("behavior_digest") != report["behavior_digest"]):
        return False
    key = sha(receipt)
    ack = journal.operation("receipt." + key, kind="native_receipt.v1")
    return bool(ack and ack.get("receipt_digest") == key and ack.get("task_id") == task["task_id"]
                and ack.get("state") == "failed" and ack["revision"] <= report["revision"])


def _tasks(journal, plan, report):
    tasks = []
    for task, row in zip(plan["tasks"], report["tasks"], strict=True):
        require((task["task_id"], task["role"]) == (row["task_id"], row["role"]),
                "native_snapshot_mismatch", "Expected the complete plan in original task order.", 3)
        receipt = row["receipt"]
        operation = row.get("native_operation")
        # Native v1 plans are immutable from initialization (revision 1).
        # Subsequent journal revisions record activity, never task amendments.
        route = plan["routes"][task["role"]]
        subject = receipt["candidate"] if receipt else None
        tasks.append({"task_id": task["task_id"], "role": task["role"], "task_revision": 1,
                      "profile_sha256": sha(route), "subject_sha256": sha(subject) if subject else None,
                      "expected_producer": route["profile_ref"].split(":")[1],
                      "receipt_sha256": sha(receipt) if receipt else None,
                      "verified_failure": _failed(journal, report, task, row),
                      "outcomes": receipt["criteria"] if receipt else None,
                      "native_operation_sha256": sha(operation) if operation else None,
                      "effects": receipt["effects"] if receipt else None,
                      "obligation_sha256": [sha(item) for item in receipt["obligations"]] if receipt else [],
                      "purpose": task["required_capabilities"][0], "required_criteria": task["acceptance"],
                      "state": row["state"], "reasons": row["blockers"]})
    return tasks


def decide(journal, *, require_current):
    with journal.snapshot() as (plan, report):
        require(report["dispatch"] == "fixed_native_cli", "native_plan_required",
                "Decision receipts require a native plan. Use gate to inspect operator history.", 3)
        tasks = _tasks(journal, plan, report)
    current = None
    passed = report["native_evidence_complete"] and report["complete"]
    if require_current:
        observed, code = current_gate(journal)
        current = observed.pop("current_candidate")
        if canonical(observed) != canonical(report):
            current = {"status": "not_verified", "reason": "workflow_changed"}
        passed = passed and code == 0 and current["status"] == "verified"

    outstanding = [{key: op[key] for key in ("task_id", "operation_id", "action")}
                   for op in report["unresolved_operations"]]
    decision = "passed" if passed else "blocked"
    if any(task["state"] in {"awaiting_approval", "needs_decision"} for task in tasks):
        decision = "needs_decision"
    if any(task["verified_failure"] for task in tasks):
        decision = "failed"
    policy = {"schema": "sensei.manager.decision/1.0", "require_current": require_current,
              "behavior_sha256": report["behavior_digest"], "approvals": plan["approvals"]}
    record = {
        "schema": policy["schema"], "workflow_id": report["workflow_id"],
        "revision": report["revision"], "plan_sha256": sha(plan), "policy_sha256": sha(policy),
        "behavior_sha256": report["behavior_digest"],
        "candidate_sha256": sha(report["candidate"]) if report["candidate"] else None,
        "evidence_sha256": sha(report), "tasks": tasks, "proof_scope": report["proof_scope"],
        "current_candidate": current, "decision": decision,
        "unresolved_operations": outstanding, "usage": report["usage"],
        "delivery_authorized": False, "evaluated_at": now(),
    }
    return record, 0 if decision == "passed" else 3
