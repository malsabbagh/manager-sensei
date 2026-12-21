"""Test-only, one-way projections of the exact offline catalog. Never dispatch."""
from manager_sensei.core import Refusal, canonical, parse, qa_manifest_entries, sha, validate_native_plan, validate_receipt
from manager_sensei.native import check, digest, fields

from code_handoff_example import assess


def document(raw):
    """Validate fixture bytes before accessing the decoded structure."""
    check(type(raw) is bytes, "Expected retained bytes.")
    try:
        value = parse(raw)
        canonical(value)  # Also rejects numeric overflow and unpaired surrogates.
    except (ValueError, RecursionError, OverflowError) as exc:
        raise Refusal("invalid_projection", "Invalid retained JSON.", 3) from exc
    return value


def native_effect(value):
    """Native observations exclude the protocol-only pending state."""
    check(value in ("confirmed", "not_sent", "unknown"), "Unrepresentable native effect.")
    return value


def artifact(role, revision, kind, raw, expected):
    check(digest(raw) == expected, "Artifact bytes differ from the independent pin.")
    return {"schema": "sensei.artifact/1.0", "kind": kind, "producer": role + "-sensei",
            "producer_revision": revision, "sha256": expected, "bytes": len(raw)}


def code_examples(inputs, revisions):
    # These inputs have already passed the native catalog's raw byte pins.
    fields(inputs, ("manager", "code"), "code catalog")
    fields(revisions, ("code",), "code revision")
    obs_path = "examples/code-handoff/observations.json"
    copy_path = "examples/code-handoff/frozen.json"
    source_path = "tests/fixtures/code-handoff/frozen.json"
    local = fields(inputs["manager"], (obs_path, copy_path), "Manager examples")
    raw = fields(inputs["code"], (source_path,), "Code example")[source_path]
    check(raw == local[copy_path], "Unmatched Code checkpoint.")
    frozen = fields(document(raw), ("candidate", "task_sha256", "effects"), "checkpoint")
    observation = fields(document(local[obs_path]),
                         ("task", "binding", "candidate_sha256", "developer_checks", "proposal", "git_diff"),
                         "Code observations")
    source = fields(observation["task"], ("intent", "role", "native_capability", "publication",
                                         "criterion", "source", "check_ids"), "Code task")
    origin = fields(source["source"], ("base_commit", "repository"), "Code source")
    check(type(origin["base_commit"]) is str and type(source["check_ids"]) is list, "Invalid Code task.")
    binding = fields(observation["binding"], ("workflow_id", "task_id", "task_revision", "command_id",
                                             "handoff_operation_id", "component_run_ref"), "Code binding")
    state = assess(observation, raw)
    subject = {k: binding[k] for k in ("workflow_id", "task_id", "task_revision")} | {"role": "code"}
    # In this example only, the exact request is canonical(observation["task"]).
    request = canonical(source)
    check(digest(request) == frozen["task_sha256"], "Unexpected proposal request.")
    policy = {"required": ["code", "review", "qa", "continuity"], "publication": "not_requested",
              "source_task_sha256": digest(request)}
    context = {"schema": "sensei.context/1.0", "subject": subject, "destination": "local_fixture",
               "requested": ["task"], "included": None, "excluded": None}
    task = {"schema": "sensei.task/1.0", "subject": subject, "intent": source["intent"],
            "criteria": [source["criterion"]], "base_commit": source["source"]["base_commit"],
            "policy_sha256": sha(policy), "context_sha256": sha(context), "publication": policy["publication"]}
    operation = {k: binding[k] for k in ("command_id", "handoff_operation_id", "component_run_ref")}
    operation.update(schema="sensei.operation/1.0", subject=subject, command="submit", request_sha256=digest(request),
                     effects=native_effect(frozen["effects"]))
    ref = artifact("code", revisions["code"], "checkpoint", raw,
                   digest(local[copy_path]))
    # The proposal operation finished. Independent assessment is still pending.
    result = {"schema": "sensei.result/1.0", "subject": subject, "candidate_sha256": sha(frozen["candidate"]),
              "execution": "completed", "assessment": "pending", "effects": operation["effects"],
              "publication": policy["publication"], "recovery": "readback_only", "usage": None, "evidence": [ref],
              "criteria": [{"role": "code", "id": source["criterion"], "outcome": "not_run"}],
              "obligations": sorted(state.outstanding)}
    gate = {"schema": "sensei.gate/1.0", "workflow_id": subject["workflow_id"],
            "policy_sha256": sha(policy), "candidate_sha256": result["candidate_sha256"],
            "evidence_sha256": sha(result), "obligations": sorted(state.outstanding),
            "decision": "blocked", "delivery_authorized": False}
    return {"task": task, "context": context, "operation": operation, "artifact": ref, "result": result, "gate": gate}


