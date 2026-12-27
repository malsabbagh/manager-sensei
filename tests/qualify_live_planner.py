"""Installed-CLI live qualification and independent grader for #119.

Design boundary:
- ``grade_qualified_plan`` is a completely independent pure-Python grader. It
  does NOT import ``planner_stages``, ``planner_orchestrator``, or
  ``planner_projections`` to evaluate a plan.
- ``LivePlannerQualificationTests`` runs deterministically offline in normal CI
  (3-route inheritance, 3 distinct overrides, unsupported override and missing
  credential refusals without fallback, valid-shaped unrelated-output negative
  rejection, wire sanitization, zero-call frozen replay with zero journal writes).
- Live execution against real configured models runs ONLY when invoked with
  ``--run-live`` or ``MANAGER_LIVE_PLANNER_QUALIFY=1``. It executes the
  **installed** ``manager-sensei`` CLI from an isolated temp directory outside
  the repository checkout with no ``PYTHONPATH``.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from typing import Any

EXPECTED_SCHEMA = "sensei.manager.live-qualification-expectations/1.0"
PLAN_SCHEMA = "sensei.manager.initiative.plan/1.0"
RECEIPT_SCHEMA = "sensei.manager.planner-run-receipt/1.0"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _detect_graph_cycle_iterative(graph: dict[str, list[str]]) -> list[str] | None:
    state: dict[str, int] = {}
    path: list[str] = []
    idx_map: dict[str, int] = {}
    for start in sorted(graph):
        if state.get(start, 0) != 0:
            continue
        state[start] = 1
        idx_map[start] = len(path)
        path.append(start)
        stack: list[tuple[str, list[str], int]] = [(start, sorted(graph.get(start, ())), 0)]
        while stack:
            node, nbrs, i = stack[-1]
            if i < len(nbrs):
                nxt = nbrs[i]
                stack[-1] = (node, nbrs, i + 1)
                st = state.get(nxt, 0)
                if st == 1:
                    return path[idx_map[nxt] :] + [nxt]
                if st == 0:
                    state[nxt] = 1
                    idx_map[nxt] = len(path)
                    path.append(nxt)
                    stack.append((nxt, sorted(graph.get(nxt, ())), 0))
            else:
                stack.pop()
                path.pop()
                idx_map.pop(node, None)
                state[node] = 2
    return None


def _path_within(child: str, prefix: str) -> bool:
    if not isinstance(child, str) or not child.strip() or "\\" in child:
        return False
    c = PurePosixPath(child)
    p = PurePosixPath(prefix)
    if c.is_absolute() or ".." in c.parts or p.is_absolute() or ".." in p.parts:
        return False
    return c == p or p in c.parents


def grade_qualified_plan(
    *,
    request: dict[str, Any],
    plan: dict[str, Any],
    receipt: dict[str, Any],
    expectations: dict[str, Any],
    trusted_profiles: dict[str, dict[str, Any]],
    replay_receipt: dict[str, Any] | None = None,
    replay_effective_digest: str | None = None,
    plan_effective_digest: str | None = None,
) -> dict[str, Any]:
    """Independently grade a compiled initiative plan against frozen expectations.

    Returns ``{"passed": bool, "checks": dict[str, bool], "failures": list[str]}``.
    """
    failures: list[str] = []
    checks: dict[str, bool] = {}

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks[name] = bool(ok)
        if not ok:
            failures.append(f"{name}: {detail}" if detail else name)

    record("plan_schema", plan.get("schema") == PLAN_SCHEMA, f"got {plan.get('schema')!r}")
    record("receipt_schema", receipt.get("schema") == RECEIPT_SCHEMA, f"got {receipt.get('schema')!r}")
    record(
        "zero_delivery_authority",
        receipt.get("delivery_authorized") is False
        and isinstance(plan.get("approvals"), dict)
        and plan["approvals"].get("behavior") is None
        and plan["approvals"].get("implementation") is None
        and plan["approvals"].get("baseline") is None
        and plan["approvals"].get("child_approvals") == {},
        "plan or receipt granted unexpected approval/authority",
    )

    # 1. Exact supplied requirement binding (verbatim text & order).
    expected_reqs = request.get("requirements") or []
    got_reqs = plan.get("supplied_requirements") or []
    req_texts_expected = [r["text"] if isinstance(r, dict) else str(r) for r in expected_reqs]
    req_texts_got = [r.get("text") if isinstance(r, dict) else str(r) for r in got_reqs]
    record(
        "exact_requirement_binding",
        req_texts_expected == req_texts_got and len(req_texts_expected) > 0,
        "supplied_requirements do not match authoritative request text/order verbatim",
    )

    # 2. Domain grounding against frozen expected term groups (without exact prose match).
    criteria = plan.get("original_criteria") or []
    supplied_criteria = [c for c in criteria if isinstance(c, dict) and c.get("scope_kind") != "release"]
    all_crit_text = " ".join(
        f"{c.get('description', '')} {c.get('observable_outcome', '')}"
        for c in supplied_criteria
    ).lower()
    missing_groups: list[str] = []
    for grp in expectations.get("expected_requirement_groups") or []:
        terms = [t.lower() for t in grp.get("any_terms") or []]
        if terms and not any(t in all_crit_text for t in terms):
            missing_groups.append(grp.get("requirement_id", "?"))
    record(
        "domain_grounding",
        not missing_groups and len(supplied_criteria) > 0,
        f"criteria missing domain coverage for requirement group(s): {missing_groups}",
    )

    # 3. Forbidden cross-domain terms absent from criteria and story outcomes.
    story_text = " ".join(str(s.get("outcome", "")) for s in (plan.get("stories") or [])).lower()
    combined = f"{all_crit_text} {story_text}"
    found_forbidden = [t for t in (expectations.get("forbidden_terms") or []) if t.lower() in combined]
    record(
        "no_unrelated_domain_substitution",
        not found_forbidden,
        f"found unrelated/forbidden domain term(s): {found_forbidden}",
    )

    # 4. Complete requirement -> criterion -> story -> independent check traceability.
    stories = plan.get("stories") or []
    obligations = plan.get("obligations") or []
    record(
        "min_stories",
        len(stories) >= int(expectations.get("min_stories", 1)),
        f"expected >= {expectations.get('min_stories', 1)} stories, got {len(stories)}",
    )
    crit_ids = {c["criterion_id"] for c in supplied_criteria if isinstance(c, dict) and "criterion_id" in c}
    story_crit_ids = {cid for s in stories for cid in (s.get("criterion_ids") or [])}
    ob_crit_ids_by_role: dict[str, set[str]] = {"qa": set(), "review": set(), "manager": set()}
    bad_profiles: list[str] = []
    for ob in obligations:
        if not isinstance(ob, dict):
            bad_profiles.append("non-dict obligation")
            continue
        pid = ob.get("route_profile_id") or ob.get("profile_id")
        role = ob.get("role")
        prof = trusted_profiles.get(pid or "")
        if not isinstance(prof, dict) or prof.get("qualified") is not True or prof.get("role") != role:
            bad_profiles.append(f"{ob.get('obligation_id')}:{pid}:{role}")
        if role in ob_crit_ids_by_role and ob.get("criterion_id"):
            ob_crit_ids_by_role[role].add(ob["criterion_id"])

    for st in stories:
        pid = st.get("route_profile_id")
        prof = trusted_profiles.get(pid or "")
        if not isinstance(prof, dict) or prof.get("qualified") is not True or prof.get("role") != "code":
            bad_profiles.append(f"{st.get('story_id')}:{pid}:code")

    uncovered = sorted(crit_ids - story_crit_ids)
    unchecked = sorted(crit_ids - (ob_crit_ids_by_role["qa"] | ob_crit_ids_by_role["review"]))
    record(
        "traceability_complete",
        bool(crit_ids) and not uncovered and not unchecked,
        f"uncovered={uncovered} unchecked={unchecked}",
    )
    record("qualified_profile_bindings", not bad_profiles, f"invalid profiles: {bad_profiles}")

    # 5. Acyclic dependency graph & valid predecessor outputs & write path bounds.
    story_by_id = {s["story_id"]: s for s in stories if isinstance(s, dict) and "story_id" in s}
    graph: dict[str, list[str]] = {}
    dep_errors: list[str] = []
    allowed_prefixes = list(expectations.get("allowed_write_prefixes") or [])
    scope_errors: list[str] = []
    for st in stories:
        sid = st.get("story_id")
        preds = list(st.get("predecessor_story_ids") or [])
        graph[sid] = preds
        for p in preds:
            if p not in story_by_id or p == sid:
                dep_errors.append(f"{sid}->{p}")
        for inp in st.get("inputs") or []:
            if isinstance(inp, dict) and inp.get("kind") == "predecessor_output":
                psid = inp.get("predecessor_story_id")
                oname = inp.get("output_name")
                pred_outs = set((story_by_id.get(psid) or {}).get("expected_outputs") or [])
                if oname and oname not in pred_outs:
                    dep_errors.append(f"{sid}:missing_output:{psid}:{oname}")
        if allowed_prefixes:
            for wp in st.get("write_paths") or []:
                if not any(_path_within(wp, pref) for pref in allowed_prefixes):
                    scope_errors.append(f"{sid}:{wp}")
    cycle = _detect_graph_cycle_iterative(graph)
    record(
        "acyclic_dependencies_and_outputs",
        cycle is None and not dep_errors,
        f"cycle={cycle} dep_errors={dep_errors}",
    )
    record("write_paths_bounded", not scope_errors, f"out-of-scope write paths: {scope_errors}")

    # 6. Distinct requested/observed model routes when required.
    stage_rcpts = receipt.get("stage_receipts") or []
    req_models = [
        (r.get("requested_route") or {}).get("model")
        for r in stage_rcpts
        if isinstance(r, dict)
    ]
    obs_models = [
        (r.get("observed_route") or {}).get("model")
        for r in stage_rcpts
        if isinstance(r, dict)
    ]
    if expectations.get("require_distinct_models"):
        record(
            "distinct_requested_models",
            len(stage_rcpts) >= 3 and len(set(m for m in req_models if m)) == 3,
            f"requested models={req_models}",
        )
        observed_non_null = [m for m in obs_models if m]
        if observed_non_null:
            record(
                "distinct_observed_models",
                len(observed_non_null) >= 3 and len(set(observed_non_null)) == 3,
                f"observed models={obs_models}",
            )
    else:
        record("three_stage_receipts", len(stage_rcpts) >= 3, f"got {len(stage_rcpts)} stage receipts")

    # 7. Zero-call replay parity (when supplied).
    if replay_receipt is not None:
        record(
            "zero_call_replay",
            replay_receipt.get("status") == "replayed"
            and replay_receipt.get("calls_made") == 0
            and replay_receipt.get("executed_stages") == []
            and sorted(replay_receipt.get("reused_stages") or []) == ["architect", "product", "tech_lead"]
            and (
                plan_effective_digest is None
                or replay_effective_digest == plan_effective_digest
            ),
            f"status={replay_receipt.get('status')} calls={replay_receipt.get('calls_made')} "
            f"digest_match={replay_effective_digest == plan_effective_digest}",
        )

    return {"passed": not failures, "checks": checks, "failures": failures}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _synthetic_chain(req: dict[str, Any], *, off_domain: bool = False) -> tuple[dict, dict, dict]:
    from manager_sensei.core import sha
    from manager_sensei.planner_contracts import (
        ARCHITECTURE_PROPOSAL_SCHEMA,
        DELIVERY_PLAN_SCHEMA,
        PRODUCT_BRIEF_SCHEMA,
    )
    from manager_sensei.planner_stages import source_requirement_digest

    src = source_requirement_digest(req)
    reqs = req["requirements"]
    crit_obs_1 = (
        "Saved note title persists across datastore restart."
        if off_domain
        else "Repeated identical lines retain distinct hunk offsets and changed-line anchors on reassessment."
    )
    brief = {
        "schema": PRODUCT_BRIEF_SCHEMA,
        "source_requirement_sha256": src,
        "problem_statement": "Repeated lines lose exact anchors during reassessment.",
        "desired_outcome": "Exact changed-line, rename, and deletion evidence.",
        "requirements_echo": [
            {"requirement_id": f"R{i}", "text": t} for i, t in enumerate(reqs, 1)
        ],
        "outcomes": [
            {"outcome_id": "O1", "requirement_ids": ["R1"], "statement": "Preserve changed-line anchors."},
            {"outcome_id": "O2", "requirement_ids": ["R2"], "statement": "Report renames and deletions faithfully."},
        ],
        "criteria": [
            {
                "criterion_id": "C-R1",
                "requirement_id": "R1",
                "observable_outcome": crit_obs_1,
                "priority": "must",
                "origin": "supplied",
            },
            {
                "criterion_id": "C-R2",
                "requirement_id": "R2",
                "observable_outcome": "Rename mappings and deletion fragments are reported without fabricating missing lines.",
                "priority": "must",
                "origin": "supplied",
            },
        ],
        "assumptions": ["Synthetic test fixture."],
        "non_goals": list(req.get("non_goals") or []),
        "unresolved_questions": [],
        "decision_summary": "Preserve verbatim requirements.",
    }
    arch = {
        "schema": ARCHITECTURE_PROPOSAL_SCHEMA,
        "source_requirement_sha256": src,
        "product_brief_digest": sha(brief),
        "summary": "Separate anchor extractor and rename/deletion reporter.",
        "rationale": "Isolates anchor computation from rename/deletion reporting.",
        "modules": [
            {
                "module_id": "M-anchors",
                "name": "anchors",
                "responsibility": "Compute exact changed-line hunk offsets.",
                "allowed_paths": ["src/evidence/anchors.py"],
                "criterion_ids": ["C-R1"],
            },
            {
                "module_id": "M-renames",
                "name": "renames",
                "responsibility": "Report rename mappings and deletion fragments.",
                "allowed_paths": ["src/evidence/renames.py"],
                "criterion_ids": ["C-R2"],
            },
        ],
        "interfaces": [
            {
                "interface_id": "IF-anchor-map",
                "producer_module_id": "M-anchors",
                "consumer_module_ids": ["M-renames"],
                "artifact_name": "anchor-map.json",
            }
        ],
        "dependencies": [
            {
                "from_module_id": "M-renames",
                "to_module_id": "M-anchors",
                "reason": "Rename/deletion report references anchor-map.json.",
            }
        ],
        "integration_obligations": [
            {"obligation_id": "IO-1", "criterion_ids": ["C-R1", "C-R2"], "description": "Verify end-to-end evidence bundle."}
        ],
        "trade_offs": ["Two modules add one interface check."],
        "behavior_impact_questions": [],
        "risks": [],
    }
    delivery = {
        "schema": DELIVERY_PLAN_SCHEMA,
        "source_requirement_sha256": src,
        "architecture_proposal_digest": sha(arch),
        "summary": "Two ordered stories covering anchors then renames/deletions.",
        "rationale": "Anchor map feeds rename/deletion report.",
        "phases": [{"phase_id": "P1", "title": "Evidence extraction", "goal": "Extract exact evidence."}],
        "features": [{"feature_id": "F1", "name": "Diff evidence", "outcome": "Exact anchors and renames.", "criterion_ids": ["C-R1", "C-R2"]}],
        "stories": [
            {
                "story_id": "S1",
                "title": "Exact changed-line anchors",
                "outcome": "Repeated identical lines preserve distinct hunk offsets and anchors.",
                "phase_id": "P1",
                "feature_ids": ["F1"],
                "module_ids": ["M-anchors"],
                "criterion_ids": ["C-R1"],
                "write_paths": ["src/evidence/anchors.py"],
                "route_profile_id": "cli:code-sensei",
                "predecessor_story_ids": [],
                "predecessor_outputs": [],
                "named_outputs": ["anchor-map.json"],
                "independent_checks": [
                    {
                        "check_id": "CHK-S1-qa",
                        "criterion_id": "C-R1",
                        "role": "qa",
                        "profile_id": "cli:qa-sensei",
                        "expected_observation": "Repeated identical lines retain distinct hunk offsets.",
                    }
                ],
            },
            {
                "story_id": "S2",
                "title": "Rename and deletion reporting",
                "outcome": "Rename mappings and deletion fragments reported without fabricating missing lines.",
                "phase_id": "P1",
                "feature_ids": ["F1"],
                "module_ids": ["M-renames"],
                "criterion_ids": ["C-R2"],
                "write_paths": ["src/evidence/renames.py"],
                "route_profile_id": "cli:code-sensei",
                "predecessor_story_ids": ["S1"],
                "predecessor_outputs": ["anchor-map.json"],
                "named_outputs": ["rename-report.json"],
                "independent_checks": [
                    {
                        "check_id": "CHK-S2-qa",
                        "criterion_id": "C-R2",
                        "role": "qa",
                        "profile_id": "cli:qa-sensei",
                        "expected_observation": "Renames and deletions report verbatim fragments without fabrication.",
                    }
                ],
            },
        ],
        "integration_checks": [
            {
                "check_id": "CHK-int",
                "criterion_ids": ["C-R1", "C-R2"],
                "role": "qa",
                "profile_id": "cli:qa-sensei",
                "expected_observation": "Integrated evidence matches diff hunks and renames.",
            }
        ],
        "release_checks": [],
        "integration_conflicts": [],
        "trade_offs": ["Sequential execution isolates write paths."],
        "risks": [],
    }
    return brief, arch, delivery


class _ScriptedTransport:
    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self._payloads = list(payloads)
        self.calls: list[dict[str, Any]] = []

    def call(self, route, messages, *, max_response_bytes):
        from manager_sensei.planner_transport import TransportResponse

        idx = len(self.calls)
        if idx >= len(self._payloads):
            raise AssertionError(f"Unexpected extra transport call for stage {route.stage}")
        self.calls.append({"route": route.public_summary(), "messages": messages})
        text = json.dumps(self._payloads[idx])
        return TransportResponse(
            text=text,
            response_bytes=len(text.encode("utf-8")),
            observed_provider=route.provider,
            observed_model=route.model,
            prompt_tokens=100,
            completion_tokens=150,
            total_tokens=250,
            cost_usd=None,
        )


class LivePlannerQualificationTests(unittest.TestCase):
    """Deterministic offline qualification checks covering #119 acceptance criteria."""

    def setUp(self) -> None:
        # The synthetic qualification inputs test native planner settings.
        # Reuse the installed harness outside the author's active checkout
        # just as the opt-in real qualification does.
        cwd = Path.cwd()
        isolated = self.enterContext(tempfile.TemporaryDirectory(prefix="planner-fixture-"))
        self.addCleanup(os.chdir, cwd)
        os.chdir(isolated)

    @classmethod
    def setUpClass(cls) -> None:
        root = _repo_root()
        cls.expected = json.loads((root / "examples/initiative/live-qualification/expected-behaviors.json").read_text())
        cls.review244 = json.loads((root / "examples/initiative/live-qualification/review244-prd-request.json").read_text())
        cls.audit_req = json.loads((root / "examples/initiative/live-qualification/audit-export-prd-request.json").read_text())
        cls.profiles = json.loads((root / "examples/initiative/trusted-profiles.json").read_text())

    def test_three_route_inheritance_and_explicit_overrides(self) -> None:
        from manager_sensei.planner_contracts import resolve_stage_routes

        inherit_cfg = {"default": {"provider": "local-ollama", "model": "shared-default"}}
        inherited = resolve_stage_routes(inherit_cfg, require_credentials=False)
        self.assertEqual([inherited[s].model for s in ("product", "architect", "tech_lead")], ["shared-default"] * 3)

        override_cfg = {
            "default": {"provider": "local-ollama", "model": "pm-default"},
            "stages": {
                "architect": {"model": "arch-override"},
                "tech_lead": {"model": "tl-override"},
            },
        }
        overridden = resolve_stage_routes(override_cfg, require_credentials=False)
        self.assertEqual(
            [overridden[s].model for s in ("product", "architect", "tech_lead")],
            ["pm-default", "arch-override", "tl-override"],
        )

    def test_unsupported_override_and_missing_credentials_refuse_without_fallback(self) -> None:
        from manager_sensei.core import Refusal
        from manager_sensei.planner_contracts import resolve_stage_routes

        bad_provider = {
            "default": {"provider": "local-ollama", "model": "pm-default"},
            "stages": {"architect": {"provider": "unknown-provider", "model": "mystery"}},
        }
        with self.assertRaises(Refusal) as ctx1:
            resolve_stage_routes(bad_provider, require_credentials=False)
        self.assertEqual(ctx1.exception.code, "unavailable_route")

        missing_cred = {
            "default": {"provider": "local-ollama", "model": "pm-default"},
            "stages": {"tech_lead": {"provider": "cloud-ollama", "model": "deepseek-v4-pro:cloud"}},
        }
        with self.assertRaises(Refusal) as ctx2:
            resolve_stage_routes(missing_cred, env={}, require_credentials=True)
        self.assertEqual(ctx2.exception.code, "missing_credentials")

    def test_independent_grader_accepts_valid_three_model_plan_and_zero_call_replay(self) -> None:
        from manager_sensei.planner_orchestrator import run_model_planner

        cfg = {
            "default": {"provider": "local-ollama", "model": "pm-model"},
            "stages": {
                "architect": {"model": "arch-model"},
                "tech_lead": {"model": "tl-model"},
            },
            "limits": {"max_calls": 6},
        }
        brief, arch, delivery = _synthetic_chain(self.review244)
        req_with_secret = copy.deepcopy(self.review244)
        req_with_secret["examples"].append("Contact alice@example.com with token sk-1234567890abcdef1234567890.")
        brief["requirements_echo"] = [
            {"requirement_id": f"R{i}", "text": t} for i, t in enumerate(req_with_secret["requirements"], 1)
        ]
        tx = _ScriptedTransport([brief, arch, delivery])
        res, rc = run_model_planner(req_with_secret, planner_config=cfg, transport=tx, trusted_profiles=self.profiles)
        self.assertEqual(rc, 0, res.get("diagnostics"))

        # Confirm wire sanitization removed raw secret & email from all outbound packets.
        all_wire = json.dumps([c["messages"] for c in tx.calls])
        self.assertNotIn("alice@example.com", all_wire)
        self.assertNotIn("sk-1234567890abcdef1234567890", all_wire)

        # Zero-call frozen replay with zero writes in the isolated working directory.
        orig_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                before = sorted(Path(tmp).iterdir())
                replay_tx = _ScriptedTransport([])
                replay, rrc = run_model_planner(
                    req_with_secret,
                    planner_config=cfg,
                    transport=replay_tx,
                    trusted_profiles=self.profiles,
                    prior_draft=res["draft"],
                )
                after = sorted(Path(tmp).iterdir())
            finally:
                os.chdir(orig_cwd)
            self.assertEqual(rrc, 0)
            self.assertEqual(before, after)
            self.assertEqual(len(replay_tx.calls), 0)

        verdict = grade_qualified_plan(
            request=req_with_secret,
            plan=res["plan"],
            receipt=res["receipt"],
            expectations=self.expected["cases"]["review244"],
            trusted_profiles=self.profiles,
            replay_receipt=replay["receipt"],
            plan_effective_digest=res["effective_plan_digest"],
            replay_effective_digest=replay["effective_plan_digest"],
        )
        self.assertTrue(verdict["passed"], verdict["failures"])

    def test_unrelated_output_negative_rejected_by_planner_and_independent_grader(self) -> None:
        from manager_sensei.core import Refusal
        from manager_sensei.planner_orchestrator import run_model_planner

        cfg = {
            "default": {"provider": "local-ollama", "model": "pm-model"},
            "stages": {"architect": {"model": "arch-model"}, "tech_lead": {"model": "tl-model"}},
        }
        bad_brief, bad_arch, bad_delivery = _synthetic_chain(self.review244, off_domain=True)
        tx = _ScriptedTransport([bad_brief, bad_arch, bad_delivery])
        with self.assertRaises(Refusal) as ctx:
            run_model_planner(self.review244, planner_config=cfg, transport=tx, trusted_profiles=self.profiles)
        self.assertEqual(ctx.exception.code, "off_domain_output")
        self.assertEqual(len(tx.calls), 1)

        # Also prove the independent grader rejects a tampered unrelated plan directly.
        good_brief, good_arch, good_delivery = _synthetic_chain(self.review244, off_domain=False)
        res, rc = run_model_planner(
            self.review244,
            planner_config=cfg,
            transport=_ScriptedTransport([good_brief, good_arch, good_delivery]),
            trusted_profiles=self.profiles,
        )
        self.assertEqual(rc, 0)
        tampered_plan = copy.deepcopy(res["plan"])
        tampered_plan["original_criteria"][0]["observable_outcome"] = "Saved note title persists across datastore restart."
        tampered_plan["original_criteria"][0]["description"] = "Saved note persists."
        verdict = grade_qualified_plan(
            request=self.review244,
            plan=tampered_plan,
            receipt=res["receipt"],
            expectations=self.expected["cases"]["review244"],
            trusted_profiles=self.profiles,
        )
        self.assertFalse(verdict["passed"])
        self.assertFalse(verdict["checks"]["no_unrelated_domain_substitution"])
        self.assertFalse(_path_within("src/evidence/../../etc/passwd", "src/evidence"))
        self.assertFalse(_path_within("/src/evidence/a.py", "src/evidence"))
        self.assertTrue(_path_within("src/evidence/anchors.py", "src/evidence"))


