"""Owner-approved architecture policy and immutable Git snapshots (#142)."""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path

from .core import HEX, Refusal, closed, load, path_scope, require, string, strings
from .portable_v2 import digest_hex as digest

MANIFEST = "sensei.manager.architecture/1.0"
OID = re.compile("[0-9a-f]{40}")
IDENTIFIER = re.compile("[A-Za-z0-9_.-]+")
PROFILES = ("static-v1", "semantic-v1")


def check(ok, message):
    require(ok, "invalid_architecture", message)


def instant(value=None):
    if value is None:
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    string(value, "UTC timestamp")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError as exc:
        raise Refusal("invalid_timestamp", "Expected UTC YYYY-MM-DDTHH:MM:SSZ.") from exc
    check(parsed.strftime("%Y-%m-%dT%H:%M:%SZ") == value, "Noncanonical UTC instant.")
    return value


def identifier(value):
    check(isinstance(value, str) and len(value) <= 128 and IDENTIFIER.fullmatch(value) and value not in (".", ".."),
          "Invalid architecture identifier.")
    return value


def unique(items, field, *, optional=False):
    check(type(items) is list and (items or optional), f"Expected list of {field}.")
    keys = [identifier(row[field]) for row in items]
    check(len(set(keys)) == len(keys), f"Duplicate {field}.")
    return dict(zip(keys, items))


