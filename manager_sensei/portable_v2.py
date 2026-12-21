"""Additive portable candidate v2 contracts (sensei.candidate/2.0).

Separates immutable source identity (SourceSubject), verification contract
(VerificationContract), and per-component runtime binding (ExecutionBinding)
while leaving sensei.candidate/1.0 and all historical v1 validators untouched.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

from .core import (
    COMMIT,
    HEX,
    ID,
    canonical,
    closed,
    require,
    sha,
    string,
    validate_candidate,
)

SOURCE_SUBJECT_SCHEMA = "sensei.source-subject/2.0"
VERIFICATION_CONTRACT_SCHEMA = "sensei.verification-contract/2.0"
EXECUTION_BINDING_SCHEMA = "sensei.execution-binding/2.0"
CANDIDATE_V2_SCHEMA = "sensei.candidate/2.0"

SOURCE_SUBJECT_FIELDS = (
    "schema",
    "repository_id",
    "base_commit",
    "merge_base_commit",
    "commit",
    "tree",
    "diff_sha256",
    "dirty",
    "untracked_sha256",
)

VERIFICATION_CONTRACT_FIELDS = (
    "schema",
    "policy_sha256",
    "suite_id",
    "oracle_sha256",
    "fixture_sha256",
    "required_roles",
)

EXECUTION_BINDING_FIELDS = (
    "schema",
    "component",
    "execution_id",
    "workspace_digest",
    "environment_sha256",
    "tool_version",
    "generation_profile",
)

CANDIDATE_V2_FIELDS = (
    "schema",
    "source_subject",
    "source_subject_sha256",
    "verification_contract",
    "verification_contract_sha256",
    "portable_identity_sha256",
    "execution_binding",
    "execution_binding_sha256",
    "v1_projection_sha256",
)

ALLOWED_ROLES = ("code", "manager", "qa", "review")
ALLOWED_ROLE_SET = frozenset(ALLOWED_ROLES)

DELIVERY_AUTHORIZED = False
PUBLICATION = None
FABRICATED_PASSES = 0

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_URI_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.-]*)://(.+)$", re.IGNORECASE)
_ALLOWED_REPO_SCHEMES = frozenset({"https", "http", "ssh", "git", "git+https", "git+ssh"})
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)+$")


def canonical_json(value: Any) -> bytes:
    """Serialize value as canonical UTF-8 JSON (sorted keys, compact separators)."""
    return canonical(value)


def digest_hex(value: Any) -> str:
    """Return lowercase 64-hex SHA-256 of canonical JSON encoding of value."""
    return sha(value)


def compute_workspace_digest(workspace_identity: str) -> str:
    """Hash a workspace path or opaque runtime identity to lowercase 64-hex SHA-256."""
    string(workspace_identity, "workspace_identity")
    return hashlib.sha256(workspace_identity.encode("utf-8")).hexdigest()


def _require_hex64(value: Any, where: str, *, code: str = "invalid_candidate_v2") -> str:
    require(
        type(value) is str and bool(HEX.fullmatch(value)),
        code,
        f"{where} must be a 64-character lowercase hex SHA-256.",
    )
    return value


def _require_commit(value: Any, where: str) -> str:
    require(
        type(value) is str and bool(COMMIT.fullmatch(value)),
        "invalid_candidate_v2",
        f"{where} must be an immutable 40- or 64-hex Git commit/tree ID.",
    )
    return value


def _require_ident(value: Any, where: str) -> str:
    require(
        type(value) is str and bool(ID.fullmatch(value)),
        "invalid_candidate_v2",
        f"{where} must be a valid identifier.",
    )
    return value


def validate_repository_id(repository_id: Any) -> str:
    """Require a logical repository slug or remote URI, never a local filesystem path."""
    string(repository_id, "repository_id")
    require(
        repository_id == repository_id.strip()
        and not any(ch.isspace() or ord(ch) < 32 for ch in repository_id),
        "invalid_repository_id",
        "repository_id must not contain whitespace or control characters.",
    )
    require(
        "\\" not in repository_id,
        "invalid_repository_id",
        "repository_id must not be a backslash filesystem path.",
    )
    require(
        not repository_id.startswith(("/", "~", "./", "../")),
        "invalid_repository_id",
        "repository_id must be a logical slug or URI, never a local path.",
    )
    require(
        not _WIN_DRIVE_RE.match(repository_id),
        "invalid_repository_id",
        "repository_id must not be a drive-letter filesystem path.",
    )
    uri_match = _URI_SCHEME_RE.match(repository_id)
    if uri_match is not None:
        scheme = uri_match.group(1).lower()
        rest = uri_match.group(2)
        require(
            scheme in _ALLOWED_REPO_SCHEMES,
            "invalid_repository_id",
            f"Unsupported repository_id URI scheme: {scheme!r}.",
        )
        authority = rest.split("/", 1)[0]
        if "@" in authority:
            userinfo = authority.rsplit("@", 1)[0]
            require(
                scheme in {"ssh", "git+ssh", "git"} and ":" not in userinfo,
                "invalid_repository_id",
                "repository_id URI must not contain embedded credentials or userinfo.",
            )
        require(
            ".." not in rest.split("/"),
            "invalid_repository_id",
            "repository_id must not contain traversal segments.",
        )
        return repository_id
    require(
        bool(_SLUG_RE.fullmatch(repository_id)),
        "invalid_repository_id",
        "repository_id must be a logical owner/repo slug or allowed remote URI.",
    )
    parts = repository_id.split("/")
    require(
        all(part not in (".", "..") for part in parts),
        "invalid_repository_id",
        "repository_id must not contain traversal segments.",
    )
    return repository_id


def compute_portable_identity(
    source_subject_sha256: str,
    verification_contract_sha256: str,
) -> str:
    """Compute portable_identity_sha256 from subject and contract digests only."""
    _require_hex64(source_subject_sha256, "source_subject_sha256")
    _require_hex64(verification_contract_sha256, "verification_contract_sha256")
    return sha(
        {
            "source_subject_sha256": source_subject_sha256,
            "verification_contract_sha256": verification_contract_sha256,
        }
    )


def validate_source_subject(subject: Any) -> dict[str, Any]:
    """Validate a closed sensei.source-subject/2.0 object."""
    closed(subject, SOURCE_SUBJECT_FIELDS, "SourceSubject")
    require(
        subject["schema"] == SOURCE_SUBJECT_SCHEMA,
        "unsupported_schema",
        f"Expected schema {SOURCE_SUBJECT_SCHEMA}.",
    )
    validate_repository_id(subject["repository_id"])
    for key in ("base_commit", "merge_base_commit", "commit", "tree"):
        _require_commit(subject[key], f"source_subject.{key}")
    for key in ("diff_sha256", "untracked_sha256"):
        _require_hex64(subject[key], f"source_subject.{key}")
    require(
        type(subject["dirty"]) is bool and subject["dirty"] is False,
        "dirty_candidate",
        "SourceSubject requires dirty=false.",
        3,
    )
    return dict(subject)


def build_source_subject(
    *,
    repository_id: str,
    base_commit: str,
    merge_base_commit: str,
    commit: str,
    tree: str,
    diff_sha256: str,
    dirty: bool = False,
    untracked_sha256: str | None = None,
) -> dict[str, Any]:
    """Build and validate a SourceSubject (sensei.source-subject/2.0)."""
    subject = {
        "schema": SOURCE_SUBJECT_SCHEMA,
        "repository_id": repository_id,
        "base_commit": base_commit,
        "merge_base_commit": merge_base_commit,
        "commit": commit,
        "tree": tree,
        "diff_sha256": diff_sha256,
        "dirty": dirty,
        "untracked_sha256": sha([]) if untracked_sha256 is None else untracked_sha256,
    }
    return validate_source_subject(subject)


def validate_verification_contract(contract: Any) -> dict[str, Any]:
    """Validate a closed sensei.verification-contract/2.0 object."""
    closed(contract, VERIFICATION_CONTRACT_FIELDS, "VerificationContract")
    require(
        contract["schema"] == VERIFICATION_CONTRACT_SCHEMA,
        "unsupported_schema",
        f"Expected schema {VERIFICATION_CONTRACT_SCHEMA}.",
    )
    for key in ("policy_sha256", "oracle_sha256", "fixture_sha256"):
        _require_hex64(contract[key], f"verification_contract.{key}")
    _require_ident(contract["suite_id"], "verification_contract.suite_id")
    roles = contract["required_roles"]
    require(
        type(roles) is list and len(roles) >= 1,
        "invalid_candidate_v2",
        "required_roles must be a non-empty list.",
    )
    require(
        all(type(r) is str and r in ALLOWED_ROLE_SET for r in roles),
        "invalid_candidate_v2",
        f"required_roles entries must belong to {list(ALLOWED_ROLES)}.",
    )
    require(
        len(roles) == len(set(roles)),
        "invalid_candidate_v2",
        "required_roles must not contain duplicates.",
    )
    require(
        roles == sorted(roles),
        "invalid_candidate_v2",
        "required_roles must be sorted in ascending lexicographical order.",
    )
    return {**contract, "required_roles": list(roles)}


def build_verification_contract(
    *,
    policy_sha256: str,
    suite_id: str,
    oracle_sha256: str,
    fixture_sha256: str,
    required_roles: list[str] | tuple[str, ...],
) -> dict[str, Any]:
    """Build and validate a VerificationContract (sensei.verification-contract/2.0)."""
    contract = {
        "schema": VERIFICATION_CONTRACT_SCHEMA,
        "policy_sha256": policy_sha256,
        "suite_id": suite_id,
        "oracle_sha256": oracle_sha256,
        "fixture_sha256": fixture_sha256,
        "required_roles": list(required_roles),
    }
    return validate_verification_contract(contract)


def validate_execution_binding(binding: Any) -> dict[str, Any]:
    """Validate a closed sensei.execution-binding/2.0 object."""
    closed(binding, EXECUTION_BINDING_FIELDS, "ExecutionBinding")
    require(
        binding["schema"] == EXECUTION_BINDING_SCHEMA,
        "unsupported_schema",
        f"Expected schema {EXECUTION_BINDING_SCHEMA}.",
    )
    require(
        type(binding["component"]) is str and binding["component"] in ALLOWED_ROLE_SET,
        "invalid_candidate_v2",
        f"component must be one of {list(ALLOWED_ROLES)}.",
    )
    _require_ident(binding["execution_id"], "execution_binding.execution_id")
    _require_hex64(binding["workspace_digest"], "execution_binding.workspace_digest")
    _require_hex64(binding["environment_sha256"], "execution_binding.environment_sha256")
    string(binding["tool_version"], "execution_binding.tool_version")
    string(binding["generation_profile"], "execution_binding.generation_profile")
    return dict(binding)


def build_execution_binding(
    *,
    component: str,
    execution_id: str,
    workspace_digest: str,
    environment_sha256: str,
    tool_version: str,
    generation_profile: str,
) -> dict[str, Any]:
    """Build and validate an ExecutionBinding (sensei.execution-binding/2.0)."""
    binding = {
        "schema": EXECUTION_BINDING_SCHEMA,
        "component": component,
        "execution_id": execution_id,
        "workspace_digest": workspace_digest,
        "environment_sha256": environment_sha256,
        "tool_version": tool_version,
        "generation_profile": generation_profile,
    }
    return validate_execution_binding(binding)


def build_candidate_v2(
    source_subject: dict[str, Any],
    verification_contract: dict[str, Any],
    execution_binding: dict[str, Any],
    *,
    v1_projection_sha256: str | None = None,
) -> dict[str, Any]:
    """Assemble and validate a closed sensei.candidate/2.0 envelope."""
    subject = validate_source_subject(source_subject)
    contract = validate_verification_contract(verification_contract)
    binding = validate_execution_binding(execution_binding)
    if v1_projection_sha256 is not None:
        _require_hex64(v1_projection_sha256, "v1_projection_sha256")
    subject_sha = sha(subject)
    contract_sha = sha(contract)
    portable_sha = compute_portable_identity(subject_sha, contract_sha)
    binding_sha = sha(binding)
    return {
        "schema": CANDIDATE_V2_SCHEMA,
        "source_subject": subject,
        "source_subject_sha256": subject_sha,
        "verification_contract": contract,
        "verification_contract_sha256": contract_sha,
        "portable_identity_sha256": portable_sha,
        "execution_binding": binding,
        "execution_binding_sha256": binding_sha,
        "v1_projection_sha256": v1_projection_sha256,
    }


def validate_candidate_v2(
    envelope: Any,
    *,
    expected_source_subject: dict[str, Any] | None = None,
    expected_verification_contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a sensei.candidate/2.0 envelope and optionally bind subject/contract."""
    closed(envelope, CANDIDATE_V2_FIELDS, "candidate_v2")
    require(
        envelope["schema"] == CANDIDATE_V2_SCHEMA,
        "unsupported_schema",
        f"Expected schema {CANDIDATE_V2_SCHEMA}.",
    )
    subject = validate_source_subject(envelope["source_subject"])
    contract = validate_verification_contract(envelope["verification_contract"])
    binding = validate_execution_binding(envelope["execution_binding"])
    if envelope["v1_projection_sha256"] is not None:
        _require_hex64(envelope["v1_projection_sha256"], "v1_projection_sha256")

    subject_sha = _require_hex64(envelope["source_subject_sha256"], "source_subject_sha256")
    contract_sha = _require_hex64(envelope["verification_contract_sha256"], "verification_contract_sha256")
    portable_sha = _require_hex64(envelope["portable_identity_sha256"], "portable_identity_sha256")
    binding_sha = _require_hex64(envelope["execution_binding_sha256"], "execution_binding_sha256")

    require(
        subject_sha == sha(subject),
        "digest_mismatch",
        "source_subject_sha256 does not match canonical SourceSubject.",
        3,
    )
    require(
        contract_sha == sha(contract),
        "digest_mismatch",
        "verification_contract_sha256 does not match canonical VerificationContract.",
        3,
    )
    require(
        portable_sha == compute_portable_identity(subject_sha, contract_sha),
        "digest_mismatch",
        "portable_identity_sha256 does not match subject and contract digests.",
        3,
    )
    require(
        binding_sha == sha(binding),
        "digest_mismatch",
        "execution_binding_sha256 does not match canonical ExecutionBinding.",
        3,
    )

    if expected_source_subject is not None:
        exp_sub = validate_source_subject(expected_source_subject)
        require(
            subject_sha == sha(exp_sub),
            "subject_mismatch",
            "SourceSubject differs from the expected subject.",
            3,
        )
    if expected_verification_contract is not None:
        exp_con = validate_verification_contract(expected_verification_contract)
        require(
            contract_sha == sha(exp_con),
            "verification_contract_mismatch",
            "VerificationContract differs from the expected verification contract.",
            3,
        )
    return {
        **envelope,
        "source_subject": subject,
        "verification_contract": contract,
        "execution_binding": binding,
    }


