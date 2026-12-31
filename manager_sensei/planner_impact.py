"""Local impact preflight for Manager-owned story proposals."""
from __future__ import annotations

from collections import defaultdict
from itertools import combinations
from pathlib import Path

from .architecture import _validate_retry_policy, project_retry_scope, valid_retry_observation
from .core import HEX, ID, Refusal, path_scope, require, sha
from .core_snapshot import inspect_snapshot, parse_document, permitted_path, read_document
from .planner_projections import project_story_impact
from .planner_stages import _path_within

REQUEST_SCHEMA = "sensei.manager.impact-request/1.0"
RESULT_SCHEMA = "sensei.manager.impact-preview/1.0"


def _check(ok):
    require(ok, "invalid_impact_input", "Invalid Manager impact input.")


def _closed(value, *keys):
    _check(type(value) is dict and value.keys() == set(keys))


def _matches(pattern, value):
    return type(value) is str and len(value) <= 128 and pattern.fullmatch(value) is not None


def _ids(value):
    _check(type(value) is list and len(value) <= 64 and all(_matches(ID, v) for v in value)
           and len(set(value)) == len(value))
    return sorted(value)


def _digest(value):
    return _matches(HEX, value)


def _request(request):
    _closed(request, "schema", "subject", "stories", "policies", "observations", "prior", "admitted")
    _check(request["schema"] == REQUEST_SCHEMA)
    subject = request["subject"]
    _closed(subject, "repo_id", "repository")
    _check(_matches(ID, subject["repo_id"]) and type(subject["repository"]) is str
           and 0 < len(subject["repository"]) <= 256)
    stories = request["stories"]
    _check(type(stories) is list and 0 < len(stories) <= 32)
    normalized = {}
    for story in stories:
        _closed(story, "story_id", "edits", "interfaces", "obligations", "policies",
                "assumptions", "predecessors", "retry_repair")
        sid = story["story_id"]
        _check(_matches(ID, sid) and sid not in normalized and type(story["retry_repair"]) is bool)
        selections = {key: _ids(story[key]) for key in ("interfaces", "obligations", "policies", "predecessors")}
        _check(bool(selections["obligations"]))
        edits = story["edits"]
        _check(type(edits) is list and 0 < len(edits) <= 64)
        pairs = set()
        for edit in edits:
            _closed(edit, "repo", "path")
            _check(_matches(ID, edit["repo"]) and permitted_path(edit["path"]))
            pairs.add((edit["repo"], edit["path"]))
        _check(len(pairs) == len(edits))
        assumptions = story["assumptions"]
        _check(type(assumptions) is dict and len(assumptions) <= 32
               and all(_matches(ID, k) and _matches(ID, v) for k, v in assumptions.items()))
        _check(sid not in selections["predecessors"])
        normalized[sid] = story | selections | {"edits": [{"repo": r, "path": p} for r, p in sorted(pairs)]}
    policies, observations, prior = (request[key] for key in ("policies", "observations", "prior"))
    _check(type(policies) is dict and len(policies) <= 64 and all(_matches(ID, k) for k in policies))
    for policy_id, policy in policies.items():
        _closed(policy, "revision", "adr_fact", "retry")
        _check(_digest(policy["revision"]) and (policy["adr_fact"] is None or _digest(policy["adr_fact"])))
        retry = policy["retry"]
        if retry is not None:
            _check(type(retry) is dict and retry.get("id") == policy_id and type(retry.get("path")) is list)
            for step in retry["path"]:
                _check(type(step) is dict and _matches(ID, step.get("repo_id"))
                       and _matches(ID, step.get("entry")) and permitted_path(step.get("module")))
            _validate_retry_policy(retry, {step["repo_id"] for step in retry["path"]})
            layers = [step["layer"] for step in retry["path"]]
            _check(len(layers) == len(set(layers)) and retry["retry_owner"] in layers
                   and all((step.get("default_unit") or "attempts") == "attempts" for step in retry["path"]))
    _check(type(observations) is dict and len(observations) <= 2048 and all(_digest(k) for k in observations))
    _check(all(valid_retry_observation(obs) for obs in observations.values()))
    _check(type(prior) is dict and len(prior) <= 32 and all(_matches(ID, k) for k in prior))
    for binding in prior.values():
        _closed(binding, "proposal_digest", "snapshot_digest")
        _check(all(_digest(v) for v in binding.values()))
    admitted = set(_ids(request["admitted"]))
    _check(admitted <= prior.keys())
    return normalized, admitted


