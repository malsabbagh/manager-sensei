"""Start one already-admitted Code Sensei unit and inspect its native run by ID."""
from pathlib import Path
import tempfile

from .core import closed, ident, parse, path_scope, sha, validate_candidate
from .native import check, digest, executable, fields, freeze, invoke, read

COMPONENT = "code-sensei"


def command_result(raw, command):
    msg = parse(raw)
    check(isinstance(msg, dict) and msg.get("kind") == "command_result" and msg.get("schema_version") == "1.0"
          and msg.get("ok") is True and msg.get("command") == command and msg.get("errors") == []
          and isinstance(msg.get("data"), dict), f"Code Sensei {command} returned an incompatible envelope.")
    return msg


def bind_spec(spec, task):
    fields(spec, ("repository", "permissions", "publication", "scope", "criteria", "checks"), "Code Sensei task spec")
    fields(spec["scope"], ("files",), "Code Sensei write scope")
    scopes = [path_scope(p) for p in task["write_paths"]]
    files = spec["scope"]["files"]
    check(type(files) is list and files, "The native write scope must name its files.")
    # Manager paths are the maximum permitted scope. A native unit can write less.
    for path in map(path_scope, files):
        check(any(path.is_relative_to(p) for p in scopes),
              "Code Sensei write scope exceeds the approved Manager task.")
    check(type(spec["criteria"]) is list and type(spec["checks"]) is list, "Missing native criteria or checks.")
    checks = {}
    for item in spec["checks"]:
        fields(item, ("id", "required", "criterion_ids"), "Code Sensei check")
        ident(item["id"], "Code Sensei check ID")
        check(item["id"] not in checks and type(item["required"]) is bool and type(item["criterion_ids"]) is list
              and all(type(key) is str for key in item["criterion_ids"]),
              "Conflicting Code Sensei developer checks.")
        checks[item["id"]] = item
    covered = {}
    for criterion in spec["criteria"]:
        fields(criterion, ("id", "check_ids"), "Code Sensei criterion")
        key = criterion["id"]
        ident(key, "Code Sensei criterion ID")
        check(key not in covered, "Duplicate Code Sensei criterion.")
        ids = criterion["check_ids"]
        check(type(ids) is list and all(type(i) is str and i in checks and key in checks[i]["criterion_ids"] for i in ids),
              "A Code Sensei criterion references an unbound check.")
        covered[key] = ids
        if key in task["acceptance"]:
            check(ids and all(checks[i]["required"] for i in ids),
                  "Each implementation criterion needs a required developer check bound to that criterion.")
    check(set(task["acceptance"]) <= covered.keys(), "Code criteria are missing from the native task.")
    for i, check_spec in checks.items():
        check(all(key in covered and i in covered[key] for key in check_spec["criterion_ids"]),
              "A Code Sensei check references an unbound criterion.")
    return checks


def command_evidence(manifest, run):
    fields(manifest, ("kind", "schema_version", "run", "evidence"), "Code Sensei export")
    check(manifest["kind"] == "run_export" and manifest["schema_version"] == "1.0" and manifest["run"] == run
          and run["qualification"] in ("synthetic", "production") and type(manifest["evidence"]) is list,
          "Code Sensei export conflicts with status or has no evidence inventory.")
    reports = []
    for row in manifest["evidence"]:
        fields(row, ("type",), "Code Sensei evidence row")
        if row["type"] == "command":
            fields(row, ("inputs", "result", "subject", "qualification"), "Code Sensei command evidence")
            fields(row["inputs"], ("check_digest",), "Code Sensei command evidence inputs")
            check(type(row["inputs"]["check_digest"]) is str and type(row["subject"]) is dict,
                  "Invalid Code Sensei command evidence binding.")
            reports.append(row)
    return reports


def prepare(h, settings, root, journal):
    closed(settings, ["state_dir", "run_id", "run_revision", "registration", "registration_sha256",
                      "spec", "spec_sha256", "spec_digest", "candidate"], "Code Sensei dispatch")
    check(h["profile_ref"] == "cli:code-sensei", "The Code route must select cli:code-sensei.")
    ident(settings["run_id"], "Code Sensei run ID")
    check(type(settings["run_revision"]) is int and settings["run_revision"] >= 1
          and Path(settings["state_dir"]).is_absolute() and Path(settings["state_dir"]).is_dir()
          and Path(settings["candidate"]).is_absolute(), "Select an existing native run and its candidate handoff path.")
    spec = parse(freeze(root, "spec.json", settings["spec"], settings["spec_sha256"]))
    bind_spec(spec, h["task"])
    registration = command_result(freeze(root, "registration.json", settings["registration"], settings["registration_sha256"]),
                                  "register-repository")
    repo = registration["data"]
    fields(repo, ("path", "repository_path", "registration_id"), "Code Sensei repository registration")
    fields(spec["repository"], ("base_commit", "registration_id"), "Code Sensei selected repository")
    fields(spec["permissions"], ("allowed_effects",), "Code Sensei permissions")
    check(repo["path"] == repo["repository_path"] == h["source"]["repository"]
          and repo["registration_id"] == spec["repository"]["registration_id"],
          "Code Sensei's repository registration differs from the selected source.")
    check(spec.get("schema_version", "1.0") == "1.0" and spec["repository"]["base_commit"] == h["source"]["base_commit"]
          and spec["publication"] is None and set(spec["permissions"]["allowed_effects"]) <= {"execute", "verify", "commit_candidate"},
          "Only scoped, single-unit Code Sensei tasks without publication are supported.")
    return {"run_ref": settings["run_id"], "registration_id": repo["registration_id"], "git": executable("git")}


