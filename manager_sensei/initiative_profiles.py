"""Manager-side contracts for #80 Code and QA initiative profiles."""
from __future__ import annotations

from typing import Any

from .core import COMMIT, HEX, MAX_ARTIFACTS, MAX_BYTES, Refusal, ident, path_scope, require, sha

REQUIREMENT_CODE_PROFILE = "cli:code-sensei:requirement-v1"
BROWSER_QA_PROFILE = "cli:qa-sensei:browser-v1"
CONTAINER_QA_PROFILE = "cli:qa-sensei:container-v1"
UNIT_QA_PROFILE = "cli:qa-sensei"

_BUILD_FIELDS = (
    "source_commit", "tree", "recipe", "material_inputs", "builder",
    "platform", "operation_id", "stage", "output_sha256", "representation",
)
_QA_OBS_FIELDS = (
    "observed_artifact_sha256", "representation", "digest_scope",
    "behavioral_outcome", "instance_id", "datastore_id",
)
_ADAPTER_CAPABILITIES: dict[str, tuple[str, ...]] = {
    UNIT_QA_PROFILE: ("local_runner", "receipt_export"),
    BROWSER_QA_PROFILE: ("browser_runtime", "dom_capture", "receipt_export"),
    CONTAINER_QA_PROFILE: ("container_runtime", "isolated_network", "receipt_export"),
}
_BEHAVIORAL_OUTCOMES = frozenset({"passed", "failed", "blocked"})
_ADMISSION_KEYS = frozenset({"state_dir", "run_id", "request", "candidate"})
_ADMISSION_REQUIRED = frozenset({"state_dir", "run_id", "request"})


def _hex64(value: Any) -> bool:
    return type(value) is str and bool(HEX.fullmatch(value))


def _commit(value: Any) -> bool:
    return type(value) is str and bool(COMMIT.fullmatch(value))


def _nonempty(value: Any) -> bool:
    return type(value) is str and bool(value.strip())


def _within_write_paths(candidate_path: str, allowed_roots: list[str]) -> bool:
    target = path_scope(candidate_path)
    return any(target == (r := path_scope(root)) or r in target.parents for root in allowed_roots)


