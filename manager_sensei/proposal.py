"""One original configured Code proposal, followed only by observation."""
from pathlib import Path
from uuid import UUID

from . import proposal_admission as owner
from .code_adapter import command_result
from .core import HEX, KEYED_CODE_PROFILE, MAX_BYTES, Refusal, canonical, closed, parse, require, sha
from .native import check, digest


RESERVE = "native_proposal.v1"
OBSERVE = "native_proposal_observed.v1"


def _lookup(journal, command_id, kind):
    row = journal._operation_row(command_id)
    if row is None:
        return None
    ack = journal._acknowledgment(command_id, row, kind=kind)
    check(ack is not None, "A command ID already belongs to a different operation or damaged record.")
    return ack


def reservation(journal):
    # V1 has exactly one implementer and one allowed implementation attempt.
    ids = list(journal.db.execute("SELECT operation_id FROM event WHERE kind=?", (RESERVE,)))
    if not ids:
        return None
    check(len(ids) == 1, "Conflicting proposal records.")
    ack = _lookup(journal, ids[0][0], RESERVE)
    check(ack is not None, "Missing proposal reservation.")
    return ack


def _prior(journal, request, raw):
    saved = _lookup(journal, request["command_id"], RESERVE)
    if saved is not None:
        require(all(saved.get(k) == v for k, v in request.items())
                and journal.artifact(saved["request_sha256"]) == raw, "operation_conflict",
                "Use the original proposal command, task, handoff and input bytes.", 3)
    return saved


def _reserve(journal, request, raw, revision):
    handoff, task = request["handoff_operation_id"], request["task_id"]
    with journal._read_transaction():
        saved = _prior(journal, request, raw)
        if saved:
            return saved, False
        check(journal._workflow()[1] == revision, "Refresh status before reserving a proposal.")
        journal._claimable(task, native=True)
        require(journal._operation_row(handoff) is None and reservation(journal) is None,
                "handoff_conflict", "Observe the original handoff.", 3)
        # Do not claim the writer slot while waiting on external CLI probes.
        settings = parse(raw)
        binding = owner.subject(journal, task, handoff, settings)
    try:
        binding, identity = owner.admit(binding, handoff, request["command_id"], settings)
    except (Refusal, OSError):
        # A concurrent winner can make the original key visible during the
        # probe. Return only an exact saved command, never a new launch.
        with journal._read_transaction():
            saved = _prior(journal, request, raw)
            if saved:
                return saved, False
        raise
    with journal._write_transaction():
        saved = _prior(journal, request, raw)
        if saved:
            return saved, False
        require(journal._operation_row(handoff) is None and reservation(journal) is None,
                "handoff_conflict", "Observe the original handoff.", 3)
        check(journal._workflow()[1] == revision, "Refresh status before reserving a proposal.")
        h = journal._reserve(task, handoff, native=True)
        check(h["profile_ref"] == KEYED_CODE_PROFILE and h["attempt_id"] == task + ".1"
              and owner.subject(journal, task, handoff, settings) == binding,
              "Only the first approved fixture attempt is eligible.")
        ack = {**request, "schema": "sensei.manager.proposal-reservation/1.0", "acknowledgement": "reserved",
               "workflow_id": h["workflow_id"], "behavior_digest": h["behavior_digest"],
               "attempt_id": h["attempt_id"], "handoff_digest": sha(binding), "identity_sha256": sha(identity),
               "executable_sha256": identity["tool"]["sha256"]}
        journal._store_blob(ack["request_sha256"], raw)
        result = journal._mutate_locked(ack["command_id"], {"kind": RESERVE, "receipt": ack}, revision, ack.copy)
        return result, True


def _valid_run(run_id):
    try:
        return type(run_id) is str and str(UUID(run_id, version=4)) == run_id
    except ValueError:
        return False