def call(h, command, *arguments):
    n = h["native"]
    args = ["--state-dir", n["settings"]["state_dir"], "--json", command, *arguments]
    code, raw = invoke(n["tool"], args, n["root"])
    check(code == 0, f"Code Sensei {command} could not confirm the reserved operation.")
    msg = command_result(raw, command)
    if command in ("start", "status", "result", "export"):
        check(msg.get("run_id") == n["run_ref"], "Code Sensei returned a different run.")
    return msg, raw


def launch(h, journal):
    n = h["native"]
    settings = n["settings"]
    spec_file = Path(n["root"]) / "spec.json"
    check(digest(read(spec_file)) == settings["spec_sha256"], "The reserved Code Sensei spec changed.")
    verified, _ = call(h, "validate", "--spec", spec_file)
    status, _ = call(h, "status", n["run_ref"])
    run = status["data"]
    fields(run, ("spec_digest", "schema_version", "kind", "repository_registration_id", "revision", "state",
                 "attempts", "active_attempt_id", "pending_effect_ids"), "Code Sensei admitted status")
    check(verified["data"].get("valid") is True and verified["data"].get("spec_digest") == run["spec_digest"] == settings["spec_digest"]
          and run["schema_version"] == "1.0" and run["kind"] == "task_run"
          and run["repository_registration_id"] == n["registration_id"]
          and run["revision"] == settings["run_revision"] and run["state"] in {"created", "ready"}
          and not run["attempts"] and not run["active_attempt_id"] and not run["pending_effect_ids"],
          "Code Sensei's admitted spec, revision or run state differs from the reservation.")
    call(h, "start", n["run_ref"], "--key", h["operation_id"], "--expected-revision", str(settings["run_revision"]))


