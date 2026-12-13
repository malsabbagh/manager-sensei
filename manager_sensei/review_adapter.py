"""One independent ReviewSensei invocation for the exact retained text diff."""
import json
from pathlib import Path
import re

from .core import HEX, Refusal, closed, parse, require, sha
from .native import check, digest, fields, file_digest, freeze, invoke, read

COMPONENT = "review-sensei"
VERSION = "0.9.0"
CLOUD_PROFILE = "deep-verification"
CLOUD_MODEL = "deepseek-v4.1-flash:cloud"
VERSION_TIMEOUT_SECONDS = 5
VERSION_OUTPUT_BYTES = 256


def inventory(patch):
    """Count text hunks. Git's newline markers consume no lines; original patch bytes are retained."""
    files, hunks = [], []
    path = None
    left = right = 0
    header = False
    for line in patch.decode("utf-8").splitlines():
        if left or right:
            if line == r"\ No newline at end of file":
                continue
            check(line and line[0] in " +-", "Unsupported diff hunk.")
            left -= line[0] in " -"
            right -= line[0] in " +"
            check(min(left, right) >= 0, "Inconsistent diff hunk lengths.")
        elif line.startswith("diff --git "):
            match = re.fullmatch(r"diff --git a/([\w./-]+) b/\1", line)
            check(match and match[1] not in files, "Review requires distinct ordinary text file modifications.")
            path = match[1]
            files.append(path)
            header = False
        elif line.startswith("+++ "):
            check(path and line == "+++ b/" + path, "Unsupported review file identity.")
            header = True
        elif line.startswith("@@ "):
            match = re.match(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)
            check(header and match, "Unsupported review hunk.")
            left, right = (int(n) if n is not None else 1 for n in match.groups())
            hunks.append((len(hunks) + 1, path))
    check(not left and not right and files and set(files) == {p for _, p in hunks},
          "Every changed file must have a complete reviewable hunk.")
    return files, hunks


def preflight(tool, cwd):
    """Qualify the exact resolved binary before the one-shot reservation."""
    message = f"Independent ReviewSensei requires a verified {VERSION} executable. No review was started."
    try:
        code, version = invoke(tool, ["--version"], cwd, timeout=VERSION_TIMEOUT_SECONDS,
                               max_stdout_bytes=VERSION_OUTPUT_BYTES)
        unchanged = file_digest(tool["path"]) == tool["sha256"]
    except (OSError, Refusal) as exc:
        raise Refusal("unqualified_review_cli", message, 3) from exc
    require(code == 0 and version.strip() == VERSION.encode() and unchanged,
            "unqualified_review_cli", message, 3)


def prepare(h, settings, root, journal):
    profile = h["profile_ref"]
    check(profile in {"cli:review-sensei:fixture", "cli:review-sensei:local-ollama",
                      "cli:review-sensei:" + CLOUD_PROFILE},
          "Select a supported explicit ReviewSensei profile.")
    provider = profile.split(":")[-1]
    keys = ["config", "config_sha256"]
    if provider == "fixture":
        keys.extend(["fixture_response", "fixture_sha256"])
    closed(settings, keys, "ReviewSensei dispatch")
    freeze(root, "config.yml", settings["config"], settings["config_sha256"])
    if provider == "fixture":
        freeze(root, "fixture.json", settings["fixture_response"], settings["fixture_sha256"])
    c = h["candidate"]
    check(c and c["dirty"] is False, "Review requires a frozen candidate.")
    patch = journal.artifact(c["diff_sha256"])
    inventory(patch)
    return {"run_ref": str(root), "provider": provider}


def launch(h, journal):
    n = h["native"]
    root, c, settings = Path(n["root"]), h["candidate"], n["settings"]
    check(digest(read(root / "config.yml")) == settings["config_sha256"], "The reserved review configuration changed.")
    patch = journal.artifact(c["diff_sha256"])
    with (root / "input.diff").open("xb") as f:
        f.write(patch)
    args = ["--diff", root / "input.diff", "--config", root / "config.yml", "--base-sha", c["base_commit"],
            "--head-sha", c["commit"], "--format", "json", "--exit-semantics", "review", "--no-learning-proposals",
            "--output", root / "result.json", "--outcome", root / "outcome.json"]
    if n["provider"] == CLOUD_PROFILE:
        args.extend(["--provider", "cloud-ollama", "--profile", CLOUD_PROFILE, "--model", CLOUD_MODEL])
    else:
        args.extend(["--provider", n["provider"]])
    if n["provider"] == "fixture":
        check(digest(read(root / "fixture.json")) == settings["fixture_sha256"], "The reserved review fixture changed.")
        args.extend(["--model", "fixture-v1", "--fixture-response", root / "fixture.json"])
    code, _ = invoke(n["tool"], args, root)
    blobs = {}
    capture = {"exit_code": code}
    for name in ("result", "outcome"):
        path = root / (name + ".json")
        if path.exists():
            raw = read(path)
            capture[name] = digest(raw)
            blobs[capture[name]] = raw
    journal._capture_review(h["operation_id"], capture, blobs)


