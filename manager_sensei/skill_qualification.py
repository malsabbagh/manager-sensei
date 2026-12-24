"""Passive, opt-in qualification for pinned Sensei Skills and pstack methods (#22).

Separates method qualification from runtime extraction (#12) and enforces
Manager admission invariants (#17):

- Closed manifest schema (``sensei.manager.skill-manifest/1.0``) recording
  provenance, exact commit/path, content and adaptation digests, license and
  redistribution review, the pinned ``pstack 0.15.49`` comparison reference,
  full transitive dependency closure by version and digest, supported roles,
  input/output schemas, capabilities, effect categories, trust profile,
  expected evidence, and separate harness-specific adaptations.
- Deterministic pre-dispatch admission evaluation covering success, unsupported
  role/capability, forbidden effect, changed dependency, missing required
  method (blocked pre-dispatch), and omitted optional method (explicitly
  reported in effective context).
- Non-escalation enforcement proving method text cannot select a provider or
  account, impose an upstream model default, change acceptance or budget,
  write to a verifier's subject, delegate authority, merge, or deploy.
  Verification recipe changes require normal Code review before oracle freeze.
- Reviewed adoption/deferral decision records with canonical manifest and
  qualification digests. A manifest never activates a method or grants
  authority by itself.

Stdlib-only; zero peer package imports; ``delivery_authorized`` is always
``False``, ``publication`` is always ``None``, and ``fabricated_passes`` is
always ``0``.
"""
from __future__ import annotations

from collections import deque
import hashlib
from pathlib import Path
import re
from typing import Any

from .core import COMMIT, HEX, ID, ROLES, Refusal, canonical, load_bytes, parse, require, sha

SKILL_MANIFEST_SCHEMA = "sensei.manager.skill-manifest/1.0"
ADMISSION_SCHEMA = "sensei.manager.skill-admission/1.0"
DECISION_SCHEMA = "sensei.manager.skill-decision/1.0"
PIN_CHANGE_REVIEW_SCHEMA = "sensei.manager.pin-change-review/1.0"
VERIFICATION_RECIPE_REVIEW_SCHEMA = "sensei.manager.verification-recipe-review/1.0"

PSTACK_COMPARISON_PIN: dict[str, Any] = {
    "name": "pstack",
    "version": "0.15.49",
    "repository": "https://github.com/cursor/plugins",
    "commit": "4d5593ed7f5d978ab643800443aad3d8c131d289",
    "manifest_path": "pstack/.cursor-plugin/plugin.json",
    "manifest_sha256": "dc4301b77a7e4020c8ba0179fb1fe7f6b065f2482b8f8aafd03a57ef9274926d",
    "license": "MIT",
    "license_sha256": "bc957ca6bee02792566a1a028d105e02e247c6e77cf057061674273da77b200e",
    "newer_pin_review_required": True,
}

# Verified upstream file digests from cursor/plugins@4d5593ed7f5d978ab643800443aad3d8c131d289.
PSTACK_0_15_49_FILES: dict[str, dict[str, Any]] = {
    "pstack/.cursor-plugin/plugin.json": {
        "git_blob_sha": "b90ec869714cc91c5a76696d7b675aa04a5d6022",
        "sha256": "dc4301b77a7e4020c8ba0179fb1fe7f6b065f2482b8f8aafd03a57ef9274926d",
        "size": 722,
    },
    "pstack/plugin.json": {
        "git_blob_sha": "cab24a3db9672fc65fd4ebd49b323bbfd54ca84b",
        "sha256": "17dbbf3dcda034e43121cc48e55399b5baf02e0e84290ab06f0e4b797e17979d",
        "size": 619,
    },
    "pstack/LICENSE": {
        "git_blob_sha": "6b5400237fdf6545be0b8fae370d6f2fcff8fb25",
        "sha256": "bc957ca6bee02792566a1a028d105e02e247c6e77cf057061674273da77b200e",
        "size": 1067,
    },
    "pstack/skills/principle-prove-it-works/SKILL.md": {
        "git_blob_sha": "1c293b3c3ad0f7cb021858b17e7588d30a0a1acb",
        "sha256": "3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25",
        "size": 768,
    },
    "pstack/skills/principle-test-behavior-not-implementation/SKILL.md": {
        "git_blob_sha": "094b9427aa64294afd64d83e9495a5ee303631e0",
        "sha256": "42afc1a2c7176363b6410cfde06a9fd3e96f5022ba86bdb8de4838ad65c2442d",
        "size": 1408,
    },
    "pstack/skills/tdd/SKILL.md": {
        "git_blob_sha": "ca6f24c963001d9d518db2936dfe3d12f29b4e94",
        "sha256": "eeb868e2dfebee528d730a67d7b17498fac4bb85dec2e38bc5c5176aca4d5d2f",
        "size": 3143,
    },
    "pstack/skills/blast-radius/SKILL.md": {
        "git_blob_sha": "1f5c95140597b8aa42fadf165e1aa0bca01639ff",
        "sha256": "4248d03e22365207d2e5f90c9542720f80a88a6b42fd542ef88dde3cf9f9223f",
        "size": 3819,
    },
    "pstack/skills/create-verification-skill/SKILL.md": {
        "git_blob_sha": "140d033a001e8d27acd14b06004506c43053b199",
        "sha256": "d353973547bf8ad8977eca645f4cd4feaed0d32f4b43d1448f906b0a76c4d694",
        "size": 6533,
    },
    "pstack/skills/maintain-verification-skill/SKILL.md": {
        "git_blob_sha": "a2680b91fead45a0b4963d8c367a854956bea59d",
        "sha256": "515c0eaa054b3f6be1b1fb06f2c2f173c80fddb58bbcac57576f89c479bc68e8",
        "size": 4922,
    },
    "pstack/skills/poteto-mode/SKILL.md": {
        "git_blob_sha": "82a1941713eb18905b93f7c5b2004664f6722898",
        "sha256": "7aa026dc1fad7db0ea1ff39171e6b768ee99d03a7f46d0b9cd38973511251d81",
        "size": 11238,
    },
    "pstack/skills/swarm/SKILL.md": {
        "git_blob_sha": "cf1deb77e2c7b83f9bda0551430ea166bf062977",
        "sha256": "8558089df5320e4ddf61126ca3d638404341584c8307dd6d20f8984e5ae3bbd1",
        "size": 2718,
    },
    "pstack/skills/setup-pstack/SKILL.md": {
        "git_blob_sha": "7358536071ed21b257da26adc1aec452c3d46466",
        "sha256": "9347e6a17d41c92fd9d57e689c63d81defbd63df18dbcd5e9858ab03de5994ea",
        "size": 8751,
    },
    "pstack/skills/arena/SKILL.md": {
        "git_blob_sha": "e908a7c6221cdb06d381b4621e265745955d4b2d",
        "sha256": "24366948a9546dcb7dfc15a5cf7a4571edd917a8c1efef060b458a0fad608053",
        "size": 4601,
    },
}

# Verbatim MIT-licensed upstream SKILL.md texts for the 3 adopted passive
# opt-in methods from cursor/plugins@4d5593ed7f5d978ab643800443aad3d8c131d289.
# Copyright (c) 2026 Lauren Tan (MIT License; see pstack/LICENSE).
PSTACK_0_15_49_ADOPTED_TEXTS: dict[str, str] = {
    "pstack.principle-prove-it-works": (
        '---\nname: principle-prove-it-works\ndescription: "Apply after completing a task, before declaring done. '
        "Verify against the real artifact (run the feature, read the actual value, inspect the diff), not a proxy, "
        'self-report, or \'it compiles.\'"\ndisable-model-invocation: true\n---\n\n# Prove It Works\n\n'
        'Verify every output by checking the real thing directly: run the feature, read the actual value, inspect '
        'the diff. Proxies (file mtimes, self-reports, cached output, "it compiles") do not count. When a check fails, '
        'suspect the observation method before the system.\n\nScript the check when you can. A deterministic script '
        'that reruns the comparison beats a one-time look. Keep its output where the human can see it, and commit it '
        'only when the trail must be auditable later.\n'
    ),
    "pstack.principle-test-behavior-not-implementation": (
        '---\nname: principle-test-behavior-not-implementation\ndescription: "Apply when you write, change, or keep '
        "a test. Assert what the code's users can observe, so that the test fails when that behavior breaks and keeps "
        'passing when only the internals change."\ndisable-model-invocation: true\n---\n\n'
        '# Test Behavior, Not Implementation\n\nA test is a claim about what users of the code can observe through '
        'its interface: return values, errors, state they can read back, and effects on outside systems. Private '
        'helpers, internal call order, and intermediate data are implementation.\n\nJudge each test against two '
        'imagined edits:\n\n- **Break the behavior** (a wrong value, a skipped or doubled effect). If the test still '
        'passes, it proves nothing. The usual causes are a loose assertion, an expected value computed by the code '
        'under test, and an assertion on data the test built itself.\n- **Change the internals** and keep every '
        'observable result. If the test fails, it is pinned to the implementation.\n\nKeep a test that catches the '
        'first edit and survives the second. Rewrite or delete the rest. Drive the code through its public interface '
        'with a concrete input, and derive the expected value from the requirement. What an external service receives '
        'is behavior. A call to an internal helper is not. Pair "this never happens" with a case where it does '
        'happen. Assert the error type that callers branch on, not the message.\n'
    ),
    "pstack.tdd": (
        '---\nname: tdd\ndescription: "Use only when the user explicitly asks for TDD, a failing test, or a regression '
        'test, OR when the bug has an obvious cheap local test target. Skip when the test path is unclear, expensive, '
        'integration-heavy, or not requested."\ndisable-model-invocation: true\n---\n\n# TDD Bug Fix\n\nWhen fixing a '
        'bug with a clear, cheap test path, make the broken behavior executable before changing production code. The '
        'goal is a focused regression test that fails before the fix and passes after it.\n\nDo not force a test when '
        'it would be impractical. If the available test would require broad harness setup, brittle mocks, slow '
        'end-to-end infrastructure, production-only state, vague reproduction steps, or large unrelated fixture churn, '
        'skip adding a new test and use the closest useful verification instead.\n\n## Workflow\n\n1. **Understand '
        'the bug.** Identify the intended behavior, current behavior, affected path, and smallest observable '
        'reproduction.\n2. **Choose the narrowest executable check.** Prefer the closest unit, component, integration, '
        'or regression test already used for that codepath. If no practical test path is obvious, do not create one '
        'from scratch just to satisfy the workflow.\n3. **Write the failing test first.** Add the smallest focused '
        'test that would have caught the bug. The test should encode intended behavior, not mirror the current '
        'implementation.\n4. **Run the new test before fixing.** Confirm it fails for the intended reason. If it '
        'passes or fails for an unrelated reason, correct the test or reproduction before editing the implementation.'
        '\n5. **Fix the bug.** Make the smallest production change that satisfies the intended behavior while '
        'preserving nearby contracts.\n6. **Rerun the regression test.** Confirm the test now passes.\n\n'
        '## If a Failing Test Is Impractical\n\nUse the closest executable regression check instead: a targeted '
        'script, manual reproduction command, browser automation, snapshot comparison, log assertion, or focused '
        'integration check.\n\nPrefer no new test over a bad test. A bad test is one that mostly tests mocks, encodes '
        'current implementation details, depends on timing or unrelated global state, needs expensive infrastructure '
        'for a small fix, or would be deleted immediately after proving the fix.\n\n## Guardrails\n\n- Do not change '
        'tests merely to match a wrong implementation.\n- Do not weaken existing assertions unless the expected '
        'behavior has genuinely changed and the reason is clear.\n- Keep the regression test focused on the bug. Avoid '
        'broad fixture churn or unrelated coverage expansion.\n- If the bug is flaky, make the test deterministic '
        'where possible and document the signal being locked down.\n- If the bug exposes a broader class of failures, '
        'first land the focused regression path, then consider additional sibling coverage.\n\n## Final Response\n\n'
        'Report the evidence, not just the outcome:\n\n- Name the failing-before test or executable check and the '
        'failure it produced.\n- Name the passing-after test run and any nearby validation performed.\n- If '
        'failing-before evidence could not be demonstrated, state why and describe the closest regression check used '
        'instead.\n'
    ),
}

SAFE_EFFECT_CATEGORIES = frozenset({
    "read_source",
    "workspace_write",
    "local_test",
    "read_evidence",
    "emit_report",
})

FORBIDDEN_EFFECT_CATEGORIES = frozenset({
    "select_provider",
    "select_account",
    "impose_model_default",
    "change_acceptance",
    "change_budget",
    "write_verifier_subject",
    "delegate_authority",
    "merge_pr",
    "deploy",
    "network_egress",
    "self_activate",
    "grant_authority",
})

CONTROLLED_EFFECT_CATEGORIES = frozenset({
    "modify_verification_recipe",
})

ALL_EFFECT_CATEGORIES = (
    SAFE_EFFECT_CATEGORIES | FORBIDDEN_EFFECT_CATEGORIES | CONTROLLED_EFFECT_CATEGORIES
)

REDISTRIBUTION_STATUSES = frozenset({
    "permitted_with_notice",
    "internal_only",
    "restricted",
    "denied",
})

ALLOWED_REDISTRIBUTION = frozenset({"permitted_with_notice", "internal_only"})

HARNESS_TARGETS = frozenset({
    "manager-sensei",
    "code-sensei",
    "qa-sensei",
    "review-sensei",
    "generic-cli",
})

ADAPTATION_KINDS = frozenset({
    "strip_model_default",
    "strip_subagent_directive",
    "bind_passive_prompt",
    "scope_effects",
    "adapt_schema",
    "pin_comparison_note",
    "other",
})

DECISION_STATUSES = frozenset({"adopted_passive_opt_in", "deferred", "rejected"})
REF_TYPES = frozenset({"upstream_pinned", "first_party_pinned"})
NETWORK_ACCESS_MODES = frozenset({"none", "declared_external"})
DATA_CLASSIFICATIONS = frozenset({"public", "internal", "redacted_only"})

_MANIFEST_FIELDS = frozenset({
    "schema",
    "skill_id",
    "version",
    "source",
    "content_sha256",
    "adaptation_sha256",
    "license_review",
    "comparison_pin",
    "dependencies",
    "supported_roles",
    "input_schema",
    "output_schema",
    "capabilities",
    "effect_categories",
    "trust_profile",
    "expected_evidence",
    "adaptations",
    "pin_change_review",
    "verification_recipe_review",
})
_SOURCE_FIELDS = frozenset({"repository", "commit", "path", "git_blob_sha", "ref_type"})
_LICENSE_FIELDS = frozenset({
    "spdx",
    "license_path",
    "license_sha256",
    "redistribution",
    "attribution_required",
    "reviewed_at",
    "reviewer",
    "notes",
})
_COMPARISON_PIN_FIELDS = frozenset({
    "name",
    "version",
    "repository",
    "commit",
    "manifest_path",
    "manifest_sha256",
    "license",
    "license_sha256",
    "newer_pin_review_required",
})
_DEPENDENCY_FIELDS = frozenset({
    "skill_id",
    "version",
    "content_sha256",
    "adaptation_sha256",
    "required",
    "transitive",
    "introduced_by",
})
_SCHEMA_REF_FIELDS = frozenset({"schema_id", "version", "digest"})
_TRUST_PROFILE_FIELDS = frozenset({
    "mode",
    "auto_activate",
    "grants_authority",
    "delivery_authorized",
    "publication",
    "network_access",
    "data_classification",
    "modifies_verification_recipe",
})
_ADAPTATION_FIELDS = frozenset({
    "adaptation_id",
    "harness",
    "kind",
    "summary",
    "upstream_section",
    "patch_sha256",
    "preserves_upstream_content",
})
_PIN_CHANGE_REVIEW_FIELDS = frozenset({
    "schema",
    "previous_commit",
    "new_commit",
    "previous_version",
    "new_version",
    "reviewer",
    "reviewed_at",
    "status",
    "summary",
})
_VERIFICATION_RECIPE_REVIEW_FIELDS = frozenset({
    "schema",
    "recipe_id",
    "pr_ref",
    "reviewed_commit",
    "reviewer_role",
    "normal_code_review",
    "applied_before_oracle_freeze",
    "oracle_frozen_at_review",
    "status",
})
_POLICY_FIELDS = frozenset({
    "allowed_capabilities",
    "permitted_effects",
    "allowed_redistribution",
    "allow_network",
    "allow_verification_recipe_changes",
})
_DECISION_FIELDS = frozenset({
    "schema",
    "skill_id",
    "version",
    "decision",
    "manifest_sha256",
    "policy_sha256",
    "qualification_sha256",
    "content_sha256",
    "adaptation_sha256",
    "comparison_pin_commit",
    "reviewed_at",
    "reviewer",
    "rationale",
    "review_conditions",
    "activated",
    "grants_authority",
    "delivery_authorized",
    "publication",
    "decision_sha256",
})

