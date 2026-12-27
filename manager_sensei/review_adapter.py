"""One independent ReviewSensei invocation for the exact retained text diff."""
import json
from functools import lru_cache
from importlib.resources import files
import os
import sqlite3
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from .core import HEX, TYPED_REVIEW_PROFILE, Refusal, ReviewWithheld, closed, parse, require, sha
from .llm_routing import OPERATION_KEYS, load_route_yaml, resolve_route_fields
from .native import check, digest, fields, file_digest, freeze, invoke, read
from .review_authority import authorize
from .review_inventory import inventory
from .review_install import VERSION, provenance, qualify_installation

COMPONENT = "review-sensei"
CLOUD_PROFILE = "deep-verification"
VERSION_TIMEOUT_SECONDS = 5
VERSION_OUTPUT_BYTES = 256
PLAN_TIMEOUT_SECONDS = 15


def _verify_install(tool, typed):
    if typed:
        qualify_installation(tool, typed=True)
    else:
        qualify_installation(tool)


def preflight(tool, cwd, *, typed=False):
    """Check the reviewer inside the uncommitted reservation.

    An install that lacks inventory support keeps its
    review_inventory_unavailable refusal. Other install failures and version
    probe failures use unqualified_review_cli. Neither starts Review.
    """
    _verify_install(tool, typed)
    message = f"Independent ReviewSensei requires a verified {VERSION} executable. No review was started."
    try:
        code, version = isolated_call(tool, ["--version"], cwd, timeout=VERSION_TIMEOUT_SECONDS,
                                      max_stdout_bytes=VERSION_OUTPUT_BYTES)
        unchanged = file_digest(tool["path"]) == tool["sha256"]
    except (OSError, Refusal) as exc:
        raise Refusal("unqualified_review_cli", message, 3) from exc
    require(code == 0 and version.strip() in {VERSION.encode(), f"review-sensei {VERSION}".encode()} and unchanged,
            "unqualified_review_cli", message, 3)


def isolated_call(tool, args, cwd, **bounds):
    # Avoid inherited Python search paths and cached bytecode for this subprocess.
    # The venv and its dependencies are trusted, not a sandbox for arbitrary code.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    with tempfile.TemporaryDirectory(prefix="review-pycache-", dir=cwd) as cache:
        env.update(PYTHONNOUSERSITE="1", PYTHONSAFEPATH="1", PYTHONDONTWRITEBYTECODE="1",
                   PYTHONPYCACHEPREFIX=cache)
        return invoke(tool, args, cwd, env=env, **bounds)


@lru_cache(maxsize=1)
def qualified_cloud_model() -> str:
    """The pinned backward-compatibility check; not a source of route defaults."""
    raw = files("manager_sensei").joinpath("data", "legacy-review-0.9.5.json").read_text(encoding="utf-8")
    profile = json.loads(raw)
    require(profile["review_cli_version"] == VERSION and profile["profile"] == CLOUD_PROFILE,
            "unavailable_route", "The legacy Review route capability does not match the installed profile.", 3)
    return profile["eligible_model"]


def provider_args(provider, model=None):
    if provider == "fixture":
        return ["--provider", "fixture", "--model", "fixture-v1"]
    require(isinstance(model, str) and bool(model.strip()), "unavailable_route",
            "Independent live Review requires an explicitly configured model.", 3)
    if provider == CLOUD_PROFILE:
        require(model == qualified_cloud_model(), "unavailable_route",
                "The configured model does not match the legacy qualified Review profile.", 3)
        return ["--provider", "cloud-ollama", "--profile", CLOUD_PROFILE, "--model", model]
    require(provider == "local-ollama", "unavailable_route", "The pinned Review route is unsupported.", 3)
    return ["--provider", "local-ollama", "--model", model]


