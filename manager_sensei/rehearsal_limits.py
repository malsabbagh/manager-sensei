"""Shared accounting for the two bounded Manager rehearsal graphs."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

from .core import Refusal, sha
from .planner_contracts import ResolvedStageRoute

DEFAULT_MAX_PROVIDER_CALLS = 64
STAGE2_RETRIES = 2
PILOT_RETRIES = 1


class ProviderBudget:
    """Count Manager actions and reconcile separately reported Review usage.

    A child launch always consumes a dispatch. A native report of multiple
    upstream calls further reduces remaining capacity. No report is unknown.
    """

    def __init__(
        self, max_calls: int = DEFAULT_MAX_PROVIDER_CALLS, *, max_request_bytes: int | None = None,
        allow_feedback_batches: bool = False,
    ) -> None:
        if type(max_calls) is not int or max_calls < 1:
            raise ValueError("max_provider_calls must be a positive integer")
        if max_request_bytes is not None and (type(max_request_bytes) is not int or max_request_bytes < 1):
            raise ValueError("max_request_bytes must be a positive integer")
        self.max_request_bytes = max_request_bytes
        self.allow_feedback_batches = allow_feedback_batches
        self.hold: dict[str, Any] | None = None
        self.requested = self.max_calls = max_calls
        self.by_role: dict[str, int] = {}
        self.role_limits: dict[str, int] = {}
        self.child_usage: list[int | None] = []
        self.child_allowances: list[int] = []
        self.review_history: list[dict[str, Any]] = []
        self.future_code = self.future_review = 0
        self.graph: dict[str, int] | None = None

    def configure(
        self, coder: ResolvedStageRoute, review: ResolvedStageRoute, *,
        story_rounds: int = 3, integrated_reworks: int = 0,
    ) -> None:
        if (type(story_rounds) is not int or story_rounds < 1
                or type(integrated_reworks) is not int or integrated_reworks < 0):
            raise ValueError("Each story requires at least one round and integrated reworks must be nonnegative.")
        self.max_calls = min(self.requested, coder.run_max_calls or self.requested)
        self.role_limits = {
            role: min(route.max_calls or self.max_calls, self.max_calls)
            for role, route in (("code", coder), ("review", review))
        }
        default = STAGE2_RETRIES if coder.stage == "stage2-coder" else PILOT_RETRIES
        attempts = 1 + (coder.max_retries if coder.max_retries is not None else default)
        # Each new candidate gets its own Review. Integrated repair may
        # regenerate both stories, then requires a new combined Review.
        self.graph = {
            "story_rounds": story_rounds, "integrated_reworks": integrated_reworks,
            "coder_attempts_per_round": attempts, "minimum_dispatches": 5,
            "max_dispatches_before_limits": (2 * (story_rounds + integrated_reworks) * (attempts + 1)
                                              + 1 + integrated_reworks),
        }

    @property
    def used(self) -> int:
        return sum(self.by_role.values())

    @property
    def extra_review_calls(self) -> int:
        return sum(max(0, n - 1) for n in self.child_usage if n is not None)

    @property
    def remaining(self) -> int:
        return max(0, self.max_calls - self.used - self.extra_review_calls)

    def _role_remaining(self, role: str) -> int:
        charged = self.by_role.get(role, 0) + (self.extra_review_calls if role == "review" else 0)
        return self.role_limits.get(role, self.max_calls) - charged

    def _check(self, code: int, review: int, label: str) -> None:
        for role, count in (("code", code), ("review", review)):
            if count > self._role_remaining(role):
                raise RuntimeError(f"Insufficient {role} allowance before {label} ({count} required).")
        if code + review > self.remaining:
            raise RuntimeError(f"Insufficient Manager budget before {label}: "
                               f"{code + review} required, {self.remaining} remaining.")

    def reserve_story(self, *, later_stories: int, later_coders: int | None = None) -> None:
        """Keep the next stories and the combined review possible, including on repair."""
        self.future_code = later_stories if later_coders is None else later_coders
        self.future_review = later_stories + 2  # this review, later story reviews, combined review
        self.require_coder_capacity(1)

    def require_coder_capacity(self, attempts: int) -> None:
        self._check(attempts + self.future_code, self.future_review, "coder dispatch")

    def consume(self, role: str, label: str | None = None, *, review_allowance: int | None = None) -> None:
        if label is None:  # Original Stage 2 single-argument coder API.
            label, role = role, "code"
        if role == "code":
            self.require_coder_capacity(1)
        elif role == "review":
            self._check(self.future_code, max(1, self.future_review), label)
            available = self.review_budget(None)["max_calls"]
            if review_allowance is None:
                review_allowance = available
            if type(review_allowance) is not int or not 1 <= review_allowance <= available:
                raise RuntimeError("Invalid or stale Review call allowance before launch.")
            self.child_allowances.append(review_allowance)
            self.future_review = max(0, self.future_review - 1)
            self.child_usage.append(None)
        else:
            raise ValueError("Unknown rehearsal role")
        self.by_role[role] = self.by_role.get(role, 0) + 1

    def review_budget(self, route: ResolvedStageRoute | None) -> dict[str, int]:
        # The pinned CLI validates this envelope independently. Its live argv
        # does not support enforcing an upstream call ceiling.
        future = max(0, self.future_review - 1)
        available = min(self.remaining - self.future_code - future,
                        self._role_remaining("review") - future)
        if available < 1:
            raise RuntimeError("Insufficient Manager budget for Review and required follow-up.")
        return {"max_calls": min(available, 100), "max_retries": 0,
                "timeout_seconds": int(route.timeout_seconds) if route else 300}

    def record_child(self, outcome: dict[str, Any] | None) -> None:
        calls = outcome.get("provider_calls") if isinstance(outcome, dict) else None
        if type(calls) is int and calls >= 0:
            self.child_usage[-1] = calls

    def check_settled_usage(self) -> None:
        for count, allowed in zip(self.child_usage, self.child_allowances, strict=True):
            if count is not None and count > allowed:
                raise RuntimeError(f"Reported child calls ({count}) exceeded the Review allowance ({allowed}). "
                                   "Holding further work.")
        if self.used + self.extra_review_calls > self.max_calls or self._role_remaining("review") < 0:
            raise RuntimeError("Reported child calls exceeded the remaining allowance. Holding further work.")

    def metrics(self, attempts: list[dict[str, Any]]) -> dict[str, Any]:
        direct = self.by_role.get("code", 0)
        answered = sum("response_bytes" in a for a in attempts)
        unknown = self.child_usage.count(None)
        known = answered + sum(n for n in self.child_usage if n is not None)
        return {
            "provider_calls": self.used,  # Compatibility field for the existing CI verifier.
            "provider_calls_unit": "manager_dispatches", "provider_calls_by_role": dict(self.by_role),
            "max_provider_calls": self.max_calls, "requested_max_provider_calls": self.requested,
            "rehearsal_graph": self.graph,
            "role_limits": dict(self.role_limits), "remaining_dispatches": self.remaining,
            "direct_attempts": direct, "direct_responses": answered,
            "unconfirmed_direct_attempts": direct - answered,
            "child_launches": len(self.child_usage), "child_upstream_calls": list(self.child_usage),
            "child_allowances": list(self.child_allowances),
            "review_history": list(self.review_history),
            "children_with_unknown_usage": unknown, "known_upstream_calls": known,
            "upstream_calls": None if unknown or answered != direct else known,
            "child_upstream_limit_enforced": False,
            "max_coder_request_bytes": self.max_request_bytes, "allow_feedback_batches": self.allow_feedback_batches,
            "pending_feedback": self.hold,
        }


def feedback_coverage(feedback: list[str], start: int = 0, end: int | None = None) -> dict[str, Any]:
    """Identify complete redacted comments including repeated identical occurrences."""
    ids = []
    seen: dict[str, int] = {}
    for text in feedback:
        digest = sha(text)
        seen[digest] = seen.get(digest, 0) + 1
        ids.append(f"{digest}-{seen[digest]}")
    stop = len(ids) if end is None else end
    return {
        "feedback_sha256": sha(ids), "total": len(ids), "ids": ids[start:stop],
        "start": start, "end": stop, "continuation": stop if stop < len(ids) else None,
    }


def review_output_paths(work_dir: Path, review_id: str) -> tuple[Path, Path]:
    """Keep previous evidence while isolating both native files for this launch."""
    prefix = f"{review_id}-{uuid4().hex}"
    return work_dir / f"{prefix}-cli-result.json", work_dir / f"{prefix}-cli-outcome.json"


def _read_object(path: Path) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Identify the exact launch bytes, including a malformed or partial file."""
    artifact = {"name": path.name, "sha256": None, "bytes": None}
    try:
        if not path.is_file():
            return None, {**artifact, "status": "not_file" if path.exists() else "missing"}
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, {**artifact, "status": "missing"}
    except OSError:
        return None, {**artifact, "status": "unreadable"}
    artifact.update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None, {**artifact, "status": "invalid_json"}
    if not isinstance(value, dict):
        return None, {**artifact, "status": "not_object"}
    return value, {**artifact, "status": "parsed"}


