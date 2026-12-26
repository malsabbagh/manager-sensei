"""Offline R1 receipt admission. Validate coverage and anchors, never assess source."""
from functools import lru_cache
from hashlib import sha256

from .architecture import OID, check, digest, expired, git, identifier, matches, pin
from .core import closed, parse, path_scope, require, string

REPORT = "architecture-report/v1"
ANALYZER = "1.0.0"
RETRY_OBLIGATIONS = ("budget", "retry_layers", "owner", "backoff", "jitter")
RETRY_COMPARISON_STATUSES = ("introduced", "worsened", "unchanged", "resolved", "unknown_delta")
RETRY_BASIS = "static_worst_case_bound"
RETRY_UNIT = "attempts_per_request"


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


def _opt_int(value, minimum, maximum, label):
    check(value is None or (type(value) is int and minimum <= value <= maximum), label)


def _validate_retry_factor(factor):
    req = ("layer", "repo", "file", "line", "raw_value", "raw_unit", "normalized_attempts",
           "is_owner", "backoff", "jitter", "retryable_predicate", "budget_scope")
    check(isinstance(factor, dict) and set(req) <= factor.keys() <= set(req) | {"budget_id"},
          "Invalid retry factor.")
    identifier(factor["layer"])
    identifier(factor["repo"])
    string(factor["file"], "retry factor file")
    check(len(factor["file"]) <= 4096, "Retry factor file too long.")
    _opt_int(factor["line"], 1, 2_147_483_647, "Invalid retry factor line.")
    _opt_int(factor["raw_value"], 0, 1_000_000, "Invalid retry factor raw_value.")
    check(factor["raw_unit"] in ("attempts", "retries", "unknown"), "Invalid retry factor raw_unit.")
    _opt_int(factor["normalized_attempts"], 0, 1_000_001, "Invalid retry factor normalized_attempts.")
    check(type(factor["is_owner"]) is bool, "Invalid retry factor is_owner.")
    check(factor["backoff"] in ("enabled", "disabled", "unknown", "not_applicable"),
          "Invalid retry factor backoff.")
    check(factor["jitter"] in ("enabled", "disabled", "unknown", "not_applicable"),
          "Invalid retry factor jitter.")
    if factor["retryable_predicate"] is not None:
        string(factor["retryable_predicate"], "retryable_predicate")
        check(len(factor["retryable_predicate"]) <= 256, "retryable_predicate too long.")
    check(factor["budget_scope"] in ("local", "shared", "none", "unknown"),
          "Invalid retry factor budget_scope.")
    if "budget_id" in factor and factor["budget_id"] is not None:
        string(factor["budget_id"], "budget_id")
        check(len(factor["budget_id"]) <= 128, "budget_id too long.")


def _validate_retry_obligations(obligations):
    closed(obligations, RETRY_OBLIGATIONS, "retry obligations")
    for key in ("budget", "retry_layers", "owner"):
        check(obligations[key] in ("pass", "fail", "unknown"), f"Invalid retry obligation {key}.")
    for key in ("backoff", "jitter"):
        check(obligations[key] in ("pass", "fail", "unknown", "not_applicable"),
              f"Invalid retry obligation {key}.")


def _validate_retry_comparison(comparison, current_bound):
    if comparison is None:
        return
    req = ("status", "previous_bound", "current_bound", "delta_percent", "introducing_layers")
    check(isinstance(comparison, dict) and set(req) <= comparison.keys() <= set(req) | {"reason"},
          "Invalid retry comparison.")
    check(comparison["status"] in RETRY_COMPARISON_STATUSES, "Invalid retry comparison status.")
    _opt_int(comparison["previous_bound"], 0, 1_000_000_000, "Invalid comparison previous_bound.")
    _opt_int(comparison["current_bound"], 0, 1_000_000_000, "Invalid comparison current_bound.")
    _opt_int(comparison["delta_percent"], -100, 1_000_000_000, "Invalid comparison delta_percent.")
    check(comparison["current_bound"] == current_bound, "Retry comparison current_bound mismatch.")
    layers = comparison["introducing_layers"]
    check(type(layers) is list and len(layers) <= 64, "Invalid introducing_layers.")
    for layer in layers:
        identifier(layer)
    if "reason" in comparison:
        check(isinstance(comparison["reason"], str) and len(comparison["reason"]) <= 256,
              "Invalid comparison reason.")


