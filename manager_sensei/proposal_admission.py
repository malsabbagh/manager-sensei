"""Qualify the configured Code owner without claiming a provider operation."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .code_adapter import command_result
from .keyed_policy import inspect_pair
from .core import KEYED_CODE_PROFILE, Journal, behavior_digest, canonical, closed, parse, sha
from .muse_adapter import directory_identity
from .native import check, digest, executable, invoke, read
from .review_exchange import _passed, journal_identity, validate_admission


LIMITS = {"attempt_seconds": 60, "max_output_bytes": 4194304, "max_protocol_records": 8192,
          "max_record_bytes": 1048576, "max_proposal_bytes": 65536, "max_controller_submissions": 1}
CAPABILITIES = {"configured_experimental": True, "context_exclude": "unsupported",
                "context_isolation": "unqualified", "effective_effort": "unknown",
                "hard_cost_cap": "unsupported", "hard_token_cap": "unsupported", "native_resume": "unsupported",
                "native_retry_count": "unknown", "production_dispatch": "unsupported", "provider": "codex",
                "remote_cancellation": "unknown", "tool_containment": "unqualified"}


def subject(journal, task_id, operation_id, settings):
    plan, revision = journal._workflow()
    rows = journal._rows()
    journal._check_native_snapshot(plan, revision, rows)
    by_stage = {t["required_capabilities"][0]: t for t in plan["tasks"]}
    task, baseline = by_stage["propose_patch"], by_stage["qualify_route"]
    check(task["task_id"] == task_id and plan["routes"]["code"]["profile_ref"] == KEYED_CODE_PROFILE
          and all(plan["approvals"].values()) and task["max_attempts"] == 1
          and set(task["permitted_effects"]) == {"read_source", "workspace_write", "local_test"},
          "Proposals require the approved keyed fixture task.")
    red = _passed(journal, plan, baseline, rows[baseline["task_id"]])
    closed(settings, ("state_dir", "admission", "profile", "request"), "configured proposal")
    pin, request = settings["admission"], settings["request"]
    check(type(pin) is dict and "proposal_owner" in pin,
          "This task requires an approved Manager proposal owner.")
    validate_admission(task, pin, managed=True)
    closed(request, ("repository", "base_commit", "task", "writable_paths", "artifact_format"), "Code request")
    check(request["repository"] == plan["source"]["repository"]
          and request["base_commit"] == plan["source"]["base_commit"]
          and request["writable_paths"] == task["write_paths"]
          and sorted(request["writable_paths"]) == sorted(x["path"] for x in pin["expectations"])
          and request["artifact_format"] == "file-replacements/1",
          "The Code request differs from the approved source or write scope.")
    return {"schema": "sensei.manager.proposal/1.0", "task_revision": 1,
            "workflow_id": plan["workflow_id"], "task_id": task_id, "operation_id": operation_id,
            "attempt_id": task_id + ".1", "behavior_digest": behavior_digest(plan),
            "approval_sha256": sha(plan["approvals"]), "baseline_sha256": sha(red),
            "admission_sha256": sha(pin), "journal_sha256": journal_identity(journal.path)}


def owner_record(bound, command_id, handoff_id):
    for value in (command_id, handoff_id):
        Journal._command_id(value)
    check(command_id != handoff_id, "The proposal command and handoff need distinct IDs.")
    return {"schema": "sensei.manager.proposal-owner/1.0", "destination": "trusted_local_synthetic",
            "command_id": command_id, "handoff_operation_id": handoff_id, "identity_sha256": sha(bound),
            "launcher_sha256": bound["tool"]["sha256"], "installation": bound["installation"],
            "reader_policy_sha256": bound["reader_policy_sha256"],
            "max_controller_submissions": 1}


def identity(state_dir, repository):
    state = Path(state_dir)
    repo = Path(repository)
    check(not state.is_relative_to(repo) and not repo.is_relative_to(state),
          "Keep Code state separate from the approved checkout.")
    tool = executable("code-sensei")
    pair = inspect_pair()
    installed = pair["installations"]["code"]
    check(installed["launcher_sha256"] == tool["sha256"] and tool == executable("code-sensei"),
          "The selected Code owner changed during qualification.")
    return {"state_identity": directory_identity(state, label="Code state"),
            "checkout_identity": directory_identity(repo, label="checkout"),
            "state_dir": str(state), "repository": str(repo),
            "tool": tool, "reader_policy_sha256": sha(pair),
            "installation": {k: v for k, v in installed.items() if k != "launcher_sha256"}}


def _observation(raw, command):
    msg = command_result(raw, command)
    expected = {"kind": "command_result", "schema_version": "1.0", "command": command, "ok": True,
                "disposition": "observed", "data": msg["data"], "operation_key": None, "run_id": None,
                "run_revision": None, "state": None, "errors": [], "warnings": [], "next_actions": [],
                "extensions": {}}
    check(canonical(msg) == canonical(expected), "Expected an unambiguous Code observation without a run.")
    return msg["data"]


def _profile(settings):
    profile = settings["profile"]
    config = settings["admission"]["configuration_digest"]
    check(sha(profile) == config, "Supply the approved Code profile.")
    exe = profile["adapter_configuration"]["executable"]
    closed(exe, ("path", "version", "sha256"), "fixture executable")
    expected = {"format": "configured-provider-profile/1", "provider": "codex", "limits": LIMITS,
                "adapter_configuration": {"format": "codex-local/1", "executable": exe,
                                          "model": "synthetic-model", "effort": "high", "context": "include",
                                          "runtime_closure": {"kind": "native"}}}
    check(canonical(profile) == canonical(expected) and exe["version"] == "synthetic"
          and Path(exe["path"]).is_absolute() and os.access(exe["path"], os.X_OK)
          and digest(read(exe["path"])) == exe["sha256"],
          "Use the exact trusted, inert Code fixture with the qualified limits.")
    return {"provider": "codex", "configured": True, "experimental": True, "model": "synthetic-model",
            "configuration_digest": config, "reasoning_effort": "high", "context": "include",
            "backend": None, "activation_required": False, "limits": LIMITS, "capabilities": CAPABILITIES}


def _invoke(tool, args, root, timeout):
    # Pass no account configuration or inherited Python/Git settings to
    # the installed reader or fixture owner. The CLI uses explicit State.
    env = {"HOME": str(root), "PATH": os.defpath, "PYTHONNOUSERSITE": "1", "PYTHONSAFEPATH": "1",
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": str(root / "cache"),
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_NO_REPLACE_OBJECTS": "1",
           "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    return invoke(tool, args, root, timeout=timeout, env=env)


def _check_paths(bound, settings):
    check(settings["state_dir"] == bound["state_dir"]
          and settings["request"]["repository"] == bound["repository"]
          and directory_identity(Path(bound["state_dir"]), label="Code state") == bound["state_identity"]
          and directory_identity(Path(bound["repository"]), label="checkout") == bound["checkout_identity"],
          "Restore the original Code state and checkout.")


def call(bound, settings, command, *, handoff=None, reservation=None, include_reservation=True):
    if command == "run":
        # Only propose's winner may submit. A readback or a preflight
        # lacks the committed Manager acknowledgement.
        check(type(reservation) is dict and reservation.get("acknowledgement") == "reserved"
              and reservation.get("schema") == "sensei.manager.proposal-reservation/1.0"
              and reservation["handoff_digest"] == handoff and reservation["identity_sha256"] == sha(bound)
              and reservation["executable_sha256"] == bound["tool"]["sha256"]
              and canonical(owner_record(bound, reservation["command_id"], reservation["handoff_operation_id"]))
                  == canonical(settings["admission"]["proposal_owner"]),
              "Only the original reserved proposal may submit.")
    with TemporaryDirectory() as temp:
        root = Path(temp)
        check(command in {"providers", "prepare-provider-task", "provider-operation", "run"},
              "Use only the configured proposal route.")
        args = ["--state-dir", settings["state_dir"], "--json", command]
        if command in {"providers", "prepare-provider-task"}:
            args.append("--existing-state")
        if command != "providers":
            path = root / "request.json"
            path.write_bytes(canonical(settings["request"]))
            if command == "prepare-provider-task":
                args.extend(["codex", "--request", path])
            else:
                pin = settings["admission"]
                check(handoff, "Use the original operation.")
                args.extend(["--provider", "codex", "--request", path, "--key", pin["command_id"],
                             "--expected-plan-digest", pin["request_digest"],
                             "--expected-configuration-digest", pin["configuration_digest"],
                             "--handoff-digest", handoff])
                if command == "provider-operation" and include_reservation:
                    args.append("--include-reservation")
        _check_paths(bound, settings)
        result = _invoke(bound["tool"], args, root, timeout=75 if command == "run" else 15)
        _check_paths(bound, settings)
        return result


def admit(binding, handoff_id, command_id, settings):
    """Probe peers outside a journal transaction. The caller rechecks the subject."""
    original = identity(settings["state_dir"], settings["request"]["repository"])
    check(canonical(settings["admission"].get("proposal_owner"))
          == canonical(owner_record(original, command_id, handoff_id)),
          "This plan does not authorize Manager to start the selected proposal.")
    tool, expected = original["tool"], _profile(settings)
    for command in ("run", "provider-operation"):
        with TemporaryDirectory() as private:
            status, help_text = _invoke(tool, [command, "--help"], Path(private), timeout=10)
        required = {b"--handoff-digest", b"--expected-plan-digest", b"--expected-configuration-digest", b"--key"}
        if command == "provider-operation":
            required.add(b"--include-reservation")
        check(status == 0 and required.issubset(help_text.split()),
              "Install the qualified Code CLI with keyed approval and reservation readback.")
    status, raw = call(original, settings, "providers")
    check(status == 0, "Could not inspect the configured Code provider.")
    providers = _observation(raw, "providers")
    closed(providers, ("providers",), "Code providers")
    rows = providers["providers"]
    check(type(rows) is list, "Expected the installed provider inventory.")
    check(canonical([r for r in rows if r["provider"] == "codex"]) == canonical([expected]),
          "Code profile, capabilities or limits changed.")
    status, raw = call(original, settings, "prepare-provider-task")
    check(status == 0, "Could not prepare the original Code task.")
    plan = _observation(raw, "prepare-provider-task")
    request = settings["request"]
    check(plan["digest"] == settings["admission"]["request_digest"]
          == sha({k: v for k, v in plan.items() if k != "digest"})
          and plan["format"] == "configured-provider-task-plan/1" and plan["provider"] == "codex"
          and plan["model"] == expected["model"] and plan["reasoning_effort"] == "high"
          and plan["context_policy"] == "include" and plan["backend"] is None
          and plan["read_context"] == {} and plan["task"] == request["task"]
          and plan["base_commit"] == request["base_commit"] and plan["artifact_format"] == request["artifact_format"]
          and sorted(plan["writable_outputs"]) == sorted(request["writable_paths"])
          and plan["manual_application_required"] is True and plan["automatic_retry_allowed"] is False,
          "The prepared Code task differs from the approval.")
    # The approved first submission is a separate decision. Missing evidence
    # never authorizes a retry of an existing Manager reservation.
    status, raw = call(original, settings, "provider-operation", handoff=sha(binding))
    msg = parse(raw)
    missing = {"kind": "command_result", "schema_version": "1.0", "command": "provider-operation",
               "ok": False, "disposition": "rejected", "operation_key": settings["admission"]["command_id"],
               "run_id": None, "run_revision": None, "state": None, "data": {}, "warnings": [],
               "next_actions": [], "extensions": {}}
    errors = msg.pop("errors", None)
    check(status == 4 and canonical(msg) == canonical(missing)
          and type(errors) is list and len(errors) == 1 and type(errors[0]) is dict
          and type(errors[0].pop("message", None)) is str
          and canonical(errors[0]) == canonical({"code": "provider_operation_unobserved",
                                                  "effect_outcome": "uncertain", "retryable": False, "recovery": []}),
          "An existing or conflicting Code key cannot start a new proposal.")
    check(original == identity(settings["state_dir"], settings["request"]["repository"])
          and expected == _profile(settings),
          "The original authority or installation changed during qualification.")
    return binding, original


def _inspectable(journal, task_id, handoff_id, command_id, task_revision, revision):
    check(type(revision) is int and revision == journal._workflow()[1]
          and type(task_revision) is int and task_revision == 1, "Refresh the task and workflow revisions.")
    for key in (command_id, handoff_id):
        journal._command_id(key)
        check(journal._operation_row(key) is None, "Inspect the existing operation instead.")
    check(command_id != handoff_id, "Use separate proposal and handoff identifiers.")
    plan, _, _ = journal._claimable(task_id, native=True)
    return plan


def inspect_proposal(journal, task_id, handoff_id, command_id, task_revision, revision, raw):
    """Report a synthetic route observation. Never allocate a claim or authorize a launch."""
    settings = parse(raw)
    with journal._read_transaction():
        _inspectable(journal, task_id, handoff_id, command_id, task_revision, revision)
        binding = subject(journal, task_id, handoff_id, settings)
    binding, original = admit(binding, handoff_id, command_id, settings)
    with journal._read_transaction():
        plan = _inspectable(journal, task_id, handoff_id, command_id, task_revision, revision)
        check(binding == subject(journal, task_id, handoff_id, settings), "Refresh the approved proposal.")
        pin = settings["admission"]
        return {"schema": "sensei.manager.proposal-preflight/1.0", "scope": "configured_synthetic_fixture",
                "dispatch_authorized": False, "live_supported": False, "controller_submissions": 0,
                "cost": None, "workflow_revision": revision, "request_sha256": digest(raw),
                "identity_sha256": sha(original), "configuration_digest": pin["configuration_digest"],
                "reader_policy_sha256": original["reader_policy_sha256"],
                "plan_digest": pin["request_digest"], "handoff_digest": sha(binding),
                "capabilities": CAPABILITIES, "limits": LIMITS, "handoffs": plan["limits"],
                "destination": pin["proposal_owner"]["destination"], "context": "include",
                "provider": "codex", "model": "synthetic-model", "reasoning_effort": "high"}