_ROLE_COMPONENTS = {"code": "code-sensei", "review": "review-sensei", "qa": "qa-sensei"}
_FOLLOWUP_FIELDS = (
    "schema", "action", "outcome", "component", "unresolved", "receipt_sha256", "effects",
    "workflow_id", "task_id", "task_revision", "command_id", "handoff_operation_id",
    "request_sha256", "native_run_id", "cancellation_confirmed",
)
_DECISION_FIELDS = (
    "schema", "workflow_id", "revision", "plan_sha256", "policy_sha256",
    "behavior_sha256", "candidate_sha256", "evidence_sha256", "tasks",
    "proof_scope", "current_candidate", "decision", "unresolved_operations",
    "delivery_authorized",
)
_REPORT_FIELDS = (
    "workflow_id", "revision", "dispatch", "behavior_digest", "candidate",
    "tasks", "proof_scope", "native_evidence_complete", "complete",
    "unresolved_operations",
)
_DECISION_TASK_FIELDS = (
    "task_id", "role", "task_revision", "subject_sha256", "receipt_sha256",
    "verified_failure", "outcomes", "effects", "obligation_sha256",
    "required_criteria", "state", "reasons",
)


def followup_operation(followup, receipt, request_bytes, *, role, expected_action=None):
    """Project a sensei.manager.followup/1.0 receipt to sensei.operation/1.0 without inventing confirmation."""
    check(role in _ROLE_COMPONENTS, "Unsupported follow-up role.")
    fields(followup, _FOLLOWUP_FIELDS, "follow-up")
    check(followup["schema"] == "sensei.manager.followup/1.0", "Expected sensei.manager.followup/1.0.")
    action = followup["action"]
    check(action in ("observe", "cancel", "reconcile"), "Unsupported follow-up action.")
    if expected_action is not None:
        check(action == expected_action, "Unexpected follow-up action.")
    check(followup["component"] == _ROLE_COMPONENTS[role], "Follow-up component conflicts with role.")
    check(type(followup["task_revision"]) is int and followup["task_revision"] >= 1,
          "Invalid follow-up task revision.")
    check(type(followup["unresolved"]) is bool, "Invalid follow-up unresolved flag.")
    check(followup["cancellation_confirmed"] is False,
          "Native route cannot manufacture cancellation confirmation.")
    run_ref = followup["native_run_id"]
    if role != "code":
        check(run_ref is None, "Non-Code locator cannot be projected as a native run ID.")
    else:
        check(run_ref is None or type(run_ref) is str, "Invalid Code run reference.")
    if action == "observe":
        check(followup["outcome"] == "observed", "Unexpected observe outcome.")
    elif action == "cancel":
        check(followup["outcome"] == "cancellation_unsupported",
              "Unexpected cancel outcome; confirmation cannot be manufactured.")
    else:
        expected_outcome = "reconciliation_requested" if followup["unresolved"] else "already_recorded"
        check(followup["outcome"] == expected_outcome,
              "Reconcile outcome conflicts with unresolved status.")
    check(type(request_bytes) is bytes and followup["request_sha256"] == digest(request_bytes),
          "Follow-up differs from the submitted request bytes.")
    effects = native_effect(followup["effects"])
    if receipt is None:
        check(followup["receipt_sha256"] is None, "Missing receipt cannot carry a receipt digest.")
        check(followup["unresolved"] is True, "Missing receipt must remain unresolved.")
        check(effects in ("unknown", "not_sent"), "Missing receipt cannot confirm effects.")
        check(followup["outcome"] != "already_recorded",
              "Missing receipt cannot report already_recorded.")
    else:
        validate_receipt(receipt)
        check(followup["receipt_sha256"] == sha(receipt)
              and all(followup[k] == receipt[k] for k in ("workflow_id", "task_id", "handoff_operation_id", "effects")),
              "Follow-up differs from the retained receipt.")
        expected_unresolved = receipt["effects"] == "unknown" or bool(receipt["obligations"])
        check(followup["unresolved"] is expected_unresolved,
              "Follow-up unresolved flag conflicts with the retained receipt.")
    subject = {k: followup[k] for k in ("workflow_id", "task_id", "task_revision")} | {"role": role}
    return {"schema": "sensei.operation/1.0", "subject": subject, "command": action,
            "command_id": followup["command_id"], "handoff_operation_id": followup["handoff_operation_id"],
            "request_sha256": followup["request_sha256"], "component_run_ref": run_ref,
            "effects": effects}


