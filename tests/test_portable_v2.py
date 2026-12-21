"""Tests for additive portable candidate v2 contracts (sensei.candidate/2.0)."""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import unittest
from pathlib import Path

from manager_sensei.core import Refusal, sha, validate_candidate
from manager_sensei.portable_v2 import (
    CANDIDATE_V2_SCHEMA,
    DELIVERY_AUTHORIZED,
    EXECUTION_BINDING_SCHEMA,
    FABRICATED_PASSES,
    PUBLICATION,
    SOURCE_SUBJECT_SCHEMA,
    VERIFICATION_CONTRACT_SCHEMA,
    build_candidate_v2,
    build_execution_binding,
    build_source_subject,
    build_verification_contract,
    canonical_json,
    compute_portable_identity,
    compute_workspace_digest,
    project_v1_to_sha256,
    prove_two_workspace_portability,
    validate_candidate_v2,
    validate_execution_binding,
    validate_repository_id,
    validate_source_subject,
    validate_verification_contract,
    verify_matching_portable_identity,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
COMMIT_A = "1" * 40
COMMIT_B = "2" * 40
COMMIT_C = "3" * 40
TREE_C = "4" * 40


def _subject(**overrides) -> dict:
    params = {
        "repository_id": "malsabbagh/manager-sensei",
        "base_commit": COMMIT_A,
        "merge_base_commit": COMMIT_A,
        "commit": COMMIT_B,
        "tree": TREE_C,
        "diff_sha256": sha({"diff": "sample"}),
        "dirty": False,
        "untracked_sha256": sha([]),
    }
    params.update(overrides)
    return build_source_subject(**params)


def _contract(**overrides) -> dict:
    params = {
        "policy_sha256": sha({"policy": 1}),
        "suite_id": "portable-suite-v2",
        "oracle_sha256": sha({"oracle": 1}),
        "fixture_sha256": sha({"fixture": 1}),
        "required_roles": ["code", "manager", "qa", "review"],
    }
    params.update(overrides)
    return build_verification_contract(**params)


def _binding(workspace_label: str, execution_id: str, **overrides) -> dict:
    params = {
        "component": "qa",
        "execution_id": execution_id,
        "workspace_digest": compute_workspace_digest(workspace_label),
        "environment_sha256": sha({"env": workspace_label}),
        "tool_version": "0.1.0a1",
        "generation_profile": "local-deterministic-v2",
    }
    params.update(overrides)
    return build_execution_binding(**params)


def _v1_candidate() -> tuple[dict, dict]:
    source = {"repository": "malsabbagh/manager-sensei", "base_commit": COMMIT_A}
    candidate = {
        "schema": "sensei.candidate/1.0",
        "repository": "malsabbagh/manager-sensei",
        "base_commit": COMMIT_A,
        "commit": COMMIT_B,
        "tree": TREE_C,
        "diff_sha256": sha({"diff": "sample"}),
        "dirty": False,
        "untracked_sha256": sha([]),
        "fixture_sha256": sha({"fixture": 1}),
        "environment_sha256": sha({"env": "workspace-alpha"}),
    }
    return candidate, source


class PortableV2Tests(unittest.TestCase):
    def test_canonical_json_and_sha256_match_contract_verbatim(self):
        sample = {"z": 1, "a": "café", "b": [True, None, 2]}
        expected = json.dumps(
            sample, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        self.assertEqual(canonical_json(sample), expected)
        expected_sha = hashlib.sha256(expected).hexdigest()
        self.assertEqual(len(expected_sha), 64)
        self.assertEqual(expected_sha, expected_sha.lower())
        self.assertEqual(sha(sample), expected_sha)

    def test_two_workspace_proof_shares_portable_identity_with_distinct_bindings(self):
        subject = _subject()
        contract = _contract()
        bind_a = _binding("workspace-alpha", "run-alpha-01")
        bind_b = _binding("workspace-beta", "run-beta-02", environment_sha256=sha({"env": "workspace-beta"}))
        v1_cand, v1_src = _v1_candidate()
        v1_sha = project_v1_to_sha256(v1_cand, v1_src)

        proof = prove_two_workspace_portability(
            subject, contract, bind_a, bind_b, v1_projection_sha256=v1_sha
        )
        env_a, env_b = proof["envelopes"]
        self.assertEqual(env_a["schema"], CANDIDATE_V2_SCHEMA)
        self.assertEqual(env_a["source_subject"]["schema"], SOURCE_SUBJECT_SCHEMA)
        self.assertEqual(env_a["verification_contract"]["schema"], VERIFICATION_CONTRACT_SCHEMA)
        self.assertEqual(env_a["execution_binding"]["schema"], EXECUTION_BINDING_SCHEMA)

        # Identical portable identity across two distinct workspaces.
        self.assertEqual(env_a["portable_identity_sha256"], env_b["portable_identity_sha256"])
        self.assertEqual(
            env_a["portable_identity_sha256"],
            compute_portable_identity(env_a["source_subject_sha256"], env_a["verification_contract_sha256"]),
        )
        self.assertTrue(proof["distinct_workspaces"])
        self.assertTrue(proof["distinct_execution_bindings"])
        self.assertNotEqual(env_a["execution_binding_sha256"], env_b["execution_binding_sha256"])
        self.assertNotEqual(
            env_a["execution_binding"]["workspace_digest"],
            env_b["execution_binding"]["workspace_digest"],
        )
        # Global invariants.
        self.assertIs(proof["delivery_authorized"], DELIVERY_AUTHORIZED)
        self.assertFalse(proof["delivery_authorized"])
        self.assertIs(proof["publication"], PUBLICATION)
        self.assertIsNone(proof["publication"])
        self.assertEqual(proof["fabricated_passes"], FABRICATED_PASSES)
        self.assertEqual(proof["fabricated_passes"], 0)
        # Workspace digest never enters SourceSubject.
        self.assertNotIn("workspace_digest", env_a["source_subject"])
        self.assertEqual(env_a["v1_projection_sha256"], v1_sha)

    def test_v1_projection_does_not_change_portable_identity(self):
        subject = _subject()
        contract = _contract()
        binding = _binding("ws-1", "exec-1")
        with_proj = build_candidate_v2(subject, contract, binding, v1_projection_sha256=sha({"v1": 1}))
        without_proj = build_candidate_v2(subject, contract, binding, v1_projection_sha256=None)
        self.assertEqual(with_proj["portable_identity_sha256"], without_proj["portable_identity_sha256"])

    def test_reject_changed_subject_and_verification_contract(self):
        subject = _subject()
        changed_subject = _subject(commit=COMMIT_C)
        contract = _contract()
        changed_contract = _contract(oracle_sha256=sha({"oracle": 2}))
        bind_a = _binding("ws-a", "exec-a")
        bind_b = _binding("ws-b", "exec-b")

        env_a = build_candidate_v2(subject, contract, bind_a)
        env_diff_sub = build_candidate_v2(changed_subject, contract, bind_b)
        env_diff_con = build_candidate_v2(subject, changed_contract, bind_b)

        with self.assertRaises(Refusal) as ctx:
            validate_candidate_v2(env_diff_sub, expected_source_subject=subject)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("subject_mismatch", 3))

        with self.assertRaises(Refusal) as ctx:
            validate_candidate_v2(env_diff_con, expected_verification_contract=contract)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("verification_contract_mismatch", 3))

        with self.assertRaises(Refusal) as ctx:
            verify_matching_portable_identity(env_a, env_diff_sub)
        self.assertEqual(ctx.exception.code, "subject_mismatch")

        with self.assertRaises(Refusal) as ctx:
            verify_matching_portable_identity(env_a, env_diff_con)
        self.assertEqual(ctx.exception.code, "verification_contract_mismatch")

    def test_reject_duplicate_workspace_or_execution_binding_when_required(self):
        subject = _subject()
        contract = _contract()
        bind = _binding("ws-same", "exec-same")
        with self.assertRaises(Refusal) as ctx:
            prove_two_workspace_portability(subject, contract, bind, copy.deepcopy(bind))
        self.assertEqual(ctx.exception.code, "duplicate_workspace")

        env = build_candidate_v2(subject, contract, bind)
        with self.assertRaises(Refusal) as ctx:
            verify_matching_portable_identity(env, copy.deepcopy(env), require_distinct_execution=True)
        self.assertEqual(ctx.exception.code, "duplicate_execution_binding")

    def test_reject_local_filesystem_paths_and_dirty_subject(self):
        for bad_repo in (
            "/abs/local/repo",
            "relative/../escape",
            "./local/repo",
            "~/repo",
            "file:///tmp/repo",
            "C:\\work\\repo",
            "owner\\repo",
            "single_token",
            "owner/repo with space",
            "https://user:secret@github.com/owner/repo",
            "https://token@github.com/owner/repo",
            "ssh://git:pass@github.com/owner/repo.git",
        ):
            with self.subTest(bad_repo=bad_repo), self.assertRaises(Refusal) as ctx:
                validate_repository_id(bad_repo)
            self.assertEqual(ctx.exception.code, "invalid_repository_id")

        # Valid logical slug and remote URIs pass.
        for ok_repo in (
            "malsabbagh/manager-sensei",
            "https://github.com/malsabbagh/manager-sensei.git",
            "git+https://github.com/malsabbagh/manager-sensei",
            "ssh://git@github.com/malsabbagh/manager-sensei.git",
        ):
            self.assertEqual(validate_repository_id(ok_repo), ok_repo)

        dirty_raw = _subject()
        dirty_raw["dirty"] = True
        with self.assertRaises(Refusal) as ctx:
            validate_source_subject(dirty_raw)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("dirty_candidate", 3))

    def test_closed_schema_and_field_validation_reject_mutations(self):
        subject = _subject()
        contract = _contract()
        binding = _binding("ws-1", "exec-1")
        env = build_candidate_v2(subject, contract, binding)

        # Extra key rejected at every layer.
        for target, validator in (
            (subject, validate_source_subject),
            (contract, validate_verification_contract),
            (binding, validate_execution_binding),
            (env, validate_candidate_v2),
        ):
            mutated = copy.deepcopy(target)
            mutated["extra"] = 1
            with self.assertRaises(Refusal) as ctx:
                validator(mutated)
            self.assertEqual(ctx.exception.code, "invalid_contract")

        # Unsorted, duplicate, empty, unknown roles rejected.
        for bad_roles in ([], ["qa", "code"], ["qa", "qa"], ["admin"]):
            mutated = copy.deepcopy(contract)
            mutated["required_roles"] = bad_roles
            with self.assertRaises(Refusal):
                validate_verification_contract(mutated)

        # Tampered digest rejected.
        tampered = copy.deepcopy(env)
        tampered["portable_identity_sha256"] = "0" * 64
        with self.assertRaises(Refusal) as ctx:
            validate_candidate_v2(tampered)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("digest_mismatch", 3))

        # Unknown component rejected.
        bad_bind = copy.deepcopy(binding)
        bad_bind["component"] = "release"
        with self.assertRaises(Refusal):
            validate_execution_binding(bad_bind)

    def test_historical_v1_validator_remains_preserved_and_distinct(self):
        v1_cand, v1_src = _v1_candidate()
        self.assertEqual(validate_candidate(v1_cand, v1_src), v1_cand)
        env_v2 = build_candidate_v2(_subject(), _contract(), _binding("ws-1", "exec-1"))
        with self.assertRaises(Refusal) as ctx:
            validate_candidate(env_v2, v1_src)
        self.assertIn(ctx.exception.code, {"invalid_contract", "unsupported_schema"})
        with self.assertRaises(Refusal) as ctx:
            validate_candidate_v2(v1_cand)
        self.assertIn(ctx.exception.code, {"invalid_contract", "unsupported_schema"})

    def test_zero_peer_package_imports_in_new_modules(self):
        forbidden = {"code_sensei", "qa_sensei", "review_sensei"}
        for name in ("portable_v2.py", "transport_v2.py", "journal_evolution.py"):
            tree = ast.parse((REPO_ROOT / "manager_sensei" / name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name.split(".")[0], forbidden, name)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn(node.module.split(".")[0], forbidden, name)


if __name__ == "__main__":
    unittest.main()
