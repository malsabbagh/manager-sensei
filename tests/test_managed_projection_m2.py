"""Tests for EN-M2 (#182): authorized impact & managed projection before planning."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core_snapshot_fixtures import fact, git as fixture_git, local_repo
from manager_sensei import planner_orchestrator
from manager_sensei.core import canonical, sha
from manager_sensei.core_activation import ManagerCoreOptions
from manager_sensei.managed_projection import (
    ManagedProjectionRequest,
    ManagedRepoPin,
    resolve_manager_projection,
)
from manager_sensei.native_effects import ALL_COUNTERS, evaluate_effect_verdict, observe_native_effects
from manager_sensei.planner_impact import plan_impact
from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.protected_planner import ProtectedPlannerBinding, protected_planner_scope
from native_planner_fixture import NativePlannerFixtureCase
from test_planner_orchestrator import _arch, _delivery, _pm_brief, _request
from test_protected_planner_m3 import (
    _LoopbackPlannerServer,
    _approved_routes_for_cfg,
    _loopback_planner_cfg,
)
import test_sensei_core_2 as impact_fixtures
from test_sensei_core_2 import evidence, story
from test_sensei_core_3 import POLICY, OfflinePrivacy
from test_sensei_core_4 import LocalCapabilities


def _repo_pins(root: Path, repo_id: str, files: dict[str, bytes]):
    repo_dir = Path(local_repo(root, repo_id, files))
    commit = fixture_git(repo_dir, "rev-parse", "HEAD")
    tree = fixture_git(repo_dir, "rev-parse", "HEAD^{tree}")
    return repo_dir, commit, tree


def _optional_core_src() -> Path | None:
    env_path = os.environ.get("SENSEI_CORE_SRC")
    if env_path and Path(env_path).is_dir():
        return Path(env_path)
    sibling = Path(__file__).resolve().parents[2] / "sensei-core-enablement" / "src"
    if sibling.is_dir():
        return sibling
    return None


class ManagedProjectionM2Tests(NativePlannerFixtureCase):
    def test_m2_1_impact_verified_and_reaches_planner_before_route_resolution_or_dispatch(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            src_root = local_repo(root, "orchard", {
                "src/evidence/anchors.py": b"def anchors():\n    return 1\n",
                "src/evidence/renames.py": b"def renames():\n    return 2\n",
            })
            facts = [fact(src_root, "orchard", f"src/evidence/{n}.py", n) for n in ("anchors", "renames")]
            scopes = [
                story("S1", "orchard", "src/evidence/anchors.py", obligations=["C-R1"]),
                story("S2", "orchard", "src/evidence/renames.py", obligations=["C-R2"], predecessors=["S1"]),
            ]
            inputs = evidence({"orchard": src_root}, facts, scopes)
            request = _request(
                initiative_id="INIT-M2-ORDER",
                repository="example/orchard",
                base_commit=inputs["grant"]["repositories"][0]["commit"],
            )
            brief = _pm_brief(request)
            arch = _arch(request, brief)
            delivery = _delivery(request, arch)

            call_order: list[str] = []
            orig_plan_impact = plan_impact
            orig_resolve_wf = planner_orchestrator.resolve_planning_workflow_for_transport

            def traced_impact(*args, **kwargs):
                call_order.append("impact_preflight")
                return orig_plan_impact(*args, **kwargs)

            def traced_route_resolve(*args, **kwargs):
                call_order.append("route_resolution")
                return orig_resolve_wf(*args, **kwargs)

            with (
                _LoopbackPlannerServer({"pm-fixture": brief, "arch-fixture": arch, "tl-fixture": delivery}) as srv,
                patch("manager_sensei.planner_impact.plan_impact", side_effect=traced_impact),
                patch.object(
                    planner_orchestrator,
                    "resolve_planning_workflow_for_transport",
                    side_effect=traced_route_resolve,
                ),
            ):
                cfg = _loopback_planner_cfg(srv.endpoint)
                result, code = run_model_planner(
                    request,
                    planner_config=cfg,
                    impact_input=inputs,
                )
            self.assertEqual(code, 0, result.get("diagnostics"))
            self.assertEqual(call_order, ["impact_preflight", "route_resolution"])
            self.assertEqual(len(srv.requests), 3)
            self.assertEqual(result["impact"]["status"], "ready")
            self.assertFalse(result["receipt"]["delivery_authorized"])

    def test_m2_2_service_only_conflict_27_to_9_feasible_9_to_3_and_unchanged_3_to_3(self):
        # 1. Service-only 27 -> 9 with ceiling 3 -> conflict + advisory gateway follow-up, 0 route resolution/dispatch.
        with TemporaryDirectory() as directory:
            inputs_conflict = impact_fixtures.RetryImpactTests()._setup(directory, 3, 3)
            preview = plan_impact(**inputs_conflict)
            retry = preview["stories"]["repair"]["retry"]["retry-policy"]
            self.assertEqual((retry["before"], retry["projected"], retry["status"]), (27, 9, "residual_violation"))
            self.assertEqual(preview["status"], "hold")
            self.assertFalse(preview["delivery_authorized"])
            fup = retry["followups"][0]
            self.assertEqual(fup["layer"], "gateway")
            self.assertFalse(fup["scheduled"])
            self.assertFalse(fup["authorized"])

            with (
                observe_native_effects([Path(directory).resolve()], attempt_id="m2-conflict") as obs,
                patch.object(
                    planner_orchestrator,
                    "resolve_planning_workflow_for_transport",
                    side_effect=AssertionError("route resolution must not run on impact hold"),
                ),
            ):
                res, code = run_model_planner({}, planner_config={}, impact_input=inputs_conflict)
                obs.record_result(res)
            self.assertEqual(code, 3)
            self.assertEqual(res["receipt"]["status"], "impact_hold")
            self.assertEqual(res["receipt"]["calls_made"], 0)
            self.assertFalse(res["receipt"]["delivery_authorized"])
            self.assertEqual(obs.deltas, dict.fromkeys(ALL_COUNTERS, 0))

        # 2. Feasible 9 -> 3 (gateway=1, service=3, ceiling=3) -> ready!
        with TemporaryDirectory() as directory:
            inputs_feasible = impact_fixtures.RetryImpactTests()._setup(directory, 1, 3)
            preview_f = plan_impact(**inputs_feasible)
            retry_f = preview_f["stories"]["repair"]["retry"]["retry-policy"]
            self.assertEqual((retry_f["before"], retry_f["projected"], retry_f["status"]), (9, 3, "feasible"))
            self.assertEqual(preview_f["status"], "ready")
            self.assertFalse(preview_f["delivery_authorized"])

        # 3. Already-fixed 3 -> 3 (gateway=1, service=1, ceiling=3) -> no_change!
        with TemporaryDirectory() as directory:
            inputs_fixed = impact_fixtures.RetryImpactTests()._setup(directory, 1, 1)
            preview_nc = plan_impact(**inputs_fixed)
            retry_nc = preview_nc["stories"]["repair"]["retry"]["retry-policy"]
            self.assertEqual((retry_nc["before"], retry_nc["projected"], retry_nc["status"]), (3, 3, "no_change"))
            self.assertEqual(preview_nc["status"], "no_change")
            self.assertFalse(preview_nc["delivery_authorized"])

    def test_m2_3_selective_invalidation_preserves_admitted_and_unaffected_pending_stories(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo = Path(local_repo(root, "orchard", {
                "src/admitted.py": b"def admitted_fn():\n    return 1\n",
                "src/pending_a.py": b"def pending_a():\n    return 2\n",
                "src/pending_b.py": b"def pending_b():\n    return 3\n",
            }))
            facts_v1 = [
                fact(repo, "orchard", "src/admitted.py", "admitted_fn"),
                fact(repo, "orchard", "src/pending_a.py", "pending_a"),
                fact(repo, "orchard", "src/pending_b.py", "pending_b"),
            ]
            stories = [
                story("S-ADM", "orchard", "src/admitted.py", obligations=["C-ADM"]),
                story("S-A", "orchard", "src/pending_a.py", obligations=["C-A"]),
                story("S-B", "orchard", "src/pending_b.py", obligations=["C-B"]),
            ]
            inputs_v1 = evidence({"orchard": repo}, facts_v1, stories)
            initial = plan_impact(**inputs_v1)
            self.assertEqual(initial["status"], "ready")
            prior_bindings = initial["binding"]["stories"]

            # Modify ONLY src/pending_b.py and commit a new revision; mark S-ADM as admitted.
            (repo / "src/pending_b.py").write_text("def pending_b():\n    return 99\n", encoding="utf-8")
            fixture_git(repo, "add", "src/pending_b.py")
            fixture_git(repo, "commit", "-m", "update pending_b")

            facts_v2 = [
                fact(repo, "orchard", "src/admitted.py", "admitted_fn"),
                fact(repo, "orchard", "src/pending_a.py", "pending_a"),
                fact(repo, "orchard", "src/pending_b.py", "pending_b"),
            ]
            inputs_v2 = evidence({"orchard": repo}, facts_v2, stories, prior=prior_bindings, admitted=["S-ADM"])
            refreshed = plan_impact(**inputs_v2)

            self.assertEqual(refreshed["status"], "ready")
            self.assertEqual(refreshed["disposition"]["S-ADM"], "preserve_admitted")
            self.assertEqual(refreshed["disposition"]["S-A"], "preserve_pending")
            self.assertEqual(refreshed["disposition"]["S-B"], "replan_pending")
            # Admitted story binding & untouched pending story binding stay identical!
            self.assertEqual(refreshed["binding"]["stories"]["S-ADM"], prior_bindings["S-ADM"])
            self.assertEqual(refreshed["binding"]["stories"]["S-A"], prior_bindings["S-A"])
            self.assertNotEqual(refreshed["binding"]["stories"]["S-B"], prior_bindings["S-B"])

            # If real sensei-core managed index is available locally, exercise cold -> warm -> incremental refresh!
            core_src = _optional_core_src()
            if core_src is not None:
                sys.path.insert(0, str(core_src))
                try:
                    c1 = inputs_v1["grant"]["repositories"][0]["commit"]
                    t1 = inputs_v1["grant"]["repositories"][0]["tree"]
                    c2 = inputs_v2["grant"]["repositories"][0]["commit"]
                    t2 = inputs_v2["grant"]["repositories"][0]["tree"]
                    cache_dir = root / "managed_cache"
                    ws_dir = root / "managed_ws"
                    ws_dir.mkdir()
                    paths_all = ("src/admitted.py", "src/pending_a.py", "src/pending_b.py")
                    enabled_opts = ManagerCoreOptions(core_mode="enabled", workflow="initiative", route_class="offline")

                    # Cold build on v1
                    req_v1 = ManagedProjectionRequest(
                        trust_domain="td-m2",
                        policy_digest=inputs_v1["grant"]["policy_digest"],
                        role="manager",
                        repos=(ManagedRepoPin("orchard", repo, c1, t1, paths_all),),
                        snapshot_raw=inputs_v1["raw"],
                        grant=inputs_v1["grant"],
                        roots=inputs_v1["roots"],
                        impact_request=inputs_v1["request"],
                        cache_parent=cache_dir,
                        workspace_root=ws_dir,
                    )
                    cold_out, cold_code = resolve_manager_projection(req_v1, core_options=enabled_opts)
                    self.assertEqual(cold_code, 0)
                    self.assertEqual(cold_out["managed_outcomes"]["orchard"]["outcome"], "cold")

                    # Warm reuse on v1
                    warm_out, warm_code = resolve_manager_projection(req_v1, core_options=enabled_opts)
                    self.assertEqual(warm_code, 0)
                    self.assertEqual(warm_out["managed_outcomes"]["orchard"]["outcome"], "warm")

                    # Unauthorized refresh on v2 (allow_refresh=False with base pins) -> stale hold!
                    req_v2_no_refresh = ManagedProjectionRequest(
                        trust_domain="td-m2",
                        policy_digest=inputs_v2["grant"]["policy_digest"],
                        role="manager",
                        repos=(ManagedRepoPin("orchard", repo, c2, t2, paths_all, base_commit=c1, base_tree=t1),),
                        snapshot_raw=inputs_v2["raw"],
                        grant=inputs_v2["grant"],
                        roots=inputs_v2["roots"],
                        impact_request=inputs_v2["request"],
                        cache_parent=cache_dir,
                        workspace_root=ws_dir,
                        allow_refresh=False,
                    )
                    stale_out, stale_code = resolve_manager_projection(req_v2_no_refresh, core_options=enabled_opts)
                    self.assertEqual(stale_code, 3)
                    self.assertEqual(stale_out["status"], "hold")
                    self.assertEqual(stale_out["managed_outcomes"]["orchard"]["outcome"], "stale")

                    # Authorized incremental refresh on v2 -> preserves S-ADM & S-A, invalidates ONLY S-B!
                    req_v2_refresh = ManagedProjectionRequest(
                        trust_domain="td-m2",
                        policy_digest=inputs_v2["grant"]["policy_digest"],
                        role="manager",
                        repos=(ManagedRepoPin("orchard", repo, c2, t2, paths_all, base_commit=c1, base_tree=t1),),
                        snapshot_raw=inputs_v2["raw"],
                        grant=inputs_v2["grant"],
                        roots=inputs_v2["roots"],
                        impact_request=inputs_v2["request"],
                        cache_parent=cache_dir,
                        workspace_root=ws_dir,
                        allow_refresh=True,
                    )
                    inc_out, inc_code = resolve_manager_projection(req_v2_refresh, core_options=enabled_opts)
                    self.assertEqual(inc_code, 0)
                    self.assertEqual(inc_out["managed_outcomes"]["orchard"]["outcome"], "incremental")
                    self.assertEqual(inc_out["admitted_stories"], ["S-ADM"])
                    self.assertEqual(inc_out["retained_stories"], ["S-A"])
                    self.assertEqual(inc_out["affected_stories"], ["S-B"])
                    self.assertFalse(inc_out["delivery_authorized"])

                    # Revoked grant -> denied immediately!
                    req_revoked = ManagedProjectionRequest(
                        trust_domain="td-m2",
                        policy_digest=inputs_v1["grant"]["policy_digest"],
                        role="manager",
                        repos=(ManagedRepoPin("orchard", repo, c1, t1, paths_all),),
                        snapshot_raw=inputs_v1["raw"],
                        grant=inputs_v1["grant"],
                        roots=inputs_v1["roots"],
                        impact_request=inputs_v1["request"],
                        cache_parent=cache_dir,
                        workspace_root=ws_dir,
                        revoked=True,
                    )
                    rev_out, rev_code = resolve_manager_projection(req_revoked, core_options=enabled_opts)
                    self.assertEqual(rev_code, 3)
                    self.assertEqual(rev_out["managed_outcomes"]["orchard"]["outcome"], "revoked")
                finally:
                    sys.path.remove(str(core_src))

    def test_m2_4_missing_mandatory_peer_or_changed_baseline_holds_without_fetching_or_inferring(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            inputs = impact_fixtures.RetryImpactTests()._setup(directory, 3, 3)

            # 1. Remove gateway observation (missing mandatory peer evidence) -> retry_unknown hold!
            missing_obs = {**inputs, "request": json.loads(json.dumps(inputs["request"]))}
            primary_repo = inputs["request"]["subject"]["repo_id"]
            peer_fact_id = next(
                f["id"] for f in json.loads(inputs["raw"])["facts"]
                if f["repo"] != primary_repo and f["id"] in missing_obs["request"]["observations"]
            )
            del missing_obs["request"]["observations"][peer_fact_id]
            res_missing = plan_impact(**missing_obs)
            self.assertEqual(res_missing["status"], "hold")
            self.assertIn("retry_unknown", res_missing["stories"]["repair"]["reasons"])
            self.assertEqual(res_missing["parallel_batches"], [])

            # 2. Remove mandatory peer from managed projection pins -> missing_mandatory_peer hold!
            grant_repos = inputs["grant"]["repositories"]
            svc_pin = next(r for r in grant_repos if r["id"] == primary_repo)
            partial_req = ManagedProjectionRequest(
                trust_domain="td-peer",
                policy_digest=inputs["grant"]["policy_digest"],
                role="manager",
                repos=(ManagedRepoPin(primary_repo, inputs["roots"][primary_repo], svc_pin["commit"], svc_pin["tree"], tuple(inputs["grant"]["paths"][primary_repo])),),
                snapshot_raw=inputs["raw"],
                grant=inputs["grant"],
                roots=inputs["roots"],
                impact_request=inputs["request"],
            )
            out_peer, code_peer = resolve_manager_projection(partial_req)
            self.assertEqual(code_peer, 3)
            self.assertEqual(out_peer["status"], "hold")
            self.assertTrue(out_peer["reason_code"].startswith("missing_mandatory_peer:"))

            # RS-F10AF4: Mismatched pin.root vs roots[repo_id] and extra ungranted pins/roots are refused!
            all_pins = tuple(
                ManagedRepoPin(r["id"], inputs["roots"][r["id"]], r["commit"], r["tree"], tuple(inputs["grant"]["paths"][r["id"]]))
                for r in grant_repos
            )
            bad_root_dir = root / "other_unrelated_root"
            bad_root_dir.mkdir()
            bad_root_pins = (
                ManagedRepoPin(all_pins[0].repo_id, bad_root_dir, all_pins[0].commit, all_pins[0].tree, all_pins[0].allowed_paths),
                *all_pins[1:],
            )
            mismatch_req = ManagedProjectionRequest(
                trust_domain="td-peer",
                policy_digest=inputs["grant"]["policy_digest"],
                role="manager",
                repos=bad_root_pins,
                snapshot_raw=inputs["raw"],
                grant=inputs["grant"],
                roots=inputs["roots"],
                impact_request=inputs["request"],
            )
            out_mm, code_mm = resolve_manager_projection(mismatch_req)
            self.assertEqual(code_mm, 3)
            self.assertEqual(out_mm["status"], "hold")
            self.assertTrue(out_mm["reason_code"].startswith("pin_root_mismatch:"))

            extra_root_req = ManagedProjectionRequest(
                trust_domain="td-peer",
                policy_digest=inputs["grant"]["policy_digest"],
                role="manager",
                repos=all_pins,
                snapshot_raw=inputs["raw"],
                grant=inputs["grant"],
                roots={**inputs["roots"], "ungranted-repo": str(bad_root_dir)},
                impact_request=inputs["request"],
            )
            out_ex, code_ex = resolve_manager_projection(extra_root_req)
            self.assertEqual(code_ex, 3)
            self.assertEqual(out_ex["reason_code"], "unexpected_peer_root:ungranted-repo")

            # RS-9E2363: Duplicate repo_id in ManagedProjectionRequest.repos is refused before pin validation!
            dup_pin_req = ManagedProjectionRequest(
                trust_domain="td-peer",
                policy_digest=inputs["grant"]["policy_digest"],
                role="manager",
                repos=(all_pins[0], *all_pins),
                snapshot_raw=inputs["raw"],
                grant=inputs["grant"],
                roots=inputs["roots"],
                impact_request=inputs["request"],
            )
            out_dup, code_dup = resolve_manager_projection(dup_pin_req)
            self.assertEqual(code_dup, 3)
            self.assertEqual(out_dup["reason_code"], f"duplicate_repository_pin:{all_pins[0].repo_id}")

            # RS-AE5803: run_model_planner refuses managed_projection when core_options is omitted or standalone!
            valid_proj_req = ManagedProjectionRequest(
                trust_domain="td-peer",
                policy_digest=inputs["grant"]["policy_digest"],
                role="manager",
                repos=all_pins,
                snapshot_raw=inputs["raw"],
                grant=inputs["grant"],
                roots=inputs["roots"],
                impact_request=inputs["request"],
            )
            for bad_core in (None, ManagerCoreOptions(core_mode="standalone", workflow="initiative", route_class="offline")):
                ref_out, ref_code = run_model_planner(
                    {}, planner_config={}, core_options=bad_core, managed_projection=valid_proj_req,
                )
                self.assertEqual(ref_code, 2)
                self.assertEqual(ref_out["status"], "refused")
                self.assertEqual(ref_out["reason_code"], "managed_projection_requires_core_mode")
                self.assertFalse(ref_out["effects_occurred"])

            # 3. Changed baseline tree in grant -> stale snapshot hold!
            drifted_grant = json.loads(json.dumps(inputs["grant"]))
            drifted_grant["repositories"][0]["tree"] = "0" * 40
            res_stale = plan_impact(inputs["raw"], grant=drifted_grant, roots=inputs["roots"], request=inputs["request"])
            self.assertEqual(res_stale["status"], "hold")
            self.assertEqual(res_stale["snapshot"]["status"], "stale")

    def test_m2_5_standalone_impact_and_repeated_advisory_reads_have_zero_effects(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            src_root = local_repo(root, "orchard", {"src/mod.py": b"def f():\n    return 1\n"})
            facts = [fact(src_root, "orchard", "src/mod.py", "f")]
            scopes = [story("S1", "orchard", "src/mod.py", obligations=["C-R1"])]
            inputs = evidence({"orchard": src_root}, facts, scopes)
            obs_dir = root / "obs"
            obs_dir.mkdir()

            with observe_native_effects([obs_dir], attempt_id="m2-repeated-advisory") as obs:
                first = plan_impact(**inputs)
                second = plan_impact(**inputs)
                obs.record_result(first)
                obs.record_result(second)
            self.assertEqual(first, second)
            self.assertEqual(first["status"], "ready")
            self.assertFalse(first["delivery_authorized"])
            self.assertEqual(obs.deltas, dict.fromkeys(ALL_COUNTERS, 0))
            self.assertTrue(evaluate_effect_verdict(obs.record)["clean"])


if __name__ == "__main__":
    unittest.main()