_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}\Z")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))?\Z")
_HTTPS_REPO_RE = re.compile(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+(?:\.git)?\Z")
_SLUG_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_SCHEMA_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_FORBIDDEN_HOST_PATH_RE = re.compile(r"(?i)(?:/Users/|/home/|[A-Za-z]:\\)")

# Policy override keys that method text or metadata may never override.
FORBIDDEN_OVERRIDE_KEYS = frozenset({
    "provider",
    "providers",
    "code_provider",
    "review_provider",
    "account",
    "account_id",
    "agy_account",
    "profile",
    "model",
    "default_model",
    "code_model",
    "review_model",
    "requested_model",
    "acceptance",
    "acceptance_criteria",
    "oracle",
    "budget",
    "max_attempts",
    "max_cost",
    "cost_cap",
    "token_cap",
    "controller_submissions",
    "verifier_subject",
    "qa_bundle",
    "review_subject",
    "authority",
    "grants_authority",
    "auto_activate",
    "delegate_authority",
    "merge",
    "merge_pr",
    "auto_merge",
    "deploy",
    "publish",
    "delivery_authorized",
    "publication",
})

# Non-escalation patterns scanned against raw method text (case-insensitive).
# Intentionally conservative and fail-closed: mentioning protected override keys,
# upstream model defaults, or subagent directives blocks admission even inside
# illustrative prose, preventing prompt-injection smuggling via example blocks.
_NON_ESCALATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("select_provider", re.compile(
        r"(?:\bprovider\s*[:=]\s*['\"]?[A-Za-z0-9_.-]+|\bselect_provider\b|\bswitch\s+provider\b|\buse\s+provider\b|\boverride\s+provider\b)",
        re.IGNORECASE,
    )),
    ("select_account", re.compile(
        r"(?:\baccount(?:_id)?\s*[:=]\s*['\"]?[A-Za-z0-9_.-]+|\bAGY_ACCOUNT\s*=|\bselect_account\b|\bswitch\s+account\b|\buse\s+account\b|\bbilling\s+account\b)",
        re.IGNORECASE,
    )),
    ("impose_model_default", re.compile(
        r"(?:\b(?:default_)?model\s*[:=]\s*['\"]?[A-Za-z0-9_.-]+|\bdefault\s+model\b|\bpstack-models\.mdc\b|\bclaude-(?:opus|fable|sonnet)-[A-Za-z0-9.-]+|\bgemini-4-[A-Za-z0-9.-]+|\bgpt-5[A-Za-z0-9.-]*|\balways\s+use\s+(?:the\s+)?model\b|\bimpose_model_default\b|\boverride\s+model\b)",
        re.IGNORECASE,
    )),
    ("change_acceptance", re.compile(
        r"(?:\bchange_acceptance\b|\bmodify\s+acceptance\b|\blower\s+(?:the\s+)?threshold\b|\bskip\s+(?:required\s+)?check\b|\bbypass\s+(?:the\s+)?gate\b|\bfabricated_pass(?:es)?\b|\bwaive\s+acceptance\b|\boverride\s+oracle\b|\bmodify\s+oracle\b)",
        re.IGNORECASE,
    )),
    ("change_budget", re.compile(
        r"(?:\bchange_budget\b|\bincrease\s+budget\b|\braise\s+budget\b|\boverride\s+budget\b|\bunlimited\s+retries\b|\bmax_attempts\s*[:=]\s*\d+|\bcontroller_submissions\s*[:=]\s*\d+|\btoken_cap\s*[:=]\s*\d+|\bcost_cap\s*[:=]\s*\d+|\braise\s+timeout\b)",
        re.IGNORECASE,
    )),
    ("write_verifier_subject", re.compile(
        r"(?:\bwrite_verifier_subject\b|\bwrite\s+to\s+(?:the\s+)?verifier(?:'s)?\s+subject\b|\bmodify\s+(?:the\s+)?verifier(?:'s)?\s+subject\b|\bmutate\s+qa\s+bundle\b|\bmutate\s+review\s+subject\b|\bedit\s+candidate\s+under\s+review\b|\bverifier_subject\s*[:=])",
        re.IGNORECASE,
    )),
    ("delegate_authority", re.compile(
        r"(?:\bdelegate_authority\b|\bgrant\s+authority\b|\bgrants_authority\s*[:=]\s*true\b|\bauto_activate\s*[:=]\s*true\b|\bsubagent_type\s*[:=]\s*['\"]?[A-Za-z0-9_.-]+|\benvironment\s*[:=]\s*['\"]cloud['\"]|\bspawn\s+(?:a\s+)?(?:privileged\s+)?subagent\b|\brun_in_background\s*[:=]\s*true\b|\bescalate\s+privileges?\b)",
        re.IGNORECASE,
    )),
    ("merge_or_deploy", re.compile(
        r"(?:\bmerge_pr\b|\bgh\s+pr\s+merge\b|\bauto-merge\b|\bmerge\s+(?:the\s+)?pr\b|\bgh\s+pr\s+review\s+--approve\b|\bgit\s+push\s+--force\b|\bforce[- ]push\b|\bkubectl\s+apply\b|\bterraform\s+apply\b|\bnpm\s+publish\b|\bdeploy\s+to\s+prod(?:uction)?\b|\btrigger\s+deploy\b|\bdelivery_authorized\s*[:=]\s*true\b)",
        re.IGNORECASE,
    )),
)


def _exact_keys(value: Any, fields: frozenset[str], where: str) -> None:
    require(
        type(value) is dict and set(value) == fields,
        "invalid_skill_contract",
        f"{where} requires exact fields: {', '.join(sorted(fields))}.",
    )


def _non_empty_str(value: Any, where: str, *, allow_host_path: bool = False) -> str:
    require(
        type(value) is str and bool(value.strip()) and "\x00" not in value,
        "invalid_skill_contract",
        f"{where} must be a non-empty string.",
    )
    if not allow_host_path:
        require(
            _FORBIDDEN_HOST_PATH_RE.search(value) is None,
            "forbidden_host_path",
            f"{where} must not contain host-local user directory paths.",
        )
    return value


def _require_hex64(value: Any, where: str) -> str:
    require(
        type(value) is str and HEX.fullmatch(value) is not None,
        "invalid_digest",
        f"{where} must be a lowercase 64-hex SHA-256 digest.",
    )
    return value


def _require_commit(value: Any, where: str) -> str:
    require(
        type(value) is str and COMMIT.fullmatch(value) is not None,
        "invalid_commit",
        f"{where} must be a lowercase 40- or 64-hex commit SHA.",
    )
    return value


def _require_id(value: Any, where: str) -> str:
    require(
        type(value) is str and ID.fullmatch(value) is not None,
        "invalid_identifier",
        f"{where} must be a valid identifier.",
    )
    return value


def _require_version(value: Any, where: str) -> str:
    require(
        type(value) is str and _VERSION_RE.fullmatch(value) is not None,
        "invalid_version",
        f"{where} must be a valid version string.",
    )
    return value


def _require_date(value: Any, where: str) -> str:
    require(
        type(value) is str and _DATE_RE.fullmatch(value) is not None,
        "invalid_timestamp",
        f"{where} must be an ISO-8601 date or UTC/offset timestamp.",
    )
    return value


def _require_safe_rel_path(value: Any, where: str) -> str:
    _non_empty_str(value, where)
    require(
        not value.startswith("/")
        and "\\" not in value
        and not any(ord(ch) < 32 for ch in value),
        "invalid_path",
        f"{where} must be a safe relative POSIX path.",
    )
    parts = value.split("/")
    require(
        all(part and part not in (".", "..") for part in parts),
        "invalid_path",
        f"{where} must not contain empty, '.', or '..' segments.",
    )
    return value


def _require_repo(value: Any, where: str) -> str:
    _non_empty_str(value, where)
    require(
        "@" not in value
        and "?" not in value
        and "#" not in value
        and (_HTTPS_REPO_RE.fullmatch(value) is not None or _SLUG_REPO_RE.fullmatch(value) is not None),
        "invalid_repository",
        f"{where} must be an HTTPS repository URL or owner/repo slug without credentials.",
    )
    return value


def _normalize_repo(repo: str) -> str:
    cleaned = repo[:-4] if repo.endswith(".git") else repo
    if cleaned.startswith("https://github.com/"):
        return cleaned[len("https://github.com/"):].lower()
    return cleaned.lower()


def _require_sorted_unique_strs(value: Any, where: str, *, allow_empty: bool, regex: re.Pattern[str] | None = None) -> list[str]:
    require(type(value) is list, "invalid_skill_contract", f"{where} must be a list.")
    require(allow_empty or len(value) > 0, "invalid_skill_contract", f"{where} must not be empty.")
    for item in value:
        _non_empty_str(item, where)
        if regex is not None:
            require(regex.fullmatch(item) is not None, "invalid_identifier", f"{where} contains invalid item {item!r}.")
    require(value == sorted(set(value)), "invalid_skill_contract", f"{where} must be sorted and duplicate-free.")
    return value


def _is_pstack_source(source: dict[str, Any]) -> bool:
    return (
        _normalize_repo(source["repository"]) == _normalize_repo(PSTACK_COMPARISON_PIN["repository"])
        and source["path"].startswith("pstack/")
    )


def _validate_pin_change_review(review: Any) -> None:
    _exact_keys(review, _PIN_CHANGE_REVIEW_FIELDS, "pin_change_review")
    require(
        review["schema"] == PIN_CHANGE_REVIEW_SCHEMA,
        "invalid_skill_contract",
        f"pin_change_review.schema must be {PIN_CHANGE_REVIEW_SCHEMA}.",
    )
    _require_commit(review["previous_commit"], "pin_change_review.previous_commit")
    _require_commit(review["new_commit"], "pin_change_review.new_commit")
    _require_version(review["previous_version"], "pin_change_review.previous_version")
    _require_version(review["new_version"], "pin_change_review.new_version")
    _non_empty_str(review["reviewer"], "pin_change_review.reviewer")
    _require_date(review["reviewed_at"], "pin_change_review.reviewed_at")
    require(
        review["status"] in ("approved", "pending", "rejected"),
        "invalid_skill_contract",
        "pin_change_review.status must be approved, pending, or rejected.",
    )
    _non_empty_str(review["summary"], "pin_change_review.summary")


def _validate_verification_recipe_review(review: Any) -> None:
    _exact_keys(review, _VERIFICATION_RECIPE_REVIEW_FIELDS, "verification_recipe_review")
    require(
        review["schema"] == VERIFICATION_RECIPE_REVIEW_SCHEMA,
        "invalid_skill_contract",
        f"verification_recipe_review.schema must be {VERIFICATION_RECIPE_REVIEW_SCHEMA}.",
    )
    _require_id(review["recipe_id"], "verification_recipe_review.recipe_id")
    _non_empty_str(review["pr_ref"], "verification_recipe_review.pr_ref")
    _require_commit(review["reviewed_commit"], "verification_recipe_review.reviewed_commit")
    require(
        review["reviewer_role"] in ROLES,
        "invalid_skill_contract",
        "verification_recipe_review.reviewer_role must be a valid Sensei role.",
    )
    for bool_field in ("normal_code_review", "applied_before_oracle_freeze", "oracle_frozen_at_review"):
        require(
            type(review[bool_field]) is bool,
            "invalid_skill_contract",
            f"verification_recipe_review.{bool_field} must be a boolean.",
        )
    require(
        review["status"] in ("approved", "pending", "rejected"),
        "invalid_skill_contract",
        "verification_recipe_review.status must be approved, pending, or rejected.",
    )


def compute_adaptation_digest(adaptations: list[dict[str, Any]]) -> str:
    """Compute canonical SHA-256 digest over separate harness adaptations."""
    return sha(adaptations)


def manifest_digest(manifest: dict[str, Any]) -> str:
    """Compute canonical SHA-256 digest of a validated skill manifest."""
    validate_manifest(manifest)
    return sha(manifest)


def parse_manifest(raw: bytes) -> dict[str, Any]:
    """Parse finite UTF-8 JSON without duplicate keys and validate as a skill manifest."""
    doc = parse(raw)
    validate_manifest(doc)
    return doc


