"""Operator-facing CLI subcommands for initiative planning and authorization."""
from __future__ import annotations

import argparse
from pathlib import Path

from .core import Refusal, load, require
from .initiative_plan import (
    AlternateDraftProposalSource,
    DeterministicProposalSource,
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
from .initiative_store import InitiativeJournal, _check_journal_path


def _add_common_flags(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument("--json", action="store_true", default=argparse.SUPPRESS)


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
    p.add_argument("--input", required=True)
    p.add_argument(
        "--proposal-source",
        choices=("deterministic", "alternate"),
        default="deterministic",
    )
    p.add_argument("--trusted-profiles")
    p.add_argument("--render-out")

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

    p = init_sub.add_parser("supersede", help="Preview the impact of a change request (non-committing).")
    _add_common_flags(p)
    p.add_argument("--db", required=True)
    p.add_argument("--change", required=True)
    p.add_argument("--render-out")


def _protected_paths(*paths: str | Path | None) -> tuple[Path, ...]:
    return tuple(Path(item) for item in paths if item is not None)


def _maybe_render(render_out: str | None, content: str, protected: tuple[Path, ...]) -> None:
    if not render_out:
        return
    write_render_exclusive(render_out, content, protected_paths=protected)


def _load_optional(path: str | None):
    return load(path) if path else None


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
            "diagnostics": [{"code": exc.code, "message": exc.message, "severity": "error"}],
            "effective_plan_digest": effective_plan_digest(plan) if isinstance(plan, dict) else None,
            "revision_digest": revision_digest(plan) if isinstance(plan, dict) else None,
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


def _cmd_plan(args) -> tuple[dict, int]:
    require(
        initiative_starts_enabled(),
        "initiative_disabled",
        f"Initiative starts are disabled via {INITIATIVE_DISABLED_ENV}.",
        3,
    )
    request = load(args.input)
    trusted_profiles = _load_optional(args.trusted_profiles)
    source = (
        DeterministicProposalSource()
        if args.proposal_source == "deterministic"
        else AlternateDraftProposalSource()
    )
    plan = build_initiative_plan(request, source=source, trusted_profiles=trusted_profiles)
    eff_digest = effective_plan_digest(plan)
    rev_digest = revision_digest(plan)
    summary = render_summary_markdown(plan)
    diag = _diagnostics_result(plan, trusted_profiles=trusted_profiles, for_admission=False)
    _maybe_render(args.render_out, summary, _protected_paths(args.input, args.trusted_profiles))
    result = {
        "plan": plan,
        "effective_plan_digest": eff_digest,
        "revision_digest": rev_digest,
        "summary_markdown": summary,
        "diagnostics": diag.get("diagnostics", []),
    }
    return result, 0


def _cmd_validate(args) -> tuple[dict, int]:
    plan = load(args.plan)
    trusted_profiles = _load_optional(args.trusted_profiles)
    result = _diagnostics_result(plan, trusted_profiles=trusted_profiles, for_admission=args.for_admission)
    if args.render_out:
        summary = render_summary_markdown(plan)
        _maybe_render(args.render_out, summary, _protected_paths(args.plan, args.trusted_profiles))
    return result, 0 if result["valid"] else 3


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
    db_path, st = _check_journal_path(args.db)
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


_DISPATCH = {
    "plan": _cmd_plan,
    "validate": _cmd_validate,
    "interview": _cmd_interview,
    "admit": _cmd_admit,
    "approve": _cmd_approve,
    "supersede": _cmd_supersede,
}


def execute_initiative(args) -> tuple[dict, int]:
    handler = _DISPATCH.get(getattr(args, "initiative_command", None))
    require(handler is not None, "invalid_cli", "Unknown initiative subcommand.")
    return handler(args)