def select_owned_review_route(provider, config_path, *, env=None, repository_config=None):
    """Resolve an explicit child route before consulting the old wheel's defaults."""
    if provider == "fixture":
        return {"provider": "fixture", "model": "fixture-v1"}, {}
    require(provider in {CLOUD_PROFILE, "local-ollama"}, "unavailable_route",
            "The pinned Review route is unsupported.", 3)
    authorized_provider = "cloud-ollama" if provider == CLOUD_PROFILE else "local-ollama"
    doc = load_route_yaml(config_path)
    require(isinstance(doc, dict) and isinstance(doc.get("inference", {}), dict), "invalid_llm_config",
            "The supplied Review config must contain a valid inference mapping.", 2)
    native = doc.get("inference", {})
    configured = {"provider": native.get("backend", authorized_provider)}
    for field in ("model", "reasoning", "provider_options"):
        if field in native:
            configured[field] = native[field]
    route, sources = resolve_route_fields(
        "review", "primary", native_layers=[("review-config:inference", configured)], env=env,
        repository_config=repository_config, legacy_stage_provider="REVIEWSENSEI_PROVIDER",
        legacy_stage_model="REVIEWSENSEI_MODEL",
    )
    require(route["provider"] == authorized_provider, "unavailable_route",
            "The configured child provider differs from the pinned Review profile.", 3)
    require(not ({"reasoning", "provider_options", *OPERATION_KEYS} & set(route)), "unsupported_route_option",
            "The pinned Review wheel cannot preserve the requested route options.", 3)
    provider_args(provider, route["model"])
    return route, sources


def validate_inventory(raw, patch, *, require_postimages=False):
    actual = parse(raw)
    deleted = set()
    files, hunks = inventory(patch, deletions=deleted)
    if require_postimages:
        check(not deleted, "Keyed Code requires a postimage for every path and cannot accept deletions.")
    expected = {"schema_version": "1.0", "diff_sha256": digest(patch), "paths": files,
                "hunks": [{"index": index, "path": path} for index, path in hunks]}
    # Compare canonical JSON, not Python equality (True is not a hunk index).
    check(sha(actual) == sha(expected), "The installed inventory differs from the original diff.")
    return actual


def validate_policy(raw, provider, candidate, paths, *, requested_model=None):
    plan = parse(raw)
    fields(plan, ("schema_version", "status", "identity", "diff", "verification", "operations",
                  "provider_configuration"), "Review plan")
    identity = fields(plan["identity"], ("base_sha", "head_sha", "repository", "pull_request"), "Review plan identity")
    scope = fields(plan["verification"], ("coverage_mode", "changed_paths", "reviewed_paths"), "Review plan coverage")
    diff = fields(plan["diff"], ("status", "supplied", "files"), "Review plan diff")
    effect_free = {"approval": False, "publication": False, "github_writes": 0, "provider_calls": 0}
    check(plan["schema_version"] == "v1" and plan["status"] == "ready"
          and diff["status"] == "ready" and diff["supplied"] is True and type(diff["files"]) is int
          and diff["files"] == len(paths)
          and identity["base_sha"] == candidate["base_commit"] and identity["head_sha"] == candidate["commit"]
          and identity["repository"] is None and identity["pull_request"] is None
          and scope["coverage_mode"] == "full"
          and all(type(scope[name]) is list and all(type(path) is str for path in scope[name])
                  and sorted(scope[name]) == sorted(paths) for name in ("changed_paths", "reviewed_paths"))
          and sha(plan["operations"]) == sha(effect_free), "Review planning did not describe a complete, read-only candidate.")
    selected = fields(plan["provider_configuration"], ("provider", "profile", "model", "base_url",
                       "execution_location", "inference_location", "qualification_status", "decision"), "Review provider policy")
    model = selected["model"]
    decision = fields(selected["decision"], ("enabled",), "Review decision policy")
    check(type(model) is str and bool(model.strip()) and type(selected["base_url"]) is str
          and (requested_model is None or model == requested_model)
          and selected["execution_location"] == "local" and decision["enabled"] is False,
          "The fixed Review route requires a model and no secondary decision route.")
    if provider == "fixture":
        check(selected["provider"] == "fixture" and model == "fixture-v1" and selected["base_url"] == ""
              and selected["profile"] is None and selected["inference_location"] == "local",
              "Review planning selected a different fixture policy.")
    elif provider == CLOUD_PROFILE:
        check(selected["provider"] == "ollama" and model == qualified_cloud_model() and selected["profile"] == CLOUD_PROFILE
              and selected["base_url"] == "https://ollama.com/api" and selected["qualification_status"] == "qualified"
              and selected["inference_location"] == "remote", "Review planning selected a different cloud policy.")
    else:
        url = urlsplit(selected["base_url"])
        check(provider == "local-ollama" and selected["provider"] == "ollama" and selected["profile"] is None
              and selected["inference_location"] == "local" and url.scheme in {"http", "https"}
              and url.hostname in {"127.0.0.1", "::1", "localhost"} and url.username is None and url.password is None
              and not url.query and not url.fragment, "Review planning selected a non-local provider policy.")
    # Do not persist credential status, endpoints, or the unfiltered plan output.
    return {"provider": selected["provider"], "model": model, "profile": selected["profile"],
            "inference_location": selected["inference_location"]}