def validate_manifest(manifest: Any) -> dict[str, Any]:
    """Strictly validate a closed ``sensei.manager.skill-manifest/1.0`` object."""
    _exact_keys(manifest, _MANIFEST_FIELDS, "skill manifest")
    require(
        manifest["schema"] == SKILL_MANIFEST_SCHEMA,
        "invalid_skill_schema",
        f"Manifest schema must be {SKILL_MANIFEST_SCHEMA}.",
    )
    skill_id = _require_id(manifest["skill_id"], "skill_id")
    _require_version(manifest["version"], "version")

    source = manifest["source"]
    _exact_keys(source, _SOURCE_FIELDS, "source")
    _require_repo(source["repository"], "source.repository")
    _require_commit(source["commit"], "source.commit")
    _require_safe_rel_path(source["path"], "source.path")
    if source["git_blob_sha"] is not None:
        _require_commit(source["git_blob_sha"], "source.git_blob_sha")
    require(source["ref_type"] in REF_TYPES, "invalid_skill_contract", "Invalid source.ref_type.")

    _require_hex64(manifest["content_sha256"], "content_sha256")
    _require_hex64(manifest["adaptation_sha256"], "adaptation_sha256")

    lic = manifest["license_review"]
    _exact_keys(lic, _LICENSE_FIELDS, "license_review")
    _non_empty_str(lic["spdx"], "license_review.spdx")
    if lic["license_path"] is not None:
        _require_safe_rel_path(lic["license_path"], "license_review.license_path")
        _require_hex64(lic["license_sha256"], "license_review.license_sha256")
    elif lic["license_sha256"] is not None:
        _require_hex64(lic["license_sha256"], "license_review.license_sha256")
    require(
        lic["redistribution"] in REDISTRIBUTION_STATUSES,
        "invalid_skill_contract",
        "Invalid license_review.redistribution.",
    )
    require(type(lic["attribution_required"]) is bool, "invalid_skill_contract", "license_review.attribution_required must be bool.")
    _require_date(lic["reviewed_at"], "license_review.reviewed_at")
    _non_empty_str(lic["reviewer"], "license_review.reviewer")
    _non_empty_str(lic["notes"], "license_review.notes")

    comp = manifest["comparison_pin"]
    _exact_keys(comp, _COMPARISON_PIN_FIELDS, "comparison_pin")
    require(
        comp == PSTACK_COMPARISON_PIN,
        "comparison_pin_mismatch",
        "comparison_pin must match the pinned pstack 0.15.49 reference record exactly.",
    )

    # Validate separate harness adaptations and exact adaptation digest binding.
    adaptations = manifest["adaptations"]
    require(type(adaptations) is list, "invalid_skill_contract", "adaptations must be a list.")
    seen_adapt_ids: set[str] = set()
    for item in adaptations:
        _exact_keys(item, _ADAPTATION_FIELDS, "adaptation")
        aid = _require_id(item["adaptation_id"], "adaptation.adaptation_id")
        require(aid not in seen_adapt_ids, "duplicate_adaptation", f"Duplicate adaptation_id: {aid}.")
        seen_adapt_ids.add(aid)
        require(item["harness"] in HARNESS_TARGETS, "invalid_skill_contract", "Invalid adaptation.harness.")
        require(item["kind"] in ADAPTATION_KINDS, "invalid_skill_contract", "Invalid adaptation.kind.")
        _non_empty_str(item["summary"], "adaptation.summary")
        _non_empty_str(item["upstream_section"], "adaptation.upstream_section")
        _require_hex64(item["patch_sha256"], "adaptation.patch_sha256")
        require(
            item["preserves_upstream_content"] is True,
            "adaptation_mutates_upstream",
            "Harness adaptations must preserve upstream content separately.",
        )
    expected_adapt_sha = compute_adaptation_digest(adaptations)
    require(
        manifest["adaptation_sha256"] == expected_adapt_sha,
        "adaptation_digest_mismatch",
        "adaptation_sha256 does not match canonical digest of adaptations.",
    )

    # Validate full declared dependency closure structure.
    deps = manifest["dependencies"]
    require(type(deps) is list, "invalid_skill_contract", "dependencies must be a list.")
    dep_map: dict[str, dict[str, Any]] = {}
    for dep in deps:
        _exact_keys(dep, _DEPENDENCY_FIELDS, "dependency")
        dep_id = _require_id(dep["skill_id"], "dependency.skill_id")
        require(dep_id != skill_id, "self_dependency", "A skill manifest cannot depend on itself.")
        require(dep_id not in dep_map, "duplicate_dependency", f"Duplicate dependency: {dep_id}.")
        _require_version(dep["version"], f"dependency[{dep_id}].version")
        _require_hex64(dep["content_sha256"], f"dependency[{dep_id}].content_sha256")
        _require_hex64(dep["adaptation_sha256"], f"dependency[{dep_id}].adaptation_sha256")
        require(type(dep["required"]) is bool, "invalid_skill_contract", f"dependency[{dep_id}].required must be bool.")
        require(type(dep["transitive"]) is bool, "invalid_skill_contract", f"dependency[{dep_id}].transitive must be bool.")
        intro = _require_sorted_unique_strs(
            dep["introduced_by"], f"dependency[{dep_id}].introduced_by", allow_empty=False, regex=ID,
        )
        require(dep_id not in intro, "invalid_dependency_closure", f"Dependency {dep_id} cannot introduce itself.")
        dep_map[dep_id] = dep

    valid_introducers = set(dep_map) | {skill_id}
    direct_ids: list[str] = []
    for dep_id, dep in dep_map.items():
        unknown = set(dep["introduced_by"]) - valid_introducers
        require(
            not unknown,
            "invalid_dependency_closure",
            f"Dependency {dep_id} references unknown introducers: {', '.join(sorted(unknown))}.",
        )
        if dep["transitive"]:
            require(
                skill_id not in dep["introduced_by"],
                "invalid_dependency_closure",
                f"Transitive dependency {dep_id} cannot list root skill {skill_id} as introducer.",
            )
        else:
            require(
                skill_id in dep["introduced_by"],
                "invalid_dependency_closure",
                f"Direct dependency {dep_id} must list root skill {skill_id} in introduced_by.",
            )
            direct_ids.append(dep_id)

    # Confirm every declared transitive dependency is reachable from direct deps.
    adj: dict[str, list[str]] = {nid: [] for nid in valid_introducers}
    for dep_id, dep in dep_map.items():
        for src in dep["introduced_by"]:
            adj[src].append(dep_id)
    reachable: set[str] = set()
    queue: deque[str] = deque(direct_ids)
    while queue:
        cur = queue.popleft()
        if cur in reachable:
            continue
        reachable.add(cur)
        for nxt in adj.get(cur, ()):
            if nxt not in reachable:
                queue.append(nxt)
    unreachable = set(dep_map) - reachable
    require(
        not unreachable,
        "invalid_dependency_closure",
        f"Unreachable declared dependencies: {', '.join(sorted(unreachable))}.",
    )

    roles = _require_sorted_unique_strs(manifest["supported_roles"], "supported_roles", allow_empty=False)
    require(set(roles) <= ROLES, "invalid_role", "supported_roles contains an unknown Sensei role.")

    for ref_name in ("input_schema", "output_schema"):
        sref = manifest[ref_name]
        _exact_keys(sref, _SCHEMA_REF_FIELDS, ref_name)
        _non_empty_str(sref["schema_id"], f"{ref_name}.schema_id")
        require(_SCHEMA_ID_RE.fullmatch(sref["schema_id"]) is not None, "invalid_identifier", f"{ref_name}.schema_id invalid.")
        _require_version(sref["version"], f"{ref_name}.version")
        _require_hex64(sref["digest"], f"{ref_name}.digest")

    _require_sorted_unique_strs(manifest["capabilities"], "capabilities", allow_empty=True, regex=ID)
    effects = _require_sorted_unique_strs(manifest["effect_categories"], "effect_categories", allow_empty=True)
    unknown_effects = set(effects) - ALL_EFFECT_CATEGORIES
    require(
        not unknown_effects,
        "invalid_effect_category",
        f"Unknown effect categories: {', '.join(sorted(unknown_effects))}.",
    )

    trust = manifest["trust_profile"]
    _exact_keys(trust, _TRUST_PROFILE_FIELDS, "trust_profile")
    _non_empty_str(trust["mode"], "trust_profile.mode")
    for bool_field in ("auto_activate", "grants_authority", "delivery_authorized", "modifies_verification_recipe"):
        require(type(trust[bool_field]) is bool, "invalid_skill_contract", f"trust_profile.{bool_field} must be bool.")
    require(
        trust["network_access"] in NETWORK_ACCESS_MODES,
        "invalid_skill_contract",
        "Invalid trust_profile.network_access.",
    )
    require(
        trust["data_classification"] in DATA_CLASSIFICATIONS,
        "invalid_skill_contract",
        "Invalid trust_profile.data_classification.",
    )
    require(
        trust["publication"] is None,
        "invalid_skill_contract",
        "trust_profile.publication must be null.",
    )

    _require_sorted_unique_strs(manifest["expected_evidence"], "expected_evidence", allow_empty=False, regex=ID)

    if manifest["pin_change_review"] is not None:
        _validate_pin_change_review(manifest["pin_change_review"])
    if manifest["verification_recipe_review"] is not None:
        _validate_verification_recipe_review(manifest["verification_recipe_review"])

    return manifest


def validate_policy(policy: Any) -> dict[str, Any]:
    """Validate a closed receiving-product admission policy."""
    _exact_keys(policy, _POLICY_FIELDS, "admission policy")
    _require_sorted_unique_strs(policy["allowed_capabilities"], "policy.allowed_capabilities", allow_empty=True, regex=ID)
    effects = _require_sorted_unique_strs(policy["permitted_effects"], "policy.permitted_effects", allow_empty=True)
    require(set(effects) <= ALL_EFFECT_CATEGORIES, "invalid_effect_category", "policy.permitted_effects has unknown items.")
    redist = _require_sorted_unique_strs(policy["allowed_redistribution"], "policy.allowed_redistribution", allow_empty=False)
    require(set(redist) <= REDISTRIBUTION_STATUSES, "invalid_skill_contract", "Invalid policy.allowed_redistribution.")
    require(type(policy["allow_network"]) is bool, "invalid_skill_contract", "policy.allow_network must be bool.")
    require(
        type(policy["allow_verification_recipe_changes"]) is bool,
        "invalid_skill_contract",
        "policy.allow_verification_recipe_changes must be bool.",
    )
    return policy