def qa_observation(followup, receipt, request_bytes):
    """Use the follow-up event's nested command receipt and the QA receipt from status."""
    check(receipt is not None, "Expected a settled QA receipt.")
    validate_receipt(receipt)
    fields(followup, _FOLLOWUP_FIELDS, "QA follow-up")
    check(followup["schema"] == "sensei.manager.followup/1.0" and followup["action"] == "observe"
          and followup["outcome"] == "observed" and followup["component"] == "qa-sensei"
          and followup["unresolved"] is False and followup["native_run_id"] is None,
          "Expected a settled QA observation.")
    return followup_operation(followup, receipt, request_bytes, role="qa", expected_action="observe")


def gate_projection(decision, report, plan):
    """Project a sensei.manager.decision/1.0 snapshot to sensei.gate/1.0 with full provenance checks."""
    validate_native_plan(plan)
    fields(decision, _DECISION_FIELDS, "manager decision")
    fields(report, _REPORT_FIELDS, "manager report")
    check(decision["schema"] == "sensei.manager.decision/1.0", "Expected sensei.manager.decision/1.0.")
    check(decision["delivery_authorized"] is False, "Gate projection cannot authorize delivery.")
    check(report["dispatch"] == "fixed_native_cli", "Gate projection requires a native workflow report.")
    check(decision["workflow_id"] == report["workflow_id"] == plan["workflow_id"],
          "Gate workflow identity mismatch.")
    check(decision["revision"] == report["revision"], "Gate revision differs from report.")
    check(decision["proof_scope"] == report["proof_scope"], "Gate proof scope differs from report.")
    check(decision["plan_sha256"] == sha(plan), "Gate plan digest mismatch.")
    check(decision["evidence_sha256"] == sha(report), "Gate evidence digest mismatch.")
    check(decision["behavior_sha256"] == report["behavior_digest"], "Gate behavior digest mismatch.")
    current = decision["current_candidate"]
    if current is not None:
        fields(current, ("status", "reason"), "current candidate status")
    policy = {"schema": "sensei.manager.decision/1.0", "require_current": current is not None,
              "behavior_sha256": report["behavior_digest"], "approvals": plan["approvals"]}
    check(decision["policy_sha256"] == sha(policy), "Gate policy digest mismatch.")
    candidate = report["candidate"]
    check(type(candidate) is dict and decision["candidate_sha256"] == sha(candidate),
          "Gate requires one common candidate subject digest.")
    outcome = decision["decision"]
    check(outcome in ("passed", "failed", "blocked", "needs_decision"), "Unsupported gate decision.")
    check(type(decision["unresolved_operations"]) is list
          and type(report["unresolved_operations"]) is list,
          "Invalid unresolved operations list.")
    expected_unresolved = [{k: op[k] for k in ("task_id", "operation_id", "action")}
                           for op in report["unresolved_operations"]]
    check(decision["unresolved_operations"] == expected_unresolved,
          "Gate unresolved operations differ from report.")
    check(type(decision["tasks"]) is list and type(report["tasks"]) is list
          and len(decision["tasks"]) == len(plan["tasks"]) == len(report["tasks"]),
          "Gate must cover every task in the plan.")
    obligations = []
    candidate_roles = set()
    for task, drow, rrow in zip(plan["tasks"], decision["tasks"], report["tasks"], strict=True):
        fields(drow, _DECISION_TASK_FIELDS, "decision task")
        fields(rrow, ("task_id", "role", "state", "receipt", "blockers"), "report task")
        check((task["task_id"], task["role"]) == (drow["task_id"], drow["role"]) == (rrow["task_id"], rrow["role"]),
              "Gate task order or role mismatch.")
        receipt = rrow["receipt"]
        if receipt is None:
            check(drow["receipt_sha256"] is None and drow["subject_sha256"] is None,
                  "Missing receipt cannot supply gate evidence digests.")
        else:
            validate_receipt(receipt)
            check(drow["receipt_sha256"] == sha(receipt), "Decision task receipt digest mismatch.")
            check(drow["subject_sha256"] == sha(receipt["candidate"]), "Decision task subject digest mismatch.")
            check(drow["effects"] == native_effect(receipt["effects"]), "Decision task effects mismatch.")
            check(drow["outcomes"] == receipt["criteria"], "Decision task outcomes mismatch.")
            check(drow["obligation_sha256"] == [sha(item) for item in receipt["obligations"]],
                  "Decision task obligations mismatch.")
        binds_candidate = "candidate" in task["inputs"] or task["role"] == "code"
        if binds_candidate and receipt is not None:
            check(receipt["candidate"] == candidate
                  and drow["subject_sha256"] == decision["candidate_sha256"],
                  "Candidate-bound task references a different subject.")
            candidate_roles.add(task["role"])
        if drow["state"] != "passed":
            obligations.append(task["task_id"])
    if current is not None and current != {"status": "verified", "reason": None}:
        obligations.append("current_candidate")
    obligations = sorted(set(obligations))
    if outcome == "passed":
        check(report["native_evidence_complete"] is True and report["complete"] is True,
              "Passing gate requires complete native evidence.")
        check(not decision["unresolved_operations"], "Passing gate cannot retain unresolved operations.")
        check(current is None or current == {"status": "verified", "reason": None},
              "Passing gate requires a verified current candidate when checked.")
        check(not obligations, "Passing gate cannot retain open task obligations.")
        check({"code", "review", "qa", "manager"} <= candidate_roles,
              "Passing gate must bind all four roles to the common candidate subject.")
        for task, drow, rrow in zip(plan["tasks"], decision["tasks"], report["tasks"], strict=True):
            check(drow["state"] == "passed" and drow["verified_failure"] is False
                  and drow["effects"] == "confirmed" and not drow["obligation_sha256"]
                  and not drow["reasons"] and rrow["receipt"] is not None
                  and drow["outcomes"] == dict.fromkeys(task["acceptance"], "passed"),
                  "Passing gate task is incomplete or unconfirmed.")
    return {
        "schema": "sensei.gate/1.0",
        "workflow_id": decision["workflow_id"],
        "candidate_sha256": decision["candidate_sha256"],
        "policy_sha256": decision["policy_sha256"],
        "evidence_sha256": decision["evidence_sha256"],
        "decision": outcome,
        "obligations": obligations,
        "delivery_authorized": False,
    }


