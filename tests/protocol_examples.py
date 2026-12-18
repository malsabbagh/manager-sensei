"""Test-only, one-way projections of the exact offline catalog. Never dispatch."""
from functools import wraps

from manager_sensei.core import Refusal, canonical, parse, qa_manifest_entries, sha, validate_receipt
from manager_sensei.native import check, digest, fields

from code_handoff_example import assess


def guarded(reader):
    """Keep missing fields and type errors at this fixture boundary explicit."""
    @wraps(reader)
    def read(*args, **kwargs):
        try:
            return reader(*args, **kwargs)
        except (LookupError, TypeError, ValueError, AttributeError, RecursionError, OverflowError) as exc:
            raise Refusal("invalid_projection", "Incomplete fixture observation or evidence.", 3) from exc

    return read


def native_effect(value):
    """Native observations exclude the protocol-only pending state."""
    check(value in ("confirmed", "not_sent", "unknown"), "Unrepresentable native effect.")
    return value


def artifact(role, revision, kind, raw, expected):
    check(digest(raw) == expected, "Artifact bytes differ from the independent pin.")
    return {"schema": "sensei.artifact/1.0", "kind": kind, "producer": role + "-sensei",
            "producer_revision": revision, "sha256": expected, "bytes": len(raw)}


@guarded
def code_examples(inputs, revisions):
    # The three public examples have already been pinned by the test.
    observation = parse(inputs["manager"]["examples/code-handoff/observations.json"])
    raw = inputs["code"]["tests/fixtures/code-handoff/frozen.json"]
    check(raw == inputs["manager"]["examples/code-handoff/frozen.json"], "Unmatched Code checkpoint.")
    frozen = parse(raw)
    state = assess(observation, raw)
    source, binding = observation["task"], observation["binding"]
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
                   digest(inputs["manager"]["examples/code-handoff/frozen.json"]))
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


@guarded
def qa_example(receipt, captured, case, revision):
    """Use only the completed Manager observation of QA's own verified export."""
    validate_receipt(receipt)
    blobs = getattr(captured, "blobs", None)
    check(type(blobs) is dict, "Expected a QA evidence store.")
    pins = fields(case, ("sha256",), "QA case")["sha256"]
    required = {"export.json", "bundle/manifest.json", "bundle/receipt.json", "bundle/COMPLETE"}
    check(type(pins) is dict and required <= pins.keys(), "Missing QA evidence pin.")

    def original(kind, key):
        check(type(key) is str and type(blobs.get(key)) is bytes, "Missing retained QA evidence.")
        return artifact("qa", revision, kind, blobs[key], key)

    evidence = [original(kind, pins[path]) for kind, path in (
        ("qa_export", "export.json"), ("qa_bundle_manifest", "bundle/manifest.json"),
        ("qa_complete_marker", "bundle/COMPLETE"))]
    # The catalog pins vectors.json, which pins the entire manifest.
    # Every leaf digest comes from that exact manifest, including the logs.
    manifest = parse(blobs[pins["bundle/manifest.json"]])
    entries = qa_manifest_entries(manifest)
    paths = {item["path"]: item["sha256"] for item in entries}
    check(len(paths) == len(entries) and paths.get("receipt.json") == pins["bundle/receipt.json"],
          "Missing or conflicting QA receipt in the verified manifest.")
    for index, item in enumerate(entries):
        ref = original(f"indexed.{index}", item["sha256"])
        check(ref["bytes"] == item["size"], "Incorrect QA evidence length.")
        evidence.append(ref)
    data = fields(parse(blobs[pins["export.json"]]),
                  ("checks", "manifest", "native_receipt", "execution_status", "verdict",
                   "candidate", "task_id", "workflow_id"), "QA export")
    check(type(data["checks"]) is list and 1 <= len(data["checks"]) <= 32, "Invalid QA check count.")
    for row in data["checks"]:
        fields(row, ("id", "outcome", "evidence_refs"), "QA check")
    for name, path in (("manifest", "bundle/manifest.json"), ("native_receipt", "bundle/receipt.json")):
        ref = fields(data[name], ("producer", "sha256", "bytes"), "QA evidence reference")
        check(ref["producer"] == "qasensei" and ref["sha256"] == pins[path]
              and type(ref["bytes"]) is int and ref["bytes"] == len(blobs[pins[path]]),
              "QA export refers to different evidence.")
    check(all(row["evidence_refs"] == [pins["bundle/receipt.json"]] for row in data["checks"]),
          "QA outcome refers to another native receipt.")
    outcomes = {row["id"]: row["outcome"] for row in data["checks"]}
    check(len(outcomes) == len(data["checks"]) and outcomes == receipt["criteria"]
          and data["execution_status"] == "completed" and data["verdict"] == receipt["state"]
          and canonical(data["candidate"]) == canonical(receipt["candidate"]) and data["task_id"] == receipt["task_id"]
          and data["workflow_id"] == receipt["workflow_id"], "Inconsistent QA result.")
    # Revision 1 and no publication are fixture policy, never claims by QA.
    return {"schema": "sensei.result/1.0",
            "subject": {"workflow_id": data["workflow_id"], "task_id": data["task_id"],
                        "task_revision": 1, "role": "qa"},
            "candidate_sha256": sha(data["candidate"]), "execution": data["execution_status"],
            "assessment": data["verdict"], "effects": native_effect(receipt["effects"]),
            "publication": "not_requested", "recovery": "readback_only", "usage": None, "evidence": evidence,
            "criteria": [{"role": "qa", "id": key, "outcome": value} for key, value in outcomes.items()],
            "obligations": receipt["obligations"]}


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
