"""Operator-facing CLI subcommands for initiative planning and authorization."""
from __future__ import annotations

import argparse
import os
from pathlib import Path

from .core import Refusal, load, require
from .initiative_plan import (
    AlternateDraftProposalSource,
    DeterministicProposalSource,
    RequirementMappingRequired,
    build_initiative_plan,
    interview_initiative,
    render_summary_markdown,
    write_render_exclusive,
)
from .initiative_schema import (
    INITIATIVE_DISABLED_ENV,
    effective_plan_digest,
    initiative_starts_enabled,
    revision_digest,
    validate_initiative_plan,
)
from .initiative_store import InitiativeJournal, check_journal_path
from .outbound_privacy import require_export_clean


def _add_common_flags(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument("--json", action="store_true", default=argparse.SUPPRESS)


def _add_core_activation_flags(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument("--core-profile", default=argparse.SUPPRESS,
                     help="Explicit local sensei.activation/1 operator profile JSON path.")
    cmd.add_argument("--core-mode", default=argparse.SUPPRESS,
                     help="Per-invocation activation mode override (standalone, preview, enabled).")
    cmd.add_argument("--core-explain", action="store_true", default=argparse.SUPPRESS,
                     help="Emit redacted workflow readiness and refusal diagnostics with zero effects.")
    cmd.add_argument("--core-workflow", default=argparse.SUPPRESS,
                     help="Workflow identifier for Core activation resolution (default: initiative).")
    cmd.add_argument("--core-route-class", default=argparse.SUPPRESS,
                     help="Route class for Core activation resolution (offline, api, native_cli).")


def _add_planner_route_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--llm-provider", help="Override every model-backed planner stage for this invocation.")
    p.add_argument("--llm-model", help="Override the model for every model-backed planner stage for this invocation.")
    p.add_argument("--llm-reasoning", help="Override the reasoning intent for qualified model-backed planner stages.")
    p.add_argument("--llm-max-output-tokens", type=int, help="Explicit output allowance on qualified routes.")
    p.add_argument("--llm-timeout-seconds", type=float, help="Per-call timeout within the run deadline.")
    p.add_argument("--llm-max-calls", type=int, help="Request a shared call pool within any explicit run ceiling.")
    p.add_argument("--llm-max-retries", type=int, help="Repair attempts per stage within the shared pool.")


def register_initiative_parser(sub) -> None:
    """Register `manager-sensei initiative <subcommand>` on the root subparsers."""
    init_cmd = sub.add_parser(
        "initiative",
        help="Plan, validate, interview, admit, approve, or preview superseding an initiative.",
    )
    _add_common_flags(init_cmd)
    init_sub = init_cmd.add_subparsers(dest="initiative_command", required=True)

    p = init_sub.add_parser("plan", help="Generate a deterministic initiative plan draft.")
    _add_common_flags(p)
    _add_core_activation_flags(p)
    p.add_argument("--input", default=None)
    proposals = p.add_mutually_exclusive_group()
    proposals.add_argument("--mapping", help="Completed offline requirements worksheet bound to this input.")
    proposals.add_argument(
        "--proposal-source",
        choices=("deterministic", "alternate", "model"),
        default="deterministic",
    )
    p.add_argument("--impact-input", help="Require a verified local impact proposal before model planning.")
    p.add_argument("--planner-config", help="JSON config defining default/per-stage routes and budgets for --proposal-source model.")
    _add_planner_route_flags(p)
    p.add_argument("--persona-overlay", help="Optional path to a closed sensei.manager.persona-overlay/1 JSON file.")
    p.add_argument("--method-pack", help="Optional path to a reviewed method pack directory for persona guidance.")
    p.add_argument("--persona-methods", help="Optional JSON file declaring per-persona requested methods.")
    p.add_argument("--clarifications", help="Optional JSON file containing owner answers to prior interview questions.")
    p.add_argument("--prior-draft", help="Optional JSON file containing a frozen prior planner draft for partial replan or zero-call replay.")
    p.add_argument("--replan-changed-stages", action="store_true", default=None,
                   help="Permit new calls for changed routes, budgets or incomplete evidence in --prior-draft.")
    p.add_argument("--plan-receipt-out", help="Optional path to write the non-sensitive planner run receipt (created exclusively).")
    p.add_argument("--trusted-profiles")
    p.add_argument("--render-out")

    p = init_sub.add_parser("impact", help="Preview scoped impact and selective story replanning offline.")
    _add_common_flags(p)
    _add_core_activation_flags(p)
    p.add_argument("--input", default=None, help="Trusted impact input bundle JSON.")

    p = init_sub.add_parser("plan-explain", help="Explain the effective planning persona graph and routes without making model calls.")
    _add_common_flags(p)
    p.add_argument("--planner-config", help="Optional native JSON planner routes and budgets.")
    p.add_argument("--input", help="Show effective plan limits and minimum capacity for this intake.")
    _add_planner_route_flags(p)
    p.add_argument("--persona-overlay", help="Optional path to a closed sensei.manager.persona-overlay/1 JSON file.")
    p.add_argument("--method-pack", help="Optional path to a reviewed method pack directory.")
    p.add_argument("--persona-methods", help="Optional JSON file declaring per-persona requested methods.")
    p.add_argument("--check-credentials", action="store_true", help="Fail pre-call if any resolved stage route is missing credentials.")

    p = init_sub.add_parser("validate", help="Validate an initiative plan without mutating a journal.")
    _add_common_flags(p)
    p.add_argument("--plan", required=True)
    p.add_argument("--trusted-profiles")
    p.add_argument("--for-admission", action="store_true")
    p.add_argument("--render-out")

    p = init_sub.add_parser("interview", help="List unresolved questions for an initiative plan.")
    _add_common_flags(p)
    p.add_argument("--plan", required=True)
    p.add_argument("--answers")
    p.add_argument("--render-out")

    p = init_sub.add_parser("admit", help="Admit a validated initiative plan into a v2 SQLite journal.")
    _add_common_flags(p)
    p.add_argument("--plan", required=True)
    p.add_argument("--db", required=True)
    p.add_argument("--command-id", required=True)
    p.add_argument("--expected-seq", type=int, default=0)
    p.add_argument("--expected-digest")
    p.add_argument("--trusted-profiles")
    p.add_argument("--render-out")

    p = init_sub.add_parser("approve", help="Record an immutable approval against an admitted initiative.")
    _add_common_flags(p)
    p.add_argument("--db", required=True)
    p.add_argument("--command-id", required=True)
    p.add_argument("--expected-seq", type=int, required=True)
    p.add_argument(
        "--kind",
        choices=("behavior", "implementation", "baseline", "child_behavior", "child_implementation"),
        required=True,
    )
    p.add_argument("--authority-ref", required=True)
    p.add_argument("--owner", required=True)
    p.add_argument("--digest", required=True)
    p.add_argument("--baseline-digest")
    p.add_argument("--allow-deterministic-derivation", action="store_true")
    p.add_argument("--story-id")
    p.add_argument("--resolved-base-commit")
    p.add_argument("--scope")
    p.add_argument("--render-out")

    p = init_sub.add_parser(
        "supersede",
        help="Preview or commit the impact of a change request against an initiative journal.",
    )
    _add_common_flags(p)
    p.add_argument("--db", required=True)
    p.add_argument("--change", required=True)
    p.add_argument("--commit", action="store_true", help="Atomically commit the superseding revision.")
    p.add_argument("--command-id")
    p.add_argument("--expected-seq", type=int)
    p.add_argument("--decision-digest")
    p.add_argument("--reason")
    p.add_argument("--render-out")

    p = init_sub.add_parser("status", help="Show current initiative status summary.")
    _add_common_flags(p)
    p.add_argument("--db", required=True)
    p.add_argument("--render-out")

    p = init_sub.add_parser("advance", help="Advance a baseline, story, or obligation step.")
    _add_common_flags(p)
    p.add_argument("--db", required=True)
    p.add_argument("--command-id", required=True)
    p.add_argument("--expected-seq", type=int, required=True)
    p.add_argument("--handoff-id", required=True)
    p.add_argument("--step", choices=("baseline", "story", "obligation"), required=True)
    p.add_argument("--story-id")
    p.add_argument("--obligation-id")
    p.add_argument("--resolved-base-commit")
    p.add_argument("--code-admission-sha256")
    p.add_argument("--predecessor-receipts", help="Preserve inputs for exact command replay. The journal supplies predecessor authority.")
    p.add_argument("--render-out")

    p = init_sub.add_parser("record", help="Record a verified receipt against an initiative handoff.")
    _add_common_flags(p)
    p.add_argument("--db", required=True)
    p.add_argument("--command-id", required=True)
    p.add_argument("--expected-seq", type=int, required=True)
    p.add_argument("--handoff-id", required=True)
    p.add_argument("--receipt", required=True)
    p.add_argument("--render-out")

    p = init_sub.add_parser("handoff", help="Observe, cancel, or reconcile an initiative handoff.")
    _add_common_flags(p)
    p.add_argument("--db", required=True)
    p.add_argument("--command-id", required=True)
    p.add_argument("--expected-seq", type=int, required=True)
    p.add_argument("--handoff-id", required=True)
    p.add_argument("--action", choices=("observe", "cancel", "reconcile"), required=True)
    p.add_argument("--render-out")

    p = init_sub.add_parser("resume", help="Reconcile pending, unknown, and staged handoffs.")
    _add_common_flags(p)
    p.add_argument("--db", required=True)
    p.add_argument("--render-out")

    p = init_sub.add_parser("gate", help="Evaluate initiative gate completion and optional decision.")
    _add_common_flags(p)
    p.add_argument("--db", required=True)
    p.add_argument("--scope", default="initiative")
    p.add_argument("--decision", action="store_true")
    p.add_argument("--require-current", action="store_true")
    p.add_argument("--require-native-evidence", action="store_true")
    p.add_argument("--render-out")


def _protected_paths(*paths: str | Path | None) -> tuple[Path, ...]:
    return tuple(Path(item) for item in paths if item is not None)


def _maybe_render(render_out: str | None, content: str, protected: tuple[Path, ...]) -> None:
    if not render_out:
        return
    require_export_clean(content, destination="manager:initiative-markdown")
    write_render_exclusive(render_out, content, protected_paths=protected)


def _load_optional(path: str | None):
    return load(path) if path else None


def _diagnostics_exit_code(result: dict) -> int:
    if result.get("valid"):
        return 0
    for item in result.get("diagnostics") or ():
        if not isinstance(item, dict):
            continue
        if item.get("exit_code") == 2 or item.get("category") == "malformed":
            return 2
        if item.get("code") in {"invalid_contract", "invalid_json", "unsupported_schema", "limit_exceeded", "duplicate_key"}:
            return 2
    return 3


def _diagnostics_result(plan: dict, *, trusted_profiles, for_admission: bool) -> dict:
    try:
        outcome = validate_initiative_plan(
            plan,
            trusted_profiles=trusted_profiles,
            for_admission=for_admission,
            return_diagnostics=True,
        )
    except Refusal as exc:
        return {
            "valid": False,
            "diagnostics": [{
                "code": exc.code,
                "category": "malformed" if exc.exit_code == 2 else "policy_refusal",
                "reason": exc.message,
                "severity": "error",
                "exit_code": exc.exit_code,
            }],
            "effective_plan_digest": None,
            "revision_digest": None,
        }
    if isinstance(outcome, dict) and "valid" in outcome and "diagnostics" in outcome:
        return outcome
    if isinstance(outcome, tuple) and len(outcome) == 2:
        validated_plan, diagnostics = outcome
        valid = not any(
            (d.get("severity", "error") if isinstance(d, dict) else "error") == "error"
            for d in diagnostics
        )
        return {
            "valid": valid,
            "diagnostics": list(diagnostics),
            "effective_plan_digest": effective_plan_digest(validated_plan),
            "revision_digest": revision_digest(validated_plan),
        }
    return {
        "valid": True,
        "diagnostics": [],
        "effective_plan_digest": effective_plan_digest(outcome),
        "revision_digest": revision_digest(outcome),
    }


def _core_options_from_args(args, *, default_route: str = "offline"):
    core_mode = getattr(args, "core_mode", None)
    core_profile = getattr(args, "core_profile", None)
    core_explain = bool(getattr(args, "core_explain", False))
    core_workflow = getattr(args, "core_workflow", None)
    core_route_class = getattr(args, "core_route_class", None)
    if core_mode is None and core_profile is None and not core_explain:
        return None
    from .core_activation import ManagerCoreOptions

    return ManagerCoreOptions(
        core_mode=core_mode,
        core_profile=core_profile,
        core_explain=core_explain,
        workflow=core_workflow or "initiative",
        route_class=core_route_class or default_route,
    )


def _cmd_plan(args) -> tuple[dict, int]:
    is_preview_req = getattr(args, "core_mode", None) == "preview"
    core_opts = _core_options_from_args(
        args,
        default_route="offline" if is_preview_req or args.proposal_source != "model" else "api",
    )
    activation = None
    if core_opts is not None:
        from .core_activation import resolve_manager_activation

        activation = resolve_manager_activation(core_opts)
        if activation["status"] != "ready":
            return activation, int(activation["exit_code"])

    require(bool(args.input), "invalid_cli", "--input is required.")
    require(
        initiative_starts_enabled(),
        "initiative_disabled",
        f"Initiative starts are disabled via {INITIATIVE_DISABLED_ENV}.",
        3,
    )
    if activation is not None and activation["effective_mode"] == "preview":
        from .core_activation import summarize_impact_preview
        from .initiative_plan import _normalize_request
        from .planner_impact import impact_files, plan_impact, validate_native_scope

        request = load(args.input)
        _load_optional(args.trusted_profiles)
        norm = _normalize_request(request, model_plan=(args.proposal_source == "model"))
        if args.impact_input:
            impact = plan_impact(**impact_files(args.impact_input))
            if impact["status"] == "ready":
                validate_native_scope(impact, norm)
            preview = summarize_impact_preview(impact, activation=activation, norm_request=norm)
            return preview, 3 if impact["status"] == "hold" else 0
        return {
            "schema": "sensei.manager.core-preview/1.0",
            "mode": "preview",
            "status": "ready",
            "impact_status": None,
            "activation": {
                "effective_mode": activation["effective_mode"],
                "status": activation["status"],
                "reason_code": activation["reason_code"],
                "core_version": activation.get("core_version"),
                "capability_digest": activation.get("capability_digest"),
                "config_origins": activation.get("config_origins", {}),
            },
            "affected_stories": [],
            "retained_stories": [],
            "admitted_stories": [],
            "unresolved_peers": [],
            "advisory_followups": [],
            "proposed_batches": [],
            "story_table": [],
            "estimated_work": {
                "ready_stories": 0,
                "held_stories": 0,
                "unchanged_stories": 0,
                "preserved_admitted_stories": 0,
                "proposed_batch_count": 0,
                "estimated_model_calls": 3 if args.proposal_source == "model" else 0,
            },
            "impact": None,
            "plan": None,
            "calls_made": 0,
            "authorization_granted": False,
            "delivery_authorized": False,
            "effects_occurred": False,
        }, 0

    request = load(args.input)
    trusted_profiles = _load_optional(args.trusted_profiles)
    model_only_flags = (
        args.impact_input,
        args.planner_config,
        args.persona_overlay,
        args.method_pack,
        args.persona_methods,
        args.clarifications,
        args.prior_draft,
        args.replan_changed_stages,
        args.plan_receipt_out,
        _planner_invocation_route(args),
    )
    if args.proposal_source == "model":
        from .core import canonical
        from .planner_contracts import PlannerDispatchHold, PlannerReceiptWriteError
        from .planner_impact import impact_files
        from .planner_orchestrator import run_model_planner

        impact = impact_files(args.impact_input) if args.impact_input else None
        planner_cfg = load(args.planner_config) if args.planner_config is not None else {}
        persona_methods = _load_optional(args.persona_methods)
        clarifications = _load_optional(args.clarifications)
        prior_draft = _load_optional(args.prior_draft)
        require(not args.replan_changed_stages or prior_draft is not None, "invalid_cli",
                "--replan-changed-stages requires --prior-draft.")
        model_protected = _protected_paths(
            args.input,
            args.trusted_profiles,
            args.planner_config,
            args.persona_overlay,
            args.persona_methods,
            args.clarifications,
            args.prior_draft,
            args.impact_input,
        )

        if args.plan_receipt_out and os.path.lexists(args.plan_receipt_out):
            raise Refusal("output_exists", "The requested plan receipt already exists. No dispatch.", 3)

        def write_receipt(receipt: dict) -> Refusal | None:
            if not args.plan_receipt_out:
                return None
            try:
                require_export_clean(receipt, destination="manager:planner-receipt")
                write_render_exclusive(
                    args.plan_receipt_out, canonical(receipt).decode("utf-8") + "\n",
                    protected_paths=model_protected,
                )
            except Refusal as exc:
                return exc
            except OSError:
                return Refusal("local_operation_failed", "Could not save the plan receipt. Preserve the CLI result.", 4)
            return None

        try:
            result, exit_code = run_model_planner(
                request,
                planner_config=planner_cfg,
                trusted_profiles=trusted_profiles,
                invocation_route=_planner_invocation_route(args),
                persona_overlay=args.persona_overlay,
                method_pack=args.method_pack,
                persona_methods=persona_methods,
                clarifications=clarifications,
                prior_draft=prior_draft,
                replan_changed_stages=bool(args.replan_changed_stages),
                impact_input=impact,
                core_options=core_opts,
            )
        except PlannerDispatchHold as exc:
            failure = write_receipt(exc.receipt)
            if failure is not None:
                exc.receipt_write_error = {"code": failure.code, "message": failure.message}
            raise
        if "receipt" not in result:
            return result, exit_code
        failure = write_receipt(result["receipt"])
        if failure is not None:
            raise PlannerReceiptWriteError(failure, result)
        if result["receipt"]["status"] == "impact_hold":
            return result, exit_code
        if result.get("valid") and isinstance(result.get("plan"), dict):
            summary = render_summary_markdown(result["plan"])
            result["summary_markdown"] = summary
            _maybe_render(
                args.render_out,
                summary,
                _protected_paths(
                    args.input,
                    args.trusted_profiles,
                    args.planner_config,
                    args.persona_overlay,
                    args.persona_methods,
                    args.clarifications,
                    args.prior_draft,
                    args.plan_receipt_out,
                    args.impact_input,
                ),
            )
        else:
            result["summary_markdown"] = ""
        return result, exit_code
    require(
        all(flag is None for flag in model_only_flags),
        "invalid_cli",
        "Planner flags (--impact-input, --planner-config, --persona-overlay, --method-pack, --persona-methods, --clarifications, --prior-draft, --plan-receipt-out, --llm-*) require --proposal-source model.",
        2,
    )
    source = (
        DeterministicProposalSource()
        if args.proposal_source == "deterministic"
        else AlternateDraftProposalSource()
    )
    if args.mapping is not None:
        from .initiative_mapping import MappedProposalSource
        source = MappedProposalSource(load(args.mapping))
    try:
        plan = build_initiative_plan(request, source=source, trusted_profiles=trusted_profiles)
    except RequirementMappingRequired as hold:
        return {
            "valid": False, "plan": None, "effective_plan_digest": None, "revision_digest": None,
            "summary_markdown": "", "interview": hold.interview,
            "diagnostics": [{"code": hold.code, "category": "policy_refusal", "rule": "requirement_mapping",
                             "field_or_id": "requirements", "reason": hold.message, "affected_work": []}],
        }, hold.exit_code
    diag = _diagnostics_result(plan, trusted_profiles=trusted_profiles, for_admission=False)
    exit_code = _diagnostics_exit_code(diag)
    eff_digest = diag.get("effective_plan_digest")
    rev_digest = diag.get("revision_digest")
    summary = render_summary_markdown(plan) if diag.get("valid") else ""
    if diag.get("valid"):
        _maybe_render(args.render_out, summary, _protected_paths(args.input, args.trusted_profiles, args.mapping))
    result = {
        "valid": bool(diag.get("valid")),
        "plan": plan,
        "effective_plan_digest": eff_digest,
        "revision_digest": rev_digest,
        "summary_markdown": summary,
        "diagnostics": diag.get("diagnostics", []),
    }
    return result, exit_code


def _cmd_validate(args) -> tuple[dict, int]:
    plan = load(args.plan)
    trusted_profiles = _load_optional(args.trusted_profiles)
    result = _diagnostics_result(plan, trusted_profiles=trusted_profiles, for_admission=args.for_admission)
    exit_code = _diagnostics_exit_code(result)
    if args.render_out and result.get("valid"):
        summary = render_summary_markdown(plan)
        _maybe_render(args.render_out, summary, _protected_paths(args.plan, args.trusted_profiles))
    return result, exit_code


def _cmd_interview(args) -> tuple[dict, int]:
    plan = load(args.plan)
    answers = _load_optional(args.answers)
    result = interview_initiative(plan, previous_answers=answers)
    if args.render_out:
        summary = result.get("summary_markdown") if isinstance(result, dict) else None
        if not summary:
            summary = render_summary_markdown(plan)
        _maybe_render(args.render_out, summary, _protected_paths(args.plan, args.answers))
    return result, 0


def _cmd_admit(args) -> tuple[dict, int]:
    plan = load(args.plan)
    trusted_profiles = _load_optional(args.trusted_profiles)
    db_path, st = check_journal_path(args.db)
    enabled = initiative_starts_enabled()
    if not enabled and st is None:
        raise Refusal(
            "initiative_disabled",
            f"Initiative starts are disabled via {INITIATIVE_DISABLED_ENV}.",
            3,
        )
    # Only allow creating a new file when starts are enabled; on existing files
    # open read-write so exact command replay still succeeds while disabled.
    journal = InitiativeJournal(db_path, create=enabled)
    try:
        result = journal.admit(
            plan,
            args.command_id,
            expected_seq=args.expected_seq,
            expected_digest=args.expected_digest,
            trusted_profiles=trusted_profiles,
        )
    finally:
        journal.close()
    _maybe_render(
        args.render_out,
        result["summary_markdown"],
        _protected_paths(args.plan, args.db, args.trusted_profiles),
    )
    return result, 0


def _cmd_approve(args) -> tuple[dict, int]:
    # Exact replay of an already-recorded approval stays allowed while disabled;
    # fresh mutations are refused inside InitiativeJournal.approve().
    journal = InitiativeJournal(args.db, create=False)
    try:
        result = journal.approve(
            args.command_id,
            args.expected_seq,
            args.kind,
            args.authority_ref,
            args.owner,
            args.digest,
            baseline_digest=args.baseline_digest,
            allow_deterministic_derivation=args.allow_deterministic_derivation,
            story_id=args.story_id,
            resolved_base_commit=args.resolved_base_commit,
            scope=args.scope,
        )
    finally:
        journal.close()
    _maybe_render(args.render_out, result["summary_markdown"], _protected_paths(args.db))
    return result, 0


def _cmd_supersede(args) -> tuple[dict, int]:
    change_request = load(args.change)
    journal = InitiativeJournal(args.db, create=False)
    try:
        if getattr(args, "commit", False):
            from .initiative_exec import commit_supersede
            require(
                bool(args.command_id) and args.expected_seq is not None and bool(args.decision_digest) and bool(args.reason),
                "invalid_cli",
                "--commit requires --command-id, --expected-seq, --decision-digest, and --reason.",
            )
            result = commit_supersede(
                journal,
                command_id=args.command_id,
                expected_seq=args.expected_seq,
                change_request=change_request,
                decision_digest=args.decision_digest,
                reason=args.reason,
            )
            if args.render_out and isinstance(result.get("summary_markdown"), str):
                _maybe_render(args.render_out, result["summary_markdown"], _protected_paths(args.db, args.change))
            return result, 0
        result = journal.preview_supersede_plan(change_request)
        if args.render_out:
            summary = result.get("summary_markdown") if isinstance(result, dict) else None
            if not summary:
                plan, _ = journal.active_plan()
                summary = render_summary_markdown(plan, status=journal.status_summary())
            _maybe_render(args.render_out, summary, _protected_paths(args.db, args.change))
    finally:
        journal.close()
    if isinstance(result, dict):
        result = dict(result, committed=False)
    return result, 0


def _cmd_status(args) -> tuple[dict, int]:
    journal = InitiativeJournal(args.db, create=False)
    try:
        result = journal.status_summary()
        if args.render_out:
            _maybe_render(args.render_out, result["summary_markdown"], _protected_paths(args.db))
    finally:
        journal.close()
    return result, 0


def _cmd_advance(args) -> tuple[dict, int]:
    from .initiative_exec import advance_initiative
    predecessor_receipts = None
    if args.predecessor_receipts:
        predecessor_receipts = load(args.predecessor_receipts)
        require(
            type(predecessor_receipts) is dict,
            "invalid_contract",
            "--predecessor-receipts must be a JSON object mapping story_id to receipt.",
        )
    journal = InitiativeJournal(args.db, create=False)
    try:
        result = advance_initiative(
            journal,
            command_id=args.command_id,
            expected_seq=args.expected_seq,
            handoff_id=args.handoff_id,
            step=args.step,
            story_id=args.story_id,
            obligation_id=args.obligation_id,
            resolved_base_commit=args.resolved_base_commit,
            predecessor_receipts=predecessor_receipts,
            code_admission_sha256=args.code_admission_sha256,
        )
        if args.render_out:
            _maybe_render(
                args.render_out,
                journal.status_summary()["summary_markdown"],
                _protected_paths(args.db, args.predecessor_receipts),
            )
    finally:
        journal.close()
    return result, 0


def _cmd_record(args) -> tuple[dict, int]:
    from .initiative_exec import record_initiative_receipt
    receipt = load(args.receipt)
    journal = InitiativeJournal(args.db, create=False)
    try:
        result = record_initiative_receipt(
            journal,
            command_id=args.command_id,
            expected_seq=args.expected_seq,
            handoff_id=args.handoff_id,
            receipt=receipt,
        )
        if args.render_out:
            _maybe_render(args.render_out, journal.status_summary()["summary_markdown"], _protected_paths(args.db, args.receipt))
    finally:
        journal.close()
    return result, 0


def _cmd_handoff(args) -> tuple[dict, int]:
    from .initiative_exec import handoff_action
    journal = InitiativeJournal(args.db, create=False)
    try:
        result, exit_code = handoff_action(
            journal,
            command_id=args.command_id,
            expected_seq=args.expected_seq,
            handoff_id=args.handoff_id,
            action=args.action,
        )
        if args.render_out:
            _maybe_render(args.render_out, journal.status_summary()["summary_markdown"], _protected_paths(args.db))
    finally:
        journal.close()
    return result, exit_code


def _cmd_resume(args) -> tuple[dict, int]:
    from .initiative_exec import resume_initiative
    journal = InitiativeJournal(args.db, create=False)
    try:
        result = resume_initiative(journal)
        if args.render_out:
            _maybe_render(args.render_out, result["status"]["summary_markdown"], _protected_paths(args.db))
    finally:
        journal.close()
    return result, 0


def _cmd_gate(args) -> tuple[dict, int]:
    from .initiative_gate import evaluate_initiative_gate
    journal = InitiativeJournal(args.db, create=False)
    try:
        result, exit_code = evaluate_initiative_gate(
            journal,
            scope=args.scope,
            require_current=args.require_current,
            require_native_evidence=args.require_native_evidence,
        )
        if args.render_out:
            summary = result.get("summary_markdown") if isinstance(result, dict) else None
            if not summary:
                summary = journal.status_summary()["summary_markdown"]
            _maybe_render(args.render_out, summary, _protected_paths(args.db))
    finally:
        journal.close()
    return result, exit_code


def _planner_invocation_route(args) -> dict[str, str | int | float] | None:
    from .llm_routing import OPERATION_KEYS

    values = {key: getattr(args, f"llm_{key}") for key in ("provider", "model", "reasoning", *OPERATION_KEYS)}
    return {k: v for k, v in values.items() if v is not None} or None


def _cmd_plan_explain(args) -> tuple[dict, int]:
    from .planner_personas import explain_planner_workflow

    planner_cfg = load(args.planner_config) if args.planner_config is not None else {}
    persona_methods = _load_optional(args.persona_methods)
    result = explain_planner_workflow(
        planner_cfg,
        request=_load_optional(args.input),
        persona_overlay=args.persona_overlay,
        method_pack=args.method_pack,
        persona_methods=persona_methods,
        invocation_route=_planner_invocation_route(args),
        require_credentials=bool(getattr(args, "check_credentials", False)),
    )
    return result, 0


def _cmd_impact(args) -> tuple[dict, int]:
    core_opts = _core_options_from_args(args, default_route="offline")
    if core_opts is not None:
        from .core_activation import resolve_manager_activation, run_initiative_impact
        from .planner_impact import impact_files

        activation = resolve_manager_activation(core_opts)
        if activation["status"] != "ready":
            return activation, int(activation["exit_code"])
        require(bool(args.input), "invalid_cli", "--input is required.")
        return run_initiative_impact(impact_files(args.input), core_options=core_opts)
    require(bool(args.input), "invalid_cli", "--input is required.")
    from .planner_impact import preview_impact_files
    return preview_impact_files(args.input)


_DISPATCH = {
    "impact": _cmd_impact,
    "plan": _cmd_plan,
    "plan-explain": _cmd_plan_explain,
    "validate": _cmd_validate,
    "interview": _cmd_interview,
    "admit": _cmd_admit,
    "approve": _cmd_approve,
    "supersede": _cmd_supersede,
    "status": _cmd_status,
    "advance": _cmd_advance,
    "record": _cmd_record,
    "handoff": _cmd_handoff,
    "resume": _cmd_resume,
    "gate": _cmd_gate,
}


def execute_initiative(args) -> tuple[dict, int]:
    handler = _DISPATCH.get(getattr(args, "initiative_command", None))
    require(handler is not None, "invalid_cli", "Unknown initiative subcommand.")
    return handler(args)