def _run_installed_cli(
    cli_bin: str,
    args: list[str],
    *,
    cwd: Path,
    timeout: int = 180,
) -> tuple[int, dict[str, Any]]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [cli_bin, *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    payload: dict[str, Any] = {}
    if proc.stdout.strip():
        raw = json.loads(proc.stdout)
        if (
            isinstance(raw, dict)
            and raw.get("schema") == "sensei.manager.command/1.0"
            and isinstance(raw.get("data"), dict)
        ):
            payload = raw["data"]
        else:
            payload = raw
    else:
        payload = {"stderr": proc.stderr.strip()}
    return proc.returncode, payload


def _build_default_clarifications(interview: dict[str, Any], owner: str) -> dict[str, Any]:
    """Supply explicit, conservative owner answers only when a model raises a genuine question."""
    questions = interview.get("questions") or []
    answers = []
    for q in questions:
        qid = q.get("question_id") or q.get("conflict_id") or "Q1"
        qtext = str(q.get("question") or q.get("description") or q.get("trade_off") or "").strip()
        short_q = f" Regarding '{qtext[:140]}': " if qtext else " "
        answers.append({
            "question_id": qid,
            "scope": interview.get("stage") or "product",
            "decision_owner": owner,
            "answer": (
                f"Resolved decision for {qid}.{short_q}"
                "Use strict, minimal, deterministic, fail-closed behavior that preserves every supplied requirement verbatim "
                "and leaves unrequested extensions out of scope."
            ),
        })
    return {"answers": answers}


def run_live_qualification(
    *,
    cli_bin: str,
    out_dir: Path,
    planner_config: dict[str, Any],
    cases: tuple[str, ...] = ("review244", "audit_export", "notes"),
    max_clarification_rounds: int = 4,
) -> dict[str, Any]:
    """Run live 3-model qualification via the installed CLI outside the checkout."""
    root = _repo_root()
    expected_path = root / "examples/initiative/live-qualification/expected-behaviors.json"
    expectations = json.loads(expected_path.read_text())
    profiles_path = root / "examples/initiative/trusted-profiles.json"
    profiles = json.loads(profiles_path.read_text())

    out_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = out_dir / "planner-config.json"
    cfg_path.write_text(json.dumps(planner_config, indent=2))

    report: dict[str, Any] = {
        "schema": "sensei.manager.live-qualification-report/1.0",
        "expected_behaviors_sha256": _sha256_file(expected_path),
        "cli_bin": Path(cli_bin).name,
        "cases": {},
    }

    for case_name in cases:
        case_exp = expectations["cases"][case_name]
        req_path = root / case_exp["request_path"]
        req = json.loads(req_path.read_text())
        case_dir = out_dir / case_name
        case_dir.mkdir(parents=True, exist_ok=True)
        run_cwd = case_dir / "isolated-cwd"
        run_cwd.mkdir(parents=True, exist_ok=True)

        draft_path: Path | None = None
        clar_path: Path | None = None
        clarifications_acc: list[dict[str, Any]] = []
        holds: list[dict[str, Any]] = []
        latest_stage_receipts: dict[str, dict[str, Any]] = {}
        total_live_calls = 0
        rc = 3
        payload: dict[str, Any] = {}

        for rnd in range(1, max_clarification_rounds + 2):
            receipt_path = case_dir / f"receipt-r{rnd}.json"
            render_path = case_dir / f"summary-r{rnd}.md"
            cmd = [
                "initiative", "plan",
                "--input", str(req_path),
                "--proposal-source", "model",
                "--planner-config", str(cfg_path),
                "--trusted-profiles", str(profiles_path),
                "--plan-receipt-out", str(receipt_path),
                "--render-out", str(render_path),
                "--json",
            ]
            if draft_path is not None and draft_path.exists():
                cmd.extend(["--prior-draft", str(draft_path)])
            if clar_path is not None and clar_path.exists():
                cmd.extend(["--clarifications", str(clar_path)])
            rc, payload = _run_installed_cli(cli_bin, cmd, cwd=run_cwd)
            if isinstance(payload.get("receipt"), dict):
                total_live_calls += int(payload["receipt"].get("calls_made") or 0)
                for sr in payload["receipt"].get("stage_receipts") or []:
                    if isinstance(sr, dict) and sr.get("stage"):
                        latest_stage_receipts[sr["stage"]] = sr
            if isinstance(payload.get("draft"), dict):
                draft_path = case_dir / f"draft-r{rnd}.json"
                draft_path.write_text(json.dumps(payload["draft"], indent=2))
            if rc == 0 and payload.get("valid"):
                break
            interview = payload.get("interview")
            if isinstance(interview, dict) and rnd <= max_clarification_rounds:
                holds.append({
                    "round": rnd,
                    "stage": interview.get("stage"),
                    "question_count": len(interview.get("questions") or []),
                })
                new_ans = _build_default_clarifications(interview, req.get("decision_owner", "owner"))
                clarifications_acc.extend(new_ans["answers"])
                clar_path = case_dir / f"clarifications-r{rnd}.json"
                clar_path.write_text(json.dumps({"answers": clarifications_acc}, indent=2))
                continue
            break

        case_entry: dict[str, Any] = {
            "request_sha256": _sha256_file(req_path),
            "exit_code": rc,
            "valid": bool(payload.get("valid")),
            "clarification_holds": holds,
            "diagnostics": payload.get("diagnostics") or payload.get("error"),
        }

        if rc == 0 and payload.get("valid") and draft_path is not None:
            # Zero-call offline replay from isolated dir with zero journal writes.
            replay_cwd = case_dir / "replay-cwd"
            replay_cwd.mkdir(parents=True, exist_ok=True)
            replay_receipt_path = case_dir / "replay-receipt.json"
            replay_cmd = [
                "initiative", "plan",
                "--input", str(req_path),
                "--proposal-source", "model",
                "--planner-config", str(cfg_path),
                "--trusted-profiles", str(profiles_path),
                "--prior-draft", str(draft_path),
                "--plan-receipt-out", str(replay_receipt_path),
                "--json",
            ]
            if clar_path is not None and clar_path.exists():
                replay_cmd.extend(["--clarifications", str(clar_path)])
            rrc, rpayload = _run_installed_cli(cli_bin, replay_cmd, cwd=replay_cwd)
            replay_files = [p.name for p in replay_cwd.iterdir()]

            aggregated_receipt = copy.deepcopy(payload["receipt"])
            aggregated_receipt["stage_receipts"] = [
                latest_stage_receipts[s]
                for s in ("product", "architect", "tech_lead")
                if s in latest_stage_receipts
            ]
            grader = grade_qualified_plan(
                request=req,
                plan=payload["plan"],
                receipt=aggregated_receipt,
                expectations=case_exp,
                trusted_profiles=profiles,
                replay_receipt=rpayload.get("receipt") if rrc == 0 else None,
                plan_effective_digest=payload.get("effective_plan_digest"),
                replay_effective_digest=rpayload.get("effective_plan_digest") if rrc == 0 else None,
            )
            stage_summaries = [
                {
                    "stage": sr.get("stage"),
                    "requested_route": sr.get("requested_route"),
                    "observed_route": sr.get("observed_route"),
                    "calls": sr.get("calls"),
                    "usage": sr.get("usage"),
                    "elapsed_seconds": sr.get("elapsed_seconds"),
                    "request_bytes": sr.get("request_bytes"),
                    "response_bytes": sr.get("response_bytes"),
                    "input_digest": sr.get("input_digest"),
                    "output_digest": sr.get("output_digest"),
                    "sanitizer": sr.get("sanitizer"),
                    "limitations": sr.get("limitations"),
                }
                for sr in aggregated_receipt["stage_receipts"]
            ]
            case_entry.update({
                "effective_plan_digest": payload.get("effective_plan_digest"),
                "revision_digest": payload.get("revision_digest"),
                "calls_made_final_round": payload["receipt"].get("calls_made"),
                "total_live_calls_across_rounds": total_live_calls,
                "stage_receipts": stage_summaries,
                "replay_exit_code": rrc,
                "replay_calls_made": (rpayload.get("receipt") or {}).get("calls_made"),
                "replay_status": (rpayload.get("receipt") or {}).get("status"),
                "replay_effective_digest": rpayload.get("effective_plan_digest"),
                "replay_cwd_files": replay_files,
                "grader": grader,
                "story_count": len(payload["plan"].get("stories") or []),
                "criteria_count": len(payload["plan"].get("original_criteria") or []),
                "obligation_count": len(payload["plan"].get("obligations") or []),
            })
        report["cases"][case_name] = case_entry

    (out_dir / "qualification-report.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Live planner qualification and independent grader (#119).")
    parser.add_argument("--run-live", action="store_true", help="Execute live 3-model qualification via installed CLI.")
    parser.add_argument("--cli-bin", help="Path to installed manager-sensei executable.")
    parser.add_argument("--out-dir", help="Output directory for live qualification artifacts.")
    parser.add_argument("--default-provider")
    parser.add_argument("--default-model")
    parser.add_argument("--architect-model")
    parser.add_argument("--tech-lead-model")
    parser.add_argument("--cases", default="review244,audit_export,notes")
    args = parser.parse_args()

    if args.run_live or os.environ.get("MANAGER_LIVE_PLANNER_QUALIFY") == "1":
        if not args.cli_bin or not args.out_dir:
            parser.error("--run-live requires --cli-bin and --out-dir")
        # Only emit explicitly supplied native fields. The installed CLI
        # resolves environment and checkout routes and refuses missing pairs.
        cfg = {
            "default": {k: v for k, v in (("provider", args.default_provider), ("model", args.default_model))
                        if v is not None},
            "stages": {stage: {"model": model} for stage, model in
                       (("architect", args.architect_model), ("tech_lead", args.tech_lead_model))
                       if model is not None},
            "limits": {"max_calls": 9},
        }
        cases = tuple(c.strip() for c in args.cases.split(",") if c.strip())
        if not cases:
            parser.error("--cases must include at least one qualification case")
        rep = run_live_qualification(cli_bin=args.cli_bin, out_dir=Path(args.out_dir), planner_config=cfg, cases=cases)
        print(json.dumps(rep, indent=2))
        all_ok = all(
            c.get("valid") and (c.get("grader") or {}).get("passed") is True
            for c in rep["cases"].values()
        )
        return 0 if all_ok else 1

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(LivePlannerQualificationTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