def prepare(h, settings, root, journal):
    profile = h["profile_ref"]
    check(profile in {TYPED_REVIEW_PROFILE, "cli:review-sensei:fixture", "cli:review-sensei:local-ollama",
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
    inventory(patch, ordinary=provider != "fixture")
    with (root / "input.diff").open("xb") as stream:
        stream.write(patch)
    return {"run_ref": str(root), "provider": provider}


def qualify(tool, *, root, provider, candidate, typed=False):
    """Freeze the wheel, diff inventory and effective policy before the claim commits."""
    diff = root / "input.diff"
    patch = read(diff)
    check(digest(patch) == candidate["diff_sha256"], "The Review input is not the retained candidate diff.")
    _verify_install(tool, typed)
    selected, _sources = select_owned_review_route(provider, root / "config.yml")
    unavailable = "The installed reviewer cannot inventory this diff. No review was started."
    try:
        code, raw = isolated_call(tool, ["plan", "--diff", diff, "--json", "--diff-inventory-only"], root,
                                  timeout=PLAN_TIMEOUT_SECONDS)
    except (Refusal, OSError) as exc:
        raise Refusal("review_inventory_unavailable", unavailable, 3) from exc
    require(code == 0, "review_inventory_unavailable", unavailable, 3)
    observed = validate_inventory(raw, patch)
    code, plan = isolated_call(tool, ["plan", "--diff", diff, "--json", "--config", root / "config.yml",
                               "--base-sha", candidate["base_commit"], "--head-sha", candidate["commit"],
                               *provider_args(provider, selected["model"])], root, timeout=PLAN_TIMEOUT_SECONDS)
    check(code == 0, "The installed reviewer could not resolve this policy.")
    try:
        policy = validate_policy(plan, provider, candidate, observed["paths"], requested_model=selected["model"])
    except (ValueError, TypeError) as exc:
        raise Refusal("native_evidence", "The installed reviewer reported an invalid policy.", 3) from exc
    _verify_install(tool, typed)
    qualification = {**provenance(typed=typed), "inventory_sha256": digest(raw),
                     "diff_sha256": candidate["diff_sha256"], "policy": policy}
    if typed:
        qualification["launcher_sha256"] = tool["sha256"]
    return {"review_qualification": qualification}


def _command(h, journal, typed):
    n = h["native"]
    root, c, settings = Path(n["root"]), h["candidate"], n["settings"]
    check(digest(read(root / "config.yml")) == settings["config_sha256"], "The reserved review configuration changed.")
    check(read(root / "input.diff") == journal.artifact(c["diff_sha256"]),
          "The reserved review diff changed.")
    args = ["--diff", root / "input.diff", "--config", root / "config.yml", "--base-sha", c["base_commit"],
            "--head-sha", c["commit"], "--format", "json", "--exit-semantics", "review", "--no-learning-proposals",
            "--output", root / "result.json", "--outcome", root / "outcome.json"]
    model = n.get("review_qualification", {}).get("policy", {}).get("model")
    args.extend(provider_args(n["provider"], model))
    if n["provider"] == "fixture":
        check(digest(read(root / "fixture.json")) == settings["fixture_sha256"], "The reserved review fixture changed.")
        args.extend(["--fixture-response", root / "fixture.json"])
    outputs = ["result", "outcome"]
    if typed:
        from .typed_review import launch_args
        request_args = launch_args(h)
        authorize(h, journal)
        args.extend(request_args)
        outputs.append("typed")
    return n["tool"], args, root, outputs


def launch(h, journal):
    typed = h["profile_ref"] == TYPED_REVIEW_PROFILE
    # Preserve the original installation trust boundary. If the selected
    # runner itself has drifted, Manager cannot attest its effects.
    n = h["native"]
    _verify_install(n["tool"], typed)
    if typed:
        check(n["review_qualification"].get("launcher_sha256") == n["tool"]["sha256"],
              "The typed Review launcher differs from its qualification.")
    try:
        tool, args, root, outputs = _command(h, journal, typed)
    except (Refusal, OSError, sqlite3.Error, TypeError, ValueError, KeyError, IndexError, AttributeError) as exc:
        if not typed:
            raise
        # Never include file paths, parser details or provider output.
        reason = "Typed Review withheld before analysis."
        if isinstance(exc, Refusal) and exc.code in {"review_authority", "review_scope"}:
            reason += " " + str(exc)
        raise ReviewWithheld("review_withheld", reason, 3) from exc
    # Outside the pre-launch handler. A failed call or capture has unknown effects.
    code, _ = isolated_call(tool, args, root)
    blobs = {}
    capture = {"exit_code": code}
    for name in outputs:
        path = root / (name + ".json")
        if path.exists():
            raw = read(path)
            capture[name] = digest(raw)
            blobs[capture[name]] = raw
    journal._capture_review(h["operation_id"], capture, blobs, typed=typed)


def observe(h, journal, evidence):
    if h.get("profile_ref") == TYPED_REVIEW_PROFILE:
        from .typed_review import observe as observe_typed
        return observe_typed(h, journal, evidence)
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
    route = expected_provider = n["provider"]
    if "review_qualification" in n:
        pinned = provenance()
        observed = fields(n["review_qualification"], (*pinned, "diff_sha256", "inventory_sha256", "policy"),
                          "retained Review qualification")
        policy = fields(observed["policy"], ("provider", "model", "profile", "inference_location"),
                        "retained Review policy")
        expected_provider = "ollama" if route in {"local-ollama", CLOUD_PROFILE} else route
        check(route in {"fixture", "local-ollama", CLOUD_PROFILE}
              and all(observed[k] == v for k, v in pinned.items())
              and observed["diff_sha256"] == c["diff_sha256"]
              and type(observed["inventory_sha256"]) is str and HEX.fullmatch(observed["inventory_sha256"])
              and policy["provider"] == expected_provider
              and policy["profile"] == (CLOUD_PROFILE if route == CLOUD_PROFILE else None)
              and policy["inference_location"] == ("remote" if route == CLOUD_PROFILE else "local")
              and type(policy["model"]) is str and bool(policy["model"].strip())
              and (route != "fixture" or policy["model"] == "fixture-v1")
              and result.get("model") == policy["model"] and result["provider"] == policy["provider"],
              "The review differs from its reserved wheel, candidate, or effective provider policy.")
    if route == CLOUD_PROFILE:
        check(result.get("model") == qualified_cloud_model(), "The review model differs from the selected profile.")
        expected_provider = "ollama"
    check(outcome["schema_version"] == "1.0" and outcome["base_sha"] == c["base_commit"]
          and outcome["head_sha"] == c["commit"] and result["provider"] == expected_provider,
          "The independent review has a conflicting provider or candidate.")
    postimage = {}
    files, hunks = inventory(journal.artifact(c["diff_sha256"]), postimage=postimage)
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
    comments, lifecycles = result["comments"], result.get("finding_lifecycles", [])
    check(type(comments) is list and type(lifecycles) is list
          and all(isinstance(i, dict) and i.get("state") in
                  {"fixed", "outdated", "new", "still-present"} for i in lifecycles),
          "ReviewSensei has open or unverified finding dispositions.")
    active = [i for i in lifecycles if i["state"] in {"new", "still-present"}]
    # A successful native review may retain an explicitly non-blocking note.
    # Match active lifecycle IDs using the supported lifecycle identity, not list
    # position, and never use an advisory to clear an unrelated obligation.
    advisory_ids = set()
    explicit_advisories = bool(comments)
    for comment in comments:
        if (type(comment) is not dict or comment.get("blocking") is not False
                or comment.get("severity") != "low" or comment.get("path") not in files
                or type(comment.get("body")) is not str or not comment["body"].strip()
                or type(comment.get("line")) is not int or comment["line"] <= 0
                or not any(comment["line"] in span for span in postimage.get(comment["path"], ()))
                or any(type(comment.get(k, "")) is not str for k in ("evidence_id", "symbol", "defect_kind"))):
            explicit_advisories = False
            break
        parts = {"path": comment["path"], "evidence_id": comment.get("evidence_id", ""),
                 "symbol": " ".join(comment.get("symbol", "").split()),
                 "defect_kind": " ".join(comment.get("defect_kind", "").lower().split()) or "unknown",
                 "evidence": ""}
        advisory_ids.add(digest(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()))
    if (active or explicit_advisories) and capture["exit_code"] != 1:
        check(bool(comments) and explicit_advisories,
              "ReviewSensei has open or unverified finding dispositions without matching advisories.")
        ids = [i.get("fingerprint") for i in active]
        check(all(type(i) is str for i in ids) and len(ids) == len(comments) == len(advisory_ids)
              and set(ids) == advisory_ids, "ReviewSensei has open or unverified finding dispositions.")
    needs_native_decision = False
    if "review_verdict" in result:
        verdict = result["review_verdict"]
        closed(verdict, ["schema_version", "policy_digest", "unselected_blocking_defect", "unselected_human_decision",
                         "selected_comments_sha256", "selected_admission"], "ReviewSensei verdict")
        selection = json.dumps(result["comments"], ensure_ascii=True, allow_nan=False,
                               sort_keys=True, separators=(",", ":")).encode()
        admission = verdict["selected_admission"]
        check(type(admission) is str and len(admission) == len(comments)
              and all(char in "ABH" for char in admission), "Conflicting native review verdict selection.")
        check(verdict["schema_version"] == "1.0" and isinstance(verdict["policy_digest"], str)
              and HEX.fullmatch(verdict["policy_digest"])
              and type(verdict["unselected_blocking_defect"]) is bool and type(verdict["unselected_human_decision"]) is bool
              and verdict["selected_comments_sha256"] == digest(selection), "Conflicting native review verdict.")
        needs_native_decision = (verdict["unselected_blocking_defect"] or verdict["unselected_human_decision"]
                                 or admission != "A" * len(comments))
    undecided = bool(comments and not explicit_advisories or needs_native_decision)
    state = "failed" if capture["exit_code"] == 1 else "passed"
    if state == "failed":
        check(needs_native_decision or any(isinstance(c, dict) and c.get("blocking") is True for c in comments),
              "ReviewSensei exited with a failure but supplied no blocking decision.")
    check(capture["exit_code"] in (0, 1) and (not undecided or state == "failed"),
          "The independent review requires a decision or has conflicting findings.")
    advisory = f" Retained {len(comments)} non-blocking advisory note(s)." if state == "passed" and explicit_advisories else ""
    return evidence.receipt(state, f"Independent {n['provider']} review finished with exit {capture['exit_code']}." + advisory,
                            candidate=c, criteria=dict.fromkeys(h["task"]["acceptance"], state))