def _reservation_record(ack, settings, msg):
    """Bind the native run to Code's original reservation, independently of the event."""
    pin = settings["admission"]
    # Code allocates a run only after Manager commits its reservation.
    # The pinned provider-operation reader returns that owner's record by
    # the original key and handoff. A run reply alone is never evidence.
    admitted = pin.get("proposal_owner")
    check(type(admitted) is dict and admitted["command_id"] == ack["command_id"]
          and admitted["handoff_operation_id"] == ack["handoff_operation_id"]
          and admitted["identity_sha256"] == ack["identity_sha256"]
          and admitted["launcher_sha256"] == ack["executable_sha256"],
          "The proposal command or its original owner changed.")
    extensions = msg["extensions"]
    closed(extensions, ("code-sensei:reservation-v1",), "Code reservation evidence")
    record = extensions["code-sensei:reservation-v1"]
    closed(record, ("operation_key", "payload_digest", "run_id", "configuration_digest",
                    "plan_digest", "deadline_ms", "handoff_digest", "digest"), "Code reservation")
    payload = {"provider": "codex", "request": settings["request"], "output": None}
    check(record["digest"] == sha({k: v for k, v in record.items() if k != "digest"})
          and record["payload_digest"] == sha(payload)
          and record["operation_key"] == msg["operation_key"] == pin["command_id"]
          and record["handoff_digest"] == ack["handoff_digest"]
          and record["configuration_digest"] == pin["configuration_digest"]
          and record["plan_digest"] == pin["request_digest"]
          and type(record["deadline_ms"]) is int and record["deadline_ms"] > 0
          and _valid_run(record["run_id"]) and record["run_id"] == msg["run_id"] == msg["data"]["run_id"],
          "The Code reservation does not match the approved handoff and run.")
    return record["digest"]


def _observation(ack, settings, raw):
    msg = command_result(raw, "provider-operation")
    run, pin = msg["data"], settings["admission"]
    closed(msg, ("kind", "schema_version", "command", "operation_key", "ok", "disposition", "run_id",
                 "run_revision", "state", "data", "errors", "warnings", "next_actions", "extensions"),
           "Code observation")
    reservation_digest = _reservation_record(ack, settings, msg)
    # This pin always requests Code's default output. Check only the
    # returned strings. Manager never opens a provider workspace or State.
    output = Path(settings["state_dir"]) / "provider-output" / msg["run_id"]
    check(run["output"] == str(output) and run["control_root"] == str(output / "control")
          and run["proposal_path"] == str(output / "proposed.patch"),
          "The proposal output does not belong to the original Code run.")
    proc, capture = run["process"], run["capture"]
    check(canonical(proc["receipt"]) == canonical(run["process_receipt"])
          and proc["root_exit_observed"] is True and type(proc["root_exit_code"]) is int
          and proc["root_exit_code"] == 0 and proc["process_stream_complete"] is True
          and proc["failure_code"] is None and proc["protocol_error"] is None
          and all(proc[k] is False for k in ("timed_out", "cancelled", "output_limited"))
          and capture["status"] == "closed" and capture["byte_closure"] is True
          and capture["output_limited"] is False and capture["metadata_limited"] is False,
          "Incomplete Code process or capture.")
    observation = run["observation"]
    expected = settings["profile"]["adapter_configuration"]
    check(msg["warnings"] == [] and msg["next_actions"] == []
          and msg["operation_key"] == pin["command_id"] and msg["disposition"] == "observed"
          and msg["run_id"] == run["run_id"] and msg["state"] == run["state"] == "proposal_ready"
          and type(msg["run_revision"]) is int and type(run["revision"]) is int
          and msg["run_revision"] == run["revision"] > 0 and run["format"] == "configured-provider-run/1"
          and run["digest"] == sha({k: v for k, v in run.items() if k != "digest"})
          and run["provider"] == "codex" and run["configuration_digest"] == pin["configuration_digest"]
          and run["request_digest"] == pin["request_digest"] and run["patch_applied"] is False
          and run["process_receipt"]["executable_sha256"] == expected["executable"]["sha256"]
          and run["experimental"] is True and run["backend"] is None
          and observation["provider"] == run["provider"] and observation["terminal_status"] == "completed"
          and observation["requested_model"] == expected["model"] == "synthetic-model"
          and observation["requested_effort"] == expected["effort"] == "high"
          and observation["reported_model"] in (None, expected["model"])
          and observation["effective_effort"] in (None, expected["effort"]) and observation["backend"] is None
          and observation["protocol_errors"] == [] and observation["tool_denials"] == []
          and type(run["controller_submissions"]) is int and run["controller_submissions"] == 1
          and canonical(run["limits"]) == canonical(owner.LIMITS),
          "No matching original Code proposal is observable.")
    patch = run["proposal"]
    check(patch["format"] == "configured-provider-artifact/1" and patch["plan_digest"] == pin["request_digest"]
          and patch["base_commit"] == settings["request"]["base_commit"]
          and patch["artifact_format"] == settings["request"]["artifact_format"] == "file-replacements/1"
          and patch["intent_digest"] == run["intent_digest"]
          and all(type(patch[k]) is str and HEX.fullmatch(patch[k])
                  for k in ("intent_digest", "patch_sha256", "response_sha256"))
          and type(patch["patch_bytes"]) is int and 0 < patch["patch_bytes"] <= MAX_BYTES
          and type(patch["response_bytes"]) is int and 0 < patch["response_bytes"] <= owner.LIMITS["max_proposal_bytes"]
          and patch["digest"] == sha({k: v for k, v in patch.items() if k != "digest"})
          and patch["manual_application_required"] is True and patch["human_review_required"] is True
          and patch["execution_allowed"] is False
          and all(doc[k] is False for doc in (run, patch)
                  for k in ("production_dispatch_allowed", "acceptance_allowed", "automatic_retry_allowed"))
          and sorted((x["path"], x["after"]["sha256"]) for x in patch["files"]) ==
              sorted((x["path"], x["sha256"]) for x in pin["expectations"]),
          "The proposal is outside its original approval.")
    return {"command_id": ack["command_id"], "reservation_sha256": sha(ack), "response_sha256": digest(raw),
            "owner_reservation_sha256": reservation_digest, "native_event_sha256": sha(run),
            "run_id": run["run_id"], "run_digest": run["digest"], "proposal_digest": patch["digest"],
            "patch_sha256": patch["patch_sha256"], "controller_submissions": 1}