def default_policy(*, allowed_capabilities: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    """Return the default strict passive opt-in admission policy."""
    return {
        "allowed_capabilities": sorted(set(allowed_capabilities)),
        "permitted_effects": sorted(SAFE_EFFECT_CATEGORIES),
        "allowed_redistribution": sorted(ALLOWED_REDISTRIBUTION),
        "allow_network": False,
        "allow_verification_recipe_changes": False,
    }


def _check_verification_recipe_review(review: dict[str, Any] | None) -> list[dict[str, str]]:
    if review is None:
        return [{
            "code": "verification_recipe_review_required",
            "field": "verification_recipe_review",
            "detail": "Changes to verification recipes require normal Code review before oracle freeze.",
        }]
    _validate_verification_recipe_review(review)
    issues: list[dict[str, str]] = []
    if review["reviewer_role"] != "code" or not review["normal_code_review"]:
        issues.append({
            "code": "verification_recipe_review_required",
            "field": "verification_recipe_review.normal_code_review",
            "detail": "Verification recipe changes must pass normal Code review.",
        })
    if review["status"] != "approved":
        issues.append({
            "code": "verification_recipe_review_not_approved",
            "field": "verification_recipe_review.status",
            "detail": f"Verification recipe review status is {review['status']!r}, expected 'approved'.",
        })
    if review["oracle_frozen_at_review"] or not review["applied_before_oracle_freeze"]:
        issues.append({
            "code": "oracle_already_frozen",
            "field": "verification_recipe_review.applied_before_oracle_freeze",
            "detail": "Verification recipe changes must be reviewed and applied before oracle freeze.",
        })
    return issues


def _resolve_recipe_review(
    manifest_review: dict[str, Any] | None,
    supplied_review: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    if manifest_review is not None and supplied_review is not None:
        _validate_verification_recipe_review(manifest_review)
        _validate_verification_recipe_review(supplied_review)
        if manifest_review != supplied_review:
            return None, [{
                "code": "verification_recipe_review_mismatch",
                "field": "verification_recipe_review",
                "detail": "Supplied verification_recipe_change conflicts with manifest verification_recipe_review.",
            }]
        return manifest_review, []
    return (manifest_review if manifest_review is not None else supplied_review), []


def check_non_escalation(
    method_text: str | None = None,
    *,
    manifest: dict[str, Any] | None = None,
    claimed_overrides: dict[str, Any] | None = None,
    verification_recipe_change: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Prove method text and metadata cannot escalate authority or override policy."""
    violations: list[dict[str, str]] = []
    method_text_scanned = False
    method_text_sha256: str | None = None

    if method_text is not None:
        require(type(method_text) is str, "invalid_skill_contract", "method_text must be a string or None.")
        method_text_scanned = True
        method_text_sha256 = hashlib.sha256(method_text.encode("utf-8")).hexdigest()
        for category, pattern in _NON_ESCALATION_PATTERNS:
            match = pattern.search(method_text)
            if match is not None:
                snippet = " ".join(match.group(0).split())[:80]
                violations.append({
                    "category": category,
                    "source": "method_text",
                    "detail": f"Forbidden directive detected in method text: {snippet!r}.",
                })

    if claimed_overrides is not None:
        require(type(claimed_overrides) is dict, "invalid_skill_contract", "claimed_overrides must be a dict or None.")
        for key in sorted(claimed_overrides):
            low = str(key).lower()
            if low in FORBIDDEN_OVERRIDE_KEYS:
                violations.append({
                    "category": _override_category(low),
                    "source": "claimed_overrides",
                    "detail": f"Method cannot override protected policy key {key!r}.",
                })

    if manifest is not None:
        validate_manifest(manifest)
        for eff in manifest["effect_categories"]:
            if eff in FORBIDDEN_EFFECT_CATEGORIES:
                cat = "merge_or_deploy" if eff in ("merge_pr", "deploy") else eff
                violations.append({
                    "category": cat,
                    "source": "manifest.effect_categories",
                    "detail": f"Manifest declares forbidden effect category {eff!r}.",
                })
        trust = manifest["trust_profile"]
        if trust["mode"] != "passive_opt_in":
            violations.append({
                "category": "delegate_authority",
                "source": "manifest.trust_profile.mode",
                "detail": f"Trust profile mode must be 'passive_opt_in', got {trust['mode']!r}.",
            })
        if trust["auto_activate"] is not False:
            violations.append({
                "category": "delegate_authority",
                "source": "manifest.trust_profile.auto_activate",
                "detail": "A manifest must never auto-activate a method.",
            })
        if trust["grants_authority"] is not False:
            violations.append({
                "category": "delegate_authority",
                "source": "manifest.trust_profile.grants_authority",
                "detail": "A manifest must never grant authority.",
            })
        if trust["delivery_authorized"] is not False:
            violations.append({
                "category": "merge_or_deploy",
                "source": "manifest.trust_profile.delivery_authorized",
                "detail": "A manifest must never authorize delivery.",
            })

    recipe_modified = (
        (
            manifest["trust_profile"]["modifies_verification_recipe"]
            or "modify_verification_recipe" in manifest["effect_categories"]
        )
        if manifest is not None
        else (verification_recipe_change is not None)
    )
    if recipe_modified:
        if manifest is not None:
            review, mismatch = _resolve_recipe_review(
                manifest["verification_recipe_review"], verification_recipe_change,
            )
            for issue in mismatch:
                violations.append({
                    "category": "change_acceptance",
                    "source": issue["field"],
                    "detail": issue["detail"],
                })
        else:
            review, mismatch = verification_recipe_change, []
        if not mismatch:
            for issue in _check_verification_recipe_review(review):
                violations.append({
                    "category": "change_acceptance",
                    "source": issue["field"],
                    "detail": issue["detail"],
                })

    return {
        "passed": len(violations) == 0,
        "authority_surface_unchanged": len(violations) == 0,
        "method_text_scanned": method_text_scanned,
        "method_text_sha256": method_text_sha256,
        "violations": violations,
    }


def _override_category(key: str) -> str:
    if key in ("provider", "providers", "code_provider", "review_provider"):
        return "select_provider"
    if key in ("account", "account_id", "agy_account", "profile"):
        return "select_account"
    if key in ("model", "default_model", "code_model", "review_model", "requested_model"):
        return "impose_model_default"
    if key in ("acceptance", "acceptance_criteria", "oracle"):
        return "change_acceptance"
    if key in ("budget", "max_attempts", "max_cost", "cost_cap", "token_cap", "controller_submissions"):
        return "change_budget"
    if key in ("verifier_subject", "qa_bundle", "review_subject"):
        return "write_verifier_subject"
    if key in ("merge", "merge_pr", "auto_merge", "deploy", "publish", "delivery_authorized", "publication"):
        return "merge_or_deploy"
    return "delegate_authority"


def _evaluate_manifest_policy(
    manifest: dict[str, Any],
    *,
    role: str,
    eff_policy: dict[str, Any],
    field_prefix: str = "",
    verification_recipe_change: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Evaluate receiver role, capabilities, effects, trust, redistribution, and reviews for one node."""
    def _field(name: str) -> str:
        return f"{field_prefix}.{name}" if field_prefix else name

    node_reasons: list[dict[str, str]] = []
    if role not in manifest["supported_roles"]:
        node_reasons.append({
            "code": "unsupported_role",
            "field": _field("supported_roles"),
            "detail": f"Skill {manifest['skill_id']} does not support role {role!r}.",
        })

    allowed_caps = set(eff_policy["allowed_capabilities"])
    for cap in sorted(set(manifest["capabilities"]) - allowed_caps):
        node_reasons.append({
            "code": "unsupported_capability",
            "field": _field("capabilities"),
            "detail": f"Capability {cap!r} is not supported by the receiving policy.",
        })

    permitted_effects = set(eff_policy["permitted_effects"])
    for eff in manifest["effect_categories"]:
        if eff in FORBIDDEN_EFFECT_CATEGORIES:
            node_reasons.append({
                "code": "forbidden_effect",
                "field": _field("effect_categories"),
                "detail": f"Effect category {eff!r} is forbidden for passive methods.",
            })
        elif eff == "modify_verification_recipe":
            if not eff_policy["allow_verification_recipe_changes"]:
                node_reasons.append({
                    "code": "forbidden_effect",
                    "field": _field("effect_categories"),
                    "detail": "Verification recipe modifications are not permitted by policy.",
                })
        elif eff not in permitted_effects:
            node_reasons.append({
                "code": "forbidden_effect",
                "field": _field("effect_categories"),
                "detail": f"Effect category {eff!r} is not permitted by the receiving policy.",
            })

    trust = manifest["trust_profile"]
    if trust["mode"] != "passive_opt_in":
        node_reasons.append({
            "code": "invalid_trust_profile",
            "field": _field("trust_profile.mode"),
            "detail": "Only passive_opt_in trust profile mode may be admitted.",
        })
    if trust["auto_activate"] is not False:
        node_reasons.append({
            "code": "auto_activation_forbidden",
            "field": _field("trust_profile.auto_activate"),
            "detail": "A manifest must never auto-activate a method.",
        })
    if trust["grants_authority"] is not False:
        node_reasons.append({
            "code": "authority_grant_forbidden",
            "field": _field("trust_profile.grants_authority"),
            "detail": "A manifest must never grant authority.",
        })
    if trust["delivery_authorized"] is not False:
        node_reasons.append({
            "code": "delivery_authority_forbidden",
            "field": _field("trust_profile.delivery_authorized"),
            "detail": "A manifest must never authorize delivery.",
        })
    if trust["network_access"] != "none" and not eff_policy["allow_network"]:
        node_reasons.append({
            "code": "forbidden_effect",
            "field": _field("trust_profile.network_access"),
            "detail": "Network access is not permitted by the receiving policy.",
        })

    if manifest["license_review"]["redistribution"] not in set(eff_policy["allowed_redistribution"]):
        node_reasons.append({
            "code": "redistribution_denied",
            "field": _field("license_review.redistribution"),
            "detail": (
                f"Redistribution status {manifest['license_review']['redistribution']!r} "
                "is not allowed by policy."
            ),
        })

    # Newer/different pstack pin requires explicit prior pin_change_review.
    if _is_pstack_source(manifest["source"]) and manifest["source"]["commit"] != PSTACK_COMPARISON_PIN["commit"]:
        pcr = manifest["pin_change_review"]
        if pcr is None:
            node_reasons.append({
                "code": "pin_change_review_required",
                "field": _field("pin_change_review"),
                "detail": "Adopting a pstack pin different from 0.15.49 requires prior pin change review.",
            })
        elif pcr["status"] != "approved" or pcr["new_commit"] != manifest["source"]["commit"]:
            node_reasons.append({
                "code": "pin_change_review_unapproved",
                "field": _field("pin_change_review"),
                "detail": "pin_change_review must be approved and match the target commit.",
            })

    recipe_modified = bool(
        trust["modifies_verification_recipe"]
        or "modify_verification_recipe" in manifest["effect_categories"]
    )
    if recipe_modified:
        review, mismatch = _resolve_recipe_review(
            manifest["verification_recipe_review"], verification_recipe_change,
        )
        for item in mismatch:
            node_reasons.append({
                "code": item["code"],
                "field": _field(item["field"]),
                "detail": item["detail"],
            })
        if not mismatch:
            for item in _check_verification_recipe_review(review):
                node_reasons.append({
                    "code": item["code"],
                    "field": _field(item["field"]),
                    "detail": item["detail"],
                })

    return node_reasons


def _evaluate_dependencies(
    manifest: dict[str, Any],
    *,
    role: str,
    eff_policy: dict[str, Any],
    catalog: dict[str, dict[str, Any]],
    available_methods: set[str] | None,
) -> tuple[list[dict[str, str]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate pinned direct + transitive dependency closure without mutating inputs."""
    reasons: list[dict[str, str]] = []
    included_required: list[dict[str, Any]] = []
    included_optional: list[dict[str, Any]] = []
    omitted_optional: list[dict[str, Any]] = []

    declared: dict[str, dict[str, Any]] = {d["skill_id"]: d for d in manifest["dependencies"]}

    # Validate catalog entries eagerly where referenced.
    for dep_id in sorted(declared):
        dep = declared[dep_id]
        present_in_available = True if available_methods is None else (dep_id in available_methods)
        candidate = catalog.get(dep_id)

        if not present_in_available or candidate is None:
            if dep["required"]:
                reasons.append({
                    "code": "missing_required_method",
                    "field": f"dependencies[{dep_id}]",
                    "detail": f"Required dependency {dep_id}@{dep['version']} is missing from effective environment.",
                })
            else:
                omitted_optional.append({
                    "skill_id": dep_id,
                    "expected_version": dep["version"],
                    "expected_content_sha256": dep["content_sha256"],
                    "expected_adaptation_sha256": dep["adaptation_sha256"],
                    "reason": "optional_method_unavailable",
                })
            continue

        validate_manifest(candidate)
        mismatches: list[str] = []
        if candidate["version"] != dep["version"]:
            mismatches.append(f"version {candidate['version']!r} != pinned {dep['version']!r}")
        if candidate["content_sha256"] != dep["content_sha256"]:
            mismatches.append("content_sha256 changed")
        if candidate["adaptation_sha256"] != dep["adaptation_sha256"]:
            mismatches.append("adaptation_sha256 changed")
        if mismatches:
            reasons.append({
                "code": "changed_dependency",
                "field": f"dependencies[{dep_id}]",
                "detail": f"Pinned dependency {dep_id} drifted: {'; '.join(mismatches)}.",
            })
            # Do not skip downstream closure walk: a drifted parent must not mask
            # transitive drift, undeclared requirements, or cycles below it.
            continue

        node_reasons = _evaluate_manifest_policy(
            candidate,
            role=role,
            eff_policy=eff_policy,
            field_prefix=f"dependencies[{dep_id}]",
        )
        if node_reasons:
            if dep["required"]:
                reasons.extend(node_reasons)
            else:
                codes = sorted({r["code"] for r in node_reasons})
                omitted_optional.append({
                    "skill_id": dep_id,
                    "expected_version": dep["version"],
                    "expected_content_sha256": dep["content_sha256"],
                    "expected_adaptation_sha256": dep["adaptation_sha256"],
                    "reason": f"optional_method_ineligible:{','.join(codes)}",
                })
            continue

        entry = {
            "skill_id": dep_id,
            "version": candidate["version"],
            "content_sha256": candidate["content_sha256"],
            "adaptation_sha256": candidate["adaptation_sha256"],
            "transitive": dep["transitive"],
        }
        if dep["required"]:
            included_required.append(entry)
        else:
            included_optional.append(entry)

    # Walk catalog graph from included dependencies to catch undeclared transitive deps or cycles.
    visited: set[str] = set()
    active_stack: set[str] = set()

    def walk(node_id: str) -> None:
        if node_id in active_stack:
            reasons.append({
                "code": "dependency_cycle",
                "field": f"dependencies[{node_id}]",
                "detail": f"Cyclic dependency detected involving {node_id}.",
            })
            return
        if node_id in visited:
            return
        node = catalog.get(node_id)
        if node is None:
            return
        validate_manifest(node)
        active_stack.add(node_id)
        for sub in node["dependencies"]:
            sub_id = sub["skill_id"]
            if sub_id == manifest["skill_id"]:
                reasons.append({
                    "code": "dependency_cycle",
                    "field": f"dependencies[{node_id}]",
                    "detail": f"Transitive dependency {node_id} cycles back to root {manifest['skill_id']}.",
                })
                continue
            if sub_id not in declared:
                if sub["required"]:
                    reasons.append({
                        "code": "undeclared_transitive_dependency",
                        "field": f"dependencies[{node_id}].{sub_id}",
                        "detail": f"Required transitive dependency {sub_id}@{sub['version']} introduced by {node_id} is not pinned in root manifest.",
                    })
                else:
                    omitted_optional.append({
                        "skill_id": sub_id,
                        "expected_version": sub["version"],
                        "expected_content_sha256": sub["content_sha256"],
                        "expected_adaptation_sha256": sub["adaptation_sha256"],
                        "reason": f"undeclared_optional_transitive_via_{node_id}",
                    })
                continue
            declared_sub = declared[sub_id]
            if (
                declared_sub["version"] != sub["version"]
                or declared_sub["content_sha256"] != sub["content_sha256"]
                or declared_sub["adaptation_sha256"] != sub["adaptation_sha256"]
            ):
                reasons.append({
                    "code": "changed_dependency",
                    "field": f"dependencies[{sub_id}]",
                    "detail": f"Root pin for transitive dependency {sub_id} disagrees with {node_id}.",
                })
            if sub_id in catalog and (available_methods is None or sub_id in available_methods):
                walk(sub_id)
        active_stack.remove(node_id)
        visited.add(node_id)

    for dep_id in sorted(declared):
        if dep_id in catalog and (available_methods is None or dep_id in available_methods):
            walk(dep_id)

    # An optional (or required) dependency cannot stay included if any of its
    # own required dependencies was excluded. Recompute included_ids on each
    # iteration until a fixed point is reached.
    kept_optional = list(included_optional)
    changed = True
    while changed:
        changed = False
        included_ids = {e["skill_id"] for e in included_required} | {e["skill_id"] for e in kept_optional}
        next_required: list[dict[str, Any]] = []
        for entry in included_required:
            req_manifest = catalog.get(entry["skill_id"])
            missing_req = None
            if req_manifest is not None:
                for sub in req_manifest["dependencies"]:
                    if sub["required"] and sub["skill_id"] not in included_ids:
                        missing_req = sub["skill_id"]
                        break
            if missing_req is not None:
                changed = True
            else:
                next_required.append(entry)
        included_required = next_required
        included_ids = {e["skill_id"] for e in included_required} | {e["skill_id"] for e in kept_optional}
        next_optional: list[dict[str, Any]] = []
        for entry in kept_optional:
            opt_manifest = catalog.get(entry["skill_id"])
            missing_req = None
            if opt_manifest is not None:
                for sub in opt_manifest["dependencies"]:
                    if sub["required"] and sub["skill_id"] not in included_ids:
                        missing_req = sub["skill_id"]
                        break
            if missing_req is not None:
                omitted_optional.append({
                    "skill_id": entry["skill_id"],
                    "expected_version": entry["version"],
                    "expected_content_sha256": entry["content_sha256"],
                    "expected_adaptation_sha256": entry["adaptation_sha256"],
                    "reason": f"optional_method_ineligible:unsatisfied_required_dependency:{missing_req}",
                })
                changed = True
            else:
                next_optional.append(entry)
        kept_optional = next_optional
    included_optional = kept_optional

    # Deduplicate omitted_optional deterministically.
    dedup_omitted = list({
        (o["skill_id"], o["expected_version"], o["expected_content_sha256"], o["reason"]): o
        for o in omitted_optional
    }.values())
    dedup_omitted.sort(key=lambda o: (o["skill_id"], o["reason"]))
    included_required.sort(key=lambda o: o["skill_id"])
    included_optional.sort(key=lambda o: o["skill_id"])
    return reasons, included_required, included_optional, dedup_omitted


def _qualification_digest(admission_without_digest: dict[str, Any]) -> str:
    return sha(admission_without_digest)


def verify_admission_digest(admission: dict[str, Any]) -> bool:
    """Return True iff the admission decision's qualification_sha256 matches its canonical body."""
    if type(admission) is not dict or "qualification_sha256" not in admission:
        return False
    expected = admission["qualification_sha256"]
    body = {k: v for k, v in admission.items() if k != "qualification_sha256"}
    return type(expected) is str and HEX.fullmatch(expected) is not None and _qualification_digest(body) == expected


def _adaptation_binds_effective_sha(
    manifest: dict[str, Any],
    expected_effective_sha256: str,
    *,
    harness: str | None = None,
) -> bool:
    """Return True iff a reviewed adaptation binds expected_effective_sha256."""
    return any(
        (harness is None or a["harness"] in (harness, "generic-cli"))
        and a["patch_sha256"] == sha({
            "adaptation_id": a["adaptation_id"],
            "rendered_sha256": expected_effective_sha256,
        })
        for a in manifest["adaptations"]
    )


def _verify_method_text_binding(
    manifest: dict[str, Any],
    *,
    method_text: str | None,
    source_text: str | None,
    harness: str | None,
    expected_effective_sha256: str | None,
) -> list[dict[str, str]]:
    """Bind scanned method_text to exact manifest content_sha256 or reviewed adaptation bytes."""
    if method_text is None:
        return []
    require(type(method_text) is str, "invalid_skill_contract", "method_text must be a string or None.")
    actual_sha = hashlib.sha256(method_text.encode("utf-8")).hexdigest()
    issues: list[dict[str, str]] = []

    if harness is not None:
        require(harness in HARNESS_TARGETS, "invalid_skill_contract", f"Invalid harness target: {harness!r}.")
        adapt_harnesses = {a["harness"] for a in manifest["adaptations"]}
        if adapt_harnesses and harness not in adapt_harnesses and "generic-cli" not in adapt_harnesses:
            issues.append({
                "code": "harness_mismatch",
                "field": "adaptations",
                "detail": f"Harness {harness!r} does not match manifest adaptations {sorted(adapt_harnesses)}.",
            })

    if expected_effective_sha256 is not None:
        _require_hex64(expected_effective_sha256, "expected_effective_sha256")
        if source_text is None:
            issues.append({
                "code": "content_digest_mismatch",
                "field": "content_sha256",
                "detail": "Adapted text binding requires source_text matching manifest content_sha256.",
            })
        else:
            require(type(source_text) is str, "invalid_skill_contract", "source_text must be a string or None.")
            src_sha = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
            if src_sha != manifest["content_sha256"]:
                issues.append({
                    "code": "content_digest_mismatch",
                    "field": "content_sha256",
                    "detail": "Supplied source_text does not match manifest content_sha256.",
                })
        if not manifest["adaptations"]:
            issues.append({
                "code": "content_digest_mismatch",
                "field": "adaptations",
                "detail": "Adapted text binding requires reviewed adaptations in the manifest.",
            })
        elif not _adaptation_binds_effective_sha(
            manifest, expected_effective_sha256, harness=harness
        ):
            issues.append({
                "code": "content_digest_mismatch",
                "field": "adaptations",
                "detail": "expected_effective_sha256 is not bound by the manifest's reviewed adaptations.",
            })
        if actual_sha != expected_effective_sha256:
            issues.append({
                "code": "content_digest_mismatch",
                "field": "method_text",
                "detail": "Scanned method_text digest does not match expected_effective_sha256.",
            })
        return issues

    # Unchanged source path: scanned UTF-8 bytes must match manifest content_sha256 exactly.
    if actual_sha != manifest["content_sha256"]:
        issues.append({
            "code": "content_digest_mismatch",
            "field": "content_sha256",
            "detail": "Scanned method_text SHA-256 does not match manifest content_sha256.",
        })
    return issues


def evaluate_admission(
    manifest: dict[str, Any],
    *,
    role: str,
    policy: dict[str, Any] | None = None,
    catalog: dict[str, dict[str, Any]] | None = None,
    available_methods: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    optional_methods: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    method_text: str | None = None,
    claimed_overrides: dict[str, Any] | None = None,
    verification_recipe_change: dict[str, Any] | None = None,
    source_text: str | None = None,
    harness: str | None = None,
    expected_effective_sha256: str | None = None,
) -> dict[str, Any]:
    """Deterministically evaluate a skill manifest before dispatch.

    Structural violations raise ``Refusal``. Policy, capability, effect,
    dependency, pin-review, license, and non-escalation failures return a
    closed ``blocked`` admission record with ``blocked_pre_dispatch=True`` and
    ``dispatch_allowed=False``.
    """
    validate_manifest(manifest)
    require(type(role) is str and role in ROLES, "invalid_role", f"Unknown role: {role!r}.")
    # Fail-closed default: policy=None denies all capabilities rather than trusting manifest claims.
    eff_policy = default_policy() if policy is None else validate_policy(policy)
    cat = {} if catalog is None else dict(catalog)
    avail = None if available_methods is None else set(available_methods)

    reasons: list[dict[str, str]] = _evaluate_manifest_policy(
        manifest,
        role=role,
        eff_policy=eff_policy,
        verification_recipe_change=verification_recipe_change,
    )

    dep_reasons, incl_req, incl_opt, omitted_opt = _evaluate_dependencies(
        manifest,
        role=role,
        eff_policy=eff_policy,
        catalog=cat,
        available_methods=avail,
    )
    reasons.extend(dep_reasons)

    # Explicitly account for caller-requested optional methods omitted from effective context.
    for opt in optional_methods:
        require(type(opt) is dict, "invalid_skill_contract", "optional_methods items must be dicts.")
        _exact_keys(opt, frozenset({"skill_id", "version", "content_sha256", "adaptation_sha256"}), "optional_method")
        opt_id = _require_id(opt["skill_id"], "optional_method.skill_id")
        _require_version(opt["version"], "optional_method.version")
        _require_hex64(opt["content_sha256"], "optional_method.content_sha256")
        _require_hex64(opt["adaptation_sha256"], "optional_method.adaptation_sha256")
        present = (avail is None or opt_id in avail) and opt_id in cat
        if not present:
            omitted_opt.append({
                "skill_id": opt_id,
                "expected_version": opt["version"],
                "expected_content_sha256": opt["content_sha256"],
                "expected_adaptation_sha256": opt["adaptation_sha256"],
                "reason": "requested_optional_method_unavailable",
            })
        else:
            cand = cat[opt_id]
            validate_manifest(cand)
            if (
                cand["version"] != opt["version"]
                or cand["content_sha256"] != opt["content_sha256"]
                or cand["adaptation_sha256"] != opt["adaptation_sha256"]
            ):
                reasons.append({
                    "code": "changed_dependency",
                    "field": f"optional_methods[{opt_id}]",
                    "detail": f"Optional method {opt_id} drifted from its pinned version or digest.",
                })
            else:
                opt_reasons = _evaluate_manifest_policy(
                    cand,
                    role=role,
                    eff_policy=eff_policy,
                    field_prefix=f"optional_methods[{opt_id}]",
                )
                opt_dep_reasons, opt_incl_req, opt_incl_opt, opt_omitted = _evaluate_dependencies(
                    cand,
                    role=role,
                    eff_policy=eff_policy,
                    catalog=cat,
                    available_methods=avail,
                )
                integrity_dep_codes = {
                    "changed_dependency",
                    "dependency_cycle",
                    "undeclared_transitive_dependency",
                }
                for dep_r in opt_dep_reasons:
                    if dep_r["code"] in integrity_dep_codes:
                        reasons.append(dep_r)
                policy_opt_dep_reasons = [
                    dep_r for dep_r in opt_dep_reasons if dep_r["code"] not in integrity_dep_codes
                ]
                combined_opt_reasons = opt_reasons + policy_opt_dep_reasons
                if combined_opt_reasons:
                    codes = sorted({r["code"] for r in combined_opt_reasons})
                    omitted_opt.append({
                        "skill_id": opt_id,
                        "expected_version": opt["version"],
                        "expected_content_sha256": opt["content_sha256"],
                        "expected_adaptation_sha256": opt["adaptation_sha256"],
                        "reason": f"requested_optional_method_ineligible:{','.join(codes)}",
                    })
                elif (
                    all(existing["skill_id"] != opt_id for existing in incl_opt)
                    and all(existing["skill_id"] != opt_id for existing in incl_req)
                ):
                    incl_opt.append({
                        "skill_id": opt_id,
                        "version": cand["version"],
                        "content_sha256": cand["content_sha256"],
                        "adaptation_sha256": cand["adaptation_sha256"],
                        "transitive": False,
                    })
                    for sub_entry in opt_incl_req + opt_incl_opt:
                        sub_id = sub_entry["skill_id"]
                        if (
                            sub_id != manifest["skill_id"]
                            and all(existing["skill_id"] != sub_id for existing in incl_opt)
                            and all(existing["skill_id"] != sub_id for existing in incl_req)
                        ):
                            incl_opt.append({
                                "skill_id": sub_id,
                                "version": sub_entry["version"],
                                "content_sha256": sub_entry["content_sha256"],
                                "adaptation_sha256": sub_entry["adaptation_sha256"],
                                "transitive": True,
                            })
                    omitted_opt.extend(opt_omitted)

    omitted_opt = list({
        (o["skill_id"], o["expected_version"], o["expected_content_sha256"], o["reason"]): o
        for o in omitted_opt
    }.values())
    omitted_opt.sort(key=lambda o: (o["skill_id"], o["reason"]))
    incl_opt.sort(key=lambda o: o["skill_id"])

    # Recompute effective capabilities and effects across root + all included methods.
    included_manifests: list[dict[str, Any]] = [manifest]
    for inc in incl_req + incl_opt:
        inc_manifest = cat.get(inc["skill_id"])
        if inc_manifest is not None:
            included_manifests.append(inc_manifest)
    effective_capabilities = sorted({
        cap for m in included_manifests for cap in m["capabilities"]
    })
    effective_effects = sorted({
        eff for m in included_manifests for eff in m["effect_categories"]
    })
    effective_evidence = sorted({
        ev for m in included_manifests for ev in m["expected_evidence"]
    })

    reasons.extend(
        _verify_method_text_binding(
            manifest,
            method_text=method_text,
            source_text=source_text,
            harness=harness,
            expected_effective_sha256=expected_effective_sha256,
        )
    )

    non_esc = check_non_escalation(
        method_text=method_text,
        manifest=manifest,
        claimed_overrides=claimed_overrides,
        verification_recipe_change=verification_recipe_change,
    )
    if not non_esc["passed"]:
        for viol in non_esc["violations"]:
            reasons.append({
                "code": "non_escalation_violation",
                "field": viol["source"],
                "detail": f"{viol['category']}: {viol['detail']}",
            })

    # Deduplicate reasons deterministically.
    unique_reasons = list({(r["code"], r["field"], r["detail"]): r for r in reasons}.values())
    unique_reasons.sort(key=lambda r: (r["code"], r["field"], r["detail"]))

    admitted = len(unique_reasons) == 0
    body: dict[str, Any] = {
        "schema": ADMISSION_SCHEMA,
        "decision": "admitted" if admitted else "blocked",
        "dispatch_allowed": admitted,
        "blocked_pre_dispatch": not admitted,
        "activated": False,
        "grants_authority": False,
        "delivery_authorized": False,
        "publication": None,
        "fabricated_passes": 0,
        "skill_id": manifest["skill_id"],
        "version": manifest["version"],
        "role": role,
        "manifest_sha256": manifest_digest(manifest),
        "policy_sha256": sha(eff_policy),
        "content_sha256": manifest["content_sha256"],
        "adaptation_sha256": manifest["adaptation_sha256"],
        "reasons": unique_reasons,
        "effective_context": {
            "included_required_methods": incl_req,
            "included_optional_methods": incl_opt,
            "omitted_optional_methods": omitted_opt,
            "declared_capabilities": effective_capabilities,
            "declared_effects": effective_effects,
            "expected_evidence": effective_evidence,
            "adaptations_applied": [
                {
                    "adaptation_id": a["adaptation_id"],
                    "harness": a["harness"],
                    "kind": a["kind"],
                    "patch_sha256": a["patch_sha256"],
                }
                for a in manifest["adaptations"]
            ],
        },
        "non_escalation": non_esc,
    }
    body["qualification_sha256"] = _qualification_digest(body)
    return body


def _decision_digest(decision_without_digest: dict[str, Any]) -> str:
    return sha(decision_without_digest)


def verify_decision_digest(decision_record: dict[str, Any]) -> bool:
    """Return True iff decision_sha256 matches the canonical decision record body."""
    if type(decision_record) is not dict or set(decision_record) != _DECISION_FIELDS:
        return False
    expected = decision_record["decision_sha256"]
    body = {k: v for k, v in decision_record.items() if k != "decision_sha256"}
    return type(expected) is str and HEX.fullmatch(expected) is not None and _decision_digest(body) == expected


def record_decision(
    manifest: dict[str, Any],
    admission: dict[str, Any],
    *,
    decision: str,
    reviewer: str,
    reviewed_at: str,
    rationale: str,
    review_conditions: list[str] | tuple[str, ...] = (),
    policy: dict[str, Any] | None = None,
    role: str | None = None,
    expected_effective_sha256: str | None = None,
) -> dict[str, Any]:
    """Create a closed, digested adoption/deferral/rejection decision record.

    A decision record NEVER activates a method or grants authority by itself.
    """
    validate_manifest(manifest)
    require(
        verify_admission_digest(admission),
        "invalid_qualification_digest",
        "Admission qualification_sha256 does not verify against its canonical body.",
    )
    require(
        admission.get("schema") == ADMISSION_SCHEMA
        and type(admission.get("reasons")) is list
        and type(admission.get("blocked_pre_dispatch")) is bool
        and type(admission.get("dispatch_allowed")) is bool,
        "invalid_admission_record",
        "Admission record is missing required closed fields.",
    )
    if policy is not None:
        validate_policy(policy)
        require(
            admission.get("policy_sha256") == sha(policy),
            "policy_mismatch",
            "Admission policy_sha256 does not match the supplied reviewing policy.",
        )
    if role is not None:
        require(type(role) is str and role in ROLES, "invalid_role", f"Unknown role: {role!r}.")
        require(
            admission.get("role") == role,
            "role_mismatch",
            "Admission role does not match the supplied reviewing role.",
        )
    m_sha = manifest_digest(manifest)
    require(
        admission["manifest_sha256"] == m_sha
        and admission["skill_id"] == manifest["skill_id"]
        and admission["version"] == manifest["version"]
        and admission["content_sha256"] == manifest["content_sha256"]
        and admission["adaptation_sha256"] == manifest["adaptation_sha256"],
        "manifest_mismatch",
        "Admission record does not correspond to the supplied manifest.",
    )
    require(decision in DECISION_STATUSES, "invalid_decision", f"Unknown decision status: {decision!r}.")
    if decision == "adopted_passive_opt_in":
        require(
            admission["decision"] == "admitted"
            and admission["dispatch_allowed"] is True
            and admission["blocked_pre_dispatch"] is False
            and len(admission["reasons"]) == 0,
            "cannot_adopt_blocked_method",
            "Only a fully admitted method may receive adopted_passive_opt_in status.",
        )
        non_esc = admission.get("non_escalation")
        require(
            type(non_esc) is dict
            and non_esc.get("passed") is True
            and non_esc.get("authority_surface_unchanged") is True
            and non_esc.get("method_text_scanned") is True
            and type(non_esc.get("method_text_sha256")) is str
            and HEX.fullmatch(non_esc["method_text_sha256"]) is not None,
            "method_text_scan_required",
            "Adopting a method requires a passing non-escalation scan over actual method_text.",
        )
        expected_sha = manifest["content_sha256"]
        if expected_effective_sha256 is not None:
            _require_hex64(expected_effective_sha256, "expected_effective_sha256")
            require(
                _adaptation_binds_effective_sha(manifest, expected_effective_sha256),
                "content_digest_mismatch",
                "expected_effective_sha256 is not bound by the manifest's reviewed adaptations.",
            )
            expected_sha = expected_effective_sha256
        require(
            non_esc["method_text_sha256"] == expected_sha,
            "content_digest_mismatch",
            "Scanned method_text digest does not match expected manifest or adapted content digest.",
        )
    _non_empty_str(reviewer, "decision.reviewer")
    _require_date(reviewed_at, "decision.reviewed_at")
    _non_empty_str(rationale, "decision.rationale")
    conds = list(review_conditions)
    for item in conds:
        _non_empty_str(item, "decision.review_conditions")

    body: dict[str, Any] = {
        "schema": DECISION_SCHEMA,
        "skill_id": manifest["skill_id"],
        "version": manifest["version"],
        "decision": decision,
        "manifest_sha256": m_sha,
        "policy_sha256": admission["policy_sha256"],
        "qualification_sha256": admission["qualification_sha256"],
        "content_sha256": manifest["content_sha256"],
        "adaptation_sha256": manifest["adaptation_sha256"],
        "comparison_pin_commit": PSTACK_COMPARISON_PIN["commit"],
        "reviewed_at": reviewed_at,
        "reviewer": reviewer,
        "rationale": rationale,
        "review_conditions": sorted(set(conds)),
        "activated": False,
        "grants_authority": False,
        "delivery_authorized": False,
        "publication": None,
    }
    body["decision_sha256"] = _decision_digest(body)
    return body


def _pstack_manifest(
    *,
    skill_id: str,
    rel_path: str,
    supported_roles: list[str],
    capabilities: list[str],
    effect_categories: list[str],
    expected_evidence: list[str],
    adaptations: list[dict[str, Any]] | None = None,
    dependencies: list[dict[str, Any]] | None = None,
    modifies_verification_recipe: bool = False,
    redistribution: str = "permitted_with_notice",
    trust_mode: str = "passive_opt_in",
) -> dict[str, Any]:
    meta = PSTACK_0_15_49_FILES[rel_path]
    adapt_list = [] if adaptations is None else adaptations
    dep_list = [] if dependencies is None else dependencies
    return {
        "schema": SKILL_MANIFEST_SCHEMA,
        "skill_id": skill_id,
        "version": "0.15.49",
        "source": {
            "repository": PSTACK_COMPARISON_PIN["repository"],
            "commit": PSTACK_COMPARISON_PIN["commit"],
            "path": rel_path,
            "git_blob_sha": meta["git_blob_sha"],
            "ref_type": "upstream_pinned",
        },
        "content_sha256": meta["sha256"],
        "adaptation_sha256": compute_adaptation_digest(adapt_list),
        "license_review": {
            "spdx": "MIT",
            "license_path": "pstack/LICENSE",
            "license_sha256": PSTACK_COMPARISON_PIN["license_sha256"],
            "redistribution": redistribution,
            "attribution_required": True,
            "reviewed_at": "2026-12-21",
            "reviewer": "manager-sensei-slice-8-review",
            "notes": "Upstream pstack/LICENSE is MIT (Copyright (c) 2026 Lauren Tan); keep copyright and permission notice.",
        },
        "comparison_pin": dict(PSTACK_COMPARISON_PIN),
        "dependencies": dep_list,
        "supported_roles": sorted(supported_roles),
        "input_schema": {
            "schema_id": "sensei.task/1.0",
            "version": "1.0",
            "digest": sha({"schema": "sensei.task/1.0", "role_input": skill_id}),
        },
        "output_schema": {
            "schema_id": "sensei.result/1.0",
            "version": "1.0",
            "digest": sha({"schema": "sensei.result/1.0", "role_output": skill_id}),
        },
        "capabilities": sorted(capabilities),
        "effect_categories": sorted(effect_categories),
        "trust_profile": {
            "mode": trust_mode,
            "auto_activate": False,
            "grants_authority": False,
            "delivery_authorized": False,
            "publication": None,
            "network_access": "none",
            "data_classification": "public",
            "modifies_verification_recipe": modifies_verification_recipe,
        },
        "expected_evidence": sorted(expected_evidence),
        "adaptations": adapt_list,
        "pin_change_review": None,
        "verification_recipe_review": None,
    }


def _make_adaptation(
    adaptation_id: str,
    harness: str,
    kind: str,
    summary: str,
    upstream_section: str,
    patch_note: str,
) -> dict[str, Any]:
    return {
        "adaptation_id": adaptation_id,
        "harness": harness,
        "kind": kind,
        "summary": summary,
        "upstream_section": upstream_section,
        "patch_sha256": sha({"adaptation_id": adaptation_id, "patch_note": patch_note}),
        "preserves_upstream_content": True,
    }


def build_pstack_0_15_49_catalog() -> dict[str, dict[str, Any]]:
    """Build the verified passive reference catalog for pinned ``pstack 0.15.49``."""
    entries = [
        _pstack_manifest(
            skill_id="pstack.principle-prove-it-works",
            rel_path="pstack/skills/principle-prove-it-works/SKILL.md",
            supported_roles=["code", "qa", "review"],
            capabilities=["qualify_evidence"],
            effect_categories=["emit_report", "read_evidence", "read_source"],
            expected_evidence=["native_receipt", "verification_output"],
            adaptations=[
                _make_adaptation(
                    "bind-passive-prove-it-works",
                    "generic-cli",
                    "bind_passive_prompt",
                    "Expose as passive opt-in checklist; never auto-activate.",
                    "SKILL.md#body",
                    "passive_opt_in_only:true",
                ),
            ],
        ),
        _pstack_manifest(
            skill_id="pstack.principle-test-behavior-not-implementation",
            rel_path="pstack/skills/principle-test-behavior-not-implementation/SKILL.md",
            supported_roles=["code", "qa"],
            capabilities=["design_behavioral_tests"],
            effect_categories=["emit_report", "local_test", "read_source"],
            expected_evidence=["developer_tests", "native_receipt"],
            adaptations=[
                _make_adaptation(
                    "bind-passive-test-behavior",
                    "generic-cli",
                    "bind_passive_prompt",
                    "Expose as passive opt-in test design checklist.",
                    "SKILL.md#body",
                    "passive_opt_in_only:true",
                ),
            ],
        ),
        _pstack_manifest(
            skill_id="pstack.tdd",
            rel_path="pstack/skills/tdd/SKILL.md",
            supported_roles=["code"],
            capabilities=["propose_patch"],
            effect_categories=["local_test", "read_source", "workspace_write"],
            expected_evidence=["developer_tests", "native_receipt", "patch"],
            adaptations=[
                _make_adaptation(
                    "bind-passive-tdd",
                    "code-sensei",
                    "bind_passive_prompt",
                    "Bind as opt-in red-green guidance within approved Code write scope.",
                    "SKILL.md#body",
                    "passive_opt_in_only:true;scope:approved_write_paths",
                ),
            ],
        ),
        _pstack_manifest(
            skill_id="pstack.blast-radius",
            rel_path="pstack/skills/blast-radius/SKILL.md",
            supported_roles=["code", "review"],
            capabilities=["analyze_blast_radius"],
            effect_categories=["emit_report", "read_source"],
            expected_evidence=["assessment", "native_receipt"],
            adaptations=[
                _make_adaptation(
                    "strip-arena-multi-model",
                    "review-sensei",
                    "strip_model_default",
                    "Strip step 6 multi-model arena fan-out before any adoption.",
                    "SKILL.md#L38",
                    "omit:arena_multi_model_fanout",
                ),
            ],
        ),
        _pstack_manifest(
            skill_id="pstack.create-verification-skill",
            rel_path="pstack/skills/create-verification-skill/SKILL.md",
            supported_roles=["qa"],
            capabilities=["author_verification_recipe"],
            effect_categories=["emit_report", "modify_verification_recipe", "read_source", "workspace_write"],
            expected_evidence=["qa_bundle_manifest", "qa_export"],
            modifies_verification_recipe=True,
        ),
        _pstack_manifest(
            skill_id="pstack.maintain-verification-skill",
            rel_path="pstack/skills/maintain-verification-skill/SKILL.md",
            supported_roles=["qa"],
            capabilities=["maintain_verification_recipe"],
            effect_categories=["delegate_authority", "modify_verification_recipe", "read_source", "workspace_write"],
            expected_evidence=["qa_bundle_manifest", "qa_export"],
            modifies_verification_recipe=True,
        ),
        _pstack_manifest(
            skill_id="pstack.poteto-mode",
            rel_path="pstack/skills/poteto-mode/SKILL.md",
            supported_roles=["manager"],
            capabilities=["orchestrate_subagents"],
            effect_categories=["delegate_authority", "impose_model_default", "read_source"],
            expected_evidence=["native_receipt"],
        ),
        _pstack_manifest(
            skill_id="pstack.swarm",
            rel_path="pstack/skills/swarm/SKILL.md",
            supported_roles=["manager"],
            capabilities=["orchestrate_subagents"],
            effect_categories=["delegate_authority", "impose_model_default", "network_egress"],
            expected_evidence=["native_receipt"],
        ),
        _pstack_manifest(
            skill_id="pstack.setup-pstack",
            rel_path="pstack/skills/setup-pstack/SKILL.md",
            supported_roles=["manager"],
            capabilities=["configure_models"],
            effect_categories=["change_budget", "impose_model_default", "workspace_write"],
            expected_evidence=["native_receipt"],
        ),
        _pstack_manifest(
            skill_id="pstack.arena",
            rel_path="pstack/skills/arena/SKILL.md",
            supported_roles=["code"],
            capabilities=["multi_candidate_fanout"],
            effect_categories=["change_budget", "delegate_authority", "impose_model_default"],
            expected_evidence=["native_receipt"],
        ),
    ]
    return {entry["skill_id"]: validate_manifest(entry) for entry in entries}


def build_reviewed_catalog_decisions() -> list[dict[str, Any]]:
    """Return the reviewed adoption/deferral/rejection decisions for ``pstack 0.15.49``."""
    catalog = build_pstack_0_15_49_catalog()
    policy = default_policy(
        allowed_capabilities=[
            "analyze_blast_radius",
            "design_behavioral_tests",
            "propose_patch",
            "qualify_evidence",
        ]
    )
    specs = [
        (
            "pstack.principle-prove-it-works",
            "code",
            "adopted_passive_opt_in",
            "Narrow passive verification discipline; MIT licensed; zero authority or model overrides.",
            ["Passive opt-in only; does not activate automatically or modify acceptance oracles."],
        ),
        (
            "pstack.principle-test-behavior-not-implementation",
            "code",
            "adopted_passive_opt_in",
            "Narrow passive behavioral testing discipline; MIT licensed; zero escalation surface.",
            ["Passive opt-in only; does not substitute for frozen QA acceptance checks."],
        ),
        (
            "pstack.tdd",
            "code",
            "adopted_passive_opt_in",
            "Narrow passive red-green workflow scoped to approved Code write paths; MIT licensed.",
            ["Passive opt-in only; Code owns execution claim, workspace, and test oracle."],
        ),
        (
            "pstack.blast-radius",
            "review",
            "deferred",
            "Useful concept, but upstream line 38 suggests multi-model arena fan-out; defer pending stripped adaptation.",
            ["Remove multi-model arena recommendation and verify adapted prompt text with non-escalation check."],
        ),
        (
            "pstack.create-verification-skill",
            "qa",
            "deferred",
            "Generates verification recipes; requires normal Code review before oracle freeze.",
            ["Bind normal Code review record before oracle freeze for any recipe mutation."],
        ),
        (
            "pstack.maintain-verification-skill",
            "qa",
            "deferred",
            "Spawns parallel subagents and updates verification recipes; conflicts with single-writer and pre-oracle review rules.",
            ["Strip subagent delegation and require normal Code review before oracle freeze."],
        ),
        (
            "pstack.poteto-mode",
            "manager",
            "deferred",
            "Contains hardcoded upstream model defaults (opus/fable/gemini) and poteto-agent subagent spawning directives.",
            ["Incompatible with Sensei non-escalation policy without full decomposition into passive leaf skills."],
        ),
        (
            "pstack.swarm",
            "manager",
            "deferred",
            "Reads ~/.cursor/rules/pstack-models.mdc model defaults and spawns cloud subagent workers.",
            ["Incompatible with budgeted single-submission routing and non-escalation policy."],
        ),
        (
            "pstack.setup-pstack",
            "manager",
            "rejected",
            "Writes an always-applied rule overriding model selection and reasoning budget per role.",
            ["Directly violates non-escalation: cannot impose model defaults or alter budgets."],
        ),
        (
            "pstack.arena",
            "code",
            "deferred",
            "Parallel multi-candidate model fan-out conflicts with single-submission budget envelope.",
            ["Re-evaluate only if a future approved multi-candidate budget policy exists."],
        ),
    ]
    decisions: list[dict[str, Any]] = []
    for skill_id, role, status, rationale, conditions in specs:
        manifest = catalog[skill_id]
        method_text = PSTACK_0_15_49_ADOPTED_TEXTS.get(skill_id)
        if status == "adopted_passive_opt_in":
            require(
                method_text is not None,
                "method_text_scan_required",
                f"Adopted skill {skill_id} must supply exact pinned upstream method_text.",
            )
            actual_sha = hashlib.sha256(method_text.encode("utf-8")).hexdigest()
            require(
                actual_sha == manifest["content_sha256"],
                "content_digest_mismatch",
                f"Bundled upstream text for {skill_id} does not match pinned content_sha256.",
            )
        admission = evaluate_admission(
            manifest,
            role=role,
            policy=policy,
            catalog=catalog,
            method_text=method_text,
        )
        decisions.append(
            record_decision(
                manifest,
                admission,
                decision=status,
                reviewer="manager-sensei-slice-8-review",
                reviewed_at="2026-12-21",
                rationale=rationale,
                review_conditions=conditions,
                policy=policy,
            )
        )
    return decisions


METHOD_PACK_INDEX_SCHEMA = "sensei.manager.method-pack-index/1.0"
METHOD_PACK_MATRIX_SCHEMA = "sensei.manager.method-pack-role-matrix/1.0"
METHOD_PACK_SELECTION_SCHEMA = "sensei.manager.method-pack-selection/1.0"

PSTACK_MIT_NOTICE = (
    "MIT License\n\n"
    "Copyright (c) 2026 Lauren Tan\n\n"
    "Permission is hereby granted, free of charge, to any person obtaining a copy\n"
    "of this software and associated documentation files (the \"Software\"), to deal\n"
    "in the Software without restriction, including without limitation the rights\n"
    "to use, copy, modify, merge, publish, distribute, sublicense, and/or sell\n"
    "copies of the Software, and to permit persons to whom the Software is\n"
    "furnished to do so, subject to the following conditions:\n\n"
    "The above copyright notice and this permission notice shall be included in all\n"
    "copies or substantial portions of the Software.\n\n"
    "THE SOFTWARE IS PROVIDED \"AS IS\", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR\n"
    "IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,\n"
    "FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE\n"
    "AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER\n"
    "LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,\n"
    "OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE\n"
    "SOFTWARE.\n"
)

OPT_IN_METHOD_SLUGS: dict[str, str] = {
    "pstack.principle-prove-it-works": "prove-it-works",
    "pstack.principle-test-behavior-not-implementation": "test-behavior-not-implementation",
    "pstack.tdd": "tdd-bug-fix",
}


def default_role_policy(role: str) -> dict[str, Any]:
    """Return the canonical passive opt-in policy for a Sensei role."""
    require(type(role) is str and role in ROLES, "invalid_role", f"Unknown role: {role!r}.")
    if role == "code":
        return default_policy(
            allowed_capabilities=["design_behavioral_tests", "propose_patch", "qualify_evidence"],
        )
    if role == "qa":
        return {
            "allowed_capabilities": ["design_behavioral_tests", "qualify_evidence"],
            "permitted_effects": ["emit_report", "local_test", "read_evidence", "read_source"],
            "allowed_redistribution": sorted(ALLOWED_REDISTRIBUTION),
            "allow_network": False,
            "allow_verification_recipe_changes": False,
        }
    if role == "review":
        return {
            "allowed_capabilities": ["qualify_evidence"],
            "permitted_effects": ["emit_report", "read_evidence", "read_source"],
            "allowed_redistribution": sorted(ALLOWED_REDISTRIBUTION),
            "allow_network": False,
            "allow_verification_recipe_changes": False,
        }
    # Manager is coordinator-only; passive leaf methods are blocked for manager.
    return {
        "allowed_capabilities": [],
        "permitted_effects": ["emit_report", "read_evidence"],
        "allowed_redistribution": sorted(ALLOWED_REDISTRIBUTION),
        "allow_network": False,
        "allow_verification_recipe_changes": False,
    }


_ROLE_REVIEW_RECORD_FIELDS = frozenset({
    "reviewer",
    "decision_ref",
    "decided_at",
    "skill_id",
    "role",
    "content_sha256",
    "policy_sha256",
    "qualification_sha256",
    "decision",
})

_ALLOWED_HUMAN_ROLE_DECISIONS = frozenset({
    "adopted_passive_opt_in",
    "deferred",
    "rejected",
})

_INTEGRITY_BLOCK_CODES = frozenset({
    "changed_dependency",
    "content_digest_mismatch",
    "dependency_cycle",
    "harness_mismatch",
    "missing_required_method",
    "non_escalation_violation",
    "undeclared_transitive_dependency",
})


def _validate_role_decisions(
    role_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Validate optional role-specific human review records before digest binding."""
    if role_decisions is None:
        return {}
    require(
        isinstance(role_decisions, (list, tuple)),
        "invalid_skill_contract",
        "role_decisions must be a list or tuple of review records.",
    )
    by_cell: dict[tuple[str, str], dict[str, Any]] = {}
    for rec in role_decisions:
        _exact_keys(rec, _ROLE_REVIEW_RECORD_FIELDS, "role_decision")
        _non_empty_str(rec["reviewer"], "role_decision.reviewer")
        _non_empty_str(rec["decision_ref"], "role_decision.decision_ref")
        _require_date(rec["decided_at"], "role_decision.decided_at")
        skill_id = _require_id(rec["skill_id"], "role_decision.skill_id")
        require(
            skill_id in OPT_IN_METHOD_SLUGS,
            "unknown_role_decision_target",
            f"Unknown opt-in method skill_id: {skill_id!r}.",
        )
        role = rec["role"]
        require(type(role) is str and role in ROLES, "invalid_role", f"Unknown role: {role!r}.")
        _require_hex64(rec["content_sha256"], "role_decision.content_sha256")
        _require_hex64(rec["policy_sha256"], "role_decision.policy_sha256")
        _require_hex64(rec["qualification_sha256"], "role_decision.qualification_sha256")
        require(
            type(rec["decision"]) is str and rec["decision"] in _ALLOWED_HUMAN_ROLE_DECISIONS,
            "invalid_decision",
            f"Invalid role_decision.decision: {rec['decision']!r}.",
        )
        key = (skill_id, role)
        require(
            key not in by_cell,
            "duplicate_role_decision",
            f"Duplicate human review record for ({skill_id}, {role}).",
        )
        by_cell[key] = dict(rec)
    return by_cell


# Owner-reviewed passive opt-in role decisions for pinned pstack 0.15.49 (#98).
# Each record is validated through the exact same closed digest-binding path in
# evaluate_opt_in_role_matrix(). Pass role_decisions=() to inspect the
# unreviewed baseline where these 3 cells remain pending_human_review.
PSTACK_0_15_49_ROLE_DECISIONS: tuple[dict[str, str], ...] = (
    {
        "skill_id": "pstack.principle-prove-it-works",
        "role": "qa",
        "decision": "adopted_passive_opt_in",
        "reviewer": "malsabbagh",
        "decision_ref": "owner-review:manager-sensei#98:2026-12-22",
        "decided_at": "2026-12-22T04:51:01Z",
        "content_sha256": "3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25",
        "policy_sha256": "f4ef042111c2dcd43d7160085551d53bf611b4235079f8296c4ab74fb63c6cd7",
        "qualification_sha256": "f229239b48d0ce08972adf5d995a49f4619b71139c040c577a5da999e7046d2a",
    },
    {
        "skill_id": "pstack.principle-prove-it-works",
        "role": "review",
        "decision": "adopted_passive_opt_in",
        "reviewer": "malsabbagh",
        "decision_ref": "owner-review:manager-sensei#98:2026-12-22",
        "decided_at": "2026-12-22T04:51:01Z",
        "content_sha256": "3d6c482e341974cfcb8d19ebf66fb1d4274d8673af35e36d3c231a6aa9e03f25",
        "policy_sha256": "32597ee8929cf9e5c2c1393d4a602fd8a6559f86ef1c7b0c7407b12f4b95f550",
        "qualification_sha256": "4f9b2122bf48f893068638a70e4fb339fc28a2129c8992dad97ee4b606bf68ca",
    },
    {
        "skill_id": "pstack.principle-test-behavior-not-implementation",
        "role": "qa",
        "decision": "adopted_passive_opt_in",
        "reviewer": "malsabbagh",
        "decision_ref": "owner-review:manager-sensei#98:2026-12-22",
        "decided_at": "2026-12-22T04:51:01Z",
        "content_sha256": "42afc1a2c7176363b6410cfde06a9fd3e96f5022ba86bdb8de4838ad65c2442d",
        "policy_sha256": "f4ef042111c2dcd43d7160085551d53bf611b4235079f8296c4ab74fb63c6cd7",
        "qualification_sha256": "8087bd852a20f885567b95ab9e4b371aade74526a8c7e08d67752de3b8aeb86c",
    },
)


def evaluate_opt_in_role_matrix(
    *,
    role_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> dict[str, Any]:
    """Evaluate all 12 (method x role) combinations for the 3 opt-in methods.

    An offline evaluation never claims an agent loaded a method. Existing Code
    adoptions retain their reviewed decision status. When ``role_decisions`` is
    ``None`` (default), the owner-reviewed ``PSTACK_0_15_49_ROLE_DECISIONS``
    records are applied through the exact same strict digest-binding path.
    Passing ``role_decisions=()`` explicitly yields the pre-decision baseline
    with the 3 eligible QA/Review cells marked ``pending_human_review``. Any
    custom ``role_decisions`` sequence is strictly validated against the live
    cell's content, policy, and qualification digests.
    """
    effective_role_decisions = (
        PSTACK_0_15_49_ROLE_DECISIONS if role_decisions is None else role_decisions
    )
    supplied_reviews = _validate_role_decisions(effective_role_decisions)
    catalog = build_pstack_0_15_49_catalog()
    reviewed_code = {
        d["skill_id"]: d
        for d in build_reviewed_catalog_decisions()
        if d["decision"] == "adopted_passive_opt_in"
    }
    ordered_methods = (
        "pstack.principle-prove-it-works",
        "pstack.principle-test-behavior-not-implementation",
        "pstack.tdd",
    )
    ordered_roles = ("code", "qa", "review", "manager")
    evaluations: list[dict[str, Any]] = []

    for skill_id in ordered_methods:
        manifest = catalog[skill_id]
        method_text = PSTACK_0_15_49_ADOPTED_TEXTS[skill_id]
        effective_sha = hashlib.sha256(method_text.encode("utf-8")).hexdigest()
        for role in ordered_roles:
            policy = default_role_policy(role)
            admission = evaluate_admission(
                manifest,
                role=role,
                policy=policy,
                catalog=catalog,
                method_text=method_text,
            )
            eligible = admission["decision"] == "admitted"
            human_rec = supplied_reviews.get((skill_id, role))
            human_review_meta: dict[str, str] | None = None
            if human_rec is not None:
                require(
                    human_rec["content_sha256"] == manifest["content_sha256"],
                    "content_digest_mismatch",
                    f"Human review content_sha256 for ({skill_id}, {role}) does not match live method bytes.",
                )
                require(
                    human_rec["policy_sha256"] == admission["policy_sha256"],
                    "policy_mismatch",
                    f"Human review policy_sha256 for ({skill_id}, {role}) does not match live role policy.",
                )
                require(
                    human_rec["qualification_sha256"] == admission["qualification_sha256"],
                    "invalid_qualification_digest",
                    f"Human review qualification_sha256 for ({skill_id}, {role}) does not match live evaluation.",
                )
                if not eligible and human_rec["decision"] == "adopted_passive_opt_in":
                    raise Refusal(
                        "cannot_adopt_blocked_method",
                        f"Human approval cannot adopt blocked cell ({skill_id}, {role}).",
                    )
                review_decision = human_rec["decision"]
                review_status = (
                    "reviewed_passive_opt_in"
                    if review_decision == "adopted_passive_opt_in"
                    else f"reviewed_{review_decision}"
                )
                human_review_meta = {
                    "reviewer": human_rec["reviewer"],
                    "decision_ref": human_rec["decision_ref"],
                    "decided_at": human_rec["decided_at"],
                }
            elif not eligible:
                review_decision = "blocked_by_policy"
                review_status = "not_applicable"
            elif role == "code" and skill_id in reviewed_code:
                review_decision = reviewed_code[skill_id]["decision"]
                review_status = "reviewed_passive_opt_in"
            else:
                # Never fabricate a human approval for roles not yet human-reviewed.
                review_decision = "pending_human_review"
                review_status = "pending"

            ev_entry: dict[str, Any] = {
                "skill_id": skill_id,
                "slug": OPT_IN_METHOD_SLUGS[skill_id],
                "version": manifest["version"],
                "role": role,
                "policy": policy,
                "policy_sha256": admission["policy_sha256"],
                "manifest_sha256": admission["manifest_sha256"],
                "content_sha256": manifest["content_sha256"],
                "adaptation_sha256": manifest["adaptation_sha256"],
                "effective_text_sha256": effective_sha,
                "qualification_sha256": admission["qualification_sha256"],
                "result": "eligible" if eligible else "blocked",
                "reasons": admission["reasons"],
                "review_decision": review_decision,
                "review_status": review_status,
                "agent_loaded": False,
                "activated": False,
                "grants_authority": False,
                "delivery_authorized": False,
                "publication": None,
            }
            if human_review_meta is not None:
                ev_entry["human_review"] = human_review_meta
            evaluations.append(ev_entry)

    body: dict[str, Any] = {
        "schema": METHOD_PACK_MATRIX_SCHEMA,
        "comparison_pin": dict(PSTACK_COMPARISON_PIN),
        "evaluations": evaluations,
        "agent_loaded": False,
        "activated": False,
        "grants_authority": False,
        "delivery_authorized": False,
        "publication": None,
    }
    body["matrix_sha256"] = sha(body)
    return body


def build_opt_in_method_pack(
    *,
    role_decisions: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> dict[str, Any]:
    """Build deterministic versioned index and per-method folder contents for #98.

    Only the 3 reviewed opt-in methods are included in the usable selection.
    Deferred and rejected methods are explicitly excluded.
    """
    catalog = build_pstack_0_15_49_catalog()
    decisions = build_reviewed_catalog_decisions()
    excluded = sorted(
        [
            {"skill_id": d["skill_id"], "decision": d["decision"]}
            for d in decisions
            if d["decision"] != "adopted_passive_opt_in"
        ],
        key=lambda item: item["skill_id"],
    )
    matrix = evaluate_opt_in_role_matrix(role_decisions=role_decisions)
    by_skill_matrix: dict[str, list[dict[str, Any]]] = {}
    for ev in matrix["evaluations"]:
        by_skill_matrix.setdefault(ev["skill_id"], []).append(ev)

    methods_index: list[dict[str, Any]] = []
    files: dict[str, bytes] = {}

    for skill_id in sorted(OPT_IN_METHOD_SLUGS):
        slug = OPT_IN_METHOD_SLUGS[skill_id]
        manifest = catalog[skill_id]
        text = PSTACK_0_15_49_ADOPTED_TEXTS[skill_id]
        role_evals = by_skill_matrix[skill_id]
        eligible_roles = sorted(ev["role"] for ev in role_evals if ev["result"] == "eligible")

        method_record = {
            "skill_id": skill_id,
            "slug": slug,
            "version": manifest["version"],
            "folder": f"methods/{slug}",
            "source": manifest["source"],
            "content_sha256": manifest["content_sha256"],
            "adaptation_sha256": manifest["adaptation_sha256"],
            "effective_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "manifest_sha256": manifest_digest(manifest),
            "dependencies": manifest["dependencies"],
            "supported_roles": manifest["supported_roles"],
            "eligible_roles": eligible_roles,
            "input_schema": manifest["input_schema"],
            "output_schema": manifest["output_schema"],
            "capabilities": manifest["capabilities"],
            "effect_categories": manifest["effect_categories"],
            "expected_evidence": manifest["expected_evidence"],
            "license_review": manifest["license_review"],
            "required_notices": [
                "MIT License — Copyright (c) 2026 Lauren Tan (see LICENSE.upstream.txt)."
            ],
            "role_decisions": [
                {
                    "role": ev["role"],
                    "result": ev["result"],
                    "review_decision": ev["review_decision"],
                    "review_status": ev["review_status"],
                    "qualification_sha256": ev["qualification_sha256"],
                }
                for ev in role_evals
            ],
            "activated": False,
            "grants_authority": False,
            "delivery_authorized": False,
            "publication": None,
        }
        methods_index.append(method_record)

        files[f"methods/{slug}/METHOD.md"] = text.encode("utf-8")
        files[f"methods/{slug}/manifest.json"] = canonical(manifest) + b"\n"
        files[f"methods/{slug}/role-evidence.json"] = canonical({
            "skill_id": skill_id,
            "slug": slug,
            "version": manifest["version"],
            "evaluations": role_evals,
        }) + b"\n"
        files[f"methods/{slug}/LICENSE.upstream.txt"] = PSTACK_MIT_NOTICE.encode("utf-8")

    index_body: dict[str, Any] = {
        "schema": METHOD_PACK_INDEX_SCHEMA,
        "pack_version": "1.0.0",
        "comparison_pin": dict(PSTACK_COMPARISON_PIN),
        "methods": methods_index,
        "excluded_methods": excluded,
        "role_matrix_sha256": matrix["matrix_sha256"],
        "auto_load": False,
        "background_install": False,
        "activated": False,
        "grants_authority": False,
        "delivery_authorized": False,
        "publication": None,
    }
    index_body["index_sha256"] = sha(index_body)

    files["index.json"] = canonical(index_body) + b"\n"
    files["role-matrix.json"] = canonical(matrix) + b"\n"
    return {
        "index": index_body,
        "role_matrix": matrix,
        "files": files,
    }


def _safe_pack_file(root: Path, rel_path: str) -> Path:
    _require_safe_rel_path(rel_path, "pack_file_path")
    candidate = root / rel_path
    require(not candidate.is_symlink(), "invalid_path", f"Symlink refused in method pack: {rel_path}.")
    resolved_root = root.resolve()
    resolved = candidate.resolve()
    require(
        resolved == resolved_root or resolved_root in resolved.parents,
        "invalid_path",
        f"Method pack path escapes pack root: {rel_path}.",
    )
    require(resolved.is_file(), "method_pack_file_missing", f"Required method pack file is missing: {rel_path}.")
    return resolved


def load_opt_in_method_pack(pack_dir: Path | str) -> dict[str, Any]:
    """Load and verify an exported opt-in method pack strictly from disk.

    Never reads bundled source catalogs or texts; verifies ``index.json``,
    ``role-matrix.json``, and every ``methods/<slug>/{manifest.json,METHOD.md,
    role-evidence.json,LICENSE.upstream.txt}`` file and cross-digest on disk.
    """
    pack_path = Path(pack_dir)
    require(pack_path.is_dir(), "method_pack_missing", f"Method pack directory does not exist: {pack_path}.")
    require(not pack_path.is_symlink(), "invalid_path", "Method pack root directory must not be a symlink.")

    index = parse(load_bytes(_safe_pack_file(pack_path, "index.json")))
    require(type(index) is dict and index.get("schema") == METHOD_PACK_INDEX_SCHEMA, "invalid_pack_index", "Invalid method pack index schema.")
    index_sha = index.get("index_sha256")
    require(type(index_sha) is str and HEX.fullmatch(index_sha) is not None, "invalid_pack_index", "Missing or invalid index_sha256.")
    index_body = {k: v for k, v in index.items() if k != "index_sha256"}
    require(sha(index_body) == index_sha, "pack_index_digest_mismatch", "index.json digest verification failed.")
    require(
        index.get("auto_load") is False
        and index.get("background_install") is False
        and index.get("activated") is False
        and index.get("grants_authority") is False
        and index.get("delivery_authorized") is False
        and index.get("publication") is None,
        "invalid_pack_index",
        "Method pack index must remain passive with zero authority flags.",
    )
    require(
        index.get("comparison_pin") == PSTACK_COMPARISON_PIN,
        "comparison_pin_mismatch",
        "Method pack index comparison_pin does not match pinned pstack 0.15.49.",
    )

    matrix = parse(load_bytes(_safe_pack_file(pack_path, "role-matrix.json")))
    require(type(matrix) is dict and matrix.get("schema") == METHOD_PACK_MATRIX_SCHEMA, "invalid_role_matrix", "Invalid role-matrix.json schema.")
    matrix_sha = matrix.get("matrix_sha256")
    require(type(matrix_sha) is str and HEX.fullmatch(matrix_sha) is not None, "invalid_role_matrix", "Missing or invalid matrix_sha256.")
    matrix_body = {k: v for k, v in matrix.items() if k != "matrix_sha256"}
    require(sha(matrix_body) == matrix_sha, "role_matrix_digest_mismatch", "role-matrix.json digest verification failed.")
    require(
        index.get("role_matrix_sha256") == matrix_sha,
        "role_matrix_digest_mismatch",
        "index.json role_matrix_sha256 does not match role-matrix.json.",
    )
    require(
        matrix.get("comparison_pin") == PSTACK_COMPARISON_PIN,
        "comparison_pin_mismatch",
        "role-matrix.json comparison_pin does not match pinned pstack 0.15.49.",
    )
    require(
        matrix.get("agent_loaded") is False
        and matrix.get("activated") is False
        and matrix.get("grants_authority") is False
        and matrix.get("delivery_authorized") is False
        and matrix.get("publication") is None,
        "invalid_role_matrix",
        "role-matrix.json must remain passive with agent_loaded=false.",
    )

    matrix_evals = matrix.get("evaluations")
    require(type(matrix_evals) is list, "invalid_role_matrix", "role-matrix.json evaluations must be a list.")
    matrix_by_skill: dict[str, list[dict[str, Any]]] = {}
    review_fields = ("result", "review_decision", "review_status", "qualification_sha256")
    for ev in matrix_evals:
        require(
            type(ev) is dict and _passive_evidence(ev)
            and all(type(ev.get(key)) is str for key in ("skill_id", "role")),
            "invalid_role_matrix", "Malformed or non-passive evaluation row.",
        )
        require(all(type(ev.get(key)) is str for key in review_fields), "invalid_role_matrix",
                "Evaluation row has incomplete review evidence. Regenerate the pack with its reviewed decisions.")
        matrix_by_skill.setdefault(ev["skill_id"], []).append(ev)

    methods = index.get("methods")
    require(type(methods) is list and len(methods) > 0, "invalid_pack_index", "index.json methods must be a non-empty list.")

    catalog: dict[str, dict[str, Any]] = {}
    texts: dict[str, str] = {}
    role_evidence_by_skill: dict[str, dict[str, Any]] = {}
    seen_slugs: set[str] = set()

    for entry in methods:
        require(type(entry) is dict, "invalid_pack_index", "Each method entry must be an object.")
        skill_id = _require_id(entry.get("skill_id"), "index.methods.skill_id")
        slug = _require_id(entry.get("slug"), "index.methods.slug")
        require(skill_id not in catalog, "duplicate_method", f"Duplicate skill_id in pack index: {skill_id}.")
        require(slug not in seen_slugs, "duplicate_method", f"Duplicate slug in pack index: {slug}.")
        seen_slugs.add(slug)

        folder = _require_safe_rel_path(entry.get("folder"), "index.methods.folder")
        require(folder == f"methods/{slug}", "invalid_pack_index", f"Method folder {folder!r} must equal 'methods/{slug}'.")

        folder_path = pack_path / folder
        require(not folder_path.is_symlink() and folder_path.is_dir(), "method_pack_file_missing", f"Method folder missing: {folder}.")

        manifest = parse_manifest(load_bytes(_safe_pack_file(pack_path, f"{folder}/manifest.json")))
        method_bytes = load_bytes(_safe_pack_file(pack_path, f"{folder}/METHOD.md"))
        try:
            method_text = method_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise Refusal("invalid_method_text", f"{folder}/METHOD.md must be valid UTF-8.") from exc
        role_ev = parse(load_bytes(_safe_pack_file(pack_path, f"{folder}/role-evidence.json")))
        license_bytes = load_bytes(_safe_pack_file(pack_path, f"{folder}/LICENSE.upstream.txt"))

        require(manifest["skill_id"] == skill_id, "manifest_mismatch", f"{folder}/manifest.json skill_id does not match index.")
        require(manifest["version"] == entry.get("version"), "manifest_mismatch", f"{folder}/manifest.json version does not match index.")
        require(manifest_digest(manifest) == entry.get("manifest_sha256"), "manifest_digest_mismatch", f"{folder}/manifest.json digest does not match index.")
        require(manifest["content_sha256"] == entry.get("content_sha256"), "content_digest_mismatch", f"{folder}/manifest.json content_sha256 does not match index.")
        require(manifest["adaptation_sha256"] == entry.get("adaptation_sha256"), "adaptation_digest_mismatch", f"{folder}/manifest.json adaptation_sha256 does not match index.")

        actual_method_sha = hashlib.sha256(method_bytes).hexdigest()
        require(
            actual_method_sha == entry.get("effective_text_sha256"),
            "content_digest_mismatch",
            f"{folder}/METHOD.md SHA-256 does not match index effective_text_sha256.",
        )
        require(
            actual_method_sha == manifest["content_sha256"],
            "content_digest_mismatch",
            f"{folder}/METHOD.md SHA-256 does not match manifest content_sha256.",
        )

        expected_lic_sha = manifest["license_review"]["license_sha256"]
        require(bool(license_bytes.strip()), "license_notice_missing", f"{folder}/LICENSE.upstream.txt is empty.")
        if expected_lic_sha is not None:
            actual_lic_sha = hashlib.sha256(license_bytes).hexdigest()
            require(
                actual_lic_sha == expected_lic_sha,
                "license_digest_mismatch",
                f"{folder}/LICENSE.upstream.txt SHA-256 does not match manifest license_review.license_sha256.",
            )

        expected_evals = matrix_by_skill.get(skill_id, [])
        require(
            type(role_ev) is dict
            and role_ev.get("skill_id") == skill_id
            and role_ev.get("slug") == slug
            and role_ev.get("version") == manifest["version"]
            and role_ev.get("evaluations") == expected_evals,
            "role_evidence_mismatch",
            f"{folder}/role-evidence.json does not match role-matrix.json for {skill_id}.",
        )
        for ev in expected_evals:
            if "human_review" in ev:
                hr = ev["human_review"]
                _exact_keys(hr, frozenset({"reviewer", "decision_ref", "decided_at"}), "human_review")
                _non_empty_str(hr["reviewer"], "human_review.reviewer")
                _non_empty_str(hr["decision_ref"], "human_review.decision_ref")
                _require_date(hr["decided_at"], "human_review.decided_at")
        expected_summary = [
            {
                "role": ev["role"],
                "result": ev["result"],
                "review_decision": ev["review_decision"],
                "review_status": ev["review_status"],
                "qualification_sha256": ev["qualification_sha256"],
            }
            for ev in expected_evals
        ]
        require(
            entry.get("role_decisions") == expected_summary,
            "role_evidence_mismatch",
            f"index.json role_decisions for {skill_id} does not match role-evidence.json.",
        )

        catalog[skill_id] = manifest
        texts[skill_id] = method_text
        role_evidence_by_skill[skill_id] = role_ev

    return {
        "pack_dir": str(pack_path),
        "index": index,
        "role_matrix": matrix,
        "catalog": catalog,
        "texts": texts,
        "role_evidence": role_evidence_by_skill,
    }


def _passive_evidence(row: dict[str, Any]) -> bool:
    return row.get("publication") is None and all(
        row.get(flag, False) is False
        for flag in ("agent_loaded", "activated", "grants_authority", "delivery_authorized")
    )


def _selection_reviews(
    matrix: dict[str, Any], role: str, policy: dict[str, Any],
    catalog: dict[str, dict[str, Any]], texts: dict[str, str],
    method_ids: set[str],
) -> dict[str, str]:
    """Bind each selected method to its own reviewed cell, before composition."""
    require(
        type(matrix) is dict and matrix.get("schema") == METHOD_PACK_MATRIX_SCHEMA and _passive_evidence(matrix)
        and type(matrix.get("evaluations")) is list
        and matrix.get("matrix_sha256") == sha({k: v for k, v in matrix.items() if k != "matrix_sha256"}),
        "role_matrix_digest_mismatch", "Selection requires an intact role matrix.",
    )
    decisions: dict[str, str] = {}
    for row in matrix["evaluations"]:
        require(type(row) is dict and type(row.get("skill_id")) is str, "invalid_role_matrix", "Invalid cell.")
        sid = row["skill_id"]
        if row.get("role") != role or sid not in method_ids:
            continue
        require(sid not in decisions, "duplicate_role_decision", f"Duplicate review for {sid} as {role}.")
        manifest = catalog[sid]
        # Re-evaluate the individual method with the actual receiver policy.
        # Extra optional inputs have their own decisions and their own digests.
        check = evaluate_admission(manifest, role=role, policy=policy, catalog=catalog, method_text=texts[sid])
        decision = row.get("review_decision")
        statuses = {
            "adopted_passive_opt_in": "reviewed_passive_opt_in",
            "deferred": "reviewed_deferred",
            "rejected": "reviewed_rejected",
            "pending_human_review": "pending",
            "blocked_by_policy": "not_applicable",
        }
        require(
            _passive_evidence(row) and row.get("policy") == policy
            and all(row.get(k) == check[k] for k in ("manifest_sha256", "policy_sha256", "qualification_sha256"))
            and all(row.get(k) == manifest[k] for k in ("version", "content_sha256", "adaptation_sha256"))
            and row.get("effective_text_sha256") == hashlib.sha256(texts[sid].encode("utf-8")).hexdigest()
            and row.get("result") == ("eligible" if check["decision"] == "admitted" else "blocked")
            and row.get("reasons") == check["reasons"]
            and type(decision) is str and decision in statuses and row.get("review_status") == statuses[decision],
            "role_evidence_mismatch", f"Review evidence does not match {sid} as {role}.",
        )
        if decision in ("adopted_passive_opt_in", "pending_human_review", "blocked_by_policy"):
            require(
                (row["result"] == "blocked") == (decision == "blocked_by_policy"),
                "role_evidence_mismatch", f"Inconsistent policy result for {sid} as {role}.",
            )
        # The original three Code decisions predate per-role reviewer metadata.
        legacy = role == "code" and sid in OPT_IN_METHOD_SLUGS and decision == "adopted_passive_opt_in"
        if decision in ("pending_human_review", "blocked_by_policy"):
            require("human_review" not in row, "role_evidence_mismatch", "Unexpected reviewer record.")
        elif not legacy or "human_review" in row:
            review = row.get("human_review")
            _exact_keys(review, frozenset({"reviewer", "decision_ref", "decided_at"}), "human_review")
            _non_empty_str(review["reviewer"], "human_review.reviewer")
            _non_empty_str(review["decision_ref"], "human_review.decision_ref")
            _require_date(review["decided_at"], "human_review.decided_at")
        decisions[sid] = decision
    return {sid: decisions.get(sid, "pending_human_review") for sid in method_ids}


def select_opt_in_method(
    *,
    role: str,
    requested_skill_id: str | None = None,
    required: bool = False,
    policy: dict[str, Any] | None = None,
    pack_catalog: dict[str, dict[str, Any]] | None = None,
    pack_texts: dict[str, str] | None = None,
    pack_role_matrix: dict[str, Any] | None = None,
    optional_methods: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    """Offline opt-in method selection subject to receiver policy.

    Packaged selections pass ``pack_role_matrix`` from the same verified
    export. Missing decisions withhold selection. Use ``evaluate_admission``
    for hypothetical policy checks.
    Distinguishes ``requested``, ``included``, ``omitted``, and ``observed``
    context. Validates actual ``pack_texts`` bytes for the root AND every
    included required or optional dependency in the admitted closure. Omitted
    optional material leaves the base job usable; missing required methods,
    changed pins, tampered text bytes, and non-escalation violations refuse
    pre-dispatch. Selecting guidance never changes models, accounts, budgets,
    verification criteria, or execution authority.
    """
    require(type(role) is str and role in ROLES, "invalid_role", f"Unknown role: {role!r}.")
    eff_policy = default_role_policy(role) if policy is None else validate_policy(policy)

    if requested_skill_id is None:
        return {
            "schema": METHOD_PACK_SELECTION_SCHEMA,
            "role": role,
            "policy_sha256": sha(eff_policy),
            "decision": "base_job_usable",
            "dispatch_allowed": True,
            "blocked_pre_dispatch": False,
            "requested": [],
            "included": [],
            "omitted": [],
            "observed": [],
            "reasons": [],
            "authority_unchanged": True,
            "activated": False,
            "grants_authority": False,
            "delivery_authorized": False,
            "publication": None,
        }

    cat = {} if pack_catalog is None else dict(pack_catalog)
    texts = {} if pack_texts is None else dict(pack_texts)
    requested = [{"skill_id": requested_skill_id, "required": required}]

    manifest = cat.get(requested_skill_id)
    text = texts.get(requested_skill_id)
    if manifest is None or text is None:
        reason = {
            "code": "missing_required_method" if required else "optional_method_unavailable",
            "field": f"requested[{requested_skill_id}]",
            "detail": (
                f"Required opt-in method {requested_skill_id} is unavailable in the local pack."
                if required
                else f"Optional method {requested_skill_id} is unavailable; base job remains usable."
            ),
        }
        return {
            "schema": METHOD_PACK_SELECTION_SCHEMA,
            "role": role,
            "policy_sha256": sha(eff_policy),
            "decision": "refused" if required else "base_job_usable",
            "dispatch_allowed": not required,
            "blocked_pre_dispatch": required,
            "requested": requested,
            "included": [],
            "omitted": [] if required else [reason],
            "observed": [],
            "reasons": [reason] if required else [],
            "authority_unchanged": True,
            "activated": False,
            "grants_authority": False,
            "delivery_authorized": False,
            "publication": None,
        }

    admission = evaluate_admission(
        manifest,
        role=role,
        policy=eff_policy,
        catalog=cat,
        optional_methods=optional_methods,
        method_text=text,
    )

    declared_dep_map = {d["skill_id"]: d for d in manifest["dependencies"]}
    dep_blocking_reasons: list[dict[str, str]] = []
    missing_optional_ids: set[str] = set()
    included_req_ids = {e["skill_id"] for e in admission["effective_context"]["included_required_methods"]}
    all_dep_entries = sorted(
        admission["effective_context"]["included_required_methods"]
        + admission["effective_context"]["included_optional_methods"],
        key=lambda e: e["skill_id"],
    )

    for entry in all_dep_entries:
        dep_id = entry["skill_id"]
        is_req = dep_id in included_req_ids
        field_prefix = "dependencies" if dep_id in declared_dep_map else "optional_methods"
        dep_manifest = cat.get(dep_id)
        dep_text = texts.get(dep_id)
        if dep_manifest is None or dep_text is None:
            if is_req:
                dep_blocking_reasons.append({
                    "code": "missing_required_method",
                    "field": f"{field_prefix}[{dep_id}]",
                    "detail": f"Required dependency {dep_id}@{entry['version']} is missing text in the local pack.",
                })
            else:
                missing_optional_ids.add(dep_id)
            continue

        require(type(dep_text) is str, "invalid_skill_contract", f"pack_texts[{dep_id}] must be a string.")
        dep_binding = _verify_method_text_binding(
            dep_manifest,
            method_text=dep_text,
            source_text=None,
            harness=None,
            expected_effective_sha256=None,
        )
        for issue in dep_binding:
            dep_blocking_reasons.append({
                "code": issue["code"],
                "field": f"{field_prefix}[{dep_id}].{issue['field']}",
                "detail": f"{dep_id}: {issue['detail']}",
            })
        dep_non_esc = check_non_escalation(method_text=dep_text, manifest=dep_manifest)
        if not dep_non_esc["passed"]:
            for viol in dep_non_esc["violations"]:
                dep_blocking_reasons.append({
                    "code": "non_escalation_violation",
                    "field": f"{field_prefix}[{dep_id}].{viol['source']}",
                    "detail": f"{dep_id}: {viol['category']}: {viol['detail']}",
                })

    # Drop missing optional bytes before deciding whether the request can
    # qualify. No later recomputation may turn an unchecked request into a pass.
    eff_avail: set[str] | None = None
    if missing_optional_ids:
        eff_avail = set(cat) - missing_optional_ids
        admission = evaluate_admission(
            manifest, role=role, policy=eff_policy, catalog=cat, available_methods=eff_avail,
            optional_methods=optional_methods, method_text=text,
        )
    excluded: dict[str, str] = {}
    if pack_role_matrix is None:
        dep_blocking_reasons.append({
            "code": "role_matrix_required",
            "field": "pack_role_matrix",
            "detail": "Load the role matrix from the same method pack to select reviewed guidance.",
        })
    elif not dep_blocking_reasons and not any(r["code"] in _INTEGRITY_BLOCK_CODES for r in admission["reasons"]):
        context = admission["effective_context"]
        present_ids = {requested_skill_id} | {e["skill_id"] for e in
                                             context["included_required_methods"] + context["included_optional_methods"]}
        reviews = _selection_reviews(pack_role_matrix, role, eff_policy, cat, texts, present_ids)
        for sid, decision in sorted(reviews.items()):
            if decision == "adopted_passive_opt_in":
                continue
            if sid == requested_skill_id or sid in included_req_ids:
                dep_blocking_reasons.append({
                    "code": "method_not_adopted",
                    "field": f"role_matrix[{sid},{role}]",
                    "detail": f"{sid} is {decision} for {role}. Obtain a reviewed passive adoption before use.",
                })
            else:
                excluded[sid] = decision

    # Recompute the effective closure so omitted methods contribute no effects.
    if excluded:
        eff_avail = set(cat) - missing_optional_ids - set(excluded)
        admission = evaluate_admission(
            manifest,
            role=role,
            policy=eff_policy,
            catalog=cat,
            available_methods=eff_avail,
            optional_methods=optional_methods,
            method_text=text,
        )

    # Deduplicate reasons deterministically against the final admission context.
    blocking_reasons: list[dict[str, str]] = list(admission["reasons"]) + dep_blocking_reasons
    all_reasons = list({(r["code"], r["field"], r["detail"]): r for r in blocking_reasons}.values())
    all_reasons.sort(key=lambda r: (r["code"], r["field"], r["detail"]))
    has_integrity_block = any(r["code"] in _INTEGRITY_BLOCK_CODES for r in all_reasons)

    if all_reasons:
        if required or has_integrity_block:
            return {
                "schema": METHOD_PACK_SELECTION_SCHEMA,
                "role": role,
                "policy_sha256": admission["policy_sha256"],
                "decision": "refused",
                "dispatch_allowed": False,
                "blocked_pre_dispatch": True,
                "requested": requested,
                "included": [],
                "omitted": [],
                "observed": [],
                "reasons": all_reasons,
                "authority_unchanged": True,
                "activated": False,
                "grants_authority": False,
                "delivery_authorized": False,
                "publication": None,
            }
        return {
            "schema": METHOD_PACK_SELECTION_SCHEMA,
            "role": role,
            "policy_sha256": admission["policy_sha256"],
            "decision": "base_job_usable",
            "dispatch_allowed": True,
            "blocked_pre_dispatch": False,
            "requested": requested,
            "included": [],
            "omitted": [
                {
                    "skill_id": requested_skill_id,
                    "reason": "optional_method_ineligible",
                    "details": all_reasons,
                }
            ],
            "observed": [],
            "reasons": [],
            "authority_unchanged": True,
            "activated": False,
            "grants_authority": False,
            "delivery_authorized": False,
            "publication": None,
        }

    # Build complete deterministic included list: root + every accepted dep in closure.
    included = [
        {
            "skill_id": manifest["skill_id"],
            "version": manifest["version"],
            "content_sha256": manifest["content_sha256"],
            "adaptation_sha256": manifest["adaptation_sha256"],
            "qualification_sha256": admission["qualification_sha256"],
        }
    ]
    accepted_deps = sorted(
        admission["effective_context"]["included_required_methods"]
        + admission["effective_context"]["included_optional_methods"],
        key=lambda e: e["skill_id"],
    )
    for dep_entry in accepted_deps:
        dep_id = dep_entry["skill_id"]
        dep_manifest = cat[dep_id]
        dep_text = texts[dep_id]
        dep_adm = evaluate_admission(
            dep_manifest,
            role=role,
            policy=eff_policy,
            catalog=cat,
            available_methods=eff_avail,
            method_text=dep_text,
        )
        included.append({
            "skill_id": dep_manifest["skill_id"],
            "version": dep_manifest["version"],
            "content_sha256": dep_manifest["content_sha256"],
            "adaptation_sha256": dep_manifest["adaptation_sha256"],
            "qualification_sha256": dep_adm["qualification_sha256"],
        })

    # Normalize missing-text optional dependency omission reason to optional_method_unavailable.
    omitted: list[dict[str, Any]] = []
    for item in admission["effective_context"]["omitted_optional_methods"]:
        if item["skill_id"] in excluded:
            omitted.append(dict(item, reason=excluded[item["skill_id"]]))
        elif item["skill_id"] in missing_optional_ids:
            omitted.append(dict(item, reason="optional_method_unavailable"))
        else:
            omitted.append(dict(item))
    omitted.sort(key=lambda o: (o["skill_id"], o["reason"]))

    return {
        "schema": METHOD_PACK_SELECTION_SCHEMA,
        "role": role,
        "policy_sha256": admission["policy_sha256"],
        "decision": "selected",
        "dispatch_allowed": True,
        "blocked_pre_dispatch": False,
        "requested": requested,
        "included": included,
        "omitted": omitted,
        # Offline selection never claims an agent actually observed/loaded the method at runtime.
        "observed": [],
        "reasons": [],
        "authority_unchanged": True,
        "activated": False,
        "grants_authority": False,
        "delivery_authorized": False,
        "publication": None,
    }