def _ancestry(stories, admitted):
    ancestors, pending = {}, set(stories) - admitted
    while pending:
        ready = [sid for sid in sorted(pending) if set(stories[sid]["predecessors"]) <= ancestors.keys() | admitted]
        _check(bool(ready))
        for sid in ready:
            direct = set(stories[sid]["predecessors"])
            ancestors[sid] = direct.union(*(ancestors.get(dep, set()) for dep in direct))
        pending.difference_update(ready)
    return ancestors


class _FactIndex:
    def __init__(self, facts):
        self.ids = {fact["id"]: fact for fact in facts}
        self.files = defaultdict(list)
        self.symbols = defaultdict(list)
        self.incoming = defaultdict(list)
        self.outgoing = defaultdict(list)
        self.hints = defaultdict(list)
        for fact in facts:
            if fact["kind"] == "hint":
                self.hints[fact["target"]].append(fact)
            elif fact["kind"] != "rule":
                self.files[fact["repo"], fact["path"]].append(fact)
                if fact["kind"] == "symbol":
                    self.symbols[fact["subject"]].append(fact)
                else:
                    self.incoming[fact["target"]].append(fact)
                    self.outgoing[fact["subject"]].append(fact)

    def affected(self, edits, interfaces):
        reasons, evidence = set(), {}
        seeds = set(interfaces)
        for edit in edits:
            local = self.files[edit]
            if not local:
                reasons.add("unobserved_edit")
            for fact in local:
                evidence[fact["id"]] = fact
                seeds.add(fact["subject"])

        pending = sorted(seeds)
        enqueued = seeds
        while pending:
            symbol = pending.pop()
            definitions = self.symbols[symbol]
            if len(definitions) > 1 or (symbol in interfaces and not definitions):
                reasons.add("unresolved_interface")
            for fact in (*definitions, *self.hints[symbol]):
                evidence[fact["id"]] = fact
            for fact in self.incoming[symbol]:
                evidence[fact["id"]] = fact
                caller = fact["subject"]
                if caller not in enqueued:
                    enqueued.add(caller)
                    pending.append(caller)
            for fact in self.outgoing[symbol]:
                evidence[fact["id"]] = fact
                if fact["kind"] == "test":
                    continue
                targets = self.symbols[fact["target"]]
                if len(targets) != 1:
                    reasons.add("unresolved_dependency")
                else:
                    evidence[targets[0]["id"]] = targets[0]
        return evidence, reasons


def _story_preview(story, index, grant, request):
    edits = {(edit["repo"], edit["path"]) for edit in story["edits"]}
    if any(path not in grant["paths"].get(repo, ()) for repo, path in edits):
        return {"status": "hold", "reasons": ["outside_scope"]}, False
    evidence, reasons = index.affected(edits, set(story["interfaces"]))
    retry, bindings = {}, {}
    for policy_id in story["policies"]:
        policy = request["policies"].get(policy_id)
        if policy is None:
            reasons.add("unresolved_policy")
            continue
        bindings[policy_id] = sha(policy)
        adr = index.ids.get(policy["adr_fact"])
        if policy["adr_fact"] is not None:
            if adr and adr["kind"] == "rule" and adr["subject"] == policy_id:
                evidence[adr["id"]] = adr
            else:
                reasons.add("unresolved_adr")
        if policy["retry"] is not None:
            factors = {}
            for step in policy["retry"]["path"]:
                matches = [fact for fact in index.symbols[step["entry"]]
                           if (fact["repo"], fact["path"]) == (step["repo_id"], step["module"])]
                if len(matches) == 1:
                    fact = matches[0]
                    evidence[fact["id"]] = fact
                    obs = request["observations"].get(fact["id"])
                    if obs is not None:
                        factors[step["layer"]] = obs
            assessment = project_retry_scope(policy["retry"], factors, edits, repair=story["retry_repair"])
            retry[policy_id] = assessment
            if assessment["status"] in ("unknown", "residual_violation"):
                reasons.add("retry_" + assessment["status"])
    if story["retry_repair"] and not retry:
        reasons.add("unresolved_retry_policy")
    no_change = story["retry_repair"] and retry and all(r["status"] == "no_change" for r in retry.values())
    known = {name for name, definitions in index.symbols.items() if len(definitions) == 1}
    view = project_story_impact(story, evidence.values(), bindings, retry, known)
    view.update(edits=story["edits"], obligations=story["obligations"], retry=retry,
                predecessors=story["predecessors"], reasons=sorted(reasons),
                status="hold" if reasons else "no_change" if no_change else "ready")
    return view, True