def project_v1_to_sha256(candidate_v1: dict[str, Any], source: dict[str, Any]) -> str:
    """Validate an untouched sensei.candidate/1.0 record and return its canonical SHA-256."""
    validate_candidate(candidate_v1, source)
    return sha(candidate_v1)


def verify_matching_portable_identity(
    first: dict[str, Any],
    second: dict[str, Any],
    *,
    require_distinct_execution: bool = False,
) -> dict[str, Any]:
    """Verify two sensei.candidate/2.0 envelopes share one portable identity."""
    a = validate_candidate_v2(first)
    b = validate_candidate_v2(second)
    require(
        a["source_subject_sha256"] == b["source_subject_sha256"],
        "subject_mismatch",
        "Portable envelopes bind different SourceSubject digests.",
        3,
    )
    require(
        a["verification_contract_sha256"] == b["verification_contract_sha256"],
        "verification_contract_mismatch",
        "Portable envelopes bind different VerificationContract digests.",
        3,
    )
    require(
        a["portable_identity_sha256"] == b["portable_identity_sha256"],
        "identity_mismatch",
        "Portable envelopes disagree on portable_identity_sha256.",
        3,
    )
    distinct_exec = a["execution_binding_sha256"] != b["execution_binding_sha256"]
    distinct_ws = a["execution_binding"]["workspace_digest"] != b["execution_binding"]["workspace_digest"]
    if require_distinct_execution:
        require(
            distinct_exec,
            "duplicate_execution_binding",
            "Expected distinct ExecutionBinding digests for separate runs.",
            3,
        )
    return {
        "portable_identity_sha256": a["portable_identity_sha256"],
        "source_subject_sha256": a["source_subject_sha256"],
        "verification_contract_sha256": a["verification_contract_sha256"],
        "execution_bindings": [a["execution_binding_sha256"], b["execution_binding_sha256"]],
        "distinct_workspaces": distinct_ws,
        "distinct_execution_bindings": distinct_exec,
        "delivery_authorized": DELIVERY_AUTHORIZED,
        "publication": PUBLICATION,
        "fabricated_passes": FABRICATED_PASSES,
    }


