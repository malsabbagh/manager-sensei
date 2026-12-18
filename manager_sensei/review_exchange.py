"""Read-only public handoff for installed Code Sensei. No inference or dispatch.

The trusting principal is the operator of both private local stores. Inputs are
handles, never a supplied verdict, artifact path, exit status or report.
"""
from pathlib import Path

from .core import (
    HEX, KEYED_CODE_PROFILE, Journal, behavior_digest, canonical, closed, ident,
    path_scope, replay_receipt, require_typed_capture_fields, sha, validate_candidate,
)
from .native import check
from .review_install import provenance
from .typed_review import admission, expected_inventory


def journal_identity(path):
    info = path.stat()
    return sha([str(path), str(info.st_dev), str(info.st_ino)])


def validate_settings(task, source, settings):
    closed(settings, ("state_dir", "run_id", "candidate", "admission"), "keyed Code input")
    ident(settings["run_id"], "Code run ID")
    candidate = validate_candidate(settings["candidate"], source)
    check(not candidate["dirty"] and candidate["untracked_sha256"] == sha([])
          and candidate["commit"] != source["base_commit"], "Select a clean, changed Git candidate.")
    pin = settings["admission"]
    validate_admission(task, pin, managed=type(pin) is dict and "proposal_owner" in pin)
    return candidate


def validate_admission(task, pin, *, managed=False):
    fields = ("command_id", "configuration_digest", "request_digest", "fixture_sha256", "expectations")
    if managed:
        fields += ("proposal_owner",)
    closed(pin, fields, "approved Code admission")
    ident(pin["command_id"], "Code command ID")
    check("code-admission:" + sha(pin) in task["inputs"]
          and all(type(pin[k]) is str and HEX.fullmatch(pin[k])
                  for k in ("request_digest", "configuration_digest", "fixture_sha256")),
          "The implementation and review inputs were not approved.")
    checks = pin["expectations"]
    check(type(checks) is list and checks, "Expected approved postimage checks.")
    paths, criteria = set(), set()
    for item in checks:
        closed(item, ("path", "criterion", "sha256"), "postimage check")
        path = path_scope(item["path"])
        check(path not in paths and any(path.is_relative_to(path_scope(p)) for p in task["write_paths"])
              and type(item["sha256"]) is str and HEX.fullmatch(item["sha256"]),
              "Each postimage must be unique, scoped and pinned.")
        paths.add(path)
        criteria.add(item["criterion"])
    check(criteria == set(task["acceptance"]), "Postimages must cover the exact Code criteria.")


def _passed(journal, plan, task, row):
    receipt = replay_receipt(row, native=True)
    check(row["state"] == "passed" and receipt and not journal._evidence_blocker(receipt, task, plan, row),
          "The original independent evidence is not complete.")
    return receipt


def bind(journal, h, *, implementation=None):
    """Validate the original admitted task, not just a transient dispatch result."""
    plan, _ = journal._workflow()
    rows = journal._rows()
    tasks = {t["required_capabilities"][0]: t for t in plan["tasks"]}
    task = tasks["propose_patch"]
    row = rows[task["task_id"]]
    n = h["native"]
    s = n["settings"]
    check(h["profile_ref"] == plan["routes"]["code"]["profile_ref"] == KEYED_CODE_PROFILE
          and h["operation_id"] == row["active_operation"] and h["task_id"] == task["task_id"]
          and h["attempt_id"] == task["task_id"] + ".1" and row["attempts"] == 1
          and h["dispatch"] == "intent_committed" and h["candidate"] is None
          and h["workflow_id"] == plan["workflow_id"] and h["source"] == plan["source"]
          and h["behavior_digest"] == behavior_digest(plan) and all(plan["approvals"].values())
          and canonical(h["task"]) == canonical(task) and n["component"] == "code-sensei"
          and s["run_id"] == n["run_ref"] and s["candidate"]["repository"] == n["repository"]
          and journal._recorded(h["operation_id"], h["revision"], "dispatch.v1", task_id=h["task_id"], settings=s),
          "Use the original approved Code dispatch and run.")
    validate_settings(task, h["source"], s)
    check(canonical(n["inventory"]) == canonical(expected_inventory(journal.artifact(s["candidate"]["diff_sha256"])))
          and type(n["snapshot_sha256"]) is str and HEX.fullmatch(n["snapshot_sha256"]),
          "The original Code inventory or snapshot changed.")
    baseline = tasks["qualify_route"]
    red = _passed(journal, plan, baseline, rows[baseline["task_id"]])
    prior = journal.operation("receipt." + sha(red), kind="native_receipt.v1")
    check(prior["revision"] < h["revision"], "Baseline proof must precede Code.")
    binding = {"workflow_id": h["workflow_id"], "task_id": h["task_id"], "attempt_id": h["attempt_id"],
               "operation_id": h["operation_id"], "behavior_digest": h["behavior_digest"],
               "approval_sha256": sha(plan["approvals"]), "baseline_sha256": sha(red),
               "dispatch_sha256": sha(h), "admission_sha256": sha(s["admission"]),
               "candidate_sha256": sha(s["candidate"]), "journal_sha256": n["journal_identity"]}
    if "proposal_owner" in s["admission"]:  # validate_settings checked the closed admission.
        from .proposal import check_history
        check_history(journal, h, binding, prior["revision"], implementation)
    else:
        check("proposal_sha256" not in n, "Unexpected managed proposal.")
    return binding