def observe(h, journal, evidence):
    n, c = h["native"], h["candidate"]
    root = Path(n["root"])
    capture = journal.operation("capture." + sha(h["operation_id"]), kind="native_capture.v1")
    check(capture and "outcome" in capture and "result" in capture,
          "ReviewSensei has no status for this one-shot run. Its captured exit and exact documents are required.")
    result_raw, outcome_raw = (journal.artifact(capture[k]) for k in ("result", "outcome"))
    result, outcome = parse(result_raw), parse(outcome_raw)
    evidence.add("native_receipt", outcome_raw, root / "outcome.json")
    evidence.add("assessment", result_raw, root / "result.json")
    fields(outcome, ("schema_version", "base_sha", "head_sha", "status", "stage_summary"), "ReviewSensei outcome")
    fields(result, ("provider", "coverage", "review_status", "evidence_policy", "comments"), "ReviewSensei result")
    expected_provider = n["provider"]
    if expected_provider == CLOUD_PROFILE:
        check(result.get("model") == CLOUD_MODEL, "The review model differs from the selected profile.")
        expected_provider = "ollama"
    check(outcome["schema_version"] == "1.0" and outcome["base_sha"] == c["base_commit"]
          and outcome["head_sha"] == c["commit"] and result["provider"] == expected_provider,
          "The independent review has a conflicting provider or candidate.")
    files, hunks = inventory(journal.artifact(c["diff_sha256"]))
    coverage = fields(result["coverage"], ("schema_version", "enumeration_complete", "fully_reviewed", "enumerated_paths",
                                          "files", "hunks"), "ReviewSensei coverage")
    check(all(type(coverage[k]) is list for k in ("enumerated_paths", "files", "hunks"))
          and all(isinstance(p, str) for p in coverage["enumerated_paths"])
          and all(isinstance(i, dict) and isinstance(i.get("path"), str) and isinstance(i.get("outcome"), str)
                  for i in coverage["files"] + coverage["hunks"])
          and all(type(i.get("index")) is int for i in coverage["hunks"]), "Invalid ReviewSensei coverage inventory.")
    check(coverage["schema_version"] == "1.0" and coverage["enumeration_complete"] is True and coverage["fully_reviewed"] is True
          and sorted(coverage["enumerated_paths"]) == sorted(files)
          and sorted(item["path"] for item in coverage["files"]) == sorted(files)
          and sorted((item["index"], item["path"]) for item in coverage["hunks"]) == sorted(hunks)
          and all(item["outcome"] == "reviewed" and "reason" not in item for item in coverage["files"] + coverage["hunks"]),
          "ReviewSensei did not cover every candidate file and hunk.")
    check(outcome["status"] == "reviewed" and type(outcome["stage_summary"]) is dict and outcome["stage_summary"]
          and all(state == "complete" for state in outcome["stage_summary"].values())
          and result["review_status"] == "complete" and result["evidence_policy"] in {"legacy", "confirmed"}
          and not result.get("coverage_only_partial") and "persistence_status" not in result
          and "bounded_work_receipt" not in result and ("decision_pass" not in result or
              isinstance(result["decision_pass"], dict) and result["decision_pass"].get("status") == "complete"),
          "ReviewSensei has pending or incomplete assessment work.")
    # A full review that rejected the candidate can have active findings.
    # A successful exit still requires every finding to have a closed disposition.
    dispositions = ("fixed", "outdated")
    if capture["exit_code"] == 1:
        dispositions += ("new", "still-present")
    check(type(result["comments"]) is list and type(result.get("finding_lifecycles", [])) is list
          and all(isinstance(i, dict) and i.get("state") in dispositions
          for i in result.get("finding_lifecycles", [])), "ReviewSensei has open or unverified finding dispositions.")
    # This conservative pilot admits a clean result. Preserve advisory or undecided findings for disposition.
    verdict = result.get("review_verdict", {})
    if "review_verdict" in result:
        closed(verdict, ["schema_version", "policy_digest", "unselected_blocking_defect", "unselected_human_decision",
                         "selected_comments_sha256", "selected_admission"], "ReviewSensei verdict")
        selection = json.dumps(result["comments"], ensure_ascii=True, allow_nan=False,
                               sort_keys=True, separators=(",", ":")).encode()
        check(verdict["schema_version"] == "1.0" and isinstance(verdict["policy_digest"], str)
              and HEX.fullmatch(verdict["policy_digest"]) and type(verdict["selected_admission"]) is str
              and type(verdict["unselected_blocking_defect"]) is bool and type(verdict["unselected_human_decision"]) is bool
              and verdict["selected_comments_sha256"] == digest(selection)
              and len(verdict["selected_admission"]) == len(result["comments"])
              and all(char in "ABH" for char in verdict["selected_admission"]), "Conflicting native review verdict.")
    undecided = bool(result["comments"] or verdict.get("unselected_blocking_defect")
                     or verdict.get("unselected_human_decision") or verdict.get("selected_admission"))
    state = "failed" if capture["exit_code"] == 1 else "passed"
    check(capture["exit_code"] in (0, 1) and (not undecided or state == "failed"),
          "The independent review requires a decision or has conflicting findings.")
    return evidence.receipt(state, f"Independent {n['provider']} review finished with exit {capture['exit_code']}.",
                            candidate=c, criteria=dict.fromkeys(h["task"]["acceptance"], state))
