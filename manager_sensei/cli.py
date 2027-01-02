"""Small operator-facing JSON CLI over the deterministic journal."""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import __version__
from .review_install import VERSION as REVIEW_VERSION, provenance as review_provenance
from .core import (Journal, MAX_ARTIFACTS, MAX_BYTES, Refusal, behavior_digest,
                   build_plan, canonical, interview, load, require, validate)
from .initiative_cli import execute_initiative, register_initiative_parser
from .initiative_schema import (DEFAULT_INITIATIVE_LIMITS, KNOWN_INITIATIVE_PROFILES,
                                initiative_starts_enabled)
from .workspace_cli import execute_workspace, register_workspace_parser


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refusal("invalid_cli", "Invalid syntax; use --help.")


def _add_root_core_flags(root: argparse.ArgumentParser) -> None:
    root.add_argument("--core-profile", default=None, help="Explicit local sensei.activation/1 operator profile JSON path.")
    root.add_argument("--core-mode", default=None, help="Per-invocation activation mode override (standalone, preview, enabled).")
    root.add_argument("--core-explain", action="store_true", help="Emit redacted workflow readiness and refusal diagnostics with zero effects.")
    root.add_argument("--core-workflow", default=None, help="Workflow identifier for Core activation resolution (default: initiative).")
    root.add_argument("--core-route-class", default=None, help="Route class for Core activation resolution (offline, api, native_cli).")


def parser():
    root = Parser(prog="manager-sensei", description="Local fixed-plan coordinator with native CLI and operator handoffs.")
    root.add_argument("--version", action="version", version=__version__)
    root.add_argument("--json", action="store_true")
    _add_root_core_flags(root)
    sub = root.add_subparsers(dest="command", required=False)
    def command(name):
        cmd = sub.add_parser(name); cmd.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        return cmd
    p = command("capabilities")
    p.add_argument("--keyed", action="store_true", help="Read installed keyed settlement requirements.")
    p.add_argument("--require-live", action="store_true", help="Require a live settlement reader with --keyed.")
    p = command("snapshot-preview")
    p.add_argument("--snapshot", required=True, help="Local knowledge snapshot JSON.")
    p.add_argument("--grant", required=True, help="Independent trusted grant JSON.")
    p.add_argument("--roots", required=True, help="Trusted local checkout map JSON.")
    p = command("proposal-owner")
    p.add_argument("--repository", required=True)
    p.add_argument("--state-dir", required=True)
    p.add_argument("--handoff-operation-id", required=True)
    p.add_argument("--command-id", required=True)
    p = command("plan"); p.add_argument("--input", required=True)
    p.add_argument("--native", action="store_true", help="Build the fixed native CLI pilot for a bounded bug.")
    p.add_argument("--behavior-authority-ref"); p.add_argument("--implementation-authority-ref")
    for name in ("validate", "interview"):
        p = command(name); p.add_argument("--plan", required=True)
    p = command("init"); p.add_argument("--plan", required=True); p.add_argument("--db", required=True)
    p.add_argument("--operation-id", required=True); p.add_argument("--expected-revision", type=int, default=0)
    p.add_argument("--native", action="store_true", help="Create a new v1 fixed-CLI journal.")
    p = command("claim"); p.add_argument("--db", required=True); p.add_argument("--task-id", required=True)
    p.add_argument("--operation-id", required=True); p.add_argument("--expected-revision", type=int, required=True)
    p = command("dispatch")
    p.add_argument("--db", required=True)
    p.add_argument("--task-id", required=True)
    p.add_argument("--operation-id", required=True)
    p.add_argument("--expected-revision", required=True, type=int)
    p.add_argument("--input", required=True, help="Trusted adapter settings JSON for this task's fixed CLI.")
    for name in ("submit", "qualify-proposal", "propose"):
        p = command(name)
        p.add_argument("--db", required=True)
        p.add_argument("--command-id", required=True)
        p.add_argument("--handoff-operation-id", required=True)
        p.add_argument("--task-id", required=True)
        p.add_argument("--task-revision", required=True, type=int)
        p.add_argument("--expected-revision", required=True, type=int)
        p.add_argument("--input", required=True, help="Original trusted settings file. Replay the exact same bytes.")
    p = command("handoff")
    p.add_argument("--db", required=True)
    p.add_argument("--action", choices=("observe", "cancel", "reconcile"), required=True)
    p.add_argument("--command-id", required=True)
    p.add_argument("--submission-id", required=True)
    p.add_argument("--handoff-operation-id", required=True)
    p.add_argument("--expected-revision", required=True, type=int)
    for name in ("record", "observe"):
        p = command(name); p.add_argument("--db", required=True); p.add_argument("--receipt", required=True)
        p.add_argument("--operation-id", required=True); p.add_argument("--expected-revision", type=int, required=True)
    for name in ("status", "resume", "report", "gate", "events", "export-artifact"):
        p = command(name); p.add_argument("--db", required=True)
        if name == "gate":
            p.add_argument("--decision", action="store_true",
                           help="Emit a decision record for the full native plan without changing the workflow.")
            p.add_argument("--require-current", action="store_true",
                           help="Also verify the exact frozen candidate against its current checkout.")
        if name == "events": p.add_argument("--after-seq", type=int, default=0)
        if name == "export-artifact": p.add_argument("--sha256", required=True); p.add_argument("--output", required=True)
    from .architecture_cli import register
    register(sub)
    register_initiative_parser(sub)
    register_workspace_parser(sub)
    return root