def git(path, *args):
    """Only read committed objects. Never inherit the caller's Git directory."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0",
               GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
    try:
        result = subprocess.run(["git", "-C", path, *args], capture_output=True, env=env,
                                timeout=30, check=True, stdin=subprocess.DEVNULL)
        return result.stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refusal("unresolved_source", "Unable to read required Git object.", 3) from exc


def pin(path, ref):
    check(git(path, "rev-parse", "--show-prefix").strip() == b"", "Expected Git repository root.")
    commit, tree = git(path, "log", "-1", "--no-show-signature", "--format=%H %T", ref, "--").decode().split()
    require(OID.fullmatch(commit) and OID.fullmatch(tree), "unsupported_object_format",
            "Review v1 requires SHA-1 Git IDs.")
    return commit, tree


def branch(ref):
    return ref.removeprefix("refs/heads/")


def matches(path, pattern):
    """R1 segment glob. A double star also matches zero path segments."""
    parts = path.split("/")
    offsets = {0}
    for part in pattern.split("/"):
        if part == "**":
            offsets = set(range(min(offsets), len(parts) + 1))
        else:
            offsets = {i + 1 for i in offsets if i < len(parts) and fnmatchcase(parts[i], part)}
        if not offsets:
            return False
    return len(parts) in offsets


def literal(path):
    check(str(path_scope(path)) == path and not any(c in path for c in "*?["),
          "A concrete repository-relative path is required.")


def _validate_retry_policy(policy, repos):
    check(isinstance(policy, dict), "Invalid retry_policy.")
    required = ("id", "operation", "dependency", "max_total_attempts", "max_retry_layers",
                "retry_owner", "require_backoff", "require_jitter", "path")
    check(set(required) <= policy.keys() <= set(required) | {"unit"},
          "Unexpected or missing field in retry_policy.")
    identifier(policy["id"])
    string(policy["operation"], "retry operation")
    check(len(policy["operation"]) <= 256, "Retry operation too long.")
    string(policy["dependency"], "retry dependency")
    check(len(policy["dependency"]) <= 256, "Retry dependency too long.")
    check(type(policy["max_total_attempts"]) is int and 1 <= policy["max_total_attempts"] <= 1_000_000,
          "Invalid max_total_attempts.")
    check(type(policy["max_retry_layers"]) is int and 0 <= policy["max_retry_layers"] <= 64,
          "Invalid max_retry_layers.")
    identifier(policy["retry_owner"])
    check(type(policy["require_backoff"]) is bool, "require_backoff must be boolean.")
    check(type(policy["require_jitter"]) is bool, "require_jitter must be boolean.")
    if "unit" in policy:
        check(policy["unit"] == "attempts_per_request", "Unsupported retry unit.")
    path = policy["path"]
    check(type(path) is list and 1 <= len(path) <= 64, "Expected non-empty retry path.")
    step_req = ("layer", "repo_id", "module")
    step_opt = ("entry", "default_unit")
    for step in path:
        check(isinstance(step, dict) and set(step_req) <= step.keys() <= set(step_req) | set(step_opt),
              "Unexpected or missing field in retry path step.")
        identifier(step["layer"])
        check(step["repo_id"] in repos, "Unknown retry path repository.")
        string(step["module"], "retry path module")
        check(len(step["module"]) <= 4096, "Retry path module too long.")
        path_scope(step["module"])
        if "entry" in step:
            string(step["entry"], "retry path entry")
            check(len(step["entry"]) <= 256, "Retry path entry too long.")
        if "default_unit" in step:
            check(step["default_unit"] in ("attempts", "retries"), "Invalid default_unit.")


def validate_policy(b):
    closed(b, ("schema", "project_id", "revision", "approved_by", "repositories", "modules",
               "rules", "exceptions"), "approved baseline")
    check(b["schema"] == "architecture-baseline/v1", "Unsupported baseline.")
    identifier(b["project_id"])
    identifier(b["revision"])
    string(b["approved_by"], "owner")
    repos = unique(b["repositories"], "repo_id")
    for row in repos.values():
        closed(row, ("repo_id", "default_ref"), "repository")
        ref = row["default_ref"]
        string(ref, "default_ref")
        check(not ref.startswith("refs/") or ref.startswith("refs/heads/"), "Expected default branch.")
        check(not branch(ref).startswith("-"), "Invalid default branch.")
        git(".", "check-ref-format", "refs/heads/" + branch(ref))
    for item in unique(b["modules"], "module_id", optional=True).values():
        closed(item, ("repo_id", "module_id", "paths"), "module")
        check(item["repo_id"] in repos, "Unknown module repository.")
        strings(item["paths"], "paths")
        for path in item["paths"]:
            path_scope(path)
    rules = unique(b["rules"], "rule_id")
    rule_base = ("rule_id", "repo_id", "kind", "scope", "target", "peer", "document", "expected")
    for rule in rules.values():
        check(isinstance(rule, dict), "Invalid architecture rule.")
        kind = rule.get("kind")
        if kind == "retry_amplification":
            closed(rule, (*rule_base, "retry_policy"), "architecture rule")
        else:
            closed(rule, rule_base, "architecture rule")
        check(rule["repo_id"] in repos and rule["rule_id"] != "_inventory", "Invalid rule scope.")
        check(kind in ("forbidden_import", "no_cycles", "forbidden_dependency", "contract", "semantic",
                       "retry_amplification"), "Unknown rule kind.")
        strings(rule["scope"], "rule scope")
        for pattern in rule["scope"]:
            path_scope(pattern)
        string(rule["expected"], "expected")
        if kind == "contract":
            check(rule["peer"] in repos and rule["peer"] != rule["repo_id"], "Unknown boundary peer.")
            literal(rule["target"])
        elif kind == "retry_amplification":
            check(rule["peer"] == "" or (rule["peer"] in repos and rule["peer"] != rule["repo_id"]),
                  "Unknown boundary peer.")
            string(rule["target"], "rule target")
            _validate_retry_policy(rule["retry_policy"], repos)
        else:
            check(rule["peer"] == "", "Unexpected boundary.")
            if kind in ("no_cycles", "semantic"):
                check(rule["target"] == "", "Unexpected target.")
            else:
                string(rule["target"], "rule target")
        doc = rule["document"]
        closed(doc, ("repo_id", "commit", "path", "sha256"), "ADR")
        literal(doc["path"])
        check(doc["repo_id"] in repos and OID.fullmatch(doc["commit"]) and HEX.fullmatch(doc["sha256"]),
              "Invalid pinned ADR.")
    scopes = set()
    for ex in unique(b["exceptions"], "exception_id", optional=True).values():
        closed(ex, ("exception_id", "rule_id", "repo_id", "path", "owner", "rationale", "expires_at"),
               "exception")
        rule = rules.get(ex["rule_id"])
        literal(ex["path"])
        key = (ex["rule_id"], ex["path"])
        check(rule and rule["repo_id"] == ex["repo_id"] and key not in scopes
              and any(matches(ex["path"], p) for p in rule["scope"]), "Invalid exception scope.")
        scopes.add(key)
        string(ex["expires_at"], "expiry")
        instant(ex["expires_at"])
        string(ex["owner"], "exception owner")
        string(ex["rationale"], "exception rationale")
    return repos


def manifest(path):
    from .architecture_cadence import validate_cadence

    m = load(path)
    if isinstance(m, dict):
        m.setdefault("cadence", {})
    closed(m, ("schema", "baseline", "locations", "profile", "cadence"), "project manifest")
    check(m["schema"] == MANIFEST and m["profile"] in PROFILES, "Unsupported manifest or profile.")
    repos = validate_policy(m["baseline"])
    closed(m["locations"], repos, "repository locations")
    for key, location in m["locations"].items():
        string(location, "repository location")
        m["locations"][key] = str((Path(path).resolve().parent / location).resolve())
    check(len(set(m["locations"].values())) == len(repos), "Duplicate repository location.")
    validate_cadence(m["cadence"], repos)
    return m


def snapshot(m):
    b = m["baseline"]
    vector, gaps = [], []
    for repo in sorted(b["repositories"], key=lambda r: r["repo_id"]):
        rid = repo["repo_id"]
        try:
            commit, tree = pin(m["locations"][rid], "refs/heads/" + branch(repo["default_ref"]))
            vector.append(dict(repo_id=rid, commit=commit, tree=tree))
        except Refusal as exc:
            reason = "unsupported_object_format" if exc.code == "unsupported_object_format" else "unresolved_repository"
            gaps.append(dict(repo_id=rid, reason=reason))
        except ValueError:
            gaps.append(dict(repo_id=rid, reason="unresolved_repository"))
    for rule in b["rules"]:
        doc = rule["document"]
        try:
            data = git(m["locations"][doc["repo_id"]], "cat-file", "blob", doc["commit"] + ":" + doc["path"])
            valid = hashlib.sha256(data).hexdigest() == doc["sha256"]
        except Refusal:
            valid = False
        if not valid:
            gaps.append(dict(repo_id=rule["repo_id"], rule_id=rule["rule_id"], reason="unreadable_adr"))
    return vector, gaps


def expired(exception, at):
    """Canonical UTC instants. The expiry second is already outside the grant."""
    return at >= exception["expires_at"]


def epoch(baseline, at):
    return sorted(e["exception_id"] for e in baseline["exceptions"] if expired(e, at))


def request(run, rid):
    m = run["manifest"]
    b = m["baseline"]
    return dict(schema="architecture-request/v1", project_id=b["project_id"], repo_id=rid,
                snapshot=run["snapshot"], baseline=b, baseline_digest=digest(b),
                evaluated_at=run["evaluated_at"], mode=run["mode"], profile=m["profile"])


def valid_retry_observation(value):
    """Accept a bounded initial attempt count and optional delay evidence."""
    return (type(value) is dict and value.keys() == {"attempts", "backoff", "jitter"}
            and type(value["attempts"]) is int and 1 <= value["attempts"] <= 1_000_001
            and all(value[key] is None or type(value[key]) is bool for key in ("backoff", "jitter")))


def project_retry_scope(policy, observations, edit_paths, *, repair):
    """Evaluate one native retry policy from independently bound attempt observations.

    Backoff and jitter apply between attempts on the projected path. A
    layer reduced to its initial attempt has no remaining retry delay.
    """
    from math import prod

    # Direct callers do not pass through the planner's policy admission.
    check(type(policy) is dict and type(policy.get("path")) is list
          and 1 <= len(policy["path"]) <= 64
          and all(type(step) is dict and type(step.get("repo_id")) is str for step in policy["path"]),
          "Invalid retry path.")
    _validate_retry_policy(policy, {step["repo_id"] for step in policy["path"]})
    ceiling = policy["max_total_attempts"]
    layers = [step["layer"] for step in policy["path"]]
    owner = policy["retry_owner"]
    # Each path step must keep its own factor when indexed by layer.
    check(all(type(layer) is str and layer for layer in layers)
          and len(layers) == len(set(layers)) and owner in layers,
          "Retry layers must be unique and include the retry owner")
    if any(layer not in observations for layer in layers):
        return {"status": "unknown", "before": None, "projected": None,
                "limit": ceiling, "reason": "missing_retry_evidence", "followups": []}
    check(all(valid_retry_observation(observations[layer]) for layer in layers),
          "Invalid retry observation.")
    before = {layer: observations[layer]["attempts"] for layer in layers}
    after = before.copy()
    for step in policy["path"]:
        if repair and step["layer"] != owner and (step["repo_id"], step["module"]) in edit_paths:
            after[step["layer"]] = 1
    bound = prod(after.values())
    non_owner = {layer for layer, count in after.items() if count > 1 and layer != owner}
    violations = []
    if bound > ceiling:
        violations.append("budget")
    if sum(count > 1 for count in after.values()) > policy["max_retry_layers"]:
        violations.append("retry_layers")
    if non_owner:
        violations.append("owner")
    unknown = []
    for obligation in ("backoff", "jitter"):
        if policy["require_" + obligation]:
            values = [observations[layer][obligation] for layer, count in after.items() if count > 1]
            if False in values:
                violations.append(obligation)
            elif None in values:
                unknown.append(obligation)
    if violations:
        status = "residual_violation"
    elif unknown:
        status = "unknown"
    elif before == after:
        status = "no_change"
    else:
        status = "feasible"
    followups = [
        {"layer": step["layer"], "repo": step["repo_id"], "path": step["module"],
         "proposed_attempts": 1, "authorized": False, "scheduled": False}
        for step in policy["path"]
        if step["layer"] in non_owner and (step["repo_id"], step["module"]) not in edit_paths
    ]
    return {"status": status, "before": prod(before.values()), "projected": bound,
            "limit": ceiling, "retry_owner": owner, "violations": violations,
            "factors": [{"layer": layer, "before": count, "projected": after[layer]}
                        for layer, count in before.items()],
            "unknown_obligations": unknown, "followups": followups}