def _review_evidence(
    request: dict[str, Any], result: Path, outcome: Path, budget: ProviderBudget,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any]]:
    result_doc, result_artifact = _read_object(result)
    outcome_doc, outcome_artifact = _read_object(outcome)
    budget.record_child(outcome_doc)
    return result_doc, outcome_doc, {
        "review_id": request["request_id"], "request_sha256": sha(request),
        "result_sha256": result_artifact["sha256"], "outcome_sha256": outcome_artifact["sha256"],
        "result_artifact": result_artifact, "outcome_artifact": outcome_artifact,
        "upstream_calls": budget.child_usage[-1], "allowance": budget.child_allowances[-1],
    }


def run_review_child(
    run_cmd, cmd: list[str], *, request: dict[str, Any], result: Path, outcome: Path,
    budget: ProviderBudget, **options: Any,
) -> int:
    """Keep the timed-out launch's evidence even when no exit status is available."""
    try:
        return run_cmd(cmd, **options).returncode
    except subprocess.TimeoutExpired:
        _, _, evidence = _review_evidence(request, result, outcome, budget)
        budget.review_history.append({
            **evidence, "exit_code": None, "timed_out": True,
            "verdict": "incomplete", "coverage_complete": False,
            "feedback_coverage": feedback_coverage([]), "blocking_feedback": [],
        })
        budget.check_settled_usage()
        raise Refusal("review_timeout", "Review timed out. Holding further work without retry.", 3) from None