def capabilities():
    return {"schema": "sensei.manager.capabilities/1.0", "version": __version__,
            "qualified_review_versions": {"independent": REVIEW_VERSION, "code_sensei_fixture": REVIEW_VERSION},
            "review_wheel": review_provenance(),
            "typed_fixture_wheel": review_provenance(typed=True),
            "operations": ["plan", "validate", "interview", "init", "claim", "dispatch", "submit", "proposal-owner", "qualify-proposal", "propose", "handoff", "record", "observe", "status", "resume", "report", "gate", "events", "export-artifact", "initiative", "architecture", "workspace", "snapshot-preview"],
            "schemas": ["sensei.manager.plan/1.0", "sensei.manager.handoff/1.0", "sensei.manager.receipt/1.0", "sensei.candidate/1.0", "sensei.manager.initiative.plan/1.0", "sensei.manager.initiative.status/1.0", "sensei.manager.initiative.decision/1.0", "sensei.workspace.root/1.0", "sensei.workspace.run-manifest/1.0", "sensei.workspace.artifact-ref/1.0", "sensei.workspace.checkpoint/1.0", "sensei.workspace.event/1.0", "sensei.workspace.capabilities/1.0", "sensei.workspace.derived-status/1.0"],
            "initiative_limits": DEFAULT_INITIATIVE_LIMITS,
            "initiative_starts_enabled": initiative_starts_enabled(),
            "initiative_profiles": sorted(KNOWN_INITIATIVE_PROFILES),
            "automatic_dispatch": True, "fixed_adapters": ["cli:qa-sensei", "cli:code-sensei", "cli:code-sensei:muse-receipt", "cli:code-sensei:keyed-typed:fixture", "cli:review-sensei:typed-v1:fixture", "cli:review-sensei:fixture", "cli:review-sensei:local-ollama", "cli:review-sensei:deep-verification", "cli:manager-sensei"], "native_status_reconciliation": True,
            "resume": "inspect the original native run or retained receipt for unresolved fixed-adapter handoffs",
            "budget_enforcement": {"handoff_count": "enforced", "provider_cost": "unsupported", "tokens": "unsupported", "provider_time": "unsupported"},
            "limits": {"input_bytes": MAX_BYTES, "artifact_bytes": MAX_BYTES, "artifacts_per_receipt": MAX_ARTIFACTS, "tasks": 32},
            "repairs": "new separately reviewed plan required", "criterion_spelling": "passed (legacy pass accepted without rewriting native receipts)",
            "effects": ["local_journal_write", "explicit_artifact_import_export", "reserved_component_cli_dispatch"],
            "unsupported": ["direct_provider_execution", "provider_fallback", "remote_cancel", "release", "PR_approval", "live_recovery"]}