def qa_task_outcomes(plan, export, native, outcomes):
    """Match the retained task to its required checks while preserving the complete QA verdict."""
    fields(native, ("workflow_id", "verdict", "checks"), "QA receipt")
    rows = native["checks"]
    check(native["workflow_id"] == export["workflow_id"] and native["verdict"] == export["verdict"]
          and type(rows) is list and len(rows) == len(outcomes), "Inconsistent native QA result.")
    required = set()
    for row, (name, outcome) in zip(rows, outcomes.items()):
        fields(row, ("id", "status", "required"), "native QA check")
        check(row["id"] == name and row["status"] == outcome and type(row["required"]) is bool,
              "QA export differs from the original check outcomes.")
        if row["required"]:
            required.add(name)
    # Only the retained plan can explain a narrower set of Manager criteria.
    if plan is None:
        return outcomes
    validate_native_plan(plan)
    tasks = [t for t in plan["tasks"] if t["task_id"] == export["task_id"]]
    candidate = fields(export["candidate"], ("repository", "base_commit"), "QA candidate")
    check(plan["workflow_id"] == export["workflow_id"] and len(tasks) == 1 and tasks[0]["role"] == "qa"
          and all(candidate[k] == v for k, v in plan["source"].items()),
          "Expected the original Manager QA task and source.")
    ids = tasks[0]["acceptance"]
    check(set(ids) <= required, "Missing required QA criterion.")
    return {key: outcomes[key] for key in ids}