def _validate_retry_fields(obj, rule):
    rp = rule["retry_policy"]
    expected_unit = rp.get("unit", RETRY_UNIT)
    check(obj["operation"] == rp["operation"] and obj["dependency"] == rp["dependency"]
          and obj["unit"] == expected_unit and obj["limit"] == rp["max_total_attempts"]
          and obj["basis"] == RETRY_BASIS, "Retry metadata does not match frozen policy.")
    _opt_int(obj["proven_bound"], 0, 1_000_000_000, "Invalid proven_bound.")
    check(obj["bound_status"] in ("proven", "unknown"), "Invalid bound_status.")
    check(type(obj["ordered_factors"]) is list and len(obj["ordered_factors"]) <= 64,
          "Invalid ordered_factors.")
    for factor in obj["ordered_factors"]:
        _validate_retry_factor(factor)
    expected_path = [(step["repo_id"], step["layer"], step["module"]) for step in rp["path"]]
    actual_path = [(f["repo"], f["layer"], f["file"]) for f in obj["ordered_factors"]]
    check(actual_path == expected_path,
          "ordered_factors must match frozen retry_policy.path order.")
    for factor in obj["ordered_factors"]:
        check(factor["is_owner"] == (factor["layer"] == rp["retry_owner"]),
              "ordered_factors is_owner must match frozen retry_owner.")
    _validate_retry_obligations(obj["obligations"])
    reasons = obj["unknown_reasons"]
    check(type(reasons) is list and len(reasons) <= 1000, "Invalid unknown_reasons.")
    for item in reasons:
        string(item, "unknown reason")
        check(len(item) <= 256, "unknown reason too long.")
    if obj["bound_status"] == "unknown":
        check(obj["proven_bound"] is None and bool(reasons),
              "Unknown bound requires null proven_bound and explicit unknown_reasons.")
    else:
        check(type(obj["proven_bound"]) is int, "Proven bound requires integer proven_bound.")
    if "comparison" in obj:
        _validate_retry_comparison(obj["comparison"], obj["proven_bound"])


