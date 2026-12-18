"""Atomic alias for exactly one native handoff. No component calls on replay."""
from hashlib import sha256

from .core import HEX, canonical, ident, parse, require, sha


def reserve(journal, task_id, handoff_id, revision, settings, prepare, *, command_id, task_revision, raw):
    ident(command_id, "command ID")
    ident(handoff_id, "handoff operation ID")
    for value in (command_id, handoff_id):
        prefix, _, digest = value.partition(".")
        require(prefix not in {"capture", "receipt"} or not HEX.fullmatch(digest),
                "reserved_operation", "Choose an ID outside the native evidence namespace.", 3)
    require(type(revision) is int and revision >= 0, "invalid_revision", "Revision must be nonnegative.")
    require(command_id != handoff_id, "operation_conflict", "Use separate command and handoff IDs.", 3)
    require(type(task_revision) is int and task_revision == 1,
            "task_revision_conflict", "The v1 plan binds immutable task revision 1.", 3)
    require(canonical(parse(raw)) == canonical(settings), "invalid_contract", "Settings differ from submitted bytes.")
    request = {"task_id": task_id, "task_revision": task_revision, "command_id": command_id,
               "handoff_operation_id": handoff_id, "request_sha256": sha256(raw).hexdigest()}
    with journal._write_transaction():
        if journal._operation_row(command_id) is not None:
            saved = journal.operation(command_id, kind="native_submit.v1")
            require(saved is not None and all(saved.get(k) == v for k, v in request.items()),
                    "operation_conflict", "The command ID already names another submission.", 3)
            original = journal.operation(handoff_id, kind="dispatch.v1")
            require(original is not None and sha(original) == saved["handoff_sha256"]
                    and journal.artifact(request["request_sha256"]) == raw
                    and journal._recorded(handoff_id, saved["handoff_revision"], "dispatch.v1",
                                          task_id=task_id, settings=settings),
                    "operation_evidence_mismatch", "Preserve the original submission and its handoff.", 3)
            return None, saved
        require(journal._operation_row(handoff_id) is None, "handoff_conflict",
                "Use the original command to observe this handoff.", 3)
        intent = {"kind": "dispatch.v1", "task_id": task_id, "settings": settings}
        handoff = journal._mutate_locked(handoff_id, intent, revision,
                                         lambda: journal._prepare_intent(task_id, handoff_id, prepare))
        journal._store_blob(request["request_sha256"], raw)
        receipt = {**request, "schema": "sensei.manager.submission/1.0", "acknowledgement": "reserved",
                   "handoff_sha256": sha(handoff), "workflow_id": handoff["workflow_id"],
                   "attempt_id": handoff["attempt_id"],
                   "handoff_revision": handoff["revision"], "behavior_digest": handoff["behavior_digest"]}
        command = {"kind": "native_submit.v1", "receipt": receipt}
        saved = journal._mutate_locked(command_id, command, handoff["revision"], receipt.copy)
        return handoff, saved
