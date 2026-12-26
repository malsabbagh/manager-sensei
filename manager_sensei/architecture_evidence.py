"""Offline R1 receipt admission. Validate coverage and anchors, never assess source."""
from functools import lru_cache
from hashlib import sha256

from .architecture import OID, check, digest, expired, git, matches, pin
from .core import closed, parse, path_scope, require, string

REPORT = "architecture-report/v1"
ANALYZER = "1.0.0"


def raw_hash(data):
    return sha256(data).hexdigest()


def inventory(root, subject):
    oid = subject["commit"]
    check(pin(root, oid) == (oid, subject["tree"]), "Wrong commit/tree pair.")
    files = {}
    for entry in git(root, "ls-tree", "-r", "-z", oid).decode().split("\0"):
        if entry:
            meta, path = entry.split("\t", 1)
            mode, _, blob = meta.split()
            files[path] = [mode, blob]
    return files


def expected_scopes(rules, files):
    required, unmatched = set(), set()
    for rule in rules.values():
        for pattern in rule["scope"]:
            paths = {p for p in files if matches(p, pattern)}
            if not paths:
                # R1 retains an unmatched pattern as an explicit unknown row.
                unmatched.add((rule["rule_id"], pattern))
            required.update((rule["rule_id"], path) for path in paths)
    return required | unmatched, unmatched


def validate(raw, req, locations, expected_digest):
    report = parse(raw)
    require(isinstance(report, dict) and report.get("schema") == REPORT
            and report.get("analyzer_version") == ANALYZER,
            "unsupported_report", "Exact-tree Review architecture v1 receipt required.", 3)
    identity = ("project_id", "repo_id", "snapshot", "baseline_digest", "evaluated_at", "mode", "profile")
    closed(report, (*identity, "schema", "request_digest", "baseline_revision", "analyzer_version",
                    "execution", "conclusion", "coverage", "findings", "inventory_digest", "report_digest"),
           "Review architecture receipt")
    b, rid = req["baseline"], req["repo_id"]
    check(report["report_digest"] == expected_digest ==
          digest({k: v for k, v in report.items() if k != "report_digest"}), "Report digest mismatch.")
    check(report["request_digest"] == digest(req) and all(report[k] == req[k] for k in identity)
          and report["baseline_revision"] == b["revision"] and req["baseline_digest"] == digest(b),
          "Receipt does not match frozen request.")
    pins = {p["repo_id"]: p for p in req["snapshot"]}

    @lru_cache(None)
    def files(repo):
        check(repo in pins, "Unpinned repository.")
        return inventory(locations[repo], pins[repo])

    @lru_cache(maxsize=512)
    def lines(repo, blob):
        return max(1, len(git(locations[repo], "cat-file", "blob", blob).splitlines()))

    def anchors(evidence, scope, rule):
        check(isinstance(evidence, list) and evidence, "Missing assessed evidence.")
        for item in evidence:
            closed(item, ("repo_id", "path", "blob", "line", "end_line"), "evidence")
            repo, path, blob = item["repo_id"], item["path"], item["blob"]
            path_scope(path)
            entry = files(repo).get(path)
            check(entry and entry[0] in ("100644", "100755") and OID.fullmatch(blob) and entry[1] == blob,
                  "Wrong source blob.")
            check(type(item["line"]) is type(item["end_line"]) is int and
                  1 <= item["line"] <= item["end_line"] <= lines(repo, blob), "Invalid evidence lines.")
        paths = [(a["repo_id"], a["path"]) for a in evidence]
        check(paths[0] == (rid, scope), "Wrong source anchor.")
        if rule["kind"] == "contract":
            check(paths == [(rid, scope), (rule["peer"], rule["target"])], "Missing boundary evidence.")
        else:
            check(all(r == rid for r, _ in paths), "Unexpected peer.")

    inventory_hash = digest(sorted([path, *meta] for path, meta in files(rid).items()))
    rules = {r["rule_id"]: r for r in b["rules"] if r["repo_id"] == rid}
    expected, unmatched = expected_scopes(rules, files(rid))
    coverage = {}
    inventory_gaps = set()
    check(type(report["coverage"]) is list and type(report["findings"]) is list, "Invalid coverage.")
    for row in report["coverage"]:
        closed(row, ("rule_id", "repo_id", "scope", "kind", "status", "reason", "evidence"), "coverage")
        key = row["rule_id"], row["scope"]
        string(row["scope"], "scope")
        check(row["repo_id"] == rid and key not in coverage and row["status"] in ("assessed", "unknown", "failed")
              and isinstance(row["reason"], str) and type(row["evidence"]) is list, "Invalid coverage row.")
        coverage[key] = row
        if key[0] == "_inventory":
            # R1 emits these only for explicit inventory gaps. They are not
            # rule obligations and cannot coexist with completed execution.
            check(row["status"] == "unknown" and row["kind"] == "module"
                  and row["scope"] == row["reason"] and not row["evidence"],
                  "Malformed Review inventory gap.")
            inventory_gaps.add(key)
            continue
        check(key in expected, "Unexpected scope.")
        rule = rules[key[0]]
        kind = "boundary" if rule["kind"] in ("contract", "no_cycles") else "module"
        check(row["kind"] == kind, "Wrong coverage kind.")
        if key in unmatched:
            check(row["status"] != "assessed" and not row["evidence"],
                  "An unmatched scope cannot be assessed.")
        if row["status"] == "assessed" or row["evidence"]:
            anchors(row["evidence"], key[1], rule)
        if row["status"] != "assessed":
            string(row["reason"], "coverage gap")
    check(expected <= coverage.keys() and coverage, "Missing required coverage.")
    check(report["inventory_digest"] == inventory_hash, "Stale repository inventory.")
    exceptions = {(e["rule_id"], e["path"]): e["exception_id"] for e in b["exceptions"]
                  if e["repo_id"] == rid and not expired(e, req["evaluated_at"])}
    seen = set()
    drift = False
    for f in report["findings"]:
        closed(f, ("finding_id", "rule_id", "repo_id", "scope", "disposition", "exception_id",
                   "expected", "evidence"), "finding")
        key = f["rule_id"], f["scope"]
        row = coverage.get(key)
        check(key not in seen and key in expected and row and row["status"] == "assessed"
              and f["repo_id"] == rid and f["expected"] == rules[key[0]]["expected"]
              and digest(f["evidence"]) == digest(row["evidence"]), "Finding lacks matching evidence.")
        seen.add(key)
        identity = [[a["repo_id"], a["path"], a["line"]] for a in f["evidence"]]
        check(f["finding_id"] == digest([b["project_id"], rid, *key, identity]), "Wrong finding ID.")
        exception = exceptions.get(key)
        disposition = f["disposition"]
        if exception is None:
            check(disposition in ("confirmed_drift", "observation") and f["exception_id"] is None,
                  "Unapproved or expired exception.")
        else:
            check(disposition == "approved_exception" and f["exception_id"] == exception,
                  "Missing or incorrect active exception.")
        drift |= disposition == "confirmed_drift"
    rules_complete = bool(expected) and not unmatched and all(
        coverage[key]["status"] == "assessed" for key in expected)
    complete = rules_complete and not inventory_gaps
    check(report["execution"] == ("completed" if complete else "partial") and
          report["conclusion"] == (("drift" if drift else "aligned") if complete else "incomplete"),
          "Contradictory coverage or conclusion.")
    return report
