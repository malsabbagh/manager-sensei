"""Pure projection of retained native evidence, with no gate or write authority."""
import json
from collections import Counter

from .architecture import check, digest
from .architecture_adapter import retained
from .architecture_store import read_run, subjects

_QA_OBS_REQUIRED = frozenset({"operation", "dependency", "observed_attempts"})
_QA_OBS_OPTIONAL = frozenset({"source", "scenario", "outcome", "unit", "revision", "receipt_sha256", "notes"})
_QA_OBS_ALLOWED = _QA_OBS_REQUIRED | _QA_OBS_OPTIONAL
_REQUIRED_ASSESSMENT_FIELDS = (
    "unit", "limit", "max_retry_layers", "retry_owner",
    "proven_bound", "bound_status", "ordered_factors", "obligations",
)


def _validate_qa_observations(obs):
    check(type(obs) is list and len(obs) <= 1000,
          "QA observations must be a list of at most 1000 entries.")
    for item in obs:
        check(isinstance(item, dict), "Each QA observation must be an object.")
        keys = item.keys()
        check(_QA_OBS_REQUIRED <= keys <= _QA_OBS_ALLOWED,
              "Unexpected or missing field in QA observation.")
        for field in ("operation", "dependency"):
            val = item[field]
            check(isinstance(val, str) and bool(val.strip()) and len(val) <= 256,
                  f"Invalid QA observation {field}.")
        attempts = item["observed_attempts"]
        check(type(attempts) is int and 0 <= attempts <= 1_000_000_000,
              "QA observation observed_attempts must be a non-negative integer.")
        for field in keys & _QA_OBS_OPTIONAL:
            val = item[field]
            check(isinstance(val, str) and len(val) <= 256,
                  f"Invalid QA observation {field}.")
    return obs


def scope(row):
    return row["repo_id"], row["rule_id"], row["scope"]


def retry_key(row):
    return row["repo_id"], row["rule_id"], row["operation"], row["dependency"]


