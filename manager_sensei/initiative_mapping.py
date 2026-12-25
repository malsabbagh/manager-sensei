"""Turn an explicitly completed, request-bound worksheet into a v2 proposal.

One feature, one story per supplied outcome and at most one input artifact
per story. More complex graphs stay on the explicit plan validation path.
"""
from __future__ import annotations

from typing import Any

from .core import COMMIT, HEX, closed, ident, path_scope, require, sha, string, strings
from .initiative_plan import (
    _baseline_plan, _make_limits, _make_obligation, _normalize_request, _policy_snapshot,
    _profile_set, _role_decisions,
)
from .initiative_schema import DEFAULT_INITIATIVE_LIMITS, PLAN_SCHEMA, initiative_starts_enabled, profile_digest

Row = dict[str, Any]
_ROLES = ("code", "review", "qa", "manager")
_IDENTITY = ("initiative_id", "input_kind", "goal", "requirement_ref", "repository", "base_commit",
             "decision_owner", "examples", "constraints", "non_goals")
_DESIGN = ("design_rationale", "trade_off", "integration_check", "release_check")
_ROW = ("requirement_id", "text", "observable_outcome", "responsibility", "output_name",
        "depends_on", "write_paths", "independent_check")


def _validate_inputs(request: Row, mapping: Row, trusted: Row | None) -> None:
    require(type(request) is dict and type(mapping) is dict, "invalid_contract", "Expected an intake and worksheet.")
    require(mapping.get("request_sha256") == sha(request) and all(mapping.get(k) == request.get(k) for k in _IDENTITY),
            "stale_mapping", "Regenerate the interview for this exact request and review the mapping again.", 3)
    closed(mapping, (*_IDENTITY, *_DESIGN, "request_sha256", "requirements", "questions", "next_action"), "mapping")
    # This route cannot infer execution authority, budgets, policy exemptions,
    # profile choices, verification pins, deferrals or permission to write.
    fields = {*_IDENTITY, "title", "slice_mode", "requirements", "write_paths", "oracle_ref", "oracle_sha256",
              "baseline_required", "release_check_required", "hosted_review_required", "max_handoffs",
              "per_task_attempts", *(role + "_profile" for role in _ROLES)}
    missing = fields - request.keys()
    require(not missing, "missing_mapping_input", "Supply these intake fields: " + ", ".join(sorted(missing)), 3)
    require(not request.keys() - fields, "unsupported_mapping_input",
            "Use an explicit initiative plan for additional constraints or deferrals.", 3)
    for key in ("initiative_id", "title", "goal", "requirement_ref", "repository", "decision_owner", "oracle_ref"):
        string(request[key], key)
    ident(request["initiative_id"], "initiative_id")
    for key in ("requirements", "constraints", "examples", "non_goals", "write_paths"):
        strings(request[key], key)
    for key in ("baseline_required", "release_check_required", "hosted_review_required"):
        require(type(request[key]) is bool, "invalid_contract", f"{key} must be boolean.")
    require(request["baseline_required"], "baseline_required", "Use an explicit plan for baseline exemptions.", 3)
    require(type(request["base_commit"]) is str and COMMIT.fullmatch(request["base_commit"])
            and request["base_commit"].strip("0"), "invalid_source", "Supply the immutable base commit.", 3)
    require(type(request["oracle_sha256"]) is str and HEX.fullmatch(request["oracle_sha256"])
            and request["oracle_sha256"].strip("0"), "missing_oracle", "Supply the independent oracle digest.", 3)
    require(2 <= len(request["requirements"]) <= DEFAULT_INITIATIVE_LIMITS["max_phases"],
            "unsupported_mapping_input", "Use an explicit plan outside the two-to-eight story worksheet.", 3)
    for key in ("max_handoffs", "per_task_attempts"):
        require(type(request[key]) is int and request[key] >= 1, "invalid_budget", f"Set a positive {key}.")
    require(type(trusted) is dict, "unavailable_route", "Supply a trusted profile registry for the mapping.", 3)
    for role in _ROLES:
        pid = request[role + "_profile"]
        string(pid, role + "_profile")
        profile = trusted.get(pid)
        require(type(profile) is dict and profile.get("qualified") is True and profile.get("role") == role
                and profile.get("profile_id") == pid and profile.get("profile_sha256") == profile_digest(profile)
                and type(profile.get("evidence_policy")) is dict
                and type(profile["evidence_policy"].get("required_evidence")) is list and profile.get("implementation"),
                "unavailable_route", f"Supply a qualified, pinned {role} profile.", 3)


