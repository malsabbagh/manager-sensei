"""One approved offline typed stage. Only the runner observes process exit."""

import json
import os
from pathlib import Path

from .core import (
    HEX,
    MAX_BYTES,
    TYPED_REVIEW_PROFILE,
    Refusal,
    canonical,
    closed,
    parse,
    require_typed_capture_fields,
    sha,
    validate_candidate,
)
from .muse_adapter import directory_identity, local_object_store
from .native import Evidence, check, digest, executable, invoke, read
from .review_adapter import inventory
from .review_install import provenance

AUTHORITY = "sensei.manager.review-authority/1.0"
STAGE = "typed-correctness-v1"
POLICY_SHA = "2020dafacc81c79e02f134fc66d5b0f2c64a5e9c53cff1e5e66d364d3d7b3e9f"
CONFIG = digest(b"schema: 1\n")


def wire(value):
    """Review hashes ASCII-escaped JSON. Manager's own journal uses UTF-8."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def _document(raw):
    """Turn malformed or over-nested local evidence into a refusal, not a crash."""
    try:
        value = parse(raw)
        check(type(value) is dict, "Typed Review documents must be JSON objects.")
        wire(value)
        return value
    except (TypeError, ValueError, RecursionError) as exc:
        raise Refusal("native_evidence", "Invalid typed Review document.", 3) from exc


def expected_inventory(raw):
    paths, hunks = inventory(raw)
    return {
        "schema_version": "1.0",
        "diff_sha256": digest(raw),
        "paths": paths,
        "hunks": [{"index": index, "path": path} for index, path in hunks],
    }


def snapshot(h, root, patch):
    """Never open candidate files. Verify the admitted Git objects, then read their blobs."""
    c = validate_candidate(h["candidate"], h["source"])
    repo = Path(h["source"]["repository"])
    binding = directory_identity(repo, label="candidate checkout")
    git = executable("git")
    env = {
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }

    def git_call(*args):
        return invoke(
            git,
            ["--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", repo, *args],
            root,
            env=env,
            timeout=5,
        )

    check(
        git_call("rev-parse", "--show-toplevel") == (0, os.fsencode(repo) + b"\n"), "Git selected a different checkout."
    )
    store = local_object_store(git_call)
    base, head = c["base_commit"], c["commit"]
    check(
        len(base) == len(head) == 40
        and git_call("rev-parse", "--verify", head + "^{tree}") == (0, c["tree"].encode() + b"\n")
        and git_call("merge-base", base, head) == (0, base.encode() + b"\n"),
        "Git cannot confirm the frozen candidate tree and merge base.",
    )
    diff_args = ("diff", "--no-ext-diff", "--no-textconv", "--binary", base, head, "--")
    check(
        digest(patch) == c["diff_sha256"] and git_call(*diff_args) == (0, patch),
        "Git cannot confirm the frozen Review diff.",
    )
    deleted = set()
    paths, _ = inventory(patch, deletions=deleted)
    files = {}
    size = 0
    for index, path in enumerate(paths, start=1):
        if path in deleted:
            # The bounded diff includes every deletion. Only retained blobs
            # consume the separate postimage budget. Never mask a failed read.
            continue
        code, blob = git_call("cat-file", "blob", head + ":" + path)
        size += len(blob)
        # Refer to the ordered inventory, not a private path or blob.
        error = f"Review postimage {index} must be available, bounded UTF-8 text."
        check(code == 0 and size <= MAX_BYTES and b"\0" not in blob, error)
        try:
            files[path] = blob.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise Refusal("native_evidence", error, 3) from exc
    check(set(files).isdisjoint(deleted) and set(files) | deleted == set(paths),
          "The frozen inventory and postimage paths differ.")
    check(
        git_call(*diff_args) == (0, patch)
        and directory_identity(repo, label="candidate checkout") == binding
        and local_object_store(git_call) == store,
        "Git diff or storage changed during Review admission.",
    )
    return files


def admission(h):
    """Recompute identity without the checkout, a provider or a Review installation."""
    n, c = h["native"], validate_candidate(h["candidate"], h["source"])
    pin, settings = n["typed"], n["settings"]
    closed(pin, ("snapshot_sha256", "stage_output_sha256", "fixture_bytes"), "typed Review input pins")
    check(
        h["profile_ref"] == TYPED_REVIEW_PROFILE
        and n["provider"] == "fixture"
        and n["component"] == "review-sensei"
        and n["run_ref"] == n["root"]
        and not c["dirty"]
        and c["untracked_sha256"] == sha([])
        and settings["config_sha256"] == CONFIG
        and all(
            type(k) is str and HEX.fullmatch(k)
            for k in (pin["snapshot_sha256"], pin["stage_output_sha256"], settings["fixture_sha256"])
        )
        and type(pin["fixture_bytes"]) is int
        and 0 < pin["fixture_bytes"] <= MAX_BYTES,
        "Typed Review requires the exact offline route, candidate and inputs.",
    )
    subject = {
        k: h[k]
        for k in (
            "workflow_id",
            "task_id",
            "attempt_id",
            "operation_id",
            "behavior_digest",
            "candidate",
            "profile_ref",
            "source",
        )
    }
    if "review_authority" in n:
        # Historical requests keep their original invocation IDs.
        subject["review_authority"] = n["review_authority"]
    if "code_freeze_sha256" in n:
        subject["code_freeze_sha256"] = n["code_freeze_sha256"]
    subject.update(
        run_ref=n["run_ref"],
        tool=n["tool"],
        settings=settings,
        qualification=n["review_qualification"],
        stage_output_sha256=pin["stage_output_sha256"],
        fixture_bytes=pin["fixture_bytes"],
        snapshot_sha256=pin["snapshot_sha256"],
        stage=STAGE,
        policy=POLICY_SHA,
    )
    return {
        "schema": "review-sensei.evidence-request/1",
        "invocation_id": sha(subject),
        "provider": "fixture",
        "model": "fixture-v1",
        "fixture_sha256": settings["fixture_sha256"],
        "config_sha256": CONFIG,
        "base_sha": c["base_commit"],
        "head_sha": c["commit"],
        "diff_sha256": c["diff_sha256"],
        "snapshot_sha256": pin["snapshot_sha256"],
    }


def admit(h):
    # Only a fresh Manager reservation can write a request. Historical
    # replay uses admission() to reconstruct its original invocation ID.
    n = h["native"]
    decision = n.get("review_authority")
    check(h.get("dispatch") == "not_performed" and type(decision) is dict
          and decision.get("schema") == AUTHORITY
          and decision.get("candidate_sha256") == sha(h["candidate"])
          and decision.get("task_sha256") == sha(h["task"])
          and decision.get("fixture_sha256") == n["settings"]["fixture_sha256"],
          "A fresh Manager request requires matching typed Review authority.")
    root = Path(h["native"]["root"])
    fixture = read(root / "fixture.json")
    check(digest(fixture) == h["native"]["settings"]["fixture_sha256"], "The original Review fixture changed.")
    files = snapshot(h, root, read(root / "input.diff"))
    pin = {
        "snapshot_sha256": digest(wire(files)),
        "fixture_bytes": len(fixture),
        "stage_output_sha256": digest(wire(_document(fixture))),
    }
    request = admission(h | {"native": h["native"] | {"typed": pin}})
    raw = wire(request | {"snapshot": files})
    check(len(raw) <= MAX_BYTES, "Typed Review admission exceeds 1 MiB.")
    # Each new reservation owns a fresh private directory. Never overwrite or
    # adopt a pre-existing request, even one with identical bytes.
    try:
        with open(root / "request.json", "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
    except FileExistsError as exc:
        raise Refusal("handoff_mismatch", "The reserved Review request already exists.", 3) from exc
    return pin


def launch_args(h):
    n = h["native"]
    root = Path(n["root"])
    raw = read(root / "request.json")
    request = _document(raw)
    files = request.get("snapshot") if type(request) is dict else None
    expected = admission(h)
    check(
        type(files) is dict
        and digest(wire(files)) == expected["snapshot_sha256"]
        and raw == wire(expected | {"snapshot": files}),
        "The Review admission is not the original request.",
    )
    return ["--evidence-request", root / "request.json", "--review-evidence", root / "typed.json"]


def observe(h, journal, evidence):
    """Only an original, complete, explicit zero-finding observation qualifies this profile."""
    n, c = h["native"], h["candidate"]
    capture = journal.operation("capture." + sha(h["operation_id"]), kind="native_capture.v2")
    require_typed_capture_fields(capture, persisted=True)
    docs = {}
    for name, kind in (("outcome", "native_receipt"), ("result", "assessment"), ("typed", "typed_evidence")):
        raw = journal.artifact(capture[name])
        check(digest(raw) == capture[name], "Typed Review artifact changed.")
        evidence.add(kind, raw, Path(n["root"]) / (name + ".json"))
        docs[name] = _document(raw)
    check(
        type(capture["exit_code"]) is int and capture["exit_code"] == 0,
        "Typed Review needs a successful observed exit. Findings and incomplete reviews are held.",
    )
    result, outcome, record = docs["result"], docs["outcome"], docs["typed"]
    inv = expected_inventory(journal.artifact(c["diff_sha256"]))
    expected = {
        **provenance(typed=True),
        "launcher_sha256": n["tool"]["sha256"],
        "diff_sha256": inv["diff_sha256"],
        "inventory_sha256": digest(wire(inv) + b"\n"),
        "policy": {"provider": "fixture", "model": "fixture-v1", "profile": None, "inference_location": "local"},
    }
    check(
        c["diff_sha256"] == inv["diff_sha256"] and n["review_qualification"] == expected,
        "Typed Review qualification, original diff or planned inventory differs.",
    )
    request = admission(h)
    stage = record.get("stage_output") if type(record) is dict else None
    closed(stage, ("summary", "candidates"), "typed Review stage")
    check(
        type(stage["summary"]) is str
        and stage["summary"].strip()
        and stage["candidates"] == []
        and digest(wire(stage)) == n["typed"]["stage_output_sha256"],
        "Typed Review requires the original explicit empty collection; findings require separate disposition.",
    )
    coverage = {
        "schema_version": "1.0",
        "enumeration_complete": True,
        "fully_reviewed": True,
        "enumerated_paths": inv["paths"],
        "files": [{"path": p, "outcome": "reviewed"} for p in inv["paths"]],
        "hunks": [row | {"outcome": "reviewed"} for row in inv["hunks"]],
    }
    common = {
        "summary": stage["summary"].strip(),
        "comments": [],
        "provider": "fixture",
        "model": "fixture-v1",
        "review_status": "complete",
        "learning_proposals": [],
    }
    # An opaque, original producer field: this route never admits continuations.
    scope = result.get("continuation_scope_digest") if type(result) is dict else None
    check(
        type(scope) is str
        and HEX.fullmatch(scope)
        and canonical(result)
        == canonical({**common, "coverage": coverage, "continuation_scope_digest": scope, "evidence_policy": "legacy"}),
        "Original Review assessment is incomplete or contains findings.",
    )
    check(
        type(outcome) is dict
        and type(outcome.get("prompt_bytes")) is int
        and outcome["prompt_bytes"] > 0
        and type(outcome.get("elapsed_ms")) is int
        and outcome["elapsed_ms"] >= 0
        and canonical(outcome)
        == canonical(
            {
                "schema_version": "1.0",
                "status": "reviewed",
                "base_sha": c["base_commit"],
                "head_sha": c["commit"],
                "repository": None,
                "pull_request_number": None,
                "stage_summary": {STAGE: "complete"},
                "diagnostic": None,
                "provider_calls": 1,
                "retry_attempts": 0,
                "structural_retries": 0,
                "prompt_bytes": outcome["prompt_bytes"],
                "elapsed_ms": outcome["elapsed_ms"],
                "response_bytes": n["typed"]["fixture_bytes"],
            }
        ),
        "Original typed Review terminal outcome differs.",
    )
    verdict = {
        "schema_version": "1.0",
        "policy_digest": POLICY_SHA,
        "selected_admission": "",
        "selected_comments_sha256": digest(b"[]"),
        "unselected_blocking_defect": False,
        "unselected_human_decision": False,
    }
    derived = {**common, "evidence_policy": "confirmed", "review_verdict": verdict}
    # Compare canonical bytes to reject e.g. false for zero or true for hunk 1.
    check(
        wire(record)
        == wire(
            {
                "schema": "review-sensei.evidence/1",
                "admission": request,
                "inventory": inv,
                "coverage": coverage,
                "stage": STAGE,
                "stage_output": stage,
                "response_sha256": request["fixture_sha256"],
                "stage_output_sha256": n["typed"]["stage_output_sha256"],
                "result_sha256": capture["result"],
                "outcome_sha256": capture["outcome"],
                "exit_code": capture["exit_code"],
                "verification": {"decisions": [], "result": derived, "unpublished": 0, "policy_sha256": POLICY_SHA},
            }
        ),
        "Typed Review does not match its frozen request, coverage, verification and observed terminal documents.",
    )
    return evidence.receipt(
        "passed",
        "Offline typed Review: complete coverage and explicit empty findings.",
        candidate=c,
        criteria=dict.fromkeys(h["task"]["acceptance"], "passed"),
    )


def matches(intent, journal, receipt):
    try:
        return canonical(observe(intent, journal, Evidence(intent))) == canonical(receipt)
    except (Refusal, OSError, TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return False
