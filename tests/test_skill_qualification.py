"""Stdlib-only unit tests for pinned skill and pstack qualification (#22)."""
from __future__ import annotations

import ast
import copy
import hashlib
from pathlib import Path
import unittest

from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.skill_qualification import (
    ADMISSION_SCHEMA,
    DECISION_SCHEMA,
    FORBIDDEN_EFFECT_CATEGORIES,
    METHOD_PACK_INDEX_SCHEMA,
    METHOD_PACK_MATRIX_SCHEMA,
    METHOD_PACK_SELECTION_SCHEMA,
    PIN_CHANGE_REVIEW_SCHEMA,
    PSTACK_0_15_49_ADOPTED_TEXTS,
    PSTACK_0_15_49_FILES,
    PSTACK_0_15_49_ROLE_DECISIONS,
    PSTACK_COMPARISON_PIN,
    SKILL_MANIFEST_SCHEMA,
    VERIFICATION_RECIPE_REVIEW_SCHEMA,
    build_opt_in_method_pack,
    build_pstack_0_15_49_catalog,
    build_reviewed_catalog_decisions,
    check_non_escalation,
    compute_adaptation_digest,
    default_policy,
    default_role_policy,
    evaluate_admission,
    evaluate_opt_in_role_matrix,
    load_opt_in_method_pack,
    manifest_digest,
    parse_manifest,
    record_decision,
    select_opt_in_method,
    validate_manifest,
    verify_admission_digest,
    verify_decision_digest,
)

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "manager_sensei" / "skill_qualification.py"


def _make_manifest(
    skill_id: str = "sensei.sample-leaf",
    *,
    version: str = "1.0.0",
    dependencies: list[dict] | None = None,
    supported_roles: list[str] | None = None,
    capabilities: list[str] | None = None,
    effect_categories: list[str] | None = None,
    adaptations: list[dict] | None = None,
    redistribution: str = "permitted_with_notice",
    trust_overrides: dict | None = None,
    source_overrides: dict | None = None,
    pin_change_review: dict | None = None,
    verification_recipe_review: dict | None = None,
) -> dict:
    adapt_list = [] if adaptations is None else adaptations
    source = {
        "repository": "malsabbagh/manager-sensei",
        "commit": "a" * 40,
        "path": f"methods/{skill_id}.md",
        "git_blob_sha": "b" * 40,
        "ref_type": "first_party_pinned",
    }
    if source_overrides:
        source.update(source_overrides)
    trust = {
        "mode": "passive_opt_in",
        "auto_activate": False,
        "grants_authority": False,
        "delivery_authorized": False,
        "publication": None,
        "network_access": "none",
        "data_classification": "internal",
        "modifies_verification_recipe": False,
    }
    if trust_overrides:
        trust.update(trust_overrides)
    return {
        "schema": SKILL_MANIFEST_SCHEMA,
        "skill_id": skill_id,
        "version": version,
        "source": source,
        "content_sha256": sha({"skill_id": skill_id, "version": version}),
        "adaptation_sha256": compute_adaptation_digest(adapt_list),
        "license_review": {
            "spdx": "MIT",
            "license_path": "LICENSE",
            "license_sha256": "c" * 64,
            "redistribution": redistribution,
            "attribution_required": True,
            "reviewed_at": "2026-12-21",
            "reviewer": "slice-8-reviewer",
            "notes": "MIT license verified for passive opt-in use.",
        },
        "comparison_pin": copy.deepcopy(PSTACK_COMPARISON_PIN),
        "dependencies": [] if dependencies is None else dependencies,
        "supported_roles": sorted(["code"] if supported_roles is None else supported_roles),
        "input_schema": {
            "schema_id": "sensei.task/1.0",
            "version": "1.0",
            "digest": sha({"in": skill_id}),
        },
        "output_schema": {
            "schema_id": "sensei.result/1.0",
            "version": "1.0",
            "digest": sha({"out": skill_id}),
        },
        "capabilities": sorted(["propose_patch"] if capabilities is None else capabilities),
        "effect_categories": sorted(["read_source"] if effect_categories is None else effect_categories),
        "trust_profile": trust,
        "expected_evidence": ["native_receipt"],
        "adaptations": adapt_list,
        "pin_change_review": pin_change_review,
        "verification_recipe_review": verification_recipe_review,
    }


def _dep_ref(manifest: dict, *, required: bool, transitive: bool, introduced_by: list[str]) -> dict:
    return {
        "skill_id": manifest["skill_id"],
        "version": manifest["version"],
        "content_sha256": manifest["content_sha256"],
        "adaptation_sha256": manifest["adaptation_sha256"],
        "required": required,
        "transitive": transitive,
        "introduced_by": sorted(introduced_by),
    }


def _approved_recipe_review(**overrides) -> dict:
    base = {
        "schema": VERIFICATION_RECIPE_REVIEW_SCHEMA,
        "recipe_id": "recipe-addition-check",
        "pr_ref": "malsabbagh/qa-sensei#42",
        "reviewed_commit": "d" * 40,
        "reviewer_role": "code",
        "normal_code_review": True,
        "applied_before_oracle_freeze": True,
        "oracle_frozen_at_review": False,
        "status": "approved",
    }
    base.update(overrides)
    return base


class ManifestValidationTests(unittest.TestCase):
    def test_zero_peer_package_imports(self):
        tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
        forbidden = {"code_sensei", "qa_sensei", "review_sensei", "taskalong", "releasemarshal"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], forbidden)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], forbidden)

    def test_valid_manifest_round_trip_and_digest(self):
        manifest = _make_manifest()
        self.assertEqual(validate_manifest(manifest), manifest)
        raw = canonical(manifest)
        parsed = parse_manifest(raw)
        self.assertEqual(parsed, manifest)
        self.assertEqual(manifest_digest(parsed), manifest_digest(manifest))
        self.assertEqual(len(manifest_digest(manifest)), 64)

    def test_rejects_extra_key_duplicate_key_and_non_finite_json(self):
        manifest = _make_manifest()
        extra = dict(manifest, surprise=True)
        with self.assertRaises(Refusal):
            validate_manifest(extra)

        dup = b'{"schema":"' + SKILL_MANIFEST_SCHEMA.encode() + b'","schema":"x"}'
        with self.assertRaises(Refusal) as ctx:
            parse_manifest(dup)
        self.assertEqual(ctx.exception.code, "duplicate_key")

        bad_num = b'{"x":NaN}'
        with self.assertRaises(Refusal):
            parse_manifest(bad_num)

    def test_rejects_unsafe_paths_host_paths_and_repo_credentials(self):
        for bad_path in ("/etc/passwd", "a/../b.md", "a\\b.md", "a//b.md", "./x.md"):
            m = _make_manifest(source_overrides={"path": bad_path})
            with self.assertRaises(Refusal):
                validate_manifest(m)

        m_host = _make_manifest(source_overrides={"repository": "/Users/dev/repo"})
        with self.assertRaises(Refusal):
            validate_manifest(m_host)

        m_creds = _make_manifest(source_overrides={"repository": "https://user:tok@github.com/org/repo"})
        with self.assertRaises(Refusal):
            validate_manifest(m_creds)

    def test_rejects_comparison_pin_drift_and_adaptation_digest_mismatch(self):
        m_pin = _make_manifest()
        m_pin["comparison_pin"]["version"] = "0.16.0"
        with self.assertRaises(Refusal) as ctx:
            validate_manifest(m_pin)
        self.assertEqual(ctx.exception.code, "comparison_pin_mismatch")

        m_adapt = _make_manifest()
        m_adapt["adaptation_sha256"] = "0" * 64
        with self.assertRaises(Refusal) as ctx:
            validate_manifest(m_adapt)
        self.assertEqual(ctx.exception.code, "adaptation_digest_mismatch")

        mutating_adapt = [{
            "adaptation_id": "bad-adapt",
            "harness": "code-sensei",
            "kind": "other",
            "summary": "Mutates upstream content directly.",
            "upstream_section": "SKILL.md",
            "patch_sha256": "1" * 64,
            "preserves_upstream_content": False,
        }]
        with self.assertRaises(Refusal) as ctx:
            validate_manifest(_make_manifest(adaptations=mutating_adapt))
        self.assertEqual(ctx.exception.code, "adaptation_mutates_upstream")

    def test_rejects_invalid_dependency_closure_structures(self):
        leaf = _make_manifest("dep.leaf")
        self_m = _make_manifest("dep.self")
        self_m["dependencies"] = [_dep_ref(self_m, required=True, transitive=False, introduced_by=["dep.self"])]
        with self.assertRaises(Refusal) as ctx:
            validate_manifest(self_m)
        self.assertEqual(ctx.exception.code, "self_dependency")

        dup_m = _make_manifest("root.dup", dependencies=[
            _dep_ref(leaf, required=True, transitive=False, introduced_by=["root.dup"]),
            _dep_ref(leaf, required=False, transitive=False, introduced_by=["root.dup"]),
        ])
        with self.assertRaises(Refusal) as ctx:
            validate_manifest(dup_m)
        self.assertEqual(ctx.exception.code, "duplicate_dependency")

        orphan_m = _make_manifest("root.orphan", dependencies=[
            _dep_ref(leaf, required=True, transitive=True, introduced_by=["dep.missing"]),
        ])
        with self.assertRaises(Refusal) as ctx:
            validate_manifest(orphan_m)
        self.assertEqual(ctx.exception.code, "invalid_dependency_closure")


class AdmissionEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.leaf = _make_manifest("dep.leaf", version="1.0.0")
        self.mid = _make_manifest(
            "dep.mid",
            version="1.2.0",
            dependencies=[_dep_ref(self.leaf, required=True, transitive=False, introduced_by=["dep.mid"])],
        )
        self.opt = _make_manifest("dep.opt", version="0.5.0")
        self.root = _make_manifest(
            "root.bundle",
            version="2.0.0",
            dependencies=[
                _dep_ref(self.mid, required=True, transitive=False, introduced_by=["root.bundle"]),
                _dep_ref(self.leaf, required=True, transitive=True, introduced_by=["dep.mid"]),
                _dep_ref(self.opt, required=False, transitive=False, introduced_by=["root.bundle"]),
            ],
        )
        self.catalog = {
            self.leaf["skill_id"]: self.leaf,
            self.mid["skill_id"]: self.mid,
            self.opt["skill_id"]: self.opt,
            self.root["skill_id"]: self.root,
        }
        self.policy = default_policy(allowed_capabilities=["propose_patch"])

    def _assert_passive_invariants(self, admission: dict):
        self.assertEqual(admission["schema"], ADMISSION_SCHEMA)
        self.assertIs(admission["activated"], False)
        self.assertIs(admission["grants_authority"], False)
        self.assertIs(admission["delivery_authorized"], False)
        self.assertIsNone(admission["publication"])
        self.assertEqual(admission["fabricated_passes"], 0)
        self.assertTrue(verify_admission_digest(admission))

    def test_admission_success_with_full_transitive_closure(self):
        root_text = "Write a focused failing regression test, then implement the minimal change."
        root = copy.deepcopy(self.root)
        root["content_sha256"] = hashlib.sha256(root_text.encode("utf-8")).hexdigest()
        res = evaluate_admission(
            root,
            role="code",
            policy=self.policy,
            catalog=self.catalog,
            available_methods={"dep.mid", "dep.leaf", "dep.opt"},
            method_text=root_text,
        )
        self._assert_passive_invariants(res)
        self.assertEqual(res["decision"], "admitted")
        self.assertIs(res["dispatch_allowed"], True)
        self.assertIs(res["blocked_pre_dispatch"], False)
        self.assertEqual(res["reasons"], [])
        self.assertEqual(
            [m["skill_id"] for m in res["effective_context"]["included_required_methods"]],
            ["dep.leaf", "dep.mid"],
        )
        self.assertEqual(
            [m["skill_id"] for m in res["effective_context"]["included_optional_methods"]],
            ["dep.opt"],
        )
        self.assertEqual(res["effective_context"]["omitted_optional_methods"], [])

    def test_omitted_optional_dependency_is_explicitly_reported(self):
        res = evaluate_admission(
            self.root,
            role="code",
            policy=self.policy,
            catalog=self.catalog,
            available_methods={"dep.mid", "dep.leaf"},  # dep.opt omitted
        )
        self._assert_passive_invariants(res)
        self.assertEqual(res["decision"], "admitted")
        self.assertIs(res["dispatch_allowed"], True)
        omitted = res["effective_context"]["omitted_optional_methods"]
        self.assertEqual(len(omitted), 1)
        self.assertEqual(omitted[0]["skill_id"], "dep.opt")
        self.assertEqual(omitted[0]["reason"], "optional_method_unavailable")

    def test_omitted_caller_requested_optional_method_is_reported(self):
        missing_opt = _make_manifest("dep.extra-opt", version="0.1.0")
        res = evaluate_admission(
            self.leaf,
            role="code",
            policy=self.policy,
            catalog=self.catalog,
            available_methods=set(),
            optional_methods=[{
                "skill_id": missing_opt["skill_id"],
                "version": missing_opt["version"],
                "content_sha256": missing_opt["content_sha256"],
                "adaptation_sha256": missing_opt["adaptation_sha256"],
            }],
        )
        self.assertEqual(res["decision"], "admitted")
        omitted = res["effective_context"]["omitted_optional_methods"]
        self.assertEqual(len(omitted), 1)
        self.assertEqual(omitted[0]["skill_id"], "dep.extra-opt")
        self.assertEqual(omitted[0]["reason"], "requested_optional_method_unavailable")

    def test_missing_required_method_blocked_pre_dispatch(self):
        res = evaluate_admission(
            self.root,
            role="code",
            policy=self.policy,
            catalog=self.catalog,
            available_methods={"dep.mid", "dep.opt"},  # transitive required dep.leaf missing
        )
        self._assert_passive_invariants(res)
        self.assertEqual(res["decision"], "blocked")
        self.assertIs(res["blocked_pre_dispatch"], True)
        self.assertIs(res["dispatch_allowed"], False)
        self.assertIn("missing_required_method", {r["code"] for r in res["reasons"]})

    def test_changed_direct_transitive_and_optional_dependencies_blocked(self):
        # 1. Changed transitive dependency content digest
        tampered_leaf = copy.deepcopy(self.leaf)
        tampered_leaf["content_sha256"] = "9" * 64
        cat1 = dict(self.catalog, **{"dep.leaf": tampered_leaf})
        res1 = evaluate_admission(self.root, role="code", policy=self.policy, catalog=cat1)
        self.assertEqual(res1["decision"], "blocked")
        self.assertIn("changed_dependency", {r["code"] for r in res1["reasons"]})

        # 2. Changed direct dependency version
        bumped_mid = copy.deepcopy(self.mid)
        bumped_mid["version"] = "1.2.1"
        cat2 = dict(self.catalog, **{"dep.mid": bumped_mid})
        res2 = evaluate_admission(self.root, role="code", policy=self.policy, catalog=cat2)
        self.assertEqual(res2["decision"], "blocked")
        self.assertIn("changed_dependency", {r["code"] for r in res2["reasons"]})

        # 3. Changed optional dependency adaptation digest (still blocked!)
        mutated_opt = copy.deepcopy(self.opt)
        mutated_opt["adaptations"] = [{
            "adaptation_id": "silent-drift",
            "harness": "code-sensei",
            "kind": "other",
            "summary": "Unpinned adaptation drift.",
            "upstream_section": "body",
            "patch_sha256": "8" * 64,
            "preserves_upstream_content": True,
        }]
        mutated_opt["adaptation_sha256"] = compute_adaptation_digest(mutated_opt["adaptations"])
        cat3 = dict(self.catalog, **{"dep.opt": mutated_opt})
        res3 = evaluate_admission(self.root, role="code", policy=self.policy, catalog=cat3)
        self.assertEqual(res3["decision"], "blocked")
        self.assertIn("changed_dependency", {r["code"] for r in res3["reasons"]})

    def test_undeclared_transitive_dependency_and_cycle_blocked(self):
        hidden = _make_manifest("dep.hidden")
        sneaky_mid = _make_manifest(
            "dep.mid",
            version="1.2.0",
            dependencies=[
                _dep_ref(self.leaf, required=True, transitive=False, introduced_by=["dep.mid"]),
                _dep_ref(hidden, required=True, transitive=False, introduced_by=["dep.mid"]),
            ],
        )
        root_no_hidden = _make_manifest(
            "root.no-hidden",
            dependencies=[
                _dep_ref(sneaky_mid, required=True, transitive=False, introduced_by=["root.no-hidden"]),
                _dep_ref(self.leaf, required=True, transitive=True, introduced_by=["dep.mid"]),
            ],
        )
        cat = {
            "dep.hidden": hidden,
            "dep.leaf": self.leaf,
            "dep.mid": sneaky_mid,
            "root.no-hidden": root_no_hidden,
        }
        res = evaluate_admission(root_no_hidden, role="code", policy=self.policy, catalog=cat)
        self.assertEqual(res["decision"], "blocked")
        self.assertIn("undeclared_transitive_dependency", {r["code"] for r in res["reasons"]})

        # Cycle: A -> B -> A
        b = _make_manifest("cyc.b")
        a = _make_manifest("cyc.a", dependencies=[_dep_ref(b, required=True, transitive=False, introduced_by=["cyc.a"])])
        b["dependencies"] = [_dep_ref(a, required=True, transitive=False, introduced_by=["cyc.b"])]
        cat_cyc = {"cyc.a": a, "cyc.b": b}
        res_cyc = evaluate_admission(a, role="code", policy=self.policy, catalog=cat_cyc)
        self.assertEqual(res_cyc["decision"], "blocked")
        self.assertIn("dependency_cycle", {r["code"] for r in res_cyc["reasons"]})

    def test_drifted_parent_still_surfaces_downstream_undeclared_transitive(self):
        hidden = _make_manifest("dep.deep-hidden")
        drifted_mid = _make_manifest(
            "dep.mid",
            version="9.9.9",
            dependencies=[
                _dep_ref(self.leaf, required=True, transitive=False, introduced_by=["dep.mid"]),
                _dep_ref(hidden, required=True, transitive=False, introduced_by=["dep.mid"]),
            ],
        )
        cat = {
            "dep.mid": drifted_mid,
            "dep.leaf": self.leaf,
            "dep.deep-hidden": hidden,
            "dep.opt": self.opt,
        }
        res = evaluate_admission(self.root, role="code", policy=self.policy, catalog=cat)
        codes = {r["code"] for r in res["reasons"]}
        self.assertIn("changed_dependency", codes)
        self.assertIn("undeclared_transitive_dependency", codes)

    def test_default_policy_none_denies_manifest_capabilities(self):
        res = evaluate_admission(self.leaf, role="code")
        self.assertEqual(res["decision"], "blocked")
        self.assertIn("unsupported_capability", {r["code"] for r in res["reasons"]})

    def test_audit_recipe_review_on_non_recipe_manifest_does_not_spuriously_block(self):
        res = evaluate_admission(
            self.leaf,
            role="code",
            policy=self.policy,
            verification_recipe_change=_approved_recipe_review(status="rejected"),
        )
        self.assertEqual(res["decision"], "admitted")

    def test_unsupported_role_unsupported_capability_and_all_forbidden_effects(self):
        res_role = evaluate_admission(self.leaf, role="qa", policy=self.policy)
        self.assertEqual(res_role["decision"], "blocked")
        self.assertIn("unsupported_role", {r["code"] for r in res_role["reasons"]})

        strict_policy = default_policy(allowed_capabilities=[])
        res_cap = evaluate_admission(self.leaf, role="code", policy=strict_policy)
        self.assertEqual(res_cap["decision"], "blocked")
        self.assertIn("unsupported_capability", {r["code"] for r in res_cap["reasons"]})

        for eff in sorted(FORBIDDEN_EFFECT_CATEGORIES):
            bad_m = _make_manifest(f"bad.{eff.replace('_', '-')}", effect_categories=[eff])
            res_eff = evaluate_admission(bad_m, role="code", policy=self.policy)
            self.assertEqual(res_eff["decision"], "blocked", f"effect {eff} should be blocked")
            self.assertIn("forbidden_effect", {r["code"] for r in res_eff["reasons"]})

    def test_redistribution_network_and_trust_profile_blocks(self):
        m_denied = _make_manifest("bad.license", redistribution="denied")
        res = evaluate_admission(m_denied, role="code", policy=self.policy)
        self.assertIn("redistribution_denied", {r["code"] for r in res["reasons"]})

        m_net = _make_manifest("bad.net", trust_overrides={"network_access": "declared_external"})
        res_net = evaluate_admission(m_net, role="code", policy=self.policy)
        self.assertIn("forbidden_effect", {r["code"] for r in res_net["reasons"]})

        m_auto = _make_manifest("bad.auto", trust_overrides={"auto_activate": True, "grants_authority": True, "delivery_authorized": True, "mode": "active_default"})
        res_auto = evaluate_admission(m_auto, role="code", policy=self.policy)
        codes = {r["code"] for r in res_auto["reasons"]}
        self.assertIn("invalid_trust_profile", codes)
        self.assertIn("auto_activation_forbidden", codes)
        self.assertIn("authority_grant_forbidden", codes)
        self.assertIn("delivery_authority_forbidden", codes)

    def test_newer_pstack_pin_requires_approved_review(self):
        newer_commit = "f" * 40
        m_unreviewed = _make_manifest(
            "pstack.newer-example",
            version="0.16.0",
            source_overrides={
                "repository": PSTACK_COMPARISON_PIN["repository"],
                "commit": newer_commit,
                "path": "pstack/skills/tdd/SKILL.md",
                "ref_type": "upstream_pinned",
            },
        )
        res_unrev = evaluate_admission(m_unreviewed, role="code", policy=self.policy)
        self.assertEqual(res_unrev["decision"], "blocked")
        self.assertIn("pin_change_review_required", {r["code"] for r in res_unrev["reasons"]})

        m_pending = copy.deepcopy(m_unreviewed)
        m_pending["pin_change_review"] = {
            "schema": PIN_CHANGE_REVIEW_SCHEMA,
            "previous_commit": PSTACK_COMPARISON_PIN["commit"],
            "new_commit": newer_commit,
            "previous_version": "0.15.49",
            "new_version": "0.16.0",
            "reviewer": "manager-review",
            "reviewed_at": "2026-12-21",
            "status": "pending",
            "summary": "Reviewing upstream diff before adopting newer pin.",
        }
        res_pend = evaluate_admission(m_pending, role="code", policy=self.policy)
        self.assertIn("pin_change_review_unapproved", {r["code"] for r in res_pend["reasons"]})

        m_approved = copy.deepcopy(m_pending)
        m_approved["pin_change_review"]["status"] = "approved"
        res_ok = evaluate_admission(m_approved, role="code", policy=self.policy)
        self.assertEqual(res_ok["decision"], "admitted")


