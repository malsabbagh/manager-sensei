"""Admission for Manager's single local typed fixture review."""

import hashlib

from .core import KEYED_CODE_PROFILE, MAX_BYTES, TYPED_REVIEW_PROFILE, behavior_digest, canonical, closed, require, sha
from .review_install import WHEEL_SHA256

AUTHORITY = "sensei.manager.review-authority/1.0"
STAGE = "typed-correctness-v1"
POLICY_SHA = "2020dafacc81c79e02f134fc66d5b0f2c64a5e9c53cff1e5e66d364d3d7b3e9f"
CONFIG = hashlib.sha256(b"schema: 1\n").hexdigest()


def _check(condition, message):
    require(condition, "review_authority", message, 3)


def decision(h, journal, tool, settings):
    """Use the caller's transaction. These reads share one snapshot.

    The preparation callback checks before probing and again before
    writing the request, in the same reservation transaction. Only its
    winner opens a fresh snapshot for the pre-launch comparison. These
    Journal reads never begin or end a transaction themselves.
    """
    _check(journal.db.in_transaction is True, "Typed Review requires a journal snapshot.")
    closed(settings, ("config", "config_sha256", "fixture_response", "fixture_sha256"), "typed Review settings")
    task = h["task"]
    effects = set(task["permitted_effects"])
    require(task["role"] == "review" and not task["write_paths"]
            and "read_source" in effects and effects <= {"read_source", "local_test"},
            "review_scope", "Independent Review requires read_source without write authority.", 3)
    plan, revision = journal._workflow()
    rows = journal._rows()
    journal._check_native_snapshot(plan, revision, rows)
    route = plan["routes"]["review"]
    approved, = (t for t in plan["tasks"] if t["role"] == "review")
    row = rows[approved["task_id"]]
    _check(all(plan["approvals"].values()) and behavior_digest(plan) == h["behavior_digest"]
          and h["workflow_id"] == plan["workflow_id"] and h["source"] == plan["source"]
          and route["profile_ref"] == h["profile_ref"] == TYPED_REVIEW_PROFILE
          and route["available"] and "review_candidate" in route["capabilities"]
          and h["task_id"] == approved["task_id"] and canonical(approved) == canonical(task)
          and h["attempt_id"] == h["task_id"] + ".1" and row["attempts"] == 1
          and row["state"] == "running" and row["active_operation"] == h["operation_id"]
          and h["candidate"] and canonical(h["candidate"]) == canonical(journal._candidate(rows, plan)),
          "The approved typed Review task, authority or frozen candidate changed.")
    _check(settings["config_sha256"] == CONFIG, "The typed fixture requires its approved configuration.")
    # The workflow budget counts handoffs across all roles. It grants
    # no model calls. The fixed fixture policy applies to this task alone.
    return {"schema": AUTHORITY, "role": "review", "operation": "review_candidate",
            "destination": "local_fixture", "stage": STAGE, "policy_sha256": POLICY_SHA,
            "profile_sha256": sha(route), "authority_sha256": sha(plan["approvals"]),
            "candidate_sha256": sha(h["candidate"]), "task_sha256": sha(task),
            "wheel_sha256": WHEEL_SHA256, "launcher_sha256": tool["sha256"],
            "config_sha256": CONFIG, "fixture_sha256": settings["fixture_sha256"],
            "max_cli_reviews": 1, "max_fixture_responses": 1, "max_model_submissions": 0,
            "max_artifact_bytes": MAX_BYTES, "handoffs": plan["limits"], "cost": None}


def authorize(h, journal):
    """Check the complete committed intent, including its original authority.

    The caller has left the write transaction. One fresh read snapshot
    covers the stored dispatch, approvals, candidate and any Code freeze.
    """
    n = h["native"]
    _check(h.get("dispatch") == "intent_committed" and type(n.get("review_authority")) is dict,
          "Typed Review needs a committed dispatch with its original authority.")
    with journal._read_transaction():
        saved = journal.operation(h["operation_id"], kind="dispatch.v1")
        _check(saved and canonical(saved) == canonical(h)
              and journal._recorded(h["operation_id"], h["revision"], "dispatch.v1",
                                    task_id=h["task_id"], settings=n["settings"]),
              "The original typed Review handoff changed.")
        _check(n["provider"] == "fixture" and n["component"] == "review-sensei"
              and canonical(n["review_authority"]) == canonical(decision(h, journal, n["tool"], n["settings"])),
              "The original typed Review authority changed.")
        plan, _ = journal._workflow()
        if plan["routes"]["code"]["profile_ref"] != KEYED_CODE_PROFILE:
            _check("code_freeze_sha256" not in n, "Unexpected keyed Code freeze.")
            return
        # Read the keyed adapter's original journal evidence, without
        # invoking Code or changing the committed handoff.
        from .keyed_adapter import review_freeze
        frozen = review_freeze(journal, n["tool"], n["settings"]["fixture_sha256"])
        _check(frozen and frozen == n.get("code_freeze_sha256"),
              "The original Code freeze changed before Review.")