def validate(raw, req, locations, expected_digest):
    report = parse(raw)
    require(isinstance(report, dict) and report.get("schema") == REPORT
            and report.get("analyzer_version") == ANALYZER,
            "unsupported_report", "Exact-tree Review architecture v1 receipt required.", 3)
    identity = ("project_id", "repo_id", "snapshot", "baseline_digest", "evaluated_at", "mode", "profile")
    required_keys = (*identity, "schema", "request_digest", "baseline_revision", "analyzer_version",
                     "execution", "conclusion", "coverage", "findings", "inventory_digest", "report_digest")
    if "retry_assessments" in report:
        closed(report, (*required_keys, "retry_assessments"), "Review architecture receipt")
    else:
        closed(report, required_keys, "Review architecture receipt")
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
        elif rule["kind"] == "retry_amplification":
            check(all(r in pins for r, _ in paths), "Unpinned retry evidence repository.")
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
        kind = "boundary" if rule["kind"] in ("contract", "no_cycles", "retry_amplification") else "module"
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
    base_finding_keys = ("finding_id", "rule_id", "repo_id", "scope", "disposition", "exception_id",
                         "expected", "evidence")
    retry_finding_keys = (*base_finding_keys, "operation", "dependency", "obligation", "unit",
                          "proven_bound", "limit", "ordered_factors", "obligations", "bound_status",
                          "unknown_reasons", "basis")
    for f in report["findings"]:
        check(isinstance(f, dict) and f.get("rule_id") in rules, "Finding lacks matching evidence.")
        rule = rules[f["rule_id"]]
        is_retry = rule["kind"] == "retry_amplification"
        if is_retry:
            check(set(retry_finding_keys) <= f.keys() <= set(retry_finding_keys) | {"comparison"},
                  "Unexpected or missing field in retry finding.")
            check(f["obligation"] in RETRY_OBLIGATIONS, "Invalid retry finding obligation.")
            _validate_retry_fields(f, rule)
            seen_key = f["rule_id"], f["scope"], f["obligation"]
        else:
            closed(f, base_finding_keys, "finding")
            seen_key = f["rule_id"], f["scope"]
        key = f["rule_id"], f["scope"]
        row = coverage.get(key)
        check(seen_key not in seen and key in expected and row and row["status"] == "assessed"
              and f["repo_id"] == rid and f["expected"] == rule["expected"],
              "Finding lacks matching evidence.")
        if is_retry:
            anchors(f["evidence"], key[1], rule)
            check(f["evidence"][0] == row["evidence"][0], "Retry finding lacks matching anchor.")
            allowed_path = {(step["repo_id"], step["module"]) for step in rule["retry_policy"]["path"]}
            check(all((a["repo_id"], a["path"]) in allowed_path for a in f["evidence"]),
                  "Retry finding anchor outside frozen retry_policy.path.")
            check(f["finding_id"] == digest([f["rule_id"], f["operation"], f["dependency"], f["obligation"]]),
                  "Wrong finding ID.")
        else:
            check(digest(f["evidence"]) == digest(row["evidence"]), "Finding lacks matching evidence.")
            identity = [[a["repo_id"], a["path"], a["line"]] for a in f["evidence"]]
            check(f["finding_id"] == digest([b["project_id"], rid, *key, identity]), "Wrong finding ID.")
        seen.add(seen_key)
        exception = exceptions.get(key)
        disposition = f["disposition"]
        if exception is None:
            check(disposition in ("confirmed_drift", "observation") and f["exception_id"] is None,
                  "Unapproved or expired exception.")
        else:
            check(disposition == "approved_exception" and f["exception_id"] == exception,
                  "Missing or incorrect active exception.")
        drift |= disposition == "confirmed_drift"
    if "retry_assessments" in report:
        assessments = report["retry_assessments"]
        check(type(assessments) is list and len(assessments) <= 100_000, "Invalid retry_assessments.")
        has_retry_rule = any(r["kind"] == "retry_amplification" for r in rules.values())
        check(has_retry_rule or not assessments,
              "Unexpected retry_assessments without a retry_amplification rule.")
        seen_ra = set()
        ra_req = ("rule_id", "repo_id", "operation", "dependency", "unit", "proven_bound", "limit",
                  "max_retry_layers", "active_retry_layers", "retry_owner", "ordered_factors",
                  "obligations", "bound_status", "unknown_reasons", "basis", "comparison")
        for ra in assessments:
            closed(ra, ra_req, "retry assessment")
            rule = rules.get(ra["rule_id"])
            check(rule and rule["kind"] == "retry_amplification"
                  and ra["repo_id"] == rid and ra["repo_id"] == rule["repo_id"],
                  "Invalid retry assessment rule scope.")
            rp = rule["retry_policy"]
            ra_key = (ra["rule_id"], ra["operation"], ra["dependency"])
            check(ra_key not in seen_ra, "Duplicate retry assessment.")
            seen_ra.add(ra_key)
            _validate_retry_fields(ra, rule)
            check(ra["max_retry_layers"] == rp["max_retry_layers"] and ra["retry_owner"] == rp["retry_owner"],
                  "Retry assessment does not match frozen policy.")
            _opt_int(ra["active_retry_layers"], 0, 64, "Invalid active_retry_layers.")
            if ra["bound_status"] == "unknown":
                rule_cov = [row for (rule_id, _), row in coverage.items() if rule_id == ra["rule_id"]]
                check(rule_cov and all(row["status"] != "assessed" for row in rule_cov),
                      "Unknown retry bound cannot be marked assessed.")
    rules_complete = bool(expected) and not unmatched and all(
        coverage[key]["status"] == "assessed" for key in expected)
    complete = rules_complete and not inventory_gaps
    check(report["execution"] == ("completed" if complete else "partial") and
          report["conclusion"] == (("drift" if drift else "aligned") if complete else "incomplete"),
          "Contradictory coverage or conclusion.")
    return report