def _validate_rows(request: Row, mapping: Row) -> list[Row]:
    rows = mapping["requirements"]
    require(type(rows) is list and len(rows) == len(request["requirements"]),
            "incomplete_mapping", "Map every requirement exactly once.", 3)
    allowed = [path_scope(path) for path in request["write_paths"]]
    seen = set()
    for i, (row, text) in enumerate(zip(rows, request["requirements"]), 1):
        closed(row, _ROW, f"requirement R{i}")
        require(row["requirement_id"] == f"R{i}" and row["text"] == text,
                "stale_mapping", "Keep the original requirement order, identities and exact text.", 3)
        for key in ("observable_outcome", "responsibility", "output_name", "independent_check"):
            require(type(row[key]) is str and row[key].strip(), "incomplete_mapping", f"Supply R{i}.{key}.", 3)
        ident(row["output_name"], "output name")
        deps = row["depends_on"]
        strings(deps, "depends_on", empty=True)
        require(len(deps) <= 1, "invalid_dependency", f"R{i} can depend on at most one earlier requirement output.", 3)
        if deps:
            require(deps[0] in seen, "invalid_dependency", f"R{i} depends on {deps[0]!r}, which is not an earlier requirement.", 3)
        strings(row["write_paths"], "write_paths")
        for path in row["write_paths"]:
            scope = path_scope(path)
            require(any(scope.is_relative_to(root) for root in allowed),
                    "invalid_scope", f"R{i} expands the request's write scope.", 3)
        seen.add(row["requirement_id"])
    for field in _DESIGN:
        if field == "release_check" and not request["release_check_required"]:
            require(mapping[field] is None, "invalid_contract", "Resolve the conflicting release policy first.")
        else:
            require(type(mapping[field]) is str and mapping[field].strip(),
                    "incomplete_mapping", f"Supply {field} in the worksheet.", 3)
    return rows


