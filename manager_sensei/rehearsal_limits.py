"""Shared accounting for the two bounded Manager rehearsal graphs."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

from .core import MAX_BYTES, Refusal, sha
from .planner_contracts import ResolvedStageRoute

DEFAULT_MAX_PROVIDER_CALLS = 64
MAX_REVIEW_HASH_BYTES = 64 * MAX_BYTES
STAGE2_RETRIES = 2
PILOT_RETRIES = 1


class ReviewEvidenceHold(Refusal):
    """A stop after reading child output retains its redacted evidence."""

    def __init__(self, error: Refusal, evidence: dict[str, Any]) -> None:
        super().__init__(error.code, str(error), error.exit_code)
        self.review_evidence = evidence


class ReviewUsageHold(ReviewEvidenceHold):
    """A settled child exceeded its allowance."""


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
        # None can also mean a completed launch with no usage report.
        self._review_pending = False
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
        self.check_settled_usage()
        for role, count in (("code", code), ("review", review)):
            if count > self._role_remaining(role):
                raise Refusal("budget_exceeded", f"Insufficient {role} allowance before {label} ({count} required).", 3)
        if code + review > self.remaining:
            raise Refusal("budget_exceeded", f"Insufficient Manager budget before {label}: "
                          f"{code + review} required, {self.remaining} remaining.", 3)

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
                raise Refusal("budget_exceeded", "Invalid or stale Review call allowance before launch.", 3)
            self.child_allowances.append(review_allowance)
            self.future_review = max(0, self.future_review - 1)
            self.child_usage.append(None)
            self._review_pending = True
        else:
            raise ValueError("Unknown rehearsal role")
        self.by_role[role] = self.by_role.get(role, 0) + 1

    def cancel_unsent_coder(self) -> None:
        """Release the current coder charge after a proven pre-dispatch refusal."""
        used = self.by_role["code"] - 1
        if used:
            self.by_role["code"] = used
        else:
            del self.by_role["code"]

    def review_budget(self, route: ResolvedStageRoute | None) -> dict[str, int]:
        self.check_settled_usage()
        # The pinned CLI validates this envelope independently. Its live argv
        # does not support enforcing an upstream call ceiling.
        future = max(0, self.future_review - 1)
        available = min(self.remaining - self.future_code - future,
                        self._role_remaining("review") - future)
        if available < 1:
            raise Refusal("budget_exceeded", "Insufficient Manager budget for Review and required follow-up.", 3)
        return {"max_calls": min(available, 100), "max_retries": 0,
                "timeout_seconds": int(route.timeout_seconds) if route else 300}

    def _check_review_state(self, *, pending: bool) -> None:
        if not (len(self.child_usage) == len(self.child_allowances) == self.by_role.get("review", 0)):
            raise Refusal("internal_budget_state", "Review launch, allowance and usage counts disagree.", 3)
        missing_slot = pending and (not self.child_usage or self.child_usage[-1] is not None)
        if self._review_pending != pending or missing_slot:
            raise Refusal("internal_budget_state", "Expected one outcome per pending Review launch.", 3)

    def record_child(self, outcome: dict[str, Any] | None) -> None:
        self._check_review_state(pending=True)
        calls = outcome.get("provider_calls") if isinstance(outcome, dict) else None
        if type(calls) is int and calls >= 0:
            self.child_usage[-1] = calls
        self._review_pending = False

    def check_settled_usage(self) -> None:
        self._check_review_state(pending=False)
        for count, allowed in zip(self.child_usage, self.child_allowances, strict=True):
            if count is not None and count > allowed:
                raise Refusal("budget_exceeded", f"Reported child calls ({count}) exceeded the Review allowance "
                              f"({allowed}). Holding further work.", 3)
        if self.used + self.extra_review_calls > self.max_calls or self._role_remaining("review") < 0:
            raise Refusal("budget_exceeded",
                          "Reported child calls exceeded the remaining allowance. Holding further work.", 3)

    def hold_details(self) -> dict[str, int]:
        unknown = self.child_usage.count(None)
        return {"children_with_unknown_usage": unknown} if unknown else {}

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
    """Hash complete launch files within the read limit. Never identify a prefix."""
    artifact = {"name": path.name, "sha256": None, "bytes": None, "parse_limit_bytes": MAX_BYTES}
    over_limit = {**artifact, "status": "oversized", "hash_limit_bytes": MAX_REVIEW_HASH_BYTES,
                  "bytes_at_least": MAX_REVIEW_HASH_BYTES + 1}
    digest, size, raw = hashlib.sha256(), 0, bytearray()
    try:
        if not path.is_file():
            return None, {**artifact, "status": "not_file" if path.exists() else "missing"}
        with path.open("rb", buffering=0) as stream:
            if os.fstat(stream.fileno()).st_size > MAX_REVIEW_HASH_BYTES:
                return None, over_limit
            # A child can still append after fstat. Probe at most one extra
            # byte, including when a valid JSON prefix ends at the limit.
            while chunk := stream.read(min(65536, MAX_REVIEW_HASH_BYTES + 1 - size)):
                size += len(chunk)
                if size > MAX_REVIEW_HASH_BYTES:
                    return None, over_limit
                digest.update(chunk)
                if size <= MAX_BYTES:
                    raw.extend(chunk)
    except FileNotFoundError:
        return None, {**artifact, "status": "missing"}
    except OSError:
        return None, {**artifact, "status": "unreadable"}
    artifact.update(sha256=digest.hexdigest(), bytes=size)
    if size > MAX_BYTES:
        return None, {**artifact, "status": "oversized"}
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


def run_review_child(run_cmd, cmd: list[str], **options: Any) -> int | None:
    """Return the child exit status, or None to reconcile a timed-out launch."""
    try:
        return run_cmd(cmd, **options).returncode
    except subprocess.TimeoutExpired:
        return None


def read_review(
    request: dict[str, Any], *, result: Path, outcome: Path, exit_code: int | None, budget: ProviderBudget, redact,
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
    for label in ("result", "outcome"):
        if evidence[f"{label}_artifact"]["status"] == "oversized":
            receipt.update(verdict="incomplete", coverage_complete=False)
            receipt.setdefault("reasons", []).append(f"{label}_artifact_oversized")
    timed_out = exit_code is None
    if timed_out:
        # The child can finish writing comments before it times out. Retain
        # redacted diagnostics, but never accept the result or run rework.
        receipt.update(verdict="incomplete", coverage_complete=False)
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
    entry = {
        **evidence, "exit_code": exit_code, "timed_out": timed_out,
        "verdict": receipt["verdict"], "coverage_complete": receipt["coverage_complete"],
        "reasons": [redact(reason) for reason in receipt["reasons"]],
        "covered_hunks": receipt["covered_hunks"], "unresolved_blocking": receipt["unresolved_blocking"],
        "usage_status": "unknown" if evidence["upstream_calls"] is None else "reported",
        "feedback_coverage": feedback_coverage(feedback), "blocking_feedback": feedback,
    }
    budget.review_history.append(entry)
    try:
        budget.check_settled_usage()
    except Refusal as exc:
        if exc.code != "budget_exceeded":
            raise ReviewEvidenceHold(exc, entry) from exc
        entry["usage_status"] = "exceeded"
        raise ReviewUsageHold(exc, entry) from exc
    if timed_out:
        timeout = Refusal("review_timeout", "Review timed out. Holding further work without retry.", 3)
        raise ReviewEvidenceHold(timeout, entry)
    summary = redact(str((result_doc or {}).get("summary") or ""))
    return receipt, summary, findings, feedback, paths


def require_approved_review(review: dict[str, Any]) -> None:
    if review["verdict"] != "approved" or review["exit_code"] != 0:
        raise Refusal("unsettled_review",
                      f"Review {review['review_id']} is {review['verdict']}. Holding further dispatch.", 3)