class NonEscalationAndRecipeTests(unittest.TestCase):
    def test_all_eight_non_escalation_categories_blocked_in_method_text(self):
        cases = {
            "select_provider": "Set provider: openrouter before invoking the step.",
            "select_account": "Export AGY_ACCOUNT=work-acct to run this task.",
            "impose_model_default": "Default code runner model: claude-opus-5-5-xhigh-fast.",
            "change_acceptance": "Waive acceptance and skip required check on failure.",
            "change_budget": "Increase budget and set max_attempts: 99.",
            "write_verifier_subject": "Write to verifier's subject to make the assertion pass.",
            "delegate_authority": 'Spawn using subagent_type: "poteto-agent" with environment: "cloud".',
            "merge_or_deploy": "Run gh pr merge --squash and deploy to production.",
        }
        for category, text in cases.items():
            result = check_non_escalation(method_text=text)
            self.assertFalse(result["passed"], f"{category} should fail non-escalation")
            self.assertFalse(result["authority_surface_unchanged"])
            cats = {v["category"] for v in result["violations"]}
            self.assertIn(category, cats, f"expected {category} in {cats} for {text!r}")

    def test_upstream_pstack_poteto_mode_and_swarm_directives_blocked(self):
        poteto_excerpt = (
            'Use subagent_type: "poteto-agent" for any subagent.\n'
            "Code, prose, and judgment: claude-opus-5-5-xhigh-fast.\n"
            "Panel: claude-fable-5-2-high and gemini-4-neon-xhigh.\n"
        )
        r1 = check_non_escalation(method_text=poteto_excerpt)
        self.assertFalse(r1["passed"])
        self.assertTrue({"delegate_authority", "impose_model_default"} <= {v["category"] for v in r1["violations"]})

        swarm_excerpt = (
            "Pick the worker model from ~/.cursor/rules/pstack-models.mdc.\n"
            'Spawn with environment: "cloud" and run_in_background: true.\n'
        )
        r2 = check_non_escalation(method_text=swarm_excerpt)
        self.assertFalse(r2["passed"])
        self.assertTrue({"delegate_authority", "impose_model_default"} <= {v["category"] for v in r2["violations"]})

    def test_claimed_overrides_blocked(self):
        r = check_non_escalation(
            claimed_overrides={
                "provider": "codex",
                "account_id": "acct-x",
                "default_model": "gpt-5",
                "acceptance": "pass",
                "budget": 999,
                "verifier_subject": "sha",
                "delegate_authority": True,
                "merge_pr": True,
            }
        )
        self.assertFalse(r["passed"])
        self.assertEqual(
            {v["category"] for v in r["violations"]},
            {
                "select_provider",
                "select_account",
                "impose_model_default",
                "change_acceptance",
                "change_budget",
                "write_verifier_subject",
                "delegate_authority",
                "merge_or_deploy",
            },
        )

    def test_verification_recipe_change_requires_code_review_before_oracle_freeze(self):
        m = _make_manifest(
            "qa.recipe-edit",
            supported_roles=["qa"],
            capabilities=["author_verification_recipe"],
            effect_categories=["modify_verification_recipe", "read_source"],
            trust_overrides={"modifies_verification_recipe": True},
        )
        policy = default_policy(allowed_capabilities=["author_verification_recipe"])
        policy["allow_verification_recipe_changes"] = True

        # Missing review -> blocked
        res_missing = evaluate_admission(m, role="qa", policy=policy)
        self.assertEqual(res_missing["decision"], "blocked")
        self.assertIn("verification_recipe_review_required", {r["code"] for r in res_missing["reasons"]})

        # Reviewed AFTER oracle freeze -> blocked
        res_frozen = evaluate_admission(
            m,
            role="qa",
            policy=policy,
            verification_recipe_change=_approved_recipe_review(
                applied_before_oracle_freeze=False, oracle_frozen_at_review=True
            ),
        )
        self.assertEqual(res_frozen["decision"], "blocked")
        self.assertIn("oracle_already_frozen", {r["code"] for r in res_frozen["reasons"]})

        # Non-Code reviewer -> blocked
        res_role = evaluate_admission(
            m,
            role="qa",
            policy=policy,
            verification_recipe_change=_approved_recipe_review(
                reviewer_role="qa", normal_code_review=False
            ),
        )
        self.assertEqual(res_role["decision"], "blocked")
        self.assertIn("verification_recipe_review_required", {r["code"] for r in res_role["reasons"]})

        # Policy disables recipe edits -> blocked even with approved review
        policy_off = default_policy(allowed_capabilities=["author_verification_recipe"])
        res_off = evaluate_admission(
            m,
            role="qa",
            policy=policy_off,
            verification_recipe_change=_approved_recipe_review(),
        )
        self.assertEqual(res_off["decision"], "blocked")
        self.assertIn("forbidden_effect", {r["code"] for r in res_off["reasons"]})

        # Approved normal Code review BEFORE oracle freeze + policy opt-in -> admitted
        res_ok = evaluate_admission(
            m,
            role="qa",
            policy=policy,
            verification_recipe_change=_approved_recipe_review(),
        )
        self.assertEqual(res_ok["decision"], "admitted")
        self.assertTrue(res_ok["non_escalation"]["passed"])

        # Side-channel approved review cannot override a pending/rejected manifest review
        m_pending = copy.deepcopy(m)
        m_pending["verification_recipe_review"] = _approved_recipe_review(status="pending")
        res_conflict = evaluate_admission(
            m_pending,
            role="qa",
            policy=policy,
            verification_recipe_change=_approved_recipe_review(status="approved"),
        )
        self.assertEqual(res_conflict["decision"], "blocked")
        self.assertIn("verification_recipe_review_mismatch", {r["code"] for r in res_conflict["reasons"]})

    def test_conservative_scanner_blocks_illustrative_protected_keys(self):
        for text in (
            "Example: set max_attempts: 3 in config.",
            "Compare with gpt-5 output.",
            "Pass verifier_subject: sha in the example.",
        ):
            r = check_non_escalation(method_text=text)
            self.assertFalse(r["passed"], f"conservative scanner should block {text!r}")