class MappedProposalSource:
    """Use a reviewed offline mapping without guessing which stories depend on each other."""

    manages_local_projection: bool = True

    def __init__(self, mapping: Row):
        self.mapping = mapping

    def propose(self, request: Row, *, trusted_profiles: Row | None = None) -> Row:
        mapping = self.mapping
        _validate_inputs(request, mapping, trusted_profiles)
        rows = _validate_rows(request, mapping)
        norm = _normalize_request(request, mapped=True)
        policy = _policy_snapshot(norm)
        profiles = _profile_set(trusted_profiles, tuple(request[role + "_profile"] for role in _ROLES))
        by_role = {role: profiles[request[role + "_profile"]] for role in _ROLES}
        code = by_role["code"]
        criteria, phases, stories, modules, interfaces, obligations = [], [], [], [], [], []

        def obligation(tag, cid, owner, role, purpose, stage, evidence, selection):
            obligations.append(_make_obligation(
                f"OB-{tag}", cid, owner, by_role[role], purpose, stage, evidence, f"CHK-{tag}", selection,
                norm["oracle_ref"], norm["oracle_sha256"],
            ))

        def criterion(cid, description, outcome, origin, kind):
            criteria.append({
                "criterion_id": cid, "description": description, "observable_outcome": outcome,
                "priority": "must", "origin": origin, "non_waivable": True, "scope_kind": kind,
            })

        for i, row in enumerate(rows, 1):
            sid, pid, mid, cid = f"S{i}", f"P{i}", f"M{i}", f"C-R{i}"
            criterion(cid, row["text"], row["observable_outcome"], "supplied", "story")
            deps = row["depends_on"]
            parent = int(deps[0][1:]) if deps else None
            predecessor = f"S{parent}" if parent else None
            output = rows[parent - 1]["output_name"] if parent else None
            interface_ids = []
            if parent:
                iid = f"I-{parent}-{i}"
                interface_ids.append(iid)
                modules[parent - 1]["interface_ids"].append(iid)
                interfaces.append({
                    "interface_id": iid, "producer_module_id": f"M{parent}", "consumer_module_ids": [mid],
                    "feature_ids": ["F1"], "inputs": [rows[parent - 1]["text"]], "outputs": [output],
                    "failure_behavior": f"Hold {sid} until {predecessor} supplies verified {output}.",
                })
            modules.append({"module_id": mid, "responsibility": row["responsibility"], "feature_ids": ["F1"],
                            "interface_ids": interface_ids, "owned_paths": row["write_paths"]})
            entry = [f"Verify {predecessor}:{output}."] if parent else ["Check the qualified baseline and approvals."]
            exit_checks = [row["independent_check"], f"Independent Review and continuity checks pass for {sid}."]
            phases.append({
                "phase_id": pid, "title": row["responsibility"], "order": i, "outcome": row["observable_outcome"],
                "predecessor_phase_ids": [f"P{parent}"] if parent else [], "feature_ids": ["F1"],
                "story_ids": [sid], "entry_checks": entry, "exit_checks": exit_checks,
            })
            stories.append({
                "story_id": sid, "phase_id": pid, "story_revision": 1, "owner": norm["decision_owner"],
                "outcome": row["observable_outcome"], "predecessor_story_ids": [predecessor] if parent else [],
                "module_ids": [mid], "feature_ids": ["F1"], "interface_ids": interface_ids, "criterion_ids": [cid],
                "entry_checks": entry, "exit_checks": exit_checks, "expected_outputs": [row["output_name"]],
                "inputs": [{"kind": "predecessor_output" if parent else "baseline",
                            "ref": f"{predecessor}:{output}" if parent else norm["requirement_ref"],
                            "predecessor_story_id": predecessor, "output_name": output}],
                "write_paths": row["write_paths"], "excluded_scope": norm["non_goals"],
                "permitted_effects": ["read_source", "workspace_write", "local_test"],
                "route_profile_id": code["profile_id"], "route_profile_sha256": code["profile_sha256"],
                "max_attempts": norm["per_task_attempts"],
                "handoff_charge_plan": [{"operation": f"implement-{sid}", "role": "code",
                                         "capability": "propose_patch", "profile_id": code["profile_id"],
                                         "charged_handoffs": 1}],
                "stop_conditions": ["Hold on failed evidence, unavailable input or uncertain effects."],
                "derivation_rule": {"mode": "deterministic_predecessor_output" if parent else "base_commit",
                                    "predecessor_story_id": predecessor, "output_name": output,
                                    "require_explicit_child_approval": True},
            })
            for role, purpose, evidence in (
                ("review", "review_candidate", f"Independently assess {sid} against {cid}."),
                ("qa", "verify_candidate", row["independent_check"]),
                ("manager", "prove_continuity", f"Verify the input and output identities for {sid}."),
            ):
                obligation(f"{sid}-{role}", cid, sid, role, purpose, "story", evidence, "story_candidate")
            obligation(f"{sid}-integrated", cid, "F1", "qa", "verify_candidate", "integration",
                       f"On the integrated candidate, repeat this check. {row['independent_check']}",
                       "integrated_candidate")

        integration = mapping["integration_check"]
        criterion("C-integration", norm["goal"], integration, "derived", "integration")
        obligation("integrated", "C-integration", "F1", "qa", "verify_candidate", "integration", integration,
                   "integrated_candidate")
        if policy["release_check_required"]:
            release = mapping["release_check"]
            criterion("C-release", "Verify the separate landed build.", release, "policy", "release")
            obligation("landed", "C-release", "F1", "qa", "verify_release", "release", release, "release_artifact")
        module_ids = [m["module_id"] for m in modules]
        contract_ids = [x["interface_id"] for x in interfaces]
        selected = [c["criterion_id"] for c in criteria]
        source = {k: norm[k] for k in ("input_kind", "requirement_ref", "requirement_sha256", "repository", "base_commit")}
        source["input_digests"] = {"requirement": source["requirement_sha256"], "request": sha(request), "mapping": sha(mapping)}
        roles = _role_decisions(norm["decision_owner"], "mapped-offline")
        roles["product"].update(summary=norm["goal"], trade_offs=[mapping["trade_off"]])
        return {
            "schema": PLAN_SCHEMA, "initiative_id": norm["initiative_id"], "plan_revision": 1,
            "parent_revision_digest": None, "source": source, "decision_owner": norm["decision_owner"],
            "selected_proposal": {"proposal_id": "mapped-offline", "source_kind": "operator_mapping",
                                  "source_id": "offline-mapping-v1", "summary": norm["title"],
                                  "first_slice_rationale": mapping["design_rationale"], "alternatives": []},
            "role_decisions": roles, "decision_references": [], "policy_snapshot": policy,
            "capability_snapshot": {"schema_versions": {"initiative": PLAN_SCHEMA, "native_plan": "sensei.manager.plan/1.0"},
                                    "limits": dict(DEFAULT_INITIATIVE_LIMITS), "qualified_profiles": sorted(profiles),
                                    "starts_enabled": initiative_starts_enabled()},
            "profiles": profiles, "limits": _make_limits(norm), "baseline_plan": _baseline_plan(norm, by_role["qa"]),
            "stop_conditions": ["Stop on missing approvals, failed checks, uncertain effects or exhausted limits."],
            "goals": [norm["goal"]], "examples": norm["examples"], "non_goals": norm["non_goals"],
            "constraints": norm["constraints"], "supplied_requirements": norm["supplied_requirements"],
            "suggested_additions": [], "assumptions": [], "original_criteria": criteria, "selected_criterion_ids": selected,
            "deferred_criteria": [], "criterion_changes": [], "modules": modules, "interfaces": interfaces,
            "features": [{"feature_id": "F1", "name": norm["title"], "outcome": norm["goal"],
                          "criterion_ids": selected, "module_ids": module_ids, "interface_ids": contract_ids,
                          "decision_ids": ["DD1"], "integrated_check_required": True}],
            "design_decisions": [{"decision_id": "DD1", "title": norm["title"], "rationale": mapping["design_rationale"],
                                  "trade_offs": [mapping["trade_off"]], "feature_ids": ["F1"],
                                  "module_ids": module_ids, "interface_ids": contract_ids}],
            "phases": phases, "stories": stories, "obligations": obligations, "unresolved_questions": [],
            "approvals": {"behavior": None, "implementation": None, "baseline": None, "child_approvals": {}},
        }