def _consumed_interfaces(story, view):
    edits = {(edit["repo"], edit["path"]) for edit in story["edits"]}
    return {row["target"] for row in view["reverse_callers"] if (row["repo"], row["path"]) in edits}


def _conflicts(stories, ancestors, visible, views):
    conflicts = []
    for left, right in combinations(sorted(visible), 2):
        a, b = stories[left], stories[right]
        pair = [left, right]
        ordered = left in ancestors[right] or right in ancestors[left]
        shared = [edit for edit in a["edits"] if edit in b["edits"]]
        a_interfaces, b_interfaces = set(a["interfaces"]), set(b["interfaces"])
        interfaces = sorted((a_interfaces & b_interfaces)
                            | (a_interfaces & _consumed_interfaces(b, views[right]))
                            | (b_interfaces & _consumed_interfaces(a, views[left])))
        assumptions = sorted(k for k in a["assumptions"].keys() & b["assumptions"].keys()
                             if a["assumptions"][k] != b["assumptions"][k])
        for kind, values, recommendation, resolved in (
            ("competing_writes", shared, "order_or_narrow", ordered),
            ("contract_migration", interfaces, "order_and_coordinate", ordered),
            ("incompatible_assumptions", assumptions, "clarify_with_owner", False),
        ):
            if values:
                conflicts.append({"kind": kind, "stories": pair, "items": values,
                                  "recommendation": recommendation, "ordered": resolved})
    return conflicts


def plan_impact(raw, *, grant, roots, request):
    """Verify the current snapshot and propose selective changes to pending work."""
    stories, admitted = _request(request)
    ancestors = _ancestry(stories, admitted)
    admission, snapshot = inspect_snapshot(raw, grant=grant, roots=roots)
    if snapshot is None:
        return {"schema": RESULT_SCHEMA, "status": "hold", "snapshot": admission}
    if snapshot["policy_digest"] != sha(request["policies"]):
        return {"schema": RESULT_SCHEMA, "status": "hold", "reason": "impact_policy_mismatch"}
    primary = next((p for p in snapshot["repositories"] if p["id"] == request["subject"]["repo_id"]), None)
    if primary is None:
        return {"schema": RESULT_SCHEMA, "status": "hold", "reason": "primary_source_unavailable"}
    index = _FactIndex(snapshot["facts"])
    views, visible = {}, set()
    for sid in sorted(stories.keys() - admitted):
        views[sid], is_visible = _story_preview(stories[sid], index, grant, request)
        if is_visible:
            visible.add(sid)
    conflicts = _conflicts(stories, ancestors, visible, views)
    conflict_holds = {sid for row in conflicts if not row["ordered"] for sid in row["stories"]}
    for sid in conflict_holds:
        views[sid]["status"] = "hold"
    prior = request["prior"]
    bindings = {sid: prior[sid] for sid in admitted}
    disposition = {sid: "preserve_admitted" for sid in admitted}
    pending = set(views)
    batches = []
    blocked = {sid for sid, view in views.items() if view["status"] == "hold"}
    while pending:
        layer = sorted(sid for sid in pending if not ancestors[sid] & pending)
        runnable = []
        for sid in layer:
            view = views[sid]
            if ancestors[sid] & blocked:
                view["status"] = "hold"
                view["reasons"].append("blocked_predecessor")
                blocked.add(sid)
            story_conflicts = [row for row in conflicts if sid in row["stories"]]
            digest = sha({"persona_digests": view.get("persona_digests"), "reasons": view["reasons"],
                          "status": view["status"], "conflicts": story_conflicts,
                          "predecessors": {d: bindings[d]["proposal_digest"] for d in sorted(ancestors[sid])}})
            binding = prior.get(sid)
            if binding is not None and digest == binding["proposal_digest"]:
                bindings[sid] = binding
                disposition[sid] = "preserve_pending"
            else:
                bindings[sid] = {"proposal_digest": digest, "snapshot_digest": snapshot["digest"]}
                disposition[sid] = "replan_pending" if binding is not None else "new_pending"
            if view["status"] == "ready":
                runnable.append(sid)
        if runnable:
            batches.append(runnable)
        pending.difference_update(layer)
    for sid in sorted(prior.keys() - bindings.keys()):
        disposition[sid] = "retire_pending"
    status = "hold" if blocked else "ready" if batches else "no_change"
    binding = {"snapshot_digest": snapshot["digest"], "stories": bindings,
               "subject": {"repository": request["subject"]["repository"], "base_commit": primary["commit"],
                           "repo_id": primary["id"]}}
    return {"schema": RESULT_SCHEMA, "status": status, "binding": binding, "revision_digest": sha(binding),
            "stories": views, "disposition": disposition, "conflicts": conflicts,
            "parallel_batches": batches, "delivery_authorized": False}