def prove_two_workspace_portability(
    source_subject: dict[str, Any],
    verification_contract: dict[str, Any],
    binding_a: dict[str, Any],
    binding_b: dict[str, Any],
    *,
    v1_projection_sha256: str | None = None,
) -> dict[str, Any]:
    """Prove one source/contract in two workspaces yields one portable identity and distinct bindings."""
    env_a = build_candidate_v2(
        source_subject,
        verification_contract,
        binding_a,
        v1_projection_sha256=v1_projection_sha256,
    )
    env_b = build_candidate_v2(
        source_subject,
        verification_contract,
        binding_b,
        v1_projection_sha256=v1_projection_sha256,
    )
    require(
        env_a["execution_binding"]["workspace_digest"] != env_b["execution_binding"]["workspace_digest"],
        "duplicate_workspace",
        "Two-workspace portability proof requires distinct workspace_digest values.",
        3,
    )
    summary = verify_matching_portable_identity(env_a, env_b, require_distinct_execution=True)
    return {
        "envelopes": [env_a, env_b],
        **summary,
    }


__all__ = [
    "ALLOWED_ROLES",
    "CANDIDATE_V2_FIELDS",
    "CANDIDATE_V2_SCHEMA",
    "DELIVERY_AUTHORIZED",
    "EXECUTION_BINDING_FIELDS",
    "EXECUTION_BINDING_SCHEMA",
    "FABRICATED_PASSES",
    "PUBLICATION",
    "SOURCE_SUBJECT_FIELDS",
    "SOURCE_SUBJECT_SCHEMA",
    "VERIFICATION_CONTRACT_FIELDS",
    "VERIFICATION_CONTRACT_SCHEMA",
    "build_candidate_v2",
    "build_execution_binding",
    "build_source_subject",
    "build_verification_contract",
    "canonical_json",
    "compute_portable_identity",
    "compute_workspace_digest",
    "digest_hex",
    "project_v1_to_sha256",
    "prove_two_workspace_portability",
    "validate_candidate_v2",
    "validate_execution_binding",
    "validate_repository_id",
    "validate_source_subject",
    "validate_verification_contract",
    "verify_matching_portable_identity",
]