def qa_obligations(receipt, verdict):
    """Map the one known QA hold. Its ID identifies the reason, never the operation."""
    if (verdict == "incomplete" and receipt["state"] == "blocked" and receipt["effects"] == "unknown"
            and receipt["obligations"] == ["resolve QA evidence or effects"]):
        return ["qa.resolve_evidence_or_effects"]
    if verdict in ("passed", "failed") and receipt["state"] == verdict and not receipt["obligations"]:
        return []
    raise Refusal("invalid_projection", "Unmapped QA assessment or obligations.", 3)


def qa_example(receipt, captured, case, revision, *, manager_plan=None):
    """Use only the completed Manager observation of QA's own verified export."""
    validate_receipt(receipt)
    blobs = getattr(captured, "blobs", None)
    check(type(blobs) is dict, "Expected a QA evidence store.")
    pins = fields(case, ("sha256",), "QA case")["sha256"]
    required = {"export.json", "bundle/manifest.json", "bundle/receipt.json", "bundle/COMPLETE"}
    check(type(pins) is dict and required <= pins.keys(), "Missing QA evidence pin.")

    def original(kind, expected):
        # Evidence.add stores bytes by SHA-256. A lookup alone proves nothing.
        check(type(expected) is str and type(revision) is str, "Invalid QA pin.")
        raw = blobs.get(expected)
        check(type(raw) is bytes, "Missing retained QA evidence.")
        return artifact("qa", revision, kind, raw, expected)

    evidence = [original(kind, pins[path]) for kind, path in (
        ("qa_export", "export.json"), ("qa_bundle_manifest", "bundle/manifest.json"),
        ("qa_complete_marker", "bundle/COMPLETE"))]
    # The catalog pins vectors.json, which pins the entire manifest.
    # Every leaf digest comes from that exact manifest, including the logs.
    manifest = document(blobs[pins["bundle/manifest.json"]])
    entries = qa_manifest_entries(manifest)
    paths = {item["path"]: item["sha256"] for item in entries}
    check(len(paths) == len(entries) and type(pins["bundle/receipt.json"]) is str
          and paths.get("receipt.json") == pins["bundle/receipt.json"],
          "Missing or conflicting QA receipt in the verified manifest.")
    for index, item in enumerate(entries):
        ref = original(f"indexed.{index}", item["sha256"])
        check(ref["bytes"] == item["size"], "Incorrect QA evidence length.")
        evidence.append(ref)
    data = fields(document(blobs[pins["export.json"]]),
                  ("schema", "checks", "manifest", "native_receipt", "execution_status", "verdict",
                   "candidate", "task_id", "workflow_id"), "QA export")
    check(type(data["checks"]) is list and 1 <= len(data["checks"]) <= 32, "Invalid QA check count.")
    for row in data["checks"]:
        fields(row, ("id", "outcome", "evidence_refs"), "QA check")
        check(type(row["id"]) is str, "Invalid QA check ID.")
    for name, path in (("manifest", "bundle/manifest.json"), ("native_receipt", "bundle/receipt.json")):
        ref = fields(data[name], ("producer", "sha256", "bytes"), "QA evidence reference")
        check(ref["producer"] == "qasensei" and ref["sha256"] == pins[path]
              and type(ref["bytes"]) is int and ref["bytes"] == len(blobs[pins[path]]),
              "QA export refers to different evidence.")
    check(all(row["evidence_refs"] == [pins["bundle/receipt.json"]] for row in data["checks"]),
          "QA outcome refers to another native receipt.")
    outcomes = {row["id"]: row["outcome"] for row in data["checks"]}
    check(len(outcomes) == len(data["checks"])
          and data["schema"] == "sensei.qa/1.0" and data["execution_status"] == "completed"
          and canonical(data["candidate"]) == canonical(receipt["candidate"]) and data["task_id"] == receipt["task_id"]
          and data["workflow_id"] == receipt["workflow_id"], "Inconsistent QA result.")
    expected = qa_task_outcomes(manager_plan, data, document(blobs[pins["bundle/receipt.json"]]), outcomes)
    check(expected == receipt["criteria"], "Inconsistent QA task criteria.")
    # Manager labels its own captures qa-sensei and retains QA's qasensei label on native references.
    for kind, path, producer in (("qa_export", "export.json", "qa-sensei"),
                                 ("qa_bundle_manifest", "bundle/manifest.json", "qasensei"),
                                 ("qa_complete_marker", "bundle/COMPLETE", "qa-sensei"),
                                 ("native_receipt", "bundle/receipt.json", "qasensei")):
        refs = [(ref["producer"], ref["sha256"], ref["bytes"])
                for ref in receipt["artifacts"] if ref["kind"] == kind]
        check(refs == [(producer, pins[path], len(blobs[pins[path]]))], "Conflicting QA receipt evidence.")
    # Revision 1 and no publication are fixture policy, never claims by QA.
    return {"schema": "sensei.result/1.0",
            "subject": {"workflow_id": data["workflow_id"], "task_id": data["task_id"],
                        "task_revision": 1, "role": "qa"},
            "candidate_sha256": sha(data["candidate"]), "execution": data["execution_status"],
            "assessment": data["verdict"], "effects": native_effect(receipt["effects"]),
            "publication": "not_requested", "recovery": "readback_only", "usage": None, "evidence": evidence,
            "criteria": [{"role": "qa", "id": key, "outcome": value} for key, value in outcomes.items()],
            "obligations": qa_obligations(receipt, data["verdict"])}


def compare(raw, expected, validator):
    """Require one UTF-8 document with unique keys and finite numbers.

    parse rejects duplicates and nonstandard constants. canonical also
    refuses overflow to infinity (e.g. 1e999). A schema match alone cannot
    establish agreement with the independently rebuilt record.
    """
    try:
        value = parse(raw)
        actual = canonical(value)
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise Refusal("invalid_projection", "Expected a finite UTF-8 document.", 3) from exc
    check(validator.is_valid(value), "Unsupported or incomplete protocol projection.")
    check(actual == canonical(expected), "Projection conflicts with native evidence or trusted policy.")
    return digest(actual)