def impact_files(path):
    """Load the explicit trusted CLI bundle relative to its own directory."""
    try:
        bundle = parse_document(read_document(path))
        _closed(bundle, "snapshot", "grant", "roots", "request")
        parent = Path(path).resolve().parent
        paths = []
        for key in ("snapshot", "grant", "roots"):
            rel = bundle[key]
            if not permitted_path(rel) or not (parent / rel).resolve().is_relative_to(parent):
                raise ValueError("impact bundle path must stay within bundle directory")
            paths.append(parent / rel)
        raw, grant, roots = (read_document(p) for p in paths)
        return {"raw": raw, "grant": parse_document(grant), "roots": parse_document(roots),
                "request": bundle["request"]}
    except OSError as exc:
        raise Refusal("impact_inputs_unavailable", "Could not read local impact inputs.", 3) from exc
    except (TypeError, ValueError) as exc:
        raise Refusal("invalid_impact_input", "Invalid Manager impact input.") from exc


def preview_impact_files(path):
    result = plan_impact(**impact_files(path))
    return result, 3 if result["status"] == "hold" else 0


def validate_native_scope(report, norm):
    """Native model planning stays single-repository and inside its own intake."""
    subject = report["binding"]["subject"]
    require(subject["repository"] == norm["repository"] and subject["base_commit"] == norm["base_commit"],
            "impact_subject_mismatch", "Impact evidence does not match the native planner subject.", 3)
    scopes = [path_scope(path) for path in norm["write_paths"]]
    ready = {sid: row for sid, row in report["stories"].items() if row["status"] == "ready"}
    require(all(set(story["predecessors"]) <= ready.keys() and all(
        edit["repo"] == subject["repo_id"]
        and any(_path_within(path_scope(edit["path"]), scope) for scope in scopes)
        for edit in story["edits"]) for story in ready.values()),
            "impact_scope_mismatch", "Impact edit sets exceed the native planning scope.", 3)


def validate_native_delivery(report, delivery, retained=None):
    ready = {sid: row for sid, row in report["stories"].items() if row["status"] == "ready"}
    generated = {story["story_id"]: story for story in delivery["stories"]}
    require(generated.keys() == ready.keys() and all(
        set(story["write_paths"]) == {edit["path"] for edit in ready[sid]["edits"]}
        and set(story["criterion_ids"]) == set(ready[sid]["obligations"])
        and set(story["predecessor_story_ids"]) == set(ready[sid]["predecessors"])
        for sid, story in generated.items()
    ), "impact_delivery_mismatch", "Generated delivery differs from the selected impact proposal.", 3)
    if retained is not None:
        saved = {story["story_id"]: story for story in retained["stories"]}
        require(all(generated[sid] == saved[sid] for sid in generated.keys() & saved.keys()
                    if report["disposition"][sid] == "preserve_pending"),
                "impact_pending_story_changed",
                "Generated delivery changed a retained pending story. Revisit its proposal explicitly.", 3)