def observe(h, journal, evidence):
    n = h["native"]
    settings, root = n["settings"], Path(n["root"])
    run_msg, run_raw = call(h, "status", n["run_ref"])
    result_msg, result_raw = call(h, "result", n["run_ref"])
    run = fields(run_msg["data"], ("kind", "schema_version", "spec_digest", "repository_registration_id", "run_id",
                                   "revision", "state", "pending_effect_ids", "active_attempt_id", "blockers", "attempts"),
                 "Code Sensei status")
    result = fields(result_msg["data"], ("kind", "schema_version", "digest", "run_id", "revision", "state", "outcome"),
                    "Code Sensei result")
    check(run["kind"] == "task_run" and run["schema_version"] == "1.0" and run["spec_digest"] == settings["spec_digest"]
          and result["kind"] == "result_view" and result["schema_version"] == "2.2"
          and result["digest"] == sha({k: v for k, v in result.items() if k != "digest"})
          and run["repository_registration_id"] == n["registration_id"]
          and run["run_id"] == result["run_id"] == n["run_ref"] and run["revision"] == result["revision"]
          and run["state"] == result["state"], "Code Sensei status and result belong to different runs or revisions.")
    evidence.add("native_receipt", result_raw, root / "result.stdout")
    evidence.add("code_sensei_status", run_raw, root / "status.stdout")
    # status/result are read-only. An unknown, rejected or pending start cannot be retried here.
    check(not run["pending_effect_ids"] and not run["active_attempt_id"] and not run["blockers"],
          "Code Sensei reports an open attempt, effect or blocker.")
    events, events_raw = call(h, "events", n["run_ref"])
    history = events["data"].get("events")
    check(type(history) is list and all(isinstance(e, dict) and e.get("run_id") == n["run_ref"]
          and type(e.get("seq")) is int and type(e.get("event_id")) is str for e in history),
          "Incomplete Code Sensei event history.")
    sequence = [event["seq"] for event in history]
    check(sequence == sorted(set(sequence)) and len({e["event_id"] for e in history}) == len(history),
          "Code Sensei event history has duplicate or unordered entries.")
    started = [event for event in history if event.get("type") == "attempt.prepared"
               and event.get("run_id") == n["run_ref"] and event.get("operation_key") == h["operation_id"]]
    check(len(started) == 1 and type(run["attempts"]) is list and len(run["attempts"]) == 1
          and isinstance(started[0].get("payload"), dict) and isinstance(run["attempts"][0], dict)
          and isinstance(started[0]["payload"].get("attempt_id"), str)
          and started[0]["payload"]["attempt_id"] == run["attempts"][0].get("attempt_id"),
          "No unique native attempt binds the reserved start operation.")
    attempt_id = started[0]["payload"]["attempt_id"]
    terminal = [event for event in history if event.get("run_id") == n["run_ref"]
                and event.get("type") in ("executor.completed", "executor.failed", "cancel.confirmed")
                and isinstance(event.get("payload"), dict) and event["payload"].get("attempt_id") == attempt_id]
    check(len(terminal) == 1 and terminal[0]["payload"].get("termination_confirmed") is True
          and type(terminal[0].get("seq")) is int and type(started[0].get("seq")) is int
          and terminal[0]["seq"] > started[0]["seq"]
          and (run["state"] != "accepted" or terminal[0]["type"] == "executor.completed"),
          "Code Sensei has no later confirmed terminal event for the reserved attempt.")
    evidence.add("code_sensei_events", events_raw, root / "events.stdout")
    registration = read(root / "registration.json")
    check(digest(registration) == settings["registration_sha256"], "The reserved repository registration changed.")
    evidence.add("code_sensei_registration", registration, root / "registration.json")
    if run["state"] == "failed" and result["outcome"] == "failed":
        return evidence.receipt("failed", "Code Sensei reports a failed implementation.",
                                criteria=dict.fromkeys(h["task"]["acceptance"], "failed"))
    fields(run, ("candidate", "qualification"), "accepted Code Sensei status")
    fields(result, ("independently_accepted", "acceptance_digest", "worker_result_digest"), "accepted Code Sensei result")
    check(run["state"] == "accepted" and result["outcome"] == "accepted" and result["independently_accepted"] is True
          and result["acceptance_digest"] and result["worker_result_digest"],
          "Code Sensei has no settled, accepted candidate for this operation.")
    raw = read(settings["candidate"])
    c = validate_candidate(parse(raw), h["source"])
    check(c["dirty"] is False and c["untracked_sha256"] == sha([])
          and run["candidate"] == {k: c[k] for k in ("base_commit", "commit", "tree", "diff_sha256")},
          "The shared candidate differs from Code Sensei's accepted source or patch.")
    git_diff = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", h["source"]["repository"],
                "diff", "--no-ext-diff", "--no-textconv"]
    revisions = [c["base_commit"], c["commit"], "--"]
    code, patch = invoke(n["git"], [*git_diff, "--binary", *revisions], root)
    check(code == 0 and digest(patch) == c["diff_sha256"] and bool(patch), "Git patch differs from the accepted candidate.")
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        directory = Path(temporary) / "export"
        call(h, "export", n["run_ref"], "--output", directory)
        exported = read(directory / "manifest.json")
    reports = command_evidence(parse(exported), run)
    spec_raw = read(root / "spec.json")
    check(digest(spec_raw) == settings["spec_sha256"], "Code Sensei spec pin changed.")
    spec = parse(spec_raw)
    checks = bind_spec(spec, h["task"])
    # Bind the changed tree entries independently of the worker's scope claim.
    code, names = invoke(n["git"], [*git_diff, "--no-renames", "--name-only", "-z", *revisions], root)
    check(code == 0 and names.endswith(b"\0"), "Git did not report the frozen candidate's changed paths.")
    scopes = [path_scope(p) for p in spec["scope"]["files"]]
    paths = [path_scope(name.decode("utf-8")) for name in names[:-1].split(b"\0")]
    check(all(any(path.is_relative_to(approved) for approved in scopes) for path in paths),
          "The candidate changes a path outside the reserved Code Sensei scope.")
    subject = {"base_commit": c["base_commit"], "candidate_commit": c["commit"],
               "candidate_tree": c["tree"], "diff_sha256": c["diff_sha256"]}
    for item in checks.values():
        if item["required"]:
            matches = [row for row in reports if row["inputs"]["check_digest"] == sha(item)]
            check(len(matches) == 1 and matches[0]["result"] == "passed" and matches[0]["subject"] == subject
                  and matches[0]["qualification"] == run["qualification"], "Missing or conflicting native developer check.")
    evidence.add("developer_tests", exported, root / "code-sensei-export.json")
    evidence.add("patch", patch, root / "candidate.diff", media_type="text/x-diff")
    evidence.add("candidate_manifest", raw, settings["candidate"])
    return evidence.receipt("passed", f"Code Sensei accepted the {run['qualification']} candidate and its required checks.",
                            candidate=c, criteria=dict.fromkeys(h["task"]["acceptance"], "passed"))
