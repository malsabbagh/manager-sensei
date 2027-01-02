"""CLI subcommands for the Sensei Durable Workspace v1 binding (#124, #125)."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .core import Refusal, canonical, load, require
from .workspace_adapter import (
    backup_manager_workspace_run,
    bind_manager_run,
    init_workspace_root,
    inspect_manager_run,
    manager_workspace_capabilities,
    restore_manager_workspace_run,
    resume_manager_run,
    rollback_manager_adoption,
    sync_manager_exports,
)
from .workspace_contract import (
    DERIVED_STATUS_FILENAME,
    RUN_MANIFEST_FILENAME,
    TIMELINE_MARKDOWN_FILENAME,
    rebuild_derived_status,
    render_timeline_markdown,
    resolve_sensei_root,
    verify_fixture_manifest,
)


def _add_root_flags(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    cmd.add_argument("--sensei-dir", action="append", dest="sensei_dir", default=None, help="Explicit private Sensei workspace root.")
    cmd.add_argument("--config", default=None, help="Optional JSON config file containing workspace.root.")


def _resolve_required_root(args: argparse.Namespace) -> str:
    res = resolve_sensei_root(
        explicit_roots=getattr(args, "sensei_dir", None),
        config_path=getattr(args, "config", None),
    )
    require(
        res["configured"] and res["root"] is not None,
        "workspace_not_configured",
        "Configure a workspace root via --sensei-dir, SENSEI_DIR, or config workspace.root.",
        2,
    )
    assert res["root"] is not None
    return res["root"]


def register_workspace_parser(sub) -> None:
    """Register `manager-sensei workspace <subcommand>` on the root parser."""
    ws = sub.add_parser("workspace", help="Manage opt-in Sensei durable workspace v1 bindings (#124/#125).")
    ws.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    ws_sub = ws.add_subparsers(dest="workspace_command", required=True)

    p = ws_sub.add_parser("resolve", help="Resolve opt-in workspace root precedence without writing.")
    _add_root_flags(p)

    p = ws_sub.add_parser("init", help="Initialize or verify <sensei-root>/workspace.v1.json.")
    _add_root_flags(p)
    p.add_argument("--workspace-id", default=None)

    p = ws_sub.add_parser("capabilities", help="Print ManagerSensei's normative v1 capability matrix.")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p = ws_sub.add_parser("verify-fixtures", help="Verify checksums and contract outcomes for golden fixtures.")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p.add_argument("--manifest", required=True)

    p = ws_sub.add_parser("bind", help="Bind or non-destructively adopt a Manager journal or planner draft.")
    _add_root_flags(p)
    p.add_argument("--repository-id", required=True)
    p.add_argument("--run-id", required=True)
    p.add_argument("--db", default=None)
    p.add_argument("--adopt", action="store_true")
    p.add_argument("--planner-draft", default=None)
    p.add_argument("--design", default=None)
    p.add_argument("--story", action="append", default=None)
    p.add_argument("--ticket", action="append", default=None)

    p = ws_sub.add_parser("sync", help="Read native Manager store read-only and refresh exports/derived status.")
    _add_root_flags(p)
    p.add_argument("--run-namespace", required=True)

    p = ws_sub.add_parser("inspect", help="Read-only inspection of a Manager workspace run.")
    _add_root_flags(p)
    p.add_argument("--run-namespace", required=True)
    p.add_argument("--story-id", default=None)
    p.add_argument("--stage-id", default=None)
    p.add_argument("--revision", type=int, default=None)

    p = ws_sub.add_parser("resume", help="Reconcile and resume the eligible original Manager operation.")
    _add_root_flags(p)
    p.add_argument("--run-namespace", required=True)
    p.add_argument("--story-id", default=None)
    p.add_argument("--stage-id", default=None)
    p.add_argument("--revision", type=int, default=None)
    p.add_argument("--expected-subject-ref", help="Current run subject_ref from workspace inspect.")
    p.add_argument("--handoff-id", help="Exact native_operation_id from workspace inspect for initiative:* stages only.")
    p.add_argument("--planner-request", default=None, help="JSON file containing the initiative planner request (optional when source_request_ref is stored).")
    p.add_argument("--planner-config", default=None, help="JSON file defining planner routes and budgets for planner_draft resume.")
    p.add_argument("--clarifications", default=None, help="Optional JSON file containing owner answers/decisions for planner_draft resume.")
    p.add_argument("--persona-overlay", default=None, help="Optional JSON file path for a sensei.manager.persona-overlay/1 configuration.")
    p.add_argument("--replan-changed-stages", action="store_true",
                   help="Allow fresh calls for changed planner profiles in the bound draft.")
    p.add_argument("--core-profile", default=argparse.SUPPRESS,
                   help="Explicit local sensei.activation/1 operator profile JSON path.")
    p.add_argument("--core-mode", default=argparse.SUPPRESS,
                   help="Per-invocation activation mode override (standalone, preview, enabled).")
    p.add_argument("--core-explain", action="store_true", default=argparse.SUPPRESS,
                   help="Emit redacted workflow readiness and refusal diagnostics with zero effects.")
    p.add_argument("--core-workflow", default=argparse.SUPPRESS,
                   help="Workflow identifier for Core activation resolution (default: workspace).")
    p.add_argument("--core-route-class", default=argparse.SUPPRESS,
                   help="Route class for Core activation resolution (offline, api, native_cli).")

    p = ws_sub.add_parser("timeline", help="Rebuild and render read-only causal timeline across all products.")
    _add_root_flags(p)
    p.add_argument("--rebuild", action="store_true")
    p.add_argument("--render-out", default=None)

    p = ws_sub.add_parser("backup", help="Create a quiescent byte-verified backup archive of a Manager run.")
    _add_root_flags(p)
    p.add_argument("--run-namespace", required=True)
    p.add_argument("--archive-dir", required=True)
    p.add_argument("--archive-id", required=True)

    p = ws_sub.add_parser("restore", help="Restore a backup archive (read_only default or writer_qualified).")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p.add_argument("--archive-dir", required=True)
    p.add_argument("--dest-sensei-dir", required=True)
    p.add_argument("--mode", choices=("read_only", "writer_qualified"), default="read_only")
    p.add_argument("--authority-ref", default=None)

    p = ws_sub.add_parser("rollback-adoption", help="Roll back an adopted/incomplete workspace projection.")
    _add_root_flags(p)
    p.add_argument("--run-namespace", required=True)


def execute_workspace(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    sub = args.workspace_command
    if sub == "capabilities":
        return manager_workspace_capabilities(), 0
    if sub == "verify-fixtures":
        return verify_fixture_manifest(args.manifest), 0
    if sub == "resolve":
        return resolve_sensei_root(explicit_roots=args.sensei_dir, config_path=args.config), 0
    if sub == "init":
        root = _resolve_required_root(args)
        return init_workspace_root(root, workspace_id=args.workspace_id), 0
    if sub == "bind":
        root = _resolve_required_root(args)
        draft = load(args.planner_draft) if args.planner_draft else None
        design = load(args.design) if args.design else None
        stories = [load(p) for p in (args.story or ())]
        tickets = [load(p) for p in (args.ticket or ())]
        return bind_manager_run(
            root,
            repository_id=args.repository_id,
            native_run_id=args.run_id,
            journal_path=args.db,
            adopt=bool(args.adopt),
            planner_draft=draft,
            design_snapshot=design,
            story_snapshots=stories,
            ticket_snapshots=tickets,
        ), 0
    if sub == "sync":
        root = _resolve_required_root(args)
        res = sync_manager_exports(root, args.run_namespace)
        return res, 0
    if sub == "inspect":
        root = _resolve_required_root(args)
        return inspect_manager_run(
            root,
            args.run_namespace,
            story_id=args.story_id,
            stage_id=args.stage_id,
            revision=args.revision,
        ), 0
    if sub == "resume":
        root = _resolve_required_root(args)
        planner_flags_set = args.replan_changed_stages or any(
            getattr(args, name, None) is not None
            for name in ("planner_request", "planner_config", "clarifications", "persona_overlay")
        )
        if planner_flags_set and args.handoff_id is not None:
            raise Refusal(
                "stage_mismatch",
                "Planner resume flags cannot be combined with --handoff-id.",
                3,
            )
        planner_request = load(args.planner_request) if args.planner_request else None
        planner_config = load(args.planner_config) if args.planner_config else None
        clarifications = load(args.clarifications) if args.clarifications else None
        persona_overlay = args.persona_overlay
        core_opts = None
        if (
            getattr(args, "core_mode", None) is not None
            or getattr(args, "core_profile", None) is not None
            or getattr(args, "core_explain", False)
        ):
            from .core_activation import ManagerCoreOptions

            core_opts = ManagerCoreOptions(
                core_mode=getattr(args, "core_mode", None),
                core_profile=getattr(args, "core_profile", None),
                core_explain=bool(getattr(args, "core_explain", False)),
                workflow=getattr(args, "core_workflow", None) or "workspace",
                route_class=getattr(args, "core_route_class", None) or "offline",
            )
        res = resume_manager_run(
            root,
            args.run_namespace,
            story_id=args.story_id,
            stage_id=args.stage_id,
            revision=args.revision,
            expected_subject_ref=args.expected_subject_ref,
            handoff_id=args.handoff_id,
            planner_request=planner_request,
            planner_config=planner_config,
            clarifications=clarifications,
            persona_overlay=persona_overlay,
            replan_changed_stages=args.replan_changed_stages,
            core_options=core_opts,
        )
        code = int(res.get("exit_code") or 3) if res.get("next_safe_action") == "hold" else 0
        return res, code
    if sub == "timeline":
        root = _resolve_required_root(args)
        derived = rebuild_derived_status(root, verify_artifacts=True)
        md = render_timeline_markdown(derived)
        if args.rebuild:
            mgr_runs = Path(root) / "manager-sensei" / "v1" / "runs"
            if mgr_runs.exists() and mgr_runs.is_dir():
                for rdir in sorted(mgr_runs.iterdir()):
                    if rdir.is_dir() and (rdir / RUN_MANIFEST_FILENAME).exists():
                        st_dir = rdir / "status"
                        st_dir.mkdir(parents=True, exist_ok=True)
                        (st_dir / DERIVED_STATUS_FILENAME).write_bytes(canonical(derived) + b"\n")
                        (st_dir / TIMELINE_MARKDOWN_FILENAME).write_text(md, encoding="utf-8")
        if args.render_out:
            out = Path(args.render_out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(md, encoding="utf-8")
        return {"derived_status": derived, "timeline_markdown": md}, 0
    if sub == "backup":
        root = _resolve_required_root(args)
        return backup_manager_workspace_run(
            root,
            args.run_namespace,
            args.archive_dir,
            archive_id=args.archive_id,
        ), 0
    if sub == "restore":
        if args.mode == "read_only":
            require(
                not args.authority_ref,
                "invalid_cli",
                "--authority-ref is only valid with --mode writer_qualified.",
                2,
            )
        res = restore_manager_workspace_run(
            args.archive_dir,
            args.dest_sensei_dir,
            mode=args.mode,
            authority_ref=args.authority_ref,
        )
        return res, 0
    if sub == "rollback-adoption":
        root = _resolve_required_root(args)
        return rollback_manager_adoption(root, args.run_namespace), 0
    raise Refusal("invalid_cli", f"Unknown workspace subcommand: {sub}.", 2)


__all__ = ["execute_workspace", "register_workspace_parser"]