def read_review(
    request: dict[str, Any], *, result: Path, outcome: Path, exit_code: int, budget: ProviderBudget, redact,
) -> tuple[dict[str, Any], str, list[dict[str, Any]], list[str], list[str]]:
    """Reconcile native status, coverage, usage and complete redacted feedback."""
    from .native_receipt_adapters import import_native_review_receipt

    result_doc, outcome_doc, evidence = _review_evidence(request, result, outcome, budget)
    candidate, inventory = request["candidate"], request["inventory"]
    receipt = import_native_review_receipt(
        result_doc=result_doc, outcome_doc=outcome_doc, exit_code=exit_code,
        expected_subject={"base_commit": candidate["base_sha"], "candidate_commit": candidate["head_sha"]},
        expected_diff_sha256=candidate["diff_sha256"],
    )
    coverage = (result_doc or {}).get("coverage")
    if isinstance(coverage, dict) and receipt["coverage_complete"]:
        def keys(doc):
            return sorted(sha([item.get("path"), item.get("index")]) for item in doc["hunks"])

        if keys(coverage) != keys(inventory):
            receipt.update(verdict="incomplete", coverage_complete=False)
            receipt.setdefault("reasons", []).append("hunk_identity_mismatch")
    if (set(receipt["covered_paths"]) != set(inventory["paths"])
            or receipt["covered_hunks"] != len(inventory["hunks"])):
        receipt.update(verdict="incomplete", coverage_complete=False)
        receipt.setdefault("reasons", []).append("inventory_coverage_mismatch")
    findings, feedback, paths = [], [], []
    for item in receipt["findings"]:
        if item["blocking"] and item.get("body"):
            loc = f"{item['path']}:{item['line']}" if item.get("line") is not None else item["path"]
            feedback.append(redact(f"{loc} [{item['severity']}] {item['body']}"))
            paths.append(item["path"])
        findings.append({k: item[k] for k in ("fingerprint", "path", "severity", "blocking", "status")})
    budget.review_history.append({
        **evidence, "exit_code": exit_code, "timed_out": False,
        "verdict": receipt["verdict"], "coverage_complete": receipt["coverage_complete"],
        "feedback_coverage": feedback_coverage(feedback), "blocking_feedback": feedback,
    })
    budget.check_settled_usage()
    summary = redact(str((result_doc or {}).get("summary") or ""))
    return receipt, summary, findings, feedback, paths


def require_approved_review(review: dict[str, Any]) -> None:
    if review["verdict"] != "approved" or review["exit_code"] != 0:
        raise Refusal("unsettled_review",
                      f"Review {review['review_id']} is {review['verdict']}. Holding further dispatch.", 3)