def observed(journal, ack):
    saved = _lookup(journal, "capture." + sha(ack["command_id"]), OBSERVE)
    if saved is not None:
        raw = journal.artifact(saved["response_sha256"])
        expected = _observation(ack, parse(journal.artifact(ack["request_sha256"])), raw)
        check(canonical(saved) == canonical(expected | {"revision": saved["revision"]})
              and saved["revision"] > ack["revision"], "The retained proposal observation changed.")
    return saved


def _pending(journal, ack):
    row = journal._rows()[ack["task_id"]]
    check(row["state"] == "running" and row["attempts"] == 1 and row["receipt"] is None
          and row["active_operation"] == ack["handoff_operation_id"] and reservation(journal) == ack,
          "Preserve the original active proposal.")
    settings = parse(journal.artifact(ack["request_sha256"]))
    return settings


def _existing(journal, ack):
    settings = _pending(journal, ack)
    identity = owner.identity(settings["state_dir"], settings["request"]["repository"])
    check(sha(identity) == ack["identity_sha256"] and identity["tool"]["sha256"] == ack["executable_sha256"],
          "Restore the original Code executable, checkout and state.")
    subject = owner.subject(journal, ack["task_id"], ack["handoff_operation_id"], settings)
    check(sha(subject) == ack["handoff_digest"], "Restore the original proposal authority and journal.")
    return settings, identity


def _confirmed_observation(ack, settings, identity, raw):
    # Read the original key again through Code's plain public reader. No
    # fields from the extended reply select the run or the second lookup.
    status, plain = owner.call(identity, settings, "provider-operation",
                               handoff=ack["handoff_digest"], include_reservation=False)
    check(status == 0, "Code could not confirm the original completed proposal.")
    original = command_result(plain, "provider-operation")
    extended = command_result(raw, "provider-operation")
    check(canonical(original) == canonical(extended | {"extensions": {}}),
          "The reservation and original Code operation disagree. Preserve the existing handoff.")
    return _observation(ack, settings, raw)


def recover(journal, handoff_id):
    """Never submit here. A missing or indeterminate native operation is still owned."""
    with journal._read_transaction():
        ack = reservation(journal)
        if not ack or ack["handoff_operation_id"] != handoff_id or observed(journal, ack):
            return
        settings, identity = _existing(journal, ack)
    status, raw = owner.call(identity, settings, "provider-operation", handoff=ack["handoff_digest"])
    if status != 0:
        return
    data = _confirmed_observation(ack, settings, identity, raw)
    with journal._write_transaction():
        if observed(journal, ack):
            return
        _existing(journal, ack)
        journal._store_blob(data["response_sha256"], raw)
        event = {"kind": OBSERVE, "receipt": data}
        journal._mutate_locked("capture." + sha(ack["command_id"]), event, journal._workflow()[1], data.copy)