def admit_requirement_code(task: dict[str, Any], settings: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    """Validate requirement-driven Code #101 admission without preselected file hashes."""
    require(type(task) is dict and type(source) is dict and type(settings) is dict,
            "invalid_contract", "task, settings, and source must be objects.")
    require("expectations" not in settings, "preselected_expectations_refused",
            "Requirement Code admission must not preselect answer expectations.", 3)
    require(_ADMISSION_REQUIRED <= set(settings) <= _ADMISSION_KEYS, "invalid_contract",
            "settings requires state_dir, run_id, request and optional candidate.")
    require(_nonempty(settings["state_dir"]), "invalid_contract", "state_dir must be nonempty text.")
    ident(settings["run_id"], "run_id")

    req = settings["request"]
    require(type(req) is dict, "invalid_contract", "request must be an object.")
    require("expectations" not in req and "expected_postimages" not in req,
            "preselected_expectations_refused", "Requirement Code request must not preselect final file hashes.", 3)
    require(req.get("repository") == source.get("repository") and req.get("base_commit") == source.get("base_commit"),
            "identity_mismatch", "Request repository or base_commit differs from approved source.", 3)

    write_paths, writable = task.get("write_paths"), req.get("writable_paths")
    require(type(write_paths) is list and bool(write_paths) and type(writable) is list and bool(writable),
            "invalid_scope", "Task write_paths and request writable_paths must be nonempty lists.")
    for item in writable:
        require(_nonempty(item) and _within_write_paths(item, write_paths), "invalid_scope",
                f"writable_paths entry {item!r} is outside task write_paths.", 3)

    cand = settings.get("candidate")
    if cand is not None:
        require(type(cand) is dict, "invalid_contract", "candidate must be an object or null.")
        require(cand.get("repository") == source.get("repository") and cand.get("base_commit") == source.get("base_commit"),
                "identity_mismatch", "Candidate differs from approved source.", 3)

    admission = {
        "profile_id": REQUIREMENT_CODE_PROFILE, "run_id": settings["run_id"],
        "state_dir": settings["state_dir"], "repository": source["repository"],
        "base_commit": source["base_commit"], "writable_paths": list(writable),
        "preselected_hashes": False, "candidate_pinned": cand is not None,
    }
    admission["admission_sha256"] = sha(admission)
    return admission


def verify_requirement_code_freeze(receipt: dict[str, Any], task: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    """Verify frozen candidate, distinct proposal/diff digests, no publication, and postimages."""
    if type(receipt) is not dict:
        return {"verified": False, "candidate_observed": False, "proposal_sha256": None,
                "diff_sha256": None, "publication": None, "reasons": ["invalid_receipt"]}
    reasons: list[str] = []
    proposal_sha, diff_sha, publication, cand = (
        receipt.get("proposal_sha256"), receipt.get("diff_sha256"),
        receipt.get("publication"), receipt.get("candidate"),
    )
    cand_ok = type(cand) is dict and bool(cand)
    if not cand_ok:
        reasons.append("candidate_missing")
    else:
        if cand.get("repository") != source.get("repository") or cand.get("base_commit") != source.get("base_commit"):
            reasons.append("candidate_source_mismatch")
        if "commit" in cand and not _commit(cand.get("commit")):
            reasons.append("candidate_commit_invalid")
        if "tree" in cand and not _commit(cand.get("tree")):
            reasons.append("candidate_tree_invalid")
    if not _hex64(proposal_sha):
        reasons.append("proposal_sha256_invalid")
    if not _hex64(diff_sha):
        reasons.append("diff_sha256_invalid")
    if _hex64(proposal_sha) and _hex64(diff_sha) and proposal_sha == diff_sha:
        reasons.append("proposal_diff_digest_collision")
    if publication is not None:
        reasons.append("publication_not_null")

    write_paths = task.get("write_paths") if type(task) is dict and type(task.get("write_paths")) is list else []
    raw_post = receipt.get("observed_postimages") if receipt.get("observed_postimages") is not None else receipt.get("postimages")
    entries: list[tuple[Any, Any]] | None = None
    if type(raw_post) is dict and raw_post:
        entries = list(raw_post.items())
    elif type(raw_post) is list and raw_post:
        entries = [(i.get("path"), i.get("sha256")) if type(i) is dict else (None, None) for i in raw_post]
    if entries is None:
        reasons.append("postimages_missing")
    else:
        for path, digest in entries:
            if not _nonempty(path) or not _hex64(digest):
                reasons.append(f"postimage_invalid:{path}")
                continue
            try:
                if not _within_write_paths(path, write_paths):
                    reasons.append(f"postimage_out_of_scope:{path}")
            except Refusal:
                reasons.append(f"postimage_invalid_path:{path}")
    return {
        "verified": not reasons, "candidate_observed": cand_ok,
        "proposal_sha256": proposal_sha if _hex64(proposal_sha) else None,
        "diff_sha256": diff_sha if _hex64(diff_sha) else None,
        "publication": publication, "reasons": reasons,
    }


def _provenance_complete(build: dict[str, Any]) -> bool:
    for field in _BUILD_FIELDS:
        val = build.get(field)
        if val is None or (type(val) is str and not val.strip()):
            return False
    return (_commit(build["source_commit"]) and _commit(build["tree"])
            and _hex64(build["output_sha256"])
            and type(build["material_inputs"]) in (list, dict) and bool(build["material_inputs"]))


def verify_build_provenance(
    build_receipt: dict[str, Any] | None,
    qa_observation: dict[str, Any] | None,
    *,
    expected_commit: str | None = None,
    expected_stage: str | None = None,
    expected_source: str | None = None,
    expected_operation_id: str | None = None,
    expected_inputs: Any = None,
) -> dict[str, Any]:
    """Verify Code #100 build receipt against QA #19 observation without conflating bytes and lineage."""
    build = build_receipt if type(build_receipt) is dict else {}
    obs = qa_observation if type(qa_observation) is dict else {}
    reasons: list[str] = []

    behavioral = obs.get("behavioral_outcome")
    require(behavioral in _BEHAVIORAL_OUTCOMES, "invalid_contract",
            f"QA observation behavioral_outcome must be one of {sorted(_BEHAVIORAL_OUTCOMES)}.")
    out_sha, obs_sha = build.get("output_sha256"), obs.get("observed_artifact_sha256")
    artifact_match = _hex64(out_sha) and _hex64(obs_sha) and out_sha == obs_sha
    if not artifact_match:
        reasons.append("artifact_digest_mismatch" if (_hex64(out_sha) and _hex64(obs_sha)) else "artifact_digest_missing")
    rep_match = _nonempty(build.get("representation")) and build.get("representation") == obs.get("representation")
    if not rep_match:
        reasons.append("representation_mismatch")
    qa_scope, build_scope = obs.get("digest_scope"), build.get("digest_scope")
    scope_match = _nonempty(qa_scope) and (build_scope is None or build_scope == qa_scope)
    if not scope_match:
        reasons.append("digest_scope_mismatch")
    obs_complete = all(_nonempty(obs.get(f)) for f in _QA_OBS_FIELDS)
    if not obs_complete:
        reasons.append("qa_observation_incomplete")

    conflict = build.get("conflicting_origin") is True
    checks = (
        ("source_commit", expected_commit if expected_commit is not None else build.get("expected_commit"), "source_commit_mismatch"),
        ("stage", expected_stage if expected_stage is not None else build.get("expected_stage"), "stage_mismatch"),
        ("operation_id", expected_operation_id if expected_operation_id is not None else build.get("expected_operation_id"), "operation_id_mismatch"),
        ("source_ref", expected_source if expected_source is not None else build.get("expected_source"), "source_mismatch"),
        ("material_inputs", expected_inputs if expected_inputs is not None else build.get("expected_inputs"), "material_inputs_mismatch"),
    )
    for field, expected, tag in checks:
        if expected is not None and build.get(field) is not None and build.get(field) != expected:
            conflict = True
            reasons.append(tag)

    complete = _provenance_complete(build)
    if conflict:
        lineage = "mismatch"
    elif not complete or build.get("provenance_verified") is not True or not obs_complete or not artifact_match:
        lineage = "unverified"
        if not complete:
            reasons.append("build_provenance_incomplete")
        if build.get("provenance_verified") is not True:
            reasons.append("provenance_not_verified")
    else:
        lineage = "verified"

    return {
        "artifact_match": artifact_match, "lineage_status": lineage,
        "representation_match": rep_match, "digest_scope_match": scope_match,
        "behavioral_outcome": behavioral,
        "source_qualified": artifact_match and rep_match and scope_match and lineage == "verified",
        "output_sha256": out_sha if _hex64(out_sha) else None,
        "observed_artifact_sha256": obs_sha if _hex64(obs_sha) else None,
        "instance_id": obs.get("instance_id"), "datastore_id": obs.get("datastore_id"),
        "reasons": reasons,
    }


def qualify_qa_adapter(
    profile_id: str,
    capabilities: dict[str, Any] | list[str] | set[str] | tuple[str, ...] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Qualify browser/container/unit QA adapter capabilities; missing capabilities hold."""
    required = _ADAPTER_CAPABILITIES.get(profile_id)
    if required is None:
        return {"qualified": False, "profile_id": profile_id, "missing_capabilities": [],
                "hold_reason": f"unknown_qa_profile:{profile_id}"}
    if capabilities is None:
        return {"qualified": False, "profile_id": profile_id, "missing_capabilities": list(required),
                "hold_reason": "capability_snapshot_missing"}
    if type(capabilities) is dict:
        listed = capabilities.get("available_capabilities")
        available = {str(x) for x in listed} if type(listed) in (list, set, tuple, frozenset) else {k for k, v in capabilities.items() if v is True}
    elif type(capabilities) in (list, set, tuple, frozenset):
        available = {str(x) for x in capabilities}
    else:
        return {"qualified": False, "profile_id": profile_id, "missing_capabilities": list(required),
                "hold_reason": "invalid_capability_snapshot"}
    missing = [cap for cap in required if cap not in available]
    return {"qualified": not missing, "profile_id": profile_id, "missing_capabilities": missing,
            "hold_reason": f"missing_capabilities:{','.join(missing)}" if missing else None}


def validate_evidence_bounds(
    receipt: dict[str, Any], *, limits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply count and size limits separately to mandatory and optional evidence.

    A standalone check uses the protocol maximum for each omitted bound.
    The journal passes both bounds from the plan that issued the handoff.
    """
    require(type(receipt) is dict, "invalid_contract", "receipt must be an object.")
    limits = {} if limits is None else limits
    count_limit = limits.get("artifacts_per_receipt", MAX_ARTIFACTS)
    byte_limit = limits.get("artifact_bytes", MAX_BYTES)
    require(type(count_limit) is int and 1 <= count_limit <= MAX_ARTIFACTS
            and type(byte_limit) is int and 1 <= byte_limit <= MAX_BYTES,
            "invalid_budget", "Receipt limits must be within the protocol bounds.", 3)
    mandatory = receipt.get("mandatory_artifacts") if receipt.get("mandatory_artifacts") is not None else receipt.get("artifacts")
    require(type(mandatory) is list and len(mandatory) <= count_limit, "evidence_bound_exceeded",
            f"mandatory_artifacts must be a list of at most {count_limit} items.", 3)
    total_bytes = 0
    for idx, item in enumerate(mandatory):
        require(type(item) is dict and not item.get("missing", False), "evidence_bound_exceeded",
                f"Mandatory artifact {idx} is missing or malformed.", 3)
        size = item.get("bytes")
        require(type(size) is int and 0 <= size <= byte_limit and _hex64(item.get("sha256")),
                "evidence_bound_exceeded", f"Mandatory artifact {item.get('kind', idx)} exceeds {byte_limit} bytes or lacks SHA-256.", 3)
        total_bytes += size
    optional = receipt.get("optional_captures", [])
    require(type(optional) is list, "invalid_contract", "optional_captures must be a list.")
    retained, dropped = [], []
    slots = count_limit - len(mandatory)
    for i, capture in enumerate(optional):
        size = capture.get("bytes") if type(capture) is dict else None
        if (type(size) is not int or not 0 <= size <= byte_limit
                or capture.get("missing") or len(retained) >= slots):
            dropped.append(str(capture.get("kind", i) if type(capture) is dict else i))
        else:
            retained.append(capture)
    return {"valid": True, "mandatory_count": len(mandatory), "optional_count": len(retained),
            "total_mandatory_bytes": total_bytes, "optional_captures": retained, "dropped_optional": dropped}
