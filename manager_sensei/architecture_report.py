"""Pure projection of retained native evidence, with no gate or write authority."""
import json
from collections import Counter

from .architecture import digest
from .architecture_adapter import retained
from .architecture_store import read_run, subjects


def scope(row):
    return row["repo_id"], row["rule_id"], row["scope"]


def compare(old, new):
    result = dict(previous=old["run_id"], comparable=[], excluded=[], new=[], persistent=[],
                  resolved=[], changed_disposition=[], changed_evidence=[])
    result["incompatible_fields"] = [
        key for key in ("project_id", "baseline_digest", "profile") if old[key] != new[key]
    ]
    compatible = not result["incompatible_fields"]

    def index(data):
        versions = {r["repo_id"]: r["analyzer_version"] for r in data["repositories"]}
        return ({scope(r): versions[r["repo_id"]] if r["status"] == "assessed" else None
                 for r in data["coverage"]}, {scope(f): f for f in data["findings"]})

    a, before = index(old)
    b, after = index(new)
    for key in sorted(a.keys() | b.keys()):
        if not compatible or not a.get(key) or a.get(key) != b.get(key):
            result["excluded"].append(key)
            continue
        result["comparable"].append(key)
        previous, current = before.get(key), after.get(key)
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
    result["status"] = ("incompatible_baseline_or_profile" if not compatible else
                        "partial" if result["excluded"] else "comparable")
    return result


def report(db, name, previous=None):
    run = read_run(db, name)
    m = run["manifest"]
    b = m["baseline"]
    pins = {p["repo_id"]: p for p in run["snapshot"]}
    repos, coverage, findings, gaps = [], [], [], list(run["gaps"])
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
        else:
            reason = row["details"] and json.loads(row["details"]) or row["state"]
            gaps.append(dict(repo_id=rid, reason=reason))
            for rule in b["rules"]:
                if rule["repo_id"] == rid:
                    for pattern in sorted(rule["scope"]):
                        coverage.append(dict(rule_id=rule["rule_id"], repo_id=rid, scope=pattern,
                            kind="boundary" if rule["kind"] in ("contract", "no_cycles") else "module",
                            status="unknown", reason=reason, evidence=[]))
    coverage.sort(key=scope)
    findings.sort(key=scope)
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
                findings=findings, counts=dict(counts), gaps=gaps, complete=complete, conclusion=conclusion,
                severity="unspecified_by_review_v1", next_actions=actions, advisory_only=True)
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
    for title, key in (("Findings", "findings"), ("Gaps", "gaps"), ("Comparison", "comparison")):
        if data.get(key):
            lines.extend(["", "## " + title, "", "```json", json.dumps(data[key], sort_keys=True, indent=2), "```"])
    lines.extend(["", "## Next actions", *["- " + a for a in data["next_actions"]]])
    return "\n".join(lines) + "\n"