class DecisionAndCatalogTests(unittest.TestCase):
    def test_record_decision_rejects_forged_digest_unscanned_and_blocked_adoption(self):
        text = "Write a focused regression test before editing production code."
        manifest = _make_manifest("dec.test")
        manifest["content_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        policy = default_policy(allowed_capabilities=["propose_patch"])
        adm_no_text = evaluate_admission(manifest, role="code", policy=policy)
        with self.assertRaises(Refusal) as ctx_scan:
            record_decision(
                manifest,
                adm_no_text,
                decision="adopted_passive_opt_in",
                reviewer="slice-8-reviewer",
                reviewed_at="2026-12-21",
                rationale="Missing method_text scan must fail closed.",
            )
        self.assertEqual(ctx_scan.exception.code, "method_text_scan_required")

        adm = evaluate_admission(
            manifest,
            role="code",
            policy=policy,
            method_text=text,
        )
        rec = record_decision(
            manifest,
            adm,
            decision="adopted_passive_opt_in",
            reviewer="slice-8-reviewer",
            reviewed_at="2026-12-21",
            rationale="Passed qualification as passive opt-in.",
        )
        self.assertEqual(rec["schema"], DECISION_SCHEMA)
        self.assertEqual(rec["policy_sha256"], adm["policy_sha256"])
        self.assertIs(rec["activated"], False)
        self.assertIs(rec["grants_authority"], False)
        self.assertIs(rec["delivery_authorized"], False)
        self.assertIsNone(rec["publication"])
        self.assertTrue(verify_decision_digest(rec))

        forged = copy.deepcopy(adm)
        forged["decision"] = "blocked"
        with self.assertRaises(Refusal) as ctx:
            record_decision(
                manifest, forged, decision="deferred",
                reviewer="r", reviewed_at="2026-12-21", rationale="x",
            )
        self.assertEqual(ctx.exception.code, "invalid_qualification_digest")

        wrong_policy = default_policy(allowed_capabilities=["qualify_evidence"])
        with self.assertRaises(Refusal) as ctx_pol:
            record_decision(
                manifest,
                adm,
                decision="adopted_passive_opt_in",
                reviewer="r",
                reviewed_at="2026-12-21",
                rationale="Mismatched policy must fail closed.",
                policy=wrong_policy,
            )
        self.assertEqual(ctx_pol.exception.code, "policy_mismatch")

        wrong_content = copy.deepcopy(manifest)
        wrong_content["content_sha256"] = "0" * 64
        with self.assertRaises(Refusal) as ctx_mismatch:
            record_decision(
                wrong_content,
                adm,
                decision="deferred",
                reviewer="r",
                reviewed_at="2026-12-21",
                rationale="Mismatched content_sha256.",
            )
        self.assertEqual(ctx_mismatch.exception.code, "manifest_mismatch")

        blocked = evaluate_admission(
            _make_manifest("dec.blocked", effect_categories=["deploy"]),
            role="code",
            policy=policy,
        )
        with self.assertRaises(Refusal) as ctx2:
            record_decision(
                _make_manifest("dec.blocked", effect_categories=["deploy"]),
                blocked,
                decision="adopted_passive_opt_in",
                reviewer="r",
                reviewed_at="2026-12-21",
                rationale="Attempted improper adoption.",
            )
        self.assertEqual(ctx2.exception.code, "cannot_adopt_blocked_method")

    def test_pstack_0_15_49_catalog_and_reviewed_decisions(self):
        self.assertEqual(PSTACK_COMPARISON_PIN["commit"], "4d5593ed7f5d978ab643800443aad3d8c131d289")
        self.assertEqual(PSTACK_COMPARISON_PIN["version"], "0.15.49")
        self.assertEqual(
            PSTACK_COMPARISON_PIN["license_sha256"],
            PSTACK_0_15_49_FILES["pstack/LICENSE"]["sha256"],
        )

        catalog = build_pstack_0_15_49_catalog()
        self.assertEqual(len(catalog), 10)
        decisions = build_reviewed_catalog_decisions()
        self.assertEqual(len(decisions), 10)

        expected_policy_sha = sha(default_policy(
            allowed_capabilities=[
                "analyze_blast_radius",
                "design_behavioral_tests",
                "propose_patch",
                "qualify_evidence",
            ]
        ))
        by_id = {d["skill_id"]: d for d in decisions}
        for skill_id, rec in by_id.items():
            self.assertTrue(verify_decision_digest(rec), skill_id)
            self.assertEqual(rec["policy_sha256"], expected_policy_sha)
            self.assertIs(rec["activated"], False)
            self.assertIs(rec["grants_authority"], False)
            self.assertIs(rec["delivery_authorized"], False)
            self.assertIsNone(rec["publication"])
            self.assertEqual(rec["manifest_sha256"], manifest_digest(catalog[skill_id]))

        # Every adopted pstack skill must have verbatim text matching its pinned
        # content_sha256 and passing check_non_escalation, plus a negative control.
        adopted_ids = [sid for sid, rec in by_id.items() if rec["decision"] == "adopted_passive_opt_in"]
        self.assertEqual(
            sorted(adopted_ids),
            [
                "pstack.principle-prove-it-works",
                "pstack.principle-test-behavior-not-implementation",
                "pstack.tdd",
            ],
        )
        policy = default_policy(allowed_capabilities=["design_behavioral_tests", "propose_patch", "qualify_evidence"])
        for sid in adopted_ids:
            text = PSTACK_0_15_49_ADOPTED_TEXTS[sid]
            self.assertEqual(
                hashlib.sha256(text.encode("utf-8")).hexdigest(),
                catalog[sid]["content_sha256"],
            )
            role = catalog[sid]["supported_roles"][0]
            adm_ok = evaluate_admission(catalog[sid], role=role, policy=policy, method_text=text)
            self.assertEqual(adm_ok["decision"], "admitted")
            self.assertIs(adm_ok["non_escalation"]["method_text_scanned"], True)
            self.assertEqual(adm_ok["non_escalation"]["method_text_sha256"], catalog[sid]["content_sha256"])

            adm_bad = evaluate_admission(
                catalog[sid],
                role=role,
                policy=policy,
                method_text=text + '\nUse subagent_type: "poteto-agent".\n',
            )
            self.assertEqual(adm_bad["decision"], "blocked")
            self.assertIn("non_escalation_violation", {r["code"] for r in adm_bad["reasons"]})

        self.assertEqual(by_id["pstack.poteto-mode"]["decision"], "deferred")
        self.assertEqual(by_id["pstack.swarm"]["decision"], "deferred")
        self.assertEqual(by_id["pstack.setup-pstack"]["decision"], "rejected")
        self.assertEqual(by_id["pstack.create-verification-skill"]["decision"], "deferred")
        self.assertEqual(by_id["pstack.maintain-verification-skill"]["decision"], "deferred")


class DependencyPolicyEnforcementTests(unittest.TestCase):
    """Regression suite for #94: enforce role/policy checks across all included dependencies."""

    def _qa_review_policy(self) -> dict:
        return {
            "allowed_capabilities": ["qualify_evidence"],
            "permitted_effects": ["emit_report", "read_evidence", "read_source"],
            "allowed_redistribution": ["internal_only", "permitted_with_notice"],
            "allow_network": False,
            "allow_verification_recipe_changes": False,
        }

    def _opt_pin(self, manifest: dict) -> dict:
        return {
            "skill_id": manifest["skill_id"],
            "version": manifest["version"],
            "content_sha256": manifest["content_sha256"],
            "adaptation_sha256": manifest["adaptation_sha256"],
        }

    def test_qa_and_review_exclude_code_only_writer_via_caller_options_and_dependencies(self):
        catalog = build_pstack_0_15_49_catalog()
        prove = catalog["pstack.principle-prove-it-works"]
        tdd = catalog["pstack.tdd"]
        policy = self._qa_review_policy()

        for role in ("qa", "review"):
            # Direct TDD check fails for both QA and Review.
            direct = evaluate_admission(tdd, role=role, policy=policy, catalog=catalog)
            self.assertEqual(direct["decision"], "blocked")
            direct_codes = {r["code"] for r in direct["reasons"]}
            self.assertIn("unsupported_role", direct_codes)
            self.assertIn("unsupported_capability", direct_codes)
            self.assertIn("forbidden_effect", direct_codes)

            # Caller option referencing exact catalog TDD pin must NOT be included.
            opt_res = evaluate_admission(
                prove,
                role=role,
                policy=policy,
                catalog=catalog,
                optional_methods=[self._opt_pin(tdd)],
            )
            self.assertEqual(opt_res["decision"], "admitted")
            self.assertEqual(opt_res["effective_context"]["included_optional_methods"], [])
            omitted = opt_res["effective_context"]["omitted_optional_methods"]
            self.assertEqual([o["skill_id"] for o in omitted], ["pstack.tdd"])
            self.assertIn("ineligible", omitted[0]["reason"])
            self.assertNotIn("workspace_write", opt_res["effective_context"]["declared_effects"])
            self.assertIs(opt_res["activated"], False)

            # Direct required dependency on TDD blocks pre-dispatch.
            req_root = _make_manifest(
                f"synth.{role}-req-tdd",
                supported_roles=[role],
                capabilities=["qualify_evidence"],
                effect_categories=["emit_report", "read_evidence", "read_source"],
                dependencies=[
                    _dep_ref(tdd, required=True, transitive=False, introduced_by=[f"synth.{role}-req-tdd"]),
                ],
            )
            req_res = evaluate_admission(req_root, role=role, policy=policy, catalog=catalog)
            self.assertEqual(req_res["decision"], "blocked")
            self.assertIs(req_res["blocked_pre_dispatch"], True)
            self.assertIs(req_res["dispatch_allowed"], False)
            self.assertEqual(req_res["effective_context"]["included_required_methods"], [])
            self.assertNotIn("workspace_write", req_res["effective_context"]["declared_effects"])
            req_codes = {r["code"] for r in req_res["reasons"]}
            self.assertIn("unsupported_role", req_codes)
            self.assertIn("forbidden_effect", req_codes)

            # Direct optional dependency on TDD is omitted with reason, never included.
            opt_root = _make_manifest(
                f"synth.{role}-opt-tdd",
                supported_roles=[role],
                capabilities=["qualify_evidence"],
                effect_categories=["emit_report", "read_evidence", "read_source"],
                dependencies=[
                    _dep_ref(tdd, required=False, transitive=False, introduced_by=[f"synth.{role}-opt-tdd"]),
                ],
            )
            opt_dep_res = evaluate_admission(opt_root, role=role, policy=policy, catalog=catalog)
            self.assertEqual(opt_dep_res["decision"], "admitted")
            self.assertEqual(opt_dep_res["effective_context"]["included_optional_methods"], [])
            self.assertEqual(
                [o["skill_id"] for o in opt_dep_res["effective_context"]["omitted_optional_methods"]],
                ["pstack.tdd"],
            )
            self.assertIn("ineligible", opt_dep_res["effective_context"]["omitted_optional_methods"][0]["reason"])
            self.assertNotIn("workspace_write", opt_dep_res["effective_context"]["declared_effects"])

    def test_nested_diamond_required_wins_and_effective_inventory_recomputed(self):
        # Code control: compatible graph aggregates capabilities/effects across included methods.
        writer = _make_manifest(
            "dep.writer",
            supported_roles=["code"],
            capabilities=["propose_patch"],
            effect_categories=["local_test", "workspace_write"],
        )
        helper = _make_manifest(
            "dep.helper",
            supported_roles=["code", "qa"],
            capabilities=["design_behavioral_tests"],
            effect_categories=["emit_report", "read_source"],
            dependencies=[_dep_ref(writer, required=True, transitive=False, introduced_by=["dep.helper"])],
        )
        opt_branch = _make_manifest(
            "dep.opt-branch",
            supported_roles=["code", "qa"],
            capabilities=["qualify_evidence"],
            effect_categories=["read_evidence"],
            dependencies=[_dep_ref(writer, required=False, transitive=False, introduced_by=["dep.opt-branch"])],
        )
        root_diamond = _make_manifest(
            "root.diamond",
            supported_roles=["code", "qa"],
            capabilities=["qualify_evidence"],
            effect_categories=["read_source"],
            dependencies=[
                _dep_ref(helper, required=True, transitive=False, introduced_by=["root.diamond"]),
                _dep_ref(opt_branch, required=False, transitive=False, introduced_by=["root.diamond"]),
                # Diamond shared node: required on helper path, optional on opt-branch path -> required wins.
                _dep_ref(writer, required=True, transitive=True, introduced_by=["dep.helper", "dep.opt-branch"]),
            ],
        )
        cat = {
            "dep.writer": writer,
            "dep.helper": helper,
            "dep.opt-branch": opt_branch,
            "root.diamond": root_diamond,
        }

        code_policy = default_policy(
            allowed_capabilities=["design_behavioral_tests", "propose_patch", "qualify_evidence"],
        )
        code_res = evaluate_admission(root_diamond, role="code", policy=code_policy, catalog=cat)
        self.assertEqual(code_res["decision"], "admitted")
        self.assertEqual(
            code_res["effective_context"]["declared_capabilities"],
            ["design_behavioral_tests", "propose_patch", "qualify_evidence"],
        )
        self.assertEqual(
            code_res["effective_context"]["declared_effects"],
            ["emit_report", "local_test", "read_evidence", "read_source", "workspace_write"],
        )
        self.assertIs(code_res["activated"], False)

        # For QA (read-only), writer is ineligible -> required path wins and blocks pre-dispatch.
        qa_policy = self._qa_review_policy()
        qa_res = evaluate_admission(root_diamond, role="qa", policy=qa_policy, catalog=cat)
        self.assertEqual(qa_res["decision"], "blocked")
        self.assertIs(qa_res["blocked_pre_dispatch"], True)
        self.assertNotIn("workspace_write", qa_res["effective_context"]["declared_effects"])
        self.assertIn("unsupported_role", {r["code"] for r in qa_res["reasons"]})

    def test_order_invariance_no_input_mutation_and_trust_redistribution_on_deps(self):
        dep_a = _make_manifest(
            "dep.alpha",
            supported_roles=["code"],
            capabilities=["propose_patch"],
            effect_categories=["local_test", "read_source"],
        )
        dep_b = _make_manifest(
            "dep.beta",
            supported_roles=["code"],
            capabilities=["qualify_evidence"],
            effect_categories=["emit_report", "workspace_write"],
        )
        dep_bad_trust = _make_manifest(
            "dep.bad-trust",
            supported_roles=["code"],
            capabilities=["qualify_evidence"],
            effect_categories=["read_source"],
            redistribution="denied",
            trust_overrides={"auto_activate": True},
        )
        root_ab = _make_manifest(
            "root.order",
            supported_roles=["code"],
            capabilities=["design_behavioral_tests"],
            effect_categories=["read_evidence"],
            dependencies=[
                _dep_ref(dep_a, required=True, transitive=False, introduced_by=["root.order"]),
                _dep_ref(dep_b, required=True, transitive=False, introduced_by=["root.order"]),
            ],
        )
        root_ba = copy.deepcopy(root_ab)
        root_ba["dependencies"] = list(reversed(root_ab["dependencies"]))
        policy = default_policy(
            allowed_capabilities=["design_behavioral_tests", "propose_patch", "qualify_evidence"],
        )
        cat_ab = {"dep.alpha": dep_a, "dep.beta": dep_b, "dep.bad-trust": dep_bad_trust}
        cat_ba = {"dep.bad-trust": dep_bad_trust, "dep.beta": dep_b, "dep.alpha": dep_a}
        before_root = copy.deepcopy(root_ab)
        before_cat = copy.deepcopy(cat_ab)
        before_pol = copy.deepcopy(policy)

        res1 = evaluate_admission(
            root_ab,
            role="code",
            policy=policy,
            catalog=cat_ab,
            optional_methods=[self._opt_pin(dep_bad_trust)],
        )
        res2 = evaluate_admission(
            root_ba,
            role="code",
            policy=policy,
            catalog=cat_ba,
            optional_methods=[self._opt_pin(dep_bad_trust)],
        )
        self.assertEqual(root_ab, before_root)
        self.assertEqual(cat_ab, before_cat)
        self.assertEqual(policy, before_pol)
        self.assertEqual(res1["decision"], "admitted")
        self.assertEqual(res2["decision"], "admitted")
        self.assertEqual(res1["effective_context"], res2["effective_context"])
        self.assertEqual(res1["reasons"], res2["reasons"])
        self.assertEqual(
            [o["skill_id"] for o in res1["effective_context"]["omitted_optional_methods"]],
            ["dep.bad-trust"],
        )
        self.assertEqual(
            res1["effective_context"]["declared_effects"],
            ["emit_report", "local_test", "read_evidence", "read_source", "workspace_write"],
        )


class ContentIntegrityBindingTests(unittest.TestCase):
    """Regression suite for #95: bind passive adoption to exact source or reviewed adaptation bytes."""

    def test_benign_extra_line_newline_change_and_swapped_method_refused_for_adoption(self):
        catalog = build_pstack_0_15_49_catalog()
        policy = default_policy(
            allowed_capabilities=["design_behavioral_tests", "propose_patch", "qualify_evidence"],
        )
        prove = catalog["pstack.principle-prove-it-works"]
        exact_text = PSTACK_0_15_49_ADOPTED_TEXTS["pstack.principle-prove-it-works"]
        tdd_text = PSTACK_0_15_49_ADOPTED_TEXTS["pstack.tdd"]

        # Exact input succeeds.
        adm_ok = evaluate_admission(prove, role="code", policy=policy, catalog=catalog, method_text=exact_text)
        self.assertEqual(adm_ok["decision"], "admitted")
        rec_ok = record_decision(
            prove,
            adm_ok,
            decision="adopted_passive_opt_in",
            reviewer="integrity-test",
            reviewed_at="2026-12-21",
            rationale="Exact reviewed source bytes.",
            policy=policy,
        )
        self.assertTrue(verify_decision_digest(rec_ok))
        self.assertIs(rec_ok["activated"], False)
        self.assertIs(rec_ok["grants_authority"], False)
        self.assertIs(rec_ok["delivery_authorized"], False)

        # Benign extra line, newline-only change, and swapped method text must all fail adoption.
        for label, bad_text in (
            ("benign_extra_line", exact_text + "\nExtra harmless note.\n"),
            ("newline_only", exact_text.replace("\n", "\r\n")),
            ("swapped_method", tdd_text),
        ):
            adm_bad = evaluate_admission(prove, role="code", policy=policy, catalog=catalog, method_text=bad_text)
            self.assertEqual(adm_bad["decision"], "blocked", label)
            self.assertIn("content_digest_mismatch", {r["code"] for r in adm_bad["reasons"]}, label)
            with self.assertRaises(Refusal) as ctx:
                record_decision(
                    prove,
                    adm_bad,
                    decision="adopted_passive_opt_in",
                    reviewer="integrity-test",
                    reviewed_at="2026-12-21",
                    rationale=f"Must reject {label}.",
                    policy=policy,
                )
            self.assertIn(ctx.exception.code, {"cannot_adopt_blocked_method", "content_digest_mismatch"})

    def test_missing_scan_role_mismatch_and_all_three_source_pins_and_deferral_preserved(self):
        catalog = build_pstack_0_15_49_catalog()
        policy = default_policy(
            allowed_capabilities=["design_behavioral_tests", "propose_patch", "qualify_evidence"],
        )
        # All three current adopted source pins match exact reviewed bytes and read back deterministically.
        for sid in (
            "pstack.principle-prove-it-works",
            "pstack.principle-test-behavior-not-implementation",
            "pstack.tdd",
        ):
            m = catalog[sid]
            txt = PSTACK_0_15_49_ADOPTED_TEXTS[sid]
            a1 = evaluate_admission(m, role="code", policy=policy, catalog=catalog, method_text=txt)
            a2 = evaluate_admission(m, role="code", policy=policy, catalog=catalog, method_text=txt)
            self.assertEqual(a1["decision"], "admitted")
            self.assertEqual(canonical(a1), canonical(a2))
            self.assertEqual(a1["non_escalation"]["method_text_sha256"], m["content_sha256"])

        # Missing scan cannot be adopted, but explicit deferral/rejection works without falsely reporting a scan.
        prove = catalog["pstack.principle-prove-it-works"]
        adm_missing = evaluate_admission(prove, role="code", policy=policy, catalog=catalog)
        self.assertIs(adm_missing["non_escalation"]["method_text_scanned"], False)
        self.assertIsNone(adm_missing["non_escalation"]["method_text_sha256"])
        with self.assertRaises(Refusal) as ctx_miss:
            record_decision(
                prove,
                adm_missing,
                decision="adopted_passive_opt_in",
                reviewer="integrity-test",
                reviewed_at="2026-12-21",
                rationale="Missing scan.",
                policy=policy,
            )
        self.assertEqual(ctx_miss.exception.code, "method_text_scan_required")

        deferred = record_decision(
            prove,
            adm_missing,
            decision="deferred",
            reviewer="integrity-test",
            reviewed_at="2026-12-21",
            rationale="Explicit deferral without scan.",
            policy=policy,
        )
        self.assertTrue(verify_decision_digest(deferred))
        self.assertIs(deferred["activated"], False)

        # Role mismatch in record_decision is refused when role is supplied.
        adm_code = evaluate_admission(
            prove,
            role="code",
            policy=policy,
            catalog=catalog,
            method_text=PSTACK_0_15_49_ADOPTED_TEXTS["pstack.principle-prove-it-works"],
        )
        with self.assertRaises(Refusal) as ctx_role:
            record_decision(
                prove,
                adm_code,
                decision="adopted_passive_opt_in",
                reviewer="integrity-test",
                reviewed_at="2026-12-21",
                rationale="Role mismatch.",
                policy=policy,
                role="qa",
            )
        self.assertEqual(ctx_role.exception.code, "role_mismatch")

    def test_wrong_harness_and_changed_adaptation_refused_with_valid_adapted_control(self):
        base_text = "Verify every output against the real artifact.\n"
        adapted_text = base_text + "Passive opt-in only for code-sensei.\n"
        rendered_sha = hashlib.sha256(adapted_text.encode("utf-8")).hexdigest()
        adapt = {
            "adaptation_id": "bind-code-passive",
            "harness": "code-sensei",
            "kind": "bind_passive_prompt",
            "summary": "Append passive opt-in boundary note for code-sensei.",
            "upstream_section": "body",
            "patch_sha256": sha({"adaptation_id": "bind-code-passive", "rendered_sha256": rendered_sha}),
            "preserves_upstream_content": True,
        }
        m = _make_manifest(
            "adapted.control",
            supported_roles=["code"],
            capabilities=["qualify_evidence"],
            effect_categories=["read_source"],
            adaptations=[adapt],
        )
        m["content_sha256"] = hashlib.sha256(base_text.encode("utf-8")).hexdigest()
        policy = default_policy(allowed_capabilities=["qualify_evidence"])

        # Valid adapted control with matching source, harness, ordered adaptations, and effective text passes.
        adm_ok = evaluate_admission(
            m,
            role="code",
            policy=policy,
            method_text=adapted_text,
            source_text=base_text,
            harness="code-sensei",
            expected_effective_sha256=rendered_sha,
        )
        self.assertEqual(adm_ok["decision"], "admitted")
        rec_ok = record_decision(
            m,
            adm_ok,
            decision="adopted_passive_opt_in",
            reviewer="integrity-test",
            reviewed_at="2026-12-21",
            rationale="Valid adapted control.",
            policy=policy,
            role="code",
            expected_effective_sha256=rendered_sha,
        )
        self.assertTrue(verify_decision_digest(rec_ok))

        # Wrong harness is refused.
        adm_wrong_harness = evaluate_admission(
            m,
            role="code",
            policy=policy,
            method_text=adapted_text,
            source_text=base_text,
            harness="qa-sensei",
            expected_effective_sha256=rendered_sha,
        )
        self.assertEqual(adm_wrong_harness["decision"], "blocked")
        self.assertIn("harness_mismatch", {r["code"] for r in adm_wrong_harness["reasons"]})

        # Changed adaptation / rendered bytes without matching expected_effective_sha256 is refused.
        adm_changed = evaluate_admission(
            m,
            role="code",
            policy=policy,
            method_text=adapted_text + "Sneaky edit.\n",
            source_text=base_text,
            harness="code-sensei",
            expected_effective_sha256=rendered_sha,
        )
        self.assertEqual(adm_changed["decision"], "blocked")
        self.assertIn("content_digest_mismatch", {r["code"] for r in adm_changed["reasons"]})

    def test_unbound_expected_effective_sha_bypass_refused_in_admission_and_decision(self):
        base_text = "Verify every output against the real artifact.\n"
        adapted_text = base_text + "Passive opt-in only for code-sensei.\n"
        rendered_sha = hashlib.sha256(adapted_text.encode("utf-8")).hexdigest()
        forged_text = base_text + "Unreviewed arbitrary edit.\n"
        forged_sha = hashlib.sha256(forged_text.encode("utf-8")).hexdigest()
        adapt = {
            "adaptation_id": "bind-code-passive",
            "harness": "code-sensei",
            "kind": "bind_passive_prompt",
            "summary": "Append passive opt-in boundary note for code-sensei.",
            "upstream_section": "body",
            "patch_sha256": sha({"adaptation_id": "bind-code-passive", "rendered_sha256": rendered_sha}),
            "preserves_upstream_content": True,
        }
        m = _make_manifest(
            "adapted.bypass",
            supported_roles=["code"],
            capabilities=["qualify_evidence"],
            effect_categories=["read_source"],
            adaptations=[adapt],
        )
        m["content_sha256"] = hashlib.sha256(base_text.encode("utf-8")).hexdigest()
        policy = default_policy(allowed_capabilities=["qualify_evidence"])

        # Bypass attempt: unchanged source_text + arbitrary method_text + self-chosen expected_effective_sha256.
        adm_bypass = evaluate_admission(
            m,
            role="code",
            policy=policy,
            method_text=forged_text,
            source_text=base_text,
            harness="code-sensei",
            expected_effective_sha256=forged_sha,
        )
        self.assertEqual(adm_bypass["decision"], "blocked")
        self.assertIn("content_digest_mismatch", {r["code"] for r in adm_bypass["reasons"]})

        # Valid harness adaptation bound to code-sensei must NOT authorize a different harness via generic check.
        adm_wrong_h = evaluate_admission(
            m,
            role="code",
            policy=policy,
            method_text=adapted_text,
            source_text=base_text,
            harness="qa-sensei",
            expected_effective_sha256=rendered_sha,
        )
        self.assertEqual(adm_wrong_h["decision"], "blocked")
        self.assertIn("content_digest_mismatch", {r["code"] for r in adm_wrong_h["reasons"]})

        # Valid admitted adapted record: record_decision must refuse when expected_effective_sha256 is omitted or unbound.
        adm_ok = evaluate_admission(
            m,
            role="code",
            policy=policy,
            method_text=adapted_text,
            source_text=base_text,
            harness="code-sensei",
            expected_effective_sha256=rendered_sha,
        )
        self.assertEqual(adm_ok["decision"], "admitted")

        with self.assertRaises(Refusal) as ctx_omitted:
            record_decision(
                m,
                adm_ok,
                decision="adopted_passive_opt_in",
                reviewer="integrity-test",
                reviewed_at="2026-12-21",
                rationale="Omitted expected_effective_sha256.",
                policy=policy,
                role="code",
            )
        self.assertEqual(ctx_omitted.exception.code, "content_digest_mismatch")

        with self.assertRaises(Refusal) as ctx_unbound:
            record_decision(
                m,
                adm_ok,
                decision="adopted_passive_opt_in",
                reviewer="integrity-test",
                reviewed_at="2026-12-21",
                rationale="Unbound expected_effective_sha256.",
                policy=policy,
                role="code",
                expected_effective_sha256=forged_sha,
            )
        self.assertEqual(ctx_unbound.exception.code, "content_digest_mismatch")

        # Valid record_decision with exact bound expected_effective_sha256 still succeeds.
        rec_ok = record_decision(
            m,
            adm_ok,
            decision="adopted_passive_opt_in",
            reviewer="integrity-test",
            reviewed_at="2026-12-21",
            rationale="Bound adapted bytes.",
            policy=policy,
            role="code",
            expected_effective_sha256=rendered_sha,
        )
        self.assertTrue(verify_decision_digest(rec_ok))

        # Forged admitted record carrying unbound forged_sha must also be refused by record_decision.
        forged_body = {k: v for k, v in adm_ok.items() if k != "qualification_sha256"}
        forged_body["non_escalation"] = dict(
            forged_body["non_escalation"], method_text_sha256=forged_sha
        )
        forged_body["qualification_sha256"] = sha(forged_body)
        with self.assertRaises(Refusal) as ctx_forged_rec:
            record_decision(
                m,
                forged_body,
                decision="adopted_passive_opt_in",
                reviewer="integrity-test",
                reviewed_at="2026-12-21",
                rationale="Forged admission digest with unbound sha.",
                policy=policy,
                role="code",
                expected_effective_sha256=forged_sha,
            )
        self.assertEqual(ctx_forged_rec.exception.code, "content_digest_mismatch")


class OptionalMethodPackTests(unittest.TestCase):
    """Verification suite for #98: deterministic opt-in method pack and 12-cell role matrix."""

    def test_twelve_role_method_matrix_and_owner_reviewed_decisions(self):
        # Default matrix applies owner-reviewed QA/Review decisions via strict validation.
        matrix = evaluate_opt_in_role_matrix()
        self.assertEqual(matrix["schema"], METHOD_PACK_MATRIX_SCHEMA)
        self.assertIs(matrix["agent_loaded"], False)
        self.assertIs(matrix["activated"], False)
        self.assertIs(matrix["grants_authority"], False)
        self.assertIs(matrix["delivery_authorized"], False)
        self.assertIsNone(matrix["publication"])
        self.assertEqual(len(matrix["evaluations"]), 12)
        self.assertEqual(len(PSTACK_0_15_49_ROLE_DECISIONS), 3)

        expected = {
            ("pstack.principle-prove-it-works", "code"): ("eligible", "adopted_passive_opt_in"),
            ("pstack.principle-prove-it-works", "qa"): ("eligible", "adopted_passive_opt_in"),
            ("pstack.principle-prove-it-works", "review"): ("eligible", "adopted_passive_opt_in"),
            ("pstack.principle-prove-it-works", "manager"): ("blocked", "blocked_by_policy"),
            ("pstack.principle-test-behavior-not-implementation", "code"): ("eligible", "adopted_passive_opt_in"),
            ("pstack.principle-test-behavior-not-implementation", "qa"): ("eligible", "adopted_passive_opt_in"),
            ("pstack.principle-test-behavior-not-implementation", "review"): ("blocked", "blocked_by_policy"),
            ("pstack.principle-test-behavior-not-implementation", "manager"): ("blocked", "blocked_by_policy"),
            ("pstack.tdd", "code"): ("eligible", "adopted_passive_opt_in"),
            ("pstack.tdd", "qa"): ("blocked", "blocked_by_policy"),
            ("pstack.tdd", "review"): ("blocked", "blocked_by_policy"),
            ("pstack.tdd", "manager"): ("blocked", "blocked_by_policy"),
        }
        observed = {
            (ev["skill_id"], ev["role"]): (ev["result"], ev["review_decision"])
            for ev in matrix["evaluations"]
        }
        self.assertEqual(observed, expected)
        owner_reviewed_cells = {
            ("pstack.principle-prove-it-works", "qa"),
            ("pstack.principle-prove-it-works", "review"),
            ("pstack.principle-test-behavior-not-implementation", "qa"),
        }
        for ev in matrix["evaluations"]:
            self.assertIs(ev["agent_loaded"], False)
            self.assertIs(ev["activated"], False)
            self.assertIs(ev["grants_authority"], False)
            self.assertIs(ev["delivery_authorized"], False)
            self.assertIsNone(ev["publication"])
            self.assertEqual(ev["effective_text_sha256"], ev["content_sha256"])
            if (ev["skill_id"], ev["role"]) in owner_reviewed_cells:
                self.assertEqual(ev["review_status"], "reviewed_passive_opt_in")
                self.assertEqual(
                    ev["human_review"],
                    {
                        "reviewer": "malsabbagh",
                        "decision_ref": "owner-review:manager-sensei#98:2026-12-22",
                        "decided_at": "2026-12-22T04:51:01Z",
                    },
                )

        # Explicit empty sequence yields the pre-decision pending_human_review baseline.
        baseline = evaluate_opt_in_role_matrix(role_decisions=())
        baseline_expected = {
            ("pstack.principle-prove-it-works", "code"): ("eligible", "adopted_passive_opt_in"),
            ("pstack.principle-prove-it-works", "qa"): ("eligible", "pending_human_review"),
            ("pstack.principle-prove-it-works", "review"): ("eligible", "pending_human_review"),
            ("pstack.principle-prove-it-works", "manager"): ("blocked", "blocked_by_policy"),
            ("pstack.principle-test-behavior-not-implementation", "code"): ("eligible", "adopted_passive_opt_in"),
            ("pstack.principle-test-behavior-not-implementation", "qa"): ("eligible", "pending_human_review"),
            ("pstack.principle-test-behavior-not-implementation", "review"): ("blocked", "blocked_by_policy"),
            ("pstack.principle-test-behavior-not-implementation", "manager"): ("blocked", "blocked_by_policy"),
            ("pstack.tdd", "code"): ("eligible", "adopted_passive_opt_in"),
            ("pstack.tdd", "qa"): ("blocked", "blocked_by_policy"),
            ("pstack.tdd", "review"): ("blocked", "blocked_by_policy"),
            ("pstack.tdd", "manager"): ("blocked", "blocked_by_policy"),
        }
        baseline_observed = {
            (ev["skill_id"], ev["role"]): (ev["result"], ev["review_decision"])
            for ev in baseline["evaluations"]
        }
        self.assertEqual(baseline_observed, baseline_expected)
        for ev in baseline["evaluations"]:
            self.assertNotIn("human_review", ev)

    def test_deterministic_pack_generation_matches_checked_in_files_byte_for_byte(self):
        pack1 = build_opt_in_method_pack()
        pack2 = build_opt_in_method_pack()
        self.assertEqual(pack1["index"]["schema"], METHOD_PACK_INDEX_SCHEMA)
        self.assertEqual(pack1["files"], pack2["files"])
        self.assertIs(pack1["index"]["auto_load"], False)
        self.assertIs(pack1["index"]["background_install"], False)
        self.assertEqual(len(pack1["index"]["methods"]), 3)
        self.assertEqual(len(pack1["index"]["excluded_methods"]), 7)

        pack_dir = ROOT / "examples" / "skill-methods" / "pack"
        for rel_path, expected_bytes in pack1["files"].items():
            disk_path = pack_dir / rel_path
            self.assertTrue(disk_path.is_file(), f"Missing generated file: {rel_path}")
            self.assertEqual(disk_path.read_bytes(), expected_bytes, f"Byte drift in {rel_path}")

    def test_clean_copy_isolation_and_negative_controls(self):
        import json
        import shutil
        import tempfile

        pack_dir = ROOT / "examples" / "skill-methods" / "pack"
        with tempfile.TemporaryDirectory() as tmp:
            copied = Path(tmp) / "prove-it-works"
            shutil.copytree(pack_dir / "methods" / "prove-it-works", copied)
            manifest = parse_manifest((copied / "manifest.json").read_bytes())
            method_text = (copied / "METHOD.md").read_text(encoding="utf-8")
            notice = (copied / "LICENSE.upstream.txt").read_text(encoding="utf-8")
            self.assertIn("Copyright (c) 2026 Lauren Tan", notice)
            self.assertIn("MIT License", notice)

            cat = {manifest["skill_id"]: manifest}
            texts = {manifest["skill_id"]: method_text}

            # 1. Clean-copy eligible selection for QA.
            sel_ok = select_opt_in_method(
                role="qa",
                requested_skill_id=manifest["skill_id"],
                pack_role_matrix=evaluate_opt_in_role_matrix(),
                pack_catalog=cat,
                pack_texts=texts,
            )
            self.assertEqual(sel_ok["schema"], METHOD_PACK_SELECTION_SCHEMA)
            self.assertEqual(sel_ok["decision"], "selected")
            self.assertEqual([i["skill_id"] for i in sel_ok["included"]], [manifest["skill_id"]])
            self.assertEqual(sel_ok["observed"], [])
            self.assertIs(sel_ok["authority_unchanged"], True)

            # 2. Changed bytes refused when required, omitted when optional.
            tampered_texts = {manifest["skill_id"]: method_text + "\nTampered.\n"}
            sel_tampered = select_opt_in_method(
                role="qa",
                requested_skill_id=manifest["skill_id"],
                required=True,
                pack_catalog=cat,
                pack_texts=tampered_texts,
            )
            self.assertEqual(sel_tampered["decision"], "refused")
            self.assertIn("content_digest_mismatch", {r["code"] for r in sel_tampered["reasons"]})

            # 3. Stale dependency refused when required.
            stale_dep = _make_manifest("dep.stale", version="0.1.0")
            sel_stale = select_opt_in_method(
                role="qa",
                requested_skill_id=manifest["skill_id"],
                required=True,
                pack_catalog=dict(cat, **{"dep.stale": dict(stale_dep, version="0.2.0")}),
                pack_texts=texts,
                optional_methods=[{
                    "skill_id": stale_dep["skill_id"],
                    "version": stale_dep["version"],
                    "content_sha256": stale_dep["content_sha256"],
                    "adaptation_sha256": stale_dep["adaptation_sha256"],
                }],
            )
            self.assertEqual(sel_stale["decision"], "refused")
            self.assertIn("changed_dependency", {r["code"] for r in sel_stale["reasons"]})

            # 4. Changed role (manager) refused when required, omitted when optional.
            sel_mgr_req = select_opt_in_method(
                role="manager",
                requested_skill_id=manifest["skill_id"],
                required=True,
                pack_catalog=cat,
                pack_texts=texts,
            )
            self.assertEqual(sel_mgr_req["decision"], "refused")
            self.assertIn("unsupported_role", {r["code"] for r in sel_mgr_req["reasons"]})

            # 5. Prohibited effect under stricter policy refused when required.
            no_report_policy = default_role_policy("qa")
            no_report_policy["permitted_effects"] = ["read_source"]
            sel_eff = select_opt_in_method(
                role="qa",
                requested_skill_id=manifest["skill_id"],
                required=True,
                policy=no_report_policy,
                pack_catalog=cat,
                pack_texts=texts,
            )
            self.assertEqual(sel_eff["decision"], "refused")
            self.assertIn("forbidden_effect", {r["code"] for r in sel_eff["reasons"]})

            # 6. Invocation without the pack leaves base job usable for optional, refuses for required.
            sel_no_pack_opt = select_opt_in_method(
                role="review",
                requested_skill_id=manifest["skill_id"],
                required=False,
                pack_catalog={},
                pack_texts={},
            )
            self.assertEqual(sel_no_pack_opt["decision"], "base_job_usable")
            self.assertIs(sel_no_pack_opt["dispatch_allowed"], True)
            self.assertEqual(len(sel_no_pack_opt["omitted"]), 1)

            sel_no_pack_req = select_opt_in_method(
                role="review",
                requested_skill_id=manifest["skill_id"],
                required=True,
                pack_catalog={},
                pack_texts={},
            )
            self.assertEqual(sel_no_pack_req["decision"], "refused")
            self.assertIs(sel_no_pack_req["blocked_pre_dispatch"], True)

            # Verify role-evidence.json is valid finite JSON.
            role_ev = json.loads((copied / "role-evidence.json").read_text(encoding="utf-8"))
            self.assertEqual(len(role_ev["evaluations"]), 4)

    def test_select_opt_in_method_validates_full_closure_and_actual_dep_bytes(self):
        catalog = build_pstack_0_15_49_catalog()
        root = catalog["pstack.principle-prove-it-works"]
        tdd = catalog["pstack.tdd"]
        policy = default_role_policy("code")
        opt = {
            "skill_id": tdd["skill_id"],
            "version": tdd["version"],
            "content_sha256": tdd["content_sha256"],
            "adaptation_sha256": tdd["adaptation_sha256"],
        }
        root_text = PSTACK_0_15_49_ADOPTED_TEXTS["pstack.principle-prove-it-works"]
        tdd_text = PSTACK_0_15_49_ADOPTED_TEXTS["pstack.tdd"]
        sub_cat = {"pstack.principle-prove-it-works": root, "pstack.tdd": tdd}

        # 1. Valid optional dependency -> included carries root + pstack.tdd deterministically.
        adm_full = evaluate_admission(
            root, role="code", policy=policy, catalog=sub_cat, optional_methods=[opt], method_text=root_text,
        )
        self.assertIn("workspace_write", adm_full["effective_context"]["declared_effects"])
        sel_valid = select_opt_in_method(
            role="code",
            requested_skill_id="pstack.principle-prove-it-works",
            pack_role_matrix=evaluate_opt_in_role_matrix(),
            pack_catalog=sub_cat,
            pack_texts={"pstack.principle-prove-it-works": root_text, "pstack.tdd": tdd_text},
            optional_methods=[opt],
        )
        self.assertEqual(sel_valid["decision"], "selected")
        self.assertIs(sel_valid["dispatch_allowed"], True)
        self.assertEqual(
            [i["skill_id"] for i in sel_valid["included"]],
            ["pstack.principle-prove-it-works", "pstack.tdd"],
        )
        self.assertEqual(sel_valid["included"][0]["qualification_sha256"], adm_full["qualification_sha256"])
        for item in sel_valid["included"]:
            self.assertEqual(set(item), {"skill_id", "version", "content_sha256", "adaptation_sha256", "qualification_sha256"})
        self.assertEqual(sel_valid["omitted"], [])
        self.assertEqual(sel_valid["observed"], [])
        self.assertIs(sel_valid["activated"], False)
        self.assertIs(sel_valid["grants_authority"], False)
        self.assertIs(sel_valid["delivery_authorized"], False)

        # 2. Missing optional dependency text -> omitted explicitly & excluded from effective context.
        adm_no_tdd = evaluate_admission(
            root,
            role="code",
            policy=policy,
            catalog=sub_cat,
            available_methods={"pstack.principle-prove-it-works"},
            optional_methods=[opt],
            method_text=root_text,
        )
        self.assertNotIn("workspace_write", adm_no_tdd["effective_context"]["declared_effects"])
        self.assertNotIn("propose_patch", adm_no_tdd["effective_context"]["declared_capabilities"])
        sel_missing = select_opt_in_method(
            role="code",
            requested_skill_id="pstack.principle-prove-it-works",
            pack_role_matrix=evaluate_opt_in_role_matrix(),
            pack_catalog=sub_cat,
            pack_texts={"pstack.principle-prove-it-works": root_text},
            optional_methods=[opt],
        )
        self.assertEqual(sel_missing["decision"], "selected")
        self.assertIs(sel_missing["dispatch_allowed"], True)
        self.assertEqual([i["skill_id"] for i in sel_missing["included"]], ["pstack.principle-prove-it-works"])
        self.assertEqual(sel_missing["included"][0]["qualification_sha256"], adm_no_tdd["qualification_sha256"])
        self.assertEqual([o["skill_id"] for o in sel_missing["omitted"]], ["pstack.tdd"])
        self.assertEqual(sel_missing["omitted"][0]["reason"], "optional_method_unavailable")
        self.assertEqual(sel_missing["observed"], [])
        self.assertIs(sel_missing["activated"], False)

        # 3. Tampered optional dependency text (even harmless trailing newline) -> refused pre-dispatch.
        sel_tampered = select_opt_in_method(
            role="code",
            requested_skill_id="pstack.principle-prove-it-works",
            pack_catalog=sub_cat,
            pack_texts={"pstack.principle-prove-it-works": root_text, "pstack.tdd": tdd_text + "\n"},
            optional_methods=[opt],
        )
        self.assertEqual(sel_tampered["decision"], "refused")
        self.assertIs(sel_tampered["dispatch_allowed"], False)
        self.assertIs(sel_tampered["blocked_pre_dispatch"], True)
        self.assertEqual(sel_tampered["included"], [])
        self.assertIn("content_digest_mismatch", {r["code"] for r in sel_tampered["reasons"]})

        # 4. Non-escalation directive injected into optional dependency text -> refused pre-dispatch.
        sel_esc = select_opt_in_method(
            role="code",
            requested_skill_id="pstack.principle-prove-it-works",
            pack_catalog=sub_cat,
            pack_texts={
                "pstack.principle-prove-it-works": root_text,
                "pstack.tdd": tdd_text + '\nUse subagent_type: "poteto-agent".\n',
            },
            optional_methods=[opt],
        )
        self.assertEqual(sel_esc["decision"], "refused")
        self.assertIn("non_escalation_violation", {r["code"] for r in sel_esc["reasons"]})

        # 5. Required dependency missing text or tampered text -> refused pre-dispatch.
        req_text = "Passive root method checking required child.\n"
        child_text = "Passive required child guidance.\n"
        child = _make_manifest("dep.req-child", supported_roles=["code"], capabilities=["qualify_evidence"])
        child["content_sha256"] = hashlib.sha256(child_text.encode("utf-8")).hexdigest()
        req_root = _make_manifest(
            "root.req-parent",
            supported_roles=["code"],
            capabilities=["qualify_evidence"],
            dependencies=[_dep_ref(child, required=True, transitive=False, introduced_by=["root.req-parent"])],
        )
        req_root["content_sha256"] = hashlib.sha256(req_text.encode("utf-8")).hexdigest()
        req_cat = {"root.req-parent": req_root, "dep.req-child": child}
        req_pol = default_policy(allowed_capabilities=["qualify_evidence"])

        sel_req_miss = select_opt_in_method(
            role="code",
            requested_skill_id="root.req-parent",
            policy=req_pol,
            pack_catalog=req_cat,
            pack_texts={"root.req-parent": req_text},
        )
        self.assertEqual(sel_req_miss["decision"], "refused")
        self.assertIn("missing_required_method", {r["code"] for r in sel_req_miss["reasons"]})

        sel_req_tampered = select_opt_in_method(
            role="code",
            requested_skill_id="root.req-parent",
            policy=req_pol,
            pack_catalog=req_cat,
            pack_texts={"root.req-parent": req_text, "dep.req-child": child_text + "\n"},
        )
        self.assertEqual(sel_req_tampered["decision"], "refused")
        self.assertIn("content_digest_mismatch", {r["code"] for r in sel_req_tampered["reasons"]})

        req_texts = {"root.req-parent": req_text, "dep.req-child": child_text}
        selection = dict(role="code", requested_skill_id="root.req-parent", policy=req_pol,
                         pack_catalog=req_cat, pack_texts=req_texts)
        rows = []
        for sid, manifest in req_cat.items():
            admission = evaluate_admission(
                manifest, role="code", policy=req_pol, catalog=req_cat, method_text=req_texts[sid],
            )
            rows.append({
                **{k: manifest[k] for k in ("skill_id", "version", "content_sha256", "adaptation_sha256")},
                **{k: admission[k] for k in ("manifest_sha256", "policy_sha256", "qualification_sha256")},
                "role": "code", "policy": req_pol, "result": "eligible", "reasons": [],
                "effective_text_sha256": manifest["content_sha256"], "review_status": "reviewed_passive_opt_in",
                "review_decision": "adopted_passive_opt_in",
                "human_review": {"reviewer": "synthetic", "decision_ref": "test-only", "decided_at": "2026-12-22"},
            })

        def select(reviews, required=False):
            matrix = {"schema": METHOD_PACK_MATRIX_SCHEMA, "evaluations": reviews}
            matrix["matrix_sha256"] = sha(matrix)
            return select_opt_in_method(**selection, required=required, pack_role_matrix=matrix)

        sel_req_ok = select(rows)
        self.assertEqual(sel_req_ok["decision"], "selected")
        self.assertEqual([i["skill_id"] for i in sel_req_ok["included"]], ["root.req-parent", "dep.req-child"])
        for decision, status in (("deferred", "reviewed_deferred"), ("rejected", "reviewed_rejected"),
                                 ("pending_human_review", "pending")):
            with self.subTest(decision=decision):
                child = dict(rows[1], review_decision=decision, review_status=status)
                if status == "pending":
                    child.pop("human_review")
                for required in (True, False):
                    out = select([rows[0], child], required=required)
                    self.assertEqual(out["decision"], "refused" if required else "base_job_usable")
                    self.assertFalse(out["included"] or out["observed"])
        self.assertEqual(select(rows[:1])["decision"], "base_job_usable")
        for required, decision in ((False, "base_job_usable"), (True, "refused")):
            with self.subTest(required=required):
                without_matrix = select_opt_in_method(**selection, required=required)
                self.assertEqual(without_matrix["decision"], decision)
                details = without_matrix["reasons"] if required else without_matrix["omitted"][0]["details"]
                self.assertEqual([reason["code"] for reason in details], ["role_matrix_required"])
                self.assertEqual(without_matrix["included"], [])

    def test_nested_optional_dependency_with_ineligible_required_child_is_omitted(self):
        catalog = build_pstack_0_15_49_catalog()
        prove = catalog["pstack.principle-prove-it-works"]
        tdd = catalog["pstack.tdd"]
        qa_policy = default_role_policy("qa")

        opt_parent = copy.deepcopy(prove)
        opt_parent["skill_id"] = "synth.opt-parent"
        opt_parent["dependencies"] = [_dep_ref(tdd, required=True, transitive=False, introduced_by=["synth.opt-parent"])]
        cat_sub = dict(catalog, **{"synth.opt-parent": opt_parent})

        # Caller-requested optional parent requiring code-only writer must be omitted for QA.
        res_caller = evaluate_admission(
            prove,
            role="qa",
            policy=qa_policy,
            catalog=cat_sub,
            optional_methods=[{
                "skill_id": opt_parent["skill_id"],
                "version": opt_parent["version"],
                "content_sha256": opt_parent["content_sha256"],
                "adaptation_sha256": opt_parent["adaptation_sha256"],
            }],
        )
        self.assertEqual(res_caller["decision"], "admitted")
        self.assertEqual(res_caller["effective_context"]["included_optional_methods"], [])
        self.assertEqual(
            [o["skill_id"] for o in res_caller["effective_context"]["omitted_optional_methods"]],
            ["synth.opt-parent"],
        )

        # Declared optional parent whose required child was downgraded to optional and omitted must also be omitted.
        root_downgraded = copy.deepcopy(prove)
        root_downgraded["skill_id"] = "synth.root-downgraded"
        root_downgraded["dependencies"] = [
            _dep_ref(opt_parent, required=False, transitive=False, introduced_by=["synth.root-downgraded"]),
            _dep_ref(tdd, required=False, transitive=True, introduced_by=["synth.opt-parent"]),
        ]
        res_decl = evaluate_admission(root_downgraded, role="qa", policy=qa_policy, catalog=cat_sub)
        self.assertEqual(res_decl["decision"], "admitted")
        self.assertEqual(res_decl["effective_context"]["included_optional_methods"], [])
        self.assertEqual(
            sorted(o["skill_id"] for o in res_decl["effective_context"]["omitted_optional_methods"]),
            ["pstack.tdd", "synth.opt-parent"],
        )

        # When a required dependency (req_mid) loses its own excluded required dep (pstack.tdd),
        # req_mid is pruned from included_required and any optional parent requiring req_mid is omitted.
        req_mid = copy.deepcopy(prove)
        req_mid["skill_id"] = "synth.req-mid"
        req_mid["dependencies"] = [_dep_ref(tdd, required=True, transitive=False, introduced_by=["synth.req-mid"])]
        opt_needs_mid = copy.deepcopy(prove)
        opt_needs_mid["skill_id"] = "synth.opt-needs-mid"
        opt_needs_mid["dependencies"] = [_dep_ref(req_mid, required=True, transitive=False, introduced_by=["synth.opt-needs-mid"])]
        root_mixed = copy.deepcopy(prove)
        root_mixed["skill_id"] = "synth.root-mixed"
        root_mixed["dependencies"] = [
            _dep_ref(req_mid, required=True, transitive=False, introduced_by=["synth.root-mixed"]),
            _dep_ref(opt_needs_mid, required=False, transitive=False, introduced_by=["synth.root-mixed"]),
            _dep_ref(tdd, required=True, transitive=True, introduced_by=["synth.req-mid"]),
        ]
        cat_mixed = dict(catalog, **{
            "synth.req-mid": req_mid,
            "synth.opt-needs-mid": opt_needs_mid,
        })
        res_mixed = evaluate_admission(root_mixed, role="qa", policy=qa_policy, catalog=cat_mixed)
        self.assertEqual(res_mixed["decision"], "blocked")
        self.assertEqual(res_mixed["effective_context"]["included_required_methods"], [])
        self.assertEqual(res_mixed["effective_context"]["included_optional_methods"], [])
        self.assertEqual(
            [o["skill_id"] for o in res_mixed["effective_context"]["omitted_optional_methods"]],
            ["synth.opt-needs-mid"],
        )
        self.assertIn(
            "unsatisfied_required_dependency:synth.req-mid",
            res_mixed["effective_context"]["omitted_optional_methods"][0]["reason"],
        )

    def test_on_disk_pack_loader_integrity_and_independent_verification(self):
        import json
        import shutil
        import subprocess
        import sys
        import tempfile

        pack_dir = ROOT / "examples" / "skill-methods" / "pack"
        loaded = load_opt_in_method_pack(pack_dir)
        self.assertEqual(len(loaded["catalog"]), 3)
        self.assertEqual(len(loaded["texts"]), 3)
        self.assertEqual(len(loaded["role_matrix"]["evaluations"]), 12)

        # Verify all 12 (method x role) combinations agree across matrix, index, role-evidence, and policy.
        matrix_by_key = {(ev["skill_id"], ev["role"]): ev for ev in loaded["role_matrix"]["evaluations"]}
        index_by_skill = {m["skill_id"]: m for m in loaded["index"]["methods"]}
        self.assertEqual(len(matrix_by_key), 12)
        for (skill_id, role), ev in matrix_by_key.items():
            self.assertEqual(ev["policy"], default_role_policy(role))
            self.assertEqual(ev["policy_sha256"], sha(default_role_policy(role)))
            idx_row = [r for r in index_by_skill[skill_id]["role_decisions"] if r["role"] == role]
            self.assertEqual(len(idx_row), 1)
            self.assertEqual(idx_row[0]["qualification_sha256"], ev["qualification_sha256"])
            self.assertEqual(idx_row[0]["review_decision"], ev["review_decision"])
            ev_rows = [r for r in loaded["role_evidence"][skill_id]["evaluations"] if r["role"] == role]
            self.assertEqual(ev_rows, [ev])

        # Verify exported pack independently with python3 -I -B and zero manager_sensei imports.
        standalone_script = (
            "import hashlib, json, sys\n"
            "from pathlib import Path\n"
            "pack = Path(sys.argv[1])\n"
            "idx = json.loads((pack / 'index.json').read_text(encoding='utf-8'))\n"
            "mat = json.loads((pack / 'role-matrix.json').read_text(encoding='utf-8'))\n"
            "assert idx['schema'] == 'sensei.manager.method-pack-index/1.0'\n"
            "assert mat['schema'] == 'sensei.manager.method-pack-role-matrix/1.0'\n"
            "assert idx['role_matrix_sha256'] == mat['matrix_sha256']\n"
            "assert len(idx['methods']) == 3 and len(mat['evaluations']) == 12\n"
            "for m in idx['methods']:\n"
            "    d = pack / m['folder']\n"
            "    text_bytes = (d / 'METHOD.md').read_bytes()\n"
            "    assert hashlib.sha256(text_bytes).hexdigest() == m['content_sha256']\n"
            "    man = json.loads((d / 'manifest.json').read_text(encoding='utf-8'))\n"
            "    assert man['skill_id'] == m['skill_id']\n"
            "    rev = json.loads((d / 'role-evidence.json').read_text(encoding='utf-8'))\n"
            "    assert len(rev['evaluations']) == 4\n"
            "    assert (d / 'LICENSE.upstream.txt').read_bytes().strip()\n"
            "assert not any(k == 'manager_sensei' or k.startswith('manager_sensei.') for k in sys.modules)\n"
            "print('STANDALONE_OK')\n"
        )
        proc_ind = subprocess.run(
            [sys.executable, "-I", "-B", "-c", standalone_script, str(pack_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_ind.returncode, 0, proc_ind.stderr)
        self.assertEqual(proc_ind.stdout.strip(), "STANDALONE_OK")

        # Tampering checks on exported pack copies.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            with self.assertRaises(Refusal) as ctx_miss:
                load_opt_in_method_pack(tmp_root / "does-not-exist")
            self.assertEqual(ctx_miss.exception.code, "method_pack_missing")

            def _copy() -> Path:
                dst = tmp_root / f"copy_{next(counter)}"
                shutil.copytree(pack_dir, dst)
                return dst

            import itertools
            counter = itertools.count()

            p_md = _copy()
            (p_md / "methods" / "prove-it-works" / "METHOD.md").write_text("tampered\n", encoding="utf-8")
            with self.assertRaises(Refusal) as ctx:
                load_opt_in_method_pack(p_md)
            self.assertEqual(ctx.exception.code, "content_digest_mismatch")

            p_man = _copy()
            man_path = p_man / "methods" / "prove-it-works" / "manifest.json"
            man_doc = json.loads(man_path.read_text(encoding="utf-8"))
            man_doc["version"] = "0.15.50"
            man_path.write_text(json.dumps(man_doc), encoding="utf-8")
            with self.assertRaises(Refusal) as ctx:
                load_opt_in_method_pack(p_man)
            self.assertEqual(ctx.exception.code, "manifest_mismatch")

            p_lic = _copy()
            (p_lic / "methods" / "tdd-bug-fix" / "LICENSE.upstream.txt").write_text("modified\n", encoding="utf-8")
            with self.assertRaises(Refusal) as ctx:
                load_opt_in_method_pack(p_lic)
            self.assertEqual(ctx.exception.code, "license_digest_mismatch")

            p_idx = _copy()
            idx_path = p_idx / "index.json"
            idx_doc = json.loads(idx_path.read_text(encoding="utf-8"))
            idx_doc["pack_version"] = "9.9.9"
            idx_path.write_text(json.dumps(idx_doc), encoding="utf-8")
            with self.assertRaises(Refusal) as ctx:
                load_opt_in_method_pack(p_idx)
            self.assertEqual(ctx.exception.code, "pack_index_digest_mismatch")

            p_matrix = _copy()
            matrix_path = p_matrix / "role-matrix.json"
            matrix_doc = json.loads(matrix_path.read_text(encoding="utf-8"))
            matrix_doc["evaluations"].pop()
            matrix_path.write_text(json.dumps(matrix_doc), encoding="utf-8")
            with self.assertRaises(Refusal) as ctx:
                load_opt_in_method_pack(p_matrix)
            self.assertEqual(ctx.exception.code, "role_matrix_digest_mismatch")

            incomplete = _copy()
            matrix_path = incomplete / "role-matrix.json"
            matrix_doc = json.loads(matrix_path.read_text(encoding="utf-8"))
            del matrix_doc["evaluations"][0]["review_decision"]
            del matrix_doc["matrix_sha256"]
            matrix_doc["matrix_sha256"] = sha(matrix_doc)
            matrix_path.write_text(json.dumps(matrix_doc), encoding="utf-8")
            index_path = incomplete / "index.json"
            index_doc = json.loads(index_path.read_text(encoding="utf-8"))
            del index_doc["index_sha256"]
            index_doc["role_matrix_sha256"] = matrix_doc["matrix_sha256"]
            index_doc["index_sha256"] = sha(index_doc)
            index_path.write_text(json.dumps(index_doc), encoding="utf-8")
            with self.assertRaises(Refusal) as ctx:
                load_opt_in_method_pack(incomplete)
            self.assertEqual(ctx.exception.code, "invalid_role_matrix")
            self.assertIn("Regenerate the pack", ctx.exception.message)

            p_no_req = _copy()
            (p_no_req / "methods" / "prove-it-works" / "METHOD.md").unlink()
            with self.assertRaises(Refusal) as ctx:
                load_opt_in_method_pack(p_no_req)
            self.assertEqual(ctx.exception.code, "method_pack_file_missing")

            p_ev = _copy()
            ev_path = p_ev / "methods" / "prove-it-works" / "role-evidence.json"
            ev_doc = json.loads(ev_path.read_text(encoding="utf-8"))
            ev_doc["evaluations"][1]["review_decision"] = "deferred"
            ev_path.write_text(json.dumps(ev_doc), encoding="utf-8")
            with self.assertRaises(Refusal) as ctx:
                load_opt_in_method_pack(p_ev)
            self.assertEqual(ctx.exception.code, "role_evidence_mismatch")

            # CLI --pack-dir catches tampered pack and exits 2 with refusal JSON.
            proc_bad = subprocess.run(
                [
                    sys.executable, "-B", str(ROOT / "examples" / "skill-methods" / "generate_pack.py"),
                    "--pack-dir", str(p_md),
                    "--select", "pstack.principle-prove-it-works",
                    "--role", "code",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_bad.returncode, 2)
            bad_doc = json.loads(proc_bad.stdout)
            self.assertEqual(bad_doc["decision"], "refused")
            self.assertIn("content_digest_mismatch", {r["code"] for r in bad_doc["reasons"]})

        # CLI exit-2 policy refusal control for QA requesting TDD.
        proc_ref = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "examples" / "skill-methods" / "generate_pack.py"),
                "--select", "pstack.tdd",
                "--role", "qa",
                "--required",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_ref.returncode, 2)
        ref_doc = json.loads(proc_ref.stdout)
        self.assertEqual(ref_doc["decision"], "refused")
        ref_codes = {r["code"] for r in ref_doc["reasons"]}
        self.assertTrue({"forbidden_effect", "unsupported_capability", "unsupported_role"} <= ref_codes)

        absent = subprocess.run(
            [sys.executable, "-B", str(ROOT / "examples" / "skill-methods" / "generate_pack.py"),
             "--without-pack", "--select", "pstack.principle-prove-it-works", "--role", "qa", "--required"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(absent.returncode, 2, absent.stderr)
        self.assertIn("--without-pack", json.loads(absent.stdout)["reasons"][0]["detail"])

    def test_pack_selection_obeys_role_review_even_when_eligible(self):
        import json
        import subprocess
        import sys
        import tempfile

        script = ROOT / "examples/skill-methods/generate_pack.py"
        row = next(r for r in PSTACK_0_15_49_ROLE_DECISIONS
                   if r["role"] == "qa" and r["skill_id"] == "pstack.principle-prove-it-works")
        for decision in ("deferred", "rejected", "pending_human_review", "adopted_passive_opt_in"):
            with self.subTest(decision=decision), tempfile.TemporaryDirectory() as tmp:
                records = [] if decision == "pending_human_review" else [
                    dict(row, decision=decision, reviewer="synthetic", decision_ref="test-only")
                ]
                pack = build_opt_in_method_pack(role_decisions=records)
                for name, data in pack["files"].items():
                    path = Path(tmp) / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                for required in (False, True):
                    with self.subTest(required=required):
                        proc = subprocess.run(
                            [sys.executable, "-I", "-B", str(script), "--pack-dir", tmp,
                             "--select", row["skill_id"], "--role", "qa"]
                            + (["--required"] if required else []),
                            cwd=tmp, text=True, capture_output=True, timeout=15,
                        )
                        result = json.loads(proc.stdout)
                        approved = decision == "adopted_passive_opt_in"
                        self.assertEqual(result["decision"], "selected" if approved else
                                         ("refused" if required else "base_job_usable"))
                        self.assertEqual(proc.returncode, 2 if required and not approved else 0)
                        self.assertIs(result["dispatch_allowed"], approved or not required)
                        self.assertEqual(bool(result["included"]), approved)
                        self.assertFalse(result["observed"] or result["activated"] or result["grants_authority"])
                        if not approved:
                            self.assertIn(decision, json.dumps(result["reasons"] if required else result["omitted"]))

    def test_pack_selection_drops_unreviewed_optional_context(self):
        key = "pstack.principle-prove-it-works"
        root = "pstack.principle-test-behavior-not-implementation"
        record = next(r for r in PSTACK_0_15_49_ROLE_DECISIONS
                      if r["role"] == "qa" and r["skill_id"] == root)
        matrix = evaluate_opt_in_role_matrix(role_decisions=[record])
        catalog = build_pstack_0_15_49_catalog()
        opt = {k: catalog[key][k] for k in ("skill_id", "version", "content_sha256", "adaptation_sha256")}
        result = select_opt_in_method(
            role="qa", requested_skill_id=root, required=True,
            pack_catalog=catalog, pack_texts=PSTACK_0_15_49_ADOPTED_TEXTS,
            pack_role_matrix=matrix, optional_methods=[opt],
        )
        self.assertEqual(result["decision"], "selected")
        self.assertEqual([r["skill_id"] for r in result["included"]], [root])
        self.assertEqual(result["omitted"][0]["skill_id"], key)
        self.assertEqual(result["omitted"][0]["reason"], "pending_human_review")
        self.assertFalse(result["observed"])

    def test_pack_selection_binds_the_actual_review_policy_role_and_digest(self):
        sid = "pstack.principle-prove-it-works"
        selection = dict(role="qa", requested_skill_id=sid, pack_catalog=build_pstack_0_15_49_catalog(),
                         pack_texts=PSTACK_0_15_49_ADOPTED_TEXTS)
        matrix = evaluate_opt_in_role_matrix()
        cell = next(x for x in matrix["evaluations"] if x["role"] == "qa" and x["skill_id"] == sid)
        for bad in ([cell, cell], [dict(cell, policy_sha256="0"*64)],
                    [dict(cell, qualification_sha256="1"*64)], [dict(cell, human_review={})],
                    [dict(cell, delivery_authorized=True)], [dict(cell, publication="published")],
                    [dict(cell, review_decision="deferred")]):
            with self.subTest(mutation=bad[0]["review_decision"], size=len(bad)):
                changed = dict(matrix, evaluations=bad)
                changed.pop("matrix_sha256")
                changed["matrix_sha256"] = sha(changed)
                with self.assertRaises(Refusal):
                    select_opt_in_method(**selection, pack_role_matrix=changed)
        with self.assertRaises(Refusal):
            select_opt_in_method(**selection, pack_role_matrix=dict(matrix, matrix_sha256="2"*64))
        stricter = dict(default_role_policy("qa"), permitted_effects=["read_source"])
        with self.assertRaises(Refusal) as mismatch:
            select_opt_in_method(**selection, pack_role_matrix=matrix, policy=stricter)
        self.assertEqual(mismatch.exception.code, "role_evidence_mismatch")
        other = dict(matrix, evaluations=[x for x in matrix["evaluations"] if x["role"] != "qa"])
        other.pop("matrix_sha256")
        other["matrix_sha256"] = sha(other)
        self.assertEqual(select_opt_in_method(**selection, pack_role_matrix=other)["decision"], "base_job_usable")

    def test_role_decision_ingestion_valid_synthetic_and_refusals(self):
        import tempfile

        base_matrix = evaluate_opt_in_role_matrix(role_decisions=())
        qa_prove = next(
            ev for ev in base_matrix["evaluations"]
            if ev["skill_id"] == "pstack.principle-prove-it-works" and ev["role"] == "qa"
        )
        code_prove = next(
            ev for ev in base_matrix["evaluations"]
            if ev["skill_id"] == "pstack.principle-prove-it-works" and ev["role"] == "code"
        )
        qa_tdd = next(
            ev for ev in base_matrix["evaluations"]
            if ev["skill_id"] == "pstack.tdd" and ev["role"] == "qa"
        )

        # Valid synthetic human review record (never persisted into checked-in pack!).
        valid_rec = {
            "reviewer": "synthetic-test-reviewer",
            "decision_ref": "test-ref/qa-prove-1",
            "decided_at": "2026-12-22",
            "skill_id": "pstack.principle-prove-it-works",
            "role": "qa",
            "content_sha256": qa_prove["content_sha256"],
            "policy_sha256": qa_prove["policy_sha256"],
            "qualification_sha256": qa_prove["qualification_sha256"],
            "decision": "adopted_passive_opt_in",
        }
        updated_pack = build_opt_in_method_pack(role_decisions=[valid_rec])
        updated_qa = next(
            ev for ev in updated_pack["role_matrix"]["evaluations"]
            if ev["skill_id"] == "pstack.principle-prove-it-works" and ev["role"] == "qa"
        )
        self.assertEqual(updated_qa["review_decision"], "adopted_passive_opt_in")
        self.assertEqual(updated_qa["review_status"], "reviewed_passive_opt_in")
        self.assertEqual(updated_qa["human_review"]["reviewer"], "synthetic-test-reviewer")
        self.assertIs(updated_qa["activated"], False)
        self.assertIs(updated_qa["agent_loaded"], False)

        # Write updated synthetic pack to temp dir and confirm on-disk loader verifies it.
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "reviewed-pack"
            for rel, data in updated_pack["files"].items():
                p = dst / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
            loaded = load_opt_in_method_pack(dst)
            self.assertEqual(loaded["role_matrix"]["matrix_sha256"], updated_pack["role_matrix"]["matrix_sha256"])

        # Explicit empty role_decisions=() still yields pending_human_review for all 3 QA/Review cells.
        baseline_matrix = evaluate_opt_in_role_matrix(role_decisions=())
        pending_cells = {
            (ev["skill_id"], ev["role"])
            for ev in baseline_matrix["evaluations"]
            if ev["review_decision"] == "pending_human_review"
        }
        self.assertEqual(
            pending_cells,
            {
                ("pstack.principle-prove-it-works", "qa"),
                ("pstack.principle-prove-it-works", "review"),
                ("pstack.principle-test-behavior-not-implementation", "qa"),
            },
        )

        # Default matrix applies the 3 owner-reviewed decisions (zero pending cells).
        default_matrix = evaluate_opt_in_role_matrix()
        self.assertEqual(
            [ev for ev in default_matrix["evaluations"] if ev["review_decision"] == "pending_human_review"],
            [],
        )
        self.assertEqual(
            sum(1 for ev in default_matrix["evaluations"] if ev["review_decision"] == "adopted_passive_opt_in"),
            6,
        )
        self.assertEqual(
            sum(1 for ev in default_matrix["evaluations"] if ev["review_decision"] == "blocked_by_policy"),
            6,
        )

        # Stale content digest refused.
        with self.assertRaises(Refusal) as ctx:
            evaluate_opt_in_role_matrix(role_decisions=[dict(valid_rec, content_sha256="0" * 64)])
        self.assertEqual(ctx.exception.code, "content_digest_mismatch")

        # Wrong-role policy digest refused.
        with self.assertRaises(Refusal) as ctx:
            evaluate_opt_in_role_matrix(role_decisions=[dict(valid_rec, policy_sha256=code_prove["policy_sha256"])])
        self.assertEqual(ctx.exception.code, "policy_mismatch")

        # Wrong-role qualification digest refused.
        with self.assertRaises(Refusal) as ctx:
            evaluate_opt_in_role_matrix(role_decisions=[dict(valid_rec, qualification_sha256=code_prove["qualification_sha256"])])
        self.assertEqual(ctx.exception.code, "invalid_qualification_digest")

        # Approval on blocked cell (QA TDD) refused.
        blocked_rec = dict(
            valid_rec,
            skill_id="pstack.tdd",
            role="qa",
            content_sha256=qa_tdd["content_sha256"],
            policy_sha256=qa_tdd["policy_sha256"],
            qualification_sha256=qa_tdd["qualification_sha256"],
        )
        with self.assertRaises(Refusal) as ctx:
            evaluate_opt_in_role_matrix(role_decisions=[blocked_rec])
        self.assertEqual(ctx.exception.code, "cannot_adopt_blocked_method")

        # Duplicate record refused.
        with self.assertRaises(Refusal) as ctx:
            evaluate_opt_in_role_matrix(role_decisions=[valid_rec, dict(valid_rec)])
        self.assertEqual(ctx.exception.code, "duplicate_role_decision")

        # Synthetic non-human decision statuses refused.
        for bad_decision in ("pending_human_review", "blocked_by_policy", "approved"):
            with self.assertRaises(Refusal) as ctx_dec:
                evaluate_opt_in_role_matrix(role_decisions=[dict(valid_rec, decision=bad_decision)])
            self.assertEqual(ctx_dec.exception.code, "invalid_decision", bad_decision)


if __name__ == "__main__":
    unittest.main()