def execute(args):
    cmd = args.command
    if cmd == "snapshot-preview":
        from .core_snapshot import preview_files
        return preview_files(args.snapshot, args.grant, args.roots)
    if cmd == "architecture":
        from .architecture_cli import execute as architecture
        return architecture(args)
    if cmd == "initiative":
        return execute_initiative(args)
    if cmd == "workspace":
        return execute_workspace(args)
    if cmd == "capabilities":
        require_live = getattr(args, "require_live", False)
        if getattr(args, "keyed", False):
            from .keyed_policy import inspect_pair
            return inspect_pair(require_live=require_live), 0
        require(not require_live, "invalid_cli", "Use --require-live with --keyed.")
        return capabilities(), 0
    if cmd == "proposal-owner":
        from .proposal_admission import identity, owner_record
        return owner_record(identity(args.state_dir, args.repository), args.command_id, args.handoff_operation_id), 0
    if cmd == "plan":
        plan = build_plan(load(args.input), native=args.native)
        for kind in ("behavior", "implementation"):
            ref = getattr(args, kind + "_authority_ref")
            if ref: plan["approvals"][kind] = {"digest": behavior_digest(plan), "authority_ref": ref}
        return validate(plan), 0
    if cmd in {"validate", "interview"}:
        plan = validate(load(args.plan))
        return interview(plan) | {"valid": True}, 0
    if cmd in {"events", "report", "export-artifact"}:
        from .initiative_store import INITIATIVE_JOURNAL_VERSION, InitiativeJournal, journal_user_version
        version = journal_user_version(args.db)
        if version == INITIATIVE_JOURNAL_VERSION:
            ijournal = InitiativeJournal(args.db, create=False)
            try:
                if cmd == "events":
                    return {"history_mode": "retained_readback", "events": ijournal.events(args.after_seq)}, 0
                if cmd == "export-artifact":
                    import hashlib
                    content = ijournal.artifact(args.sha256)
                    require(
                        hashlib.sha256(content).hexdigest() == args.sha256,
                        "artifact_integrity",
                        "Stored artifact digest does not match requested SHA-256.",
                        3,
                    )
                    with Path(args.output).open("xb") as stream:
                        stream.write(content)
                    return {
                        "history_mode": "retained_readback",
                        "sha256": args.sha256,
                        "bytes": len(content),
                        "output": args.output,
                    }, 0
                summary = ijournal.status_summary()
                return dict(summary, history_mode="retained_readback"), 0
            finally:
                ijournal.close()
        require(
            version in (None, 0, 1),
            "unsupported_journal",
            f"Unsupported journal user_version {version}.",
            3,
        )
    journal = Journal(args.db, create=cmd == "init")
    try:
        if cmd == "init": return journal.init(load(args.plan), args.operation_id, args.expected_revision, native=args.native), 0
        if cmd == "claim": return journal.claim(args.task_id, args.operation_id, args.expected_revision), 0
        if cmd == "qualify-proposal":
            from .core import load_bytes
            from .proposal_admission import inspect_proposal
            return inspect_proposal(journal, args.task_id, args.handoff_operation_id, args.command_id,
                                    args.task_revision, args.expected_revision, load_bytes(args.input)), 0
        if cmd == "propose":
            from .core import load_bytes
            from .proposal import propose
            return propose(journal, args.task_id, args.handoff_operation_id, args.command_id,
                           args.task_revision, args.expected_revision, load_bytes(args.input)), 0
        if cmd == "submit":
            from .core import load_bytes, parse
            from .native import dispatch
            raw = load_bytes(args.input)
            submission = {"command_id": args.command_id, "task_revision": args.task_revision, "raw": raw}
            return dispatch(journal, args.task_id, args.handoff_operation_id, args.expected_revision,
                            parse(raw), submission=submission), 0
        if cmd == "handoff":
            from .native import collect
            ack, pending = journal.handoff_command(args.command_id, args.submission_id,
                                                   args.handoff_operation_id, args.expected_revision, args.action)
            if pending is not None:
                hint = ("Manager saved the reconciliation request. Repeat the identical command "
                        "for its acknowledgement. Check status before requesting more work.")
                try:
                    collect(journal, pending, launch=False)
                except Refusal as exc:
                    raise Refusal(exc.code, hint + " " + exc.message, exc.exit_code) from exc
                except (OSError, sqlite3.Error) as exc:
                    raise Refusal("reconciliation_io_failed", hint + " Local I/O failed.", 4) from exc
                except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError) as exc:
                    raise Refusal("reconciliation_invalid", hint + " Check the original evidence.", 2) from exc
            return ack, 3 if ack["outcome"] == "cancellation_unsupported" else 0
        if cmd == "dispatch":
            from .native import dispatch
            return dispatch(journal, args.task_id, args.operation_id, args.expected_revision, load(args.input)), 0
        if cmd == "resume":
            from .native import resume
            return resume(journal), 0
        if cmd in {"record", "observe"}:
            return journal.record(load(args.receipt), args.operation_id, args.expected_revision, external_observation=cmd == "observe"), 0
        if cmd == "events": return {"events": journal.events(args.after_seq)}, 0
        if cmd == "export-artifact":
            content = journal.artifact(args.sha256)
            with Path(args.output).open("xb") as stream: stream.write(content)
            return {"sha256": args.sha256, "bytes": len(content), "output": args.output}, 0
        if cmd == "gate" and args.decision:
            from .decision import decide
            return decide(journal, require_current=args.require_current)
        if cmd == "gate" and args.require_current:
            from .current_gate import current_gate
            return current_gate(journal)
        report = journal.report()
        return report, 3 if cmd == "gate" and not report["complete"] else 0
    finally: journal.close()