def original_review(journal, h, freeze_sha, freeze_revision):
    """Join source receipts and observation only after all ordinary Review gates."""
    plan, _ = journal._workflow()
    task = next(t for t in plan["tasks"] if t["role"] == "review")
    row = journal._rows()[task["task_id"]]
    receipt = _passed(journal, plan, task, row)
    intent = journal.operation(row["active_operation"], kind="dispatch.v1")
    n = intent["native"]
    capture = journal.operation("capture." + sha(intent["operation_id"]), kind="native_capture.v2")
    require_typed_capture_fields(capture, persisted=True)
    settlement = journal.operation("receipt." + sha(receipt), kind="native_receipt.v1")
    settings = h["native"]["settings"]
    # Never relabel an earlier capture with the currently installed pin.
    qualification = n.get("review_qualification")
    check(type(qualification) is dict
          and qualification.get("launcher_sha256") == n["tool"]["sha256"]
          and all(qualification.get(k) == v for k, v in provenance(typed=True).items()),
          "Transfer requires the original qualified typed Review wheel.")
    check(receipt["candidate"] == settings["candidate"]
          and n["code_freeze_sha256"] == freeze_sha and n["tool"] == h["native"]["review_tool"]
          and n["typed"]["snapshot_sha256"] == h["native"]["snapshot_sha256"]
          and n["settings"]["fixture_sha256"] == settings["admission"]["fixture_sha256"]
          and freeze_revision < intent["revision"] < capture["revision"] < settlement["revision"],
          "The reviewer must inspect this exact frozen Code observation.")
    return {"operation_id": intent["operation_id"], "task_id": task["task_id"],
            "attempt_id": intent["attempt_id"], "admission": admission(intent),
            "capture": capture, "receipt_sha256": sha(receipt), "wheel_sha256": qualification["wheel_sha256"],
            "launcher_sha256": n["tool"]["sha256"]}


def read_handoff_v1(path, operation_id, *, require_review=False):
    """Return Manager-owned immutable data and, for settlement, exact captured bytes."""
    db = Path(path)
    check(db.is_absolute() and db.resolve(strict=True) == db, "Use the original canonical journal.")
    journal = Journal(db)
    try:
        journal.db.execute("PRAGMA query_only=ON")
        journal.db.execute("BEGIN")
        check(journal._workflow_table() == "native_workflow", "Only a native journal supplies evidence.")
        plan, revision = journal._workflow()
        rows = journal._rows()
        journal._check_native_snapshot(plan, revision, rows)
        h = journal.operation(operation_id, kind="dispatch.v1")
        check(h and h["operation_id"] == operation_id and h["native"]["journal_identity"] == journal_identity(db),
              "The original journal and Code dispatch are required.")
        binding = bind(journal, h)
        settings = h["native"]["settings"]
        row = rows[h["task_id"]]
        check(row["state"] in {"running", "blocked", "passed"}, "This operation cannot supply a candidate.")
        packet = {"schema": "sensei.manager.keyed-review/1", "binding": binding,
                  "settings": settings, "state_identity": h["native"]["state_identity"],
                  "checkout_identity": h["native"]["checkout_identity"],
                  "launcher_sha256": h["native"]["review_tool"]["sha256"],
                  "inventory": h["native"]["inventory"], "snapshot_sha256": h["native"]["snapshot_sha256"],
                  "patch": journal.artifact(settings["candidate"]["diff_sha256"])}
        if require_review:
            from .keyed_adapter import checked_freeze
            receipt = replay_receipt(row, native=True)
            check(row["state"] == "passed" and not journal._evidence_blocker(receipt, h["task"], plan, row)
                  or journal._frozen(plan, h["task"], row), "Code must already be frozen.")
            freeze_sha, freeze_revision = checked_freeze(journal, h, receipt)
            review = original_review(journal, h, freeze_sha, freeze_revision)
            packet.update(frozen_sha256=freeze_sha, review=review,
                          documents={k: journal.artifact(review["capture"][k]) for k in ("outcome", "result", "typed")})
        check(journal_identity(db) == binding["journal_sha256"], "Journal changed during import.")
        return packet
    finally:
        try:
            journal.db.rollback()  # End the read snapshot on success and refusal.
        finally:
            journal.close()