def propose(journal, task_id, handoff_id, command_id, task_revision, revision, raw):
    for value in (handoff_id, command_id):
        journal._command_id(value)
    require(type(revision) is int and revision >= 0, "invalid_revision", "Revision must be nonnegative.")
    require(type(task_revision) is int and task_revision == 1,
            "task_revision_conflict", "Use immutable task revision 1.", 3)
    require(handoff_id != command_id, "operation_conflict", "Use distinct command and handoff IDs.", 3)
    request = {"task_id": task_id, "task_revision": task_revision, "handoff_operation_id": handoff_id,
               "command_id": command_id, "request_sha256": digest(raw)}
    ack, launch = _reserve(journal, request, raw, revision)
    if not launch:
        return ack
    with journal._read_transaction():
        settings = _pending(journal, ack)
        binding = owner.subject(journal, task_id, handoff_id, settings)
    binding, identity = owner.admit(binding, handoff_id, command_id, settings)
    with journal._read_transaction():
        current = _pending(journal, ack)
        check(sha(binding) == ack["handoff_digest"] and sha(identity) == ack["identity_sha256"]
              and binding == owner.subject(journal, task_id, handoff_id, current),
              "The approved proposal changed after reservation. Preserve the original operation.")
    # This process alone won the reservation. Neither the submission reply
    # nor its exit code is authority for a candidate. Read Code's own store.
    try:
        owner.call(identity, settings, "run", handoff=ack["handoff_digest"], reservation=ack)
    except (OSError, Refusal):
        pass
    recover(journal, handoff_id)
    return ack


def freeze(journal, task_id, handoff_id):
    # _prepare_intent runs inside the same BEGIN IMMEDIATE as dispatch.
    check(journal.db.in_transaction, "Freeze requires the original journal transaction.")
    ack = reservation(journal)
    if not ack or ack["task_id"] != task_id:
        return None
    check(ack["handoff_operation_id"] == handoff_id, "Use the handoff that owns the configured proposal.")
    settings, identity = _existing(journal, ack)
    saved = observed(journal, ack)
    check(saved, "Observe the approved proposal before freezing it.")
    return ack, settings, saved, identity


def check_history(journal, h, binding, baseline_revision, implementation):
    """Reconstruct the original subject without opening any component State."""
    n = h["native"]
    pin = n["settings"].get("admission")
    check(type(pin) is dict and "proposal_owner" in pin, "Missing managed Code admission.")
    ack = reservation(journal)
    check(ack and n.get("proposal_sha256") == sha(ack), "Missing original managed proposal.")
    saved = observed(journal, ack)
    settings = parse(journal.artifact(ack["request_sha256"]))
    identity = {k: n[k] for k in ("state_identity", "checkout_identity", "repository", "tool")}
    identity.update(state_dir=n["settings"]["state_dir"], installation=n["code_installation"],
                    reader_policy_sha256=pin["proposal_owner"]["reader_policy_sha256"])
    earlier = ("workflow_id", "task_id", "attempt_id", "operation_id", "behavior_digest",
               "approval_sha256", "baseline_sha256", "admission_sha256", "journal_sha256")
    closed(binding, (*earlier, "dispatch_sha256", "candidate_sha256"), "Code handoff binding")
    subject = {k: binding[k] for k in earlier}
    subject.update(schema="sensei.manager.proposal/1.0", task_revision=1)
    check(saved and baseline_revision < ack["revision"] < saved["revision"] < h["revision"]
          and h["operation_id"] == ack["handoff_operation_id"] and n["run_ref"] == saved["run_id"]
          and all(h[k] == ack[k] for k in ("workflow_id", "task_id", "attempt_id", "behavior_digest"))
          and canonical(settings["admission"]) == canonical(pin)
          and settings["state_dir"] == identity["state_dir"] and sha(identity) == ack["identity_sha256"]
          and canonical(owner.owner_record(identity, ack["command_id"], h["operation_id"]))
              == canonical(pin["proposal_owner"])
          and sha(subject) == ack["handoff_digest"],
          "Use the observed proposal and the same original Code operation.")
    if implementation is not None:
        check(implementation.get("reservation_sha256") == saved["owner_reservation_sha256"]
              and all(implementation[k] == saved[k] for k in ("proposal_digest", "patch_sha256", "native_event_sha256")),
              "The frozen implementation differs from its proposal.")