def _delta_percent(previous, current):
    """Integer percentage change (round-half-away-from-zero) between Review bounds."""
    if previous is None or current is None or previous <= 0:
        return None
    diff = current - previous
    sign = -1 if diff < 0 else 1
    numerator = abs(diff) * 100
    return sign * ((numerator * 2 + previous) // (2 * previous))


def _all_obligations_pass(assessment):
    return all(v in ("pass", "not_applicable") for v in assessment["obligations"].values())


def _any_obligation_fail(assessment):
    return any(v == "fail" for v in assessment["obligations"].values())


def _any_obligation_unknown(assessment):
    return any(v == "unknown" for v in assessment["obligations"].values())


def _has_required_assessment_fields(assessment):
    return (isinstance(assessment, dict)
            and all(field in assessment for field in _REQUIRED_ASSESSMENT_FIELDS)
            and isinstance(assessment["obligations"], dict)
            and isinstance(assessment["ordered_factors"], list))


def _is_assessment_consistent(assessment):
    """Verify internal consistency of a Review-provided proven retry assessment."""
    if assessment.get("bound_status") != "proven":
        return True
    proven_bound = assessment.get("proven_bound")
    if type(proven_bound) is not int:
        return False
    obligations = assessment.get("obligations")
    if not isinstance(obligations, dict):
        return False
    if obligations.get("budget") != ("fail" if proven_bound > assessment.get("limit") else "pass"):
        return False
    non_owner = [f for f in assessment.get("ordered_factors", []) if not f.get("is_owner")]
    if any(type(f.get("normalized_attempts")) is int and f.get("normalized_attempts") > 1 for f in non_owner):
        if obligations.get("owner") != "fail":
            return False
    elif all(type(f.get("normalized_attempts")) is int for f in non_owner):
        if obligations.get("owner") != "pass":
            return False
    active_layers = assessment.get("active_retry_layers")
    if type(active_layers) is int and active_layers > assessment.get("max_retry_layers"):
        if obligations.get("retry_layers") != "fail":
            return False
    return True


def _introducing_layers(prev, curr):
    before = {f["layer"]: f["normalized_attempts"] for f in prev["ordered_factors"]}
    after = {f["layer"]: f["normalized_attempts"] for f in curr["ordered_factors"]}

    def increased(layer):
        a = after.get(layer)
        b = before.get(layer)
        return type(a) is int and a > 1 and (b is None or (type(b) is int and a > b))

    review_cmp = curr.get("comparison")
    if (isinstance(review_cmp, dict)
            and review_cmp.get("previous_bound") == prev["proven_bound"]
            and review_cmp.get("current_bound") == curr["proven_bound"]
            and all(increased(layer) for layer in review_cmp["introducing_layers"])):
        return list(review_cmp["introducing_layers"])
    introduced = []
    for factor in curr["ordered_factors"]:
        layer = factor["layer"]
        after_attempts = factor["normalized_attempts"]
        before_attempts = before.get(layer)
        if (type(after_attempts) is int and after_attempts > 1
                and (before_attempts is None or (type(before_attempts) is int and before_attempts <= 1))):
            introduced.append(layer)
    return introduced


def _path_repos(data, rule_id):
    rule = next((r for r in data["rules"] if r["rule_id"] == rule_id), None)
    if not rule or rule["kind"] != "retry_amplification":
        return []
    repos = {step["repo_id"] for step in rule["retry_policy"]["path"]}
    if rule["peer"]:
        repos.add(rule["peer"])
    return sorted(repos)


def _rule_coverage_complete(data, assessment):
    rid, rule_id = assessment["repo_id"], assessment["rule_id"]
    states = {r["repo_id"]: r["state"] for r in data["repositories"]}
    if states.get(rid) != "complete":
        return False, "incomplete_subject"
    path_repos = _path_repos(data, rule_id)
    missing_peers = [repo for repo in path_repos if states.get(repo) != "complete"]
    if missing_peers:
        return False, "missing_peer:" + ",".join(missing_peers)
    scope_repos = {rid, *path_repos}
    rows = [c for c in data["coverage"] if c["repo_id"] == rid and c["rule_id"] == rule_id]
    if not rows or any(c["status"] != "assessed" for c in rows):
        return False, "incomplete_coverage"
    peer_cov_gaps = [c for c in data["coverage"] if c["repo_id"] in path_repos and c["status"] != "assessed"]
    if peer_cov_gaps:
        return False, "incomplete_peer_coverage"
    inv_gaps = [g for g in data["gaps"] if g.get("repo_id") in scope_repos and g.get("rule_id") in (None, "_inventory")]
    if inv_gaps:
        return False, "incomplete_inventory"
    return True, None


def compare_retry_assessments(old, new, compatible, incompatible_fields):
    before = {retry_key(a): a for a in old.get("retry_assessments", [])}
    after = {retry_key(a): a for a in new.get("retry_assessments", [])}
    trends = []
    for key in sorted(before.keys() | after.keys()):
        prev, curr = before.get(key), after.get(key)
        repo_id, rule_id, operation, dependency = key
        sample = curr if curr is not None else prev
        entry = dict(
            repo_id=repo_id,
            rule_id=rule_id,
            operation=operation,
            dependency=dependency,
            unit=sample.get("unit") if isinstance(sample, dict) else None,
            basis="static_worst_case_bound",
            previous_bound=prev.get("proven_bound") if isinstance(prev, dict) else None,
            current_bound=curr.get("proven_bound") if isinstance(curr, dict) else None,
            limit=(curr.get("limit") if isinstance(curr, dict) and "limit" in curr
                   else prev.get("limit") if isinstance(prev, dict) else None),
            delta_percent=None,
            introducing_layers=[],
            review_comparison=curr.get("comparison") if isinstance(curr, dict) else None,
        )
        if not compatible:
            entry.update(status="unknown_delta", trend="coverage_gap",
                         reason="incompatible_policy:" + ",".join(incompatible_fields))
            trends.append(entry)
            continue
        if prev is None or curr is None:
            side = new if curr is None else old
            states = {r["repo_id"]: r["state"] for r in side["repositories"]}
            missing_peers = [r for r in _path_repos(side, rule_id) if states.get(r) != "complete"]
            reason = ("missing_peer:" + ",".join(missing_peers)) if missing_peers else (
                "missing_current_assessment" if curr is None else "missing_previous_assessment")
            entry.update(status="unknown_delta", trend="coverage_gap", reason=reason)
            trends.append(entry)
            continue
        if not _has_required_assessment_fields(prev) or not _has_required_assessment_fields(curr):
            entry.update(status="unknown_delta", trend="coverage_gap", reason="missing_assessment_field")
            trends.append(entry)
            continue
        if prev.get("unit") != curr.get("unit"):
            entry.update(status="unknown_delta", trend="coverage_gap", reason="incompatible_unit")
            trends.append(entry)
            continue
        if (prev.get("limit") != curr.get("limit") or prev.get("max_retry_layers") != curr.get("max_retry_layers")
                or prev.get("retry_owner") != curr.get("retry_owner")):
            entry.update(status="unknown_delta", trend="coverage_gap", reason="incompatible_policy")
            trends.append(entry)
            continue
        prev_ok, prev_gap = _rule_coverage_complete(old, prev)
        curr_ok, curr_gap = _rule_coverage_complete(new, curr)
        if (prev.get("bound_status") != "proven" or curr.get("bound_status") != "proven"
                or prev.get("proven_bound") is None or curr.get("proven_bound") is None
                or _any_obligation_unknown(prev) or _any_obligation_unknown(curr)):
            entry.update(status="unknown_delta", trend="coverage_gap", reason="unknown_bound",
                         introducing_layers=_introducing_layers(prev, curr))
            trends.append(entry)
            continue
        if not _is_assessment_consistent(prev) or not _is_assessment_consistent(curr):
            entry.update(status="unknown_delta", trend="coverage_gap", reason="inconsistent_assessment")
            trends.append(entry)
            continue
        if not prev_ok or not curr_ok:
            entry.update(status="unknown_delta", trend="coverage_gap",
                         reason=curr_gap or prev_gap,
                         introducing_layers=_introducing_layers(prev, curr))
            trends.append(entry)
            continue
        prev_b, curr_b = prev.get("proven_bound"), curr.get("proven_bound")
        entry["delta_percent"] = _delta_percent(prev_b, curr_b)
        entry["introducing_layers"] = _introducing_layers(prev, curr)
        prev_violating = _any_obligation_fail(prev)
        curr_violating = _any_obligation_fail(curr)
        if not prev_violating and curr_violating:
            entry.update(status="introduced", trend="new_drift")
        elif prev_violating and curr_violating:
            if curr_b > prev_b:
                entry.update(status="worsened", trend="worsened_persistent_drift")
            elif curr_b < prev_b:
                entry.update(status="unchanged", trend="still_violating", reason="still_violating")
            else:
                entry.update(status="unchanged", trend="persistent_drift")
        elif prev_violating and not curr_violating:
            if _all_obligations_pass(curr):
                entry.update(status="resolved", trend="resolved")
            else:
                entry.update(status="unknown_delta", trend="coverage_gap",
                             reason="incomplete_resolution_evidence")
        else:
            entry.update(status="unchanged", trend="compliant")
        trends.append(entry)
    return trends


def compare(old, new):
    result = dict(previous=old["run_id"], comparable=[], excluded=[], new=[], persistent=[],
                  resolved=[], changed_disposition=[], changed_evidence=[])
    result["incompatible_fields"] = [
        key for key in ("project_id", "baseline_digest", "profile") if old[key] != new[key]
    ]
    compatible = not result["incompatible_fields"]

    def index(data):
        versions = {r["repo_id"]: r["analyzer_version"] for r in data["repositories"]}
        cov = {scope(r): versions[r["repo_id"]] if r["status"] == "assessed" else None
               for r in data["coverage"]}
        grouped = {}
        for f in data["findings"]:
            grouped.setdefault(scope(f), {})[f.get("obligation")] = f
        return cov, grouped

    a, before = index(old)
    b, after = index(new)
    retry_trends = compare_retry_assessments(old, new, compatible, result["incompatible_fields"])
    retry_gap_keys = {(t["repo_id"], t["rule_id"]) for t in retry_trends if t["status"] == "unknown_delta"}
    for key in sorted(a.keys() | b.keys()):
        if (not compatible or not a.get(key) or a.get(key) != b.get(key)
                or (key[0], key[1]) in retry_gap_keys):
            result["excluded"].append(key)
            continue
        result["comparable"].append(key)
        prev_group, curr_group = before.get(key, {}), after.get(key, {})
        for obligation in sorted(prev_group.keys() | curr_group.keys(), key=lambda x: x or ""):
            previous, current = prev_group.get(obligation), curr_group.get(obligation)
            if previous and current:
                if (previous["finding_id"], previous["disposition"]) == (current["finding_id"], current["disposition"]):
                    result["persistent"].append(current["finding_id"])
                elif previous["disposition"] == current["disposition"]:
                    result["changed_evidence"].append(dict(scope=key, prior_id=previous["finding_id"],
                                                           finding_id=current["finding_id"]))
                else:
                    result["changed_disposition"].append(dict(scope=key, before=previous["disposition"],
                        after=current["disposition"], prior_id=previous["finding_id"], finding_id=current["finding_id"]))
            elif current and current["disposition"] == "confirmed_drift":
                result["new"].append(current["finding_id"])
            elif previous and previous["disposition"] == "confirmed_drift":
                result["resolved"].append(previous["finding_id"])
    if retry_trends:
        result["retry_trends"] = retry_trends
    result["status"] = ("incompatible_baseline_or_profile" if not compatible else
                        "partial" if (result["excluded"] or retry_gap_keys) else "comparable")
    return result


def report(db, name, previous=None, *, qa_observations=None):
    run = read_run(db, name)
    m = run["manifest"]
    b = m["baseline"]
    pins = {p["repo_id"]: p for p in run["snapshot"]}
    repos, coverage, findings, retry_assessments, gaps = [], [], [], [], list(run["gaps"])
    for rid, row in subjects(db, run).items():
        tool = json.loads(row["tool"]) if row["tool"] else None
        native = retained(row)
        repos.append(dict(repo_id=rid, pin=pins.get(rid), state=row["state"],
                          request_sha256=digest(json.loads(row["request"])), receipt_sha256=row["raw_sha"],
                          report_digest=native and native["report_digest"],
                          analyzer_version=native and native["analyzer_version"],
                          producer={k: tool[k] for k in ("sha256", "source", "capability_sha256", "execution_sha256") if k in tool} if tool else None))
        if native:
            coverage.extend(native["coverage"])
            findings.extend(native["findings"])
            retry_assessments.extend(native.get("retry_assessments", []))
        else:
            reason = row["details"] and json.loads(row["details"]) or row["state"]
            gaps.append(dict(repo_id=rid, reason=reason))
            for rule in b["rules"]:
                if rule["repo_id"] == rid:
                    for pattern in sorted(rule["scope"]):
                        coverage.append(dict(rule_id=rule["rule_id"], repo_id=rid, scope=pattern,
                            kind="boundary" if rule["kind"] in ("contract", "no_cycles", "retry_amplification") else "module",
                            status="unknown", reason=reason, evidence=[]))
    coverage.sort(key=scope)
    findings.sort(key=lambda row: (*scope(row), row.get("obligation") or ""))
    retry_assessments.sort(key=retry_key)
    for item in coverage:
        if item["status"] != "assessed":
            gaps.append({k: item[k] for k in ("repo_id", "rule_id", "scope", "reason")})
    counts = Counter(f["disposition"] for f in findings)
    complete = not gaps and all(r["state"] == "complete" for r in repos)
    conclusion = "incomplete" if not complete else "drift" if counts["confirmed_drift"] else "aligned"
    actions = []
    if gaps:
        actions.append("Recover missing sources or reconcile original receipts before drawing conclusions.")
    if counts["confirmed_drift"]:
        actions.append("Inspect confirmed drift and request separate owner approval for any follow-up.")
    if counts["approved_exception"]:
        actions.append("Reassess at exception expiry.")
    data = dict(schema="sensei.manager.architecture.report/1.0", project_id=b["project_id"],
                run_id=run["run_id"], baseline_revision=b["revision"], baseline_digest=digest(b),
                rules=sorted(b["rules"], key=lambda r: r["rule_id"]), exceptions=b["exceptions"],
                evaluated_at=run["evaluated_at"], expired=run["expired"], profile=m["profile"],
                mode=run["mode"], triggers=run["reasons"], repositories=repos, coverage=coverage,
                assessed=sum(c["status"] == "assessed" for c in coverage), required=len(coverage),
                findings=findings, retry_assessments=retry_assessments,
                counts=dict(counts), gaps=gaps, complete=complete, conclusion=conclusion,
                severity="unspecified_by_review_v1", next_actions=actions, advisory_only=True)
    if qa_observations is not None:
        _validate_qa_observations(qa_observations)
        data["qa_runtime_observations"] = dict(
            basis="qa_runtime_observation",
            separate_from_static_bounds=True,
            observations=qa_observations,
        )
    if previous:
        data["comparison"] = compare(report(db, previous), data)
    return data


def markdown(data):
    lines = [f"# {data['project_id']} · {data['run_id']} · {data['conclusion']}",
             "", (f"Advisory only. {data['assessed']}/{data['required']} scopes assessed. "
             "Unassessed patterns count once when file coverage is unavailable. Severity unspecified."),
             f"Baseline {data['baseline_revision']} `{data['baseline_digest']}`  ",
             f"{data['evaluated_at']} · {data['profile']} · {data['mode']}", "", "## Repositories"]
    for r in data["repositories"]:
        pin = r["pin"] or {}
        lines.append(f"- {r['repo_id']} · {r['state']} · {pin.get('commit')} / {pin.get('tree')} "
                     f"· report {r['report_digest']}")
    lines.extend(["", "## Approved rules"])
    for r in data["rules"]:
        doc = r["document"]
        lines.append(f"- {r['rule_id']} · {r['kind']} · {r['repo_id']} {r['scope']} → {r['peer']} "
                     f"{r['target']} · {doc['repo_id']}@{doc['commit']}/{doc['path']} · {doc['sha256']}")
    for e in data["exceptions"]:
        lines.append(f"- {e['exception_id']} · {e['rule_id']} · {e['path']} · {e['owner']} · expires {e['expires_at']}")
    lines.extend(["", "## Scope evidence"])
    for c in data["coverage"]:
        anchors = ", ".join(f"{a['repo_id']}/{a['path']}:{a['line']}-{a['end_line']}@{a['blob']}"
                            for a in c["evidence"])
        lines.append(f"- {c['repo_id']} · {c['rule_id']} · {c['kind']} · {c['scope']} · "
                     f"{c['status']} {c['reason']} {anchors}")
    if data.get("retry_assessments"):
        lines.extend(["", "## Retry amplification assessments (static worst-case bounds)"])
        for ra in data["retry_assessments"]:
            factors = ", ".join(
                f"{f['layer']}={f['normalized_attempts']}({f['raw_value']} {f['raw_unit']})"
                for f in ra["ordered_factors"]
            )
            lines.append(
                f"- {ra['rule_id']} · {ra['repo_id']} · {ra['operation']} -> {ra['dependency']} · "
                f"bound={ra['proven_bound']} / limit={ra['limit']} {ra['unit']} · "
                f"status={ra['bound_status']} · basis={ra['basis']} · "
                f"layers={ra['active_retry_layers']}/{ra['max_retry_layers']} · "
                f"owner={ra['retry_owner']} · factors=[{factors}] · "
                f"obligations={json.dumps(ra['obligations'], sort_keys=True)}"
            )
            if ra["unknown_reasons"]:
                lines.append(f"  - unknown_reasons: {', '.join(ra['unknown_reasons'])}")
    if data.get("qa_runtime_observations"):
        obs = data["qa_runtime_observations"]
        lines.extend(["", "## QA runtime attempt observations (separate from static bounds)",
                      f"basis={obs['basis']} · separate_from_static_bounds=true",
                      "```json", json.dumps(obs["observations"], sort_keys=True, indent=2), "```"])
    for title, key in (("Findings", "findings"), ("Gaps", "gaps"), ("Comparison", "comparison")):
        if data.get(key):
            lines.extend(["", "## " + title, "", "```json", json.dumps(data[key], sort_keys=True, indent=2), "```"])
    lines.extend(["", "## Next actions", *["- " + a for a in data["next_actions"]]])
    return "\n".join(lines) + "\n"