def _core_explain_output(args):
    from .core_activation import ManagerCoreOptions, explain_manager_activation

    cmd = getattr(args, "command", None)
    init_cmd = getattr(args, "initiative_command", None)
    ws_cmd = getattr(args, "workspace_command", None)
    default_wf = "workspace" if cmd == "workspace" or ws_cmd else "initiative"
    workflow = getattr(args, "core_workflow", None) or default_wf
    is_preview_req = getattr(args, "core_mode", None) == "preview"
    default_route = "offline" if is_preview_req or getattr(args, "proposal_source", None) != "model" else "api"
    route_class = getattr(args, "core_route_class", None) or default_route
    opts = ManagerCoreOptions(
        core_mode=getattr(args, "core_mode", None),
        core_profile=getattr(args, "core_profile", None),
        core_explain=True,
        workflow=workflow,
        route_class=route_class,
    )
    return explain_manager_activation(opts)


def main(argv=None):
    cmd, exit_code = "unknown", 0
    try:
        args = parser().parse_args(argv)
        if getattr(args, "core_explain", False):
            doc, human, exit_code = _core_explain_output(args)
            from .outbound_privacy import PrivacyRefusal, require_export_clean

            try:
                require_export_clean(doc, destination="manager:cli-stdout")
                if not getattr(args, "json", False):
                    require_export_clean(human, destination="manager:cli-stdout")
            except PrivacyRefusal as exc:
                err = {"schema": "sensei.manager.command/1.0", "command": "core-explain", "ok": False,
                       "error": {"code": exc.code, "message": exc.message}}
                print(canonical(err).decode())
                return exc.exit_code
            if getattr(args, "json", False):
                print(canonical(doc).decode())
            else:
                print(human, end="")
            return exit_code
        require(args.command is not None, "invalid_cli", "Invalid syntax; use --help.")
        cmd = args.command
        data, exit_code = execute(args)
        result = {"schema": "sensei.manager.command/1.0", "command": cmd, "ok": True, "data": data}
    except Refusal as exc:
        exit_code = exc.exit_code
        result = {"schema": "sensei.manager.command/1.0", "command": cmd, "ok": False,
                  "error": {"code": exc.code, "message": exc.message}}
        if cmd in {"initiative", "workspace"}:
            from .planner_contracts import PlannerDispatchHold, PlannerReceiptWriteError

            if isinstance(exc, PlannerDispatchHold):
                result["error"]["receipt"] = exc.receipt
                if exc.receipt_write_error is not None:
                    result["error"]["receipt_write_error"] = exc.receipt_write_error
            elif isinstance(exc, PlannerReceiptWriteError):
                result["data"] = exc.result
    except (OSError, sqlite3.Error) as exc:
        exit_code = 4
        result = {"schema": "sensei.manager.command/1.0", "command": cmd, "ok": False,
                  "error": {"code": "local_operation_failed", "message": "Local I/O failed; preserve state and inspect inputs before retrying."}}
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        exit_code = 2
        result = {"schema": "sensei.manager.command/1.0", "command": cmd, "ok": False,
                  "error": {"code": "invalid_contract", "message": "Malformed or unsupported input shape."}}
    from .outbound_privacy import PrivacyRefusal, require_export_clean

    try:
        require_export_clean(result, destination="manager:cli-stdout")
    except PrivacyRefusal as exc:
        exit_code = exc.exit_code
        result = {"schema": "sensei.manager.command/1.0", "command": cmd, "ok": False,
                  "error": {"code": exc.code, "message": exc.message}}
    print(canonical(result).decode())
    return exit_code
