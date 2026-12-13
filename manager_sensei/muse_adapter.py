"""Bind a previously completed Muse proposal; this adapter never dispatches inference."""
from pathlib import Path

from .code_adapter import command_result
from .core import HEX, MUSE_CODE_CRITERION, Refusal, closed, ident, parse, path_scope, sha, validate_candidate
from .native import check, digest, executable, freeze, invoke, read

COMPONENT = "code-sensei"
PROOF = "experimental_proposal"


def bound_result(message, run_id, candidate):
    data = message["data"]
    evidence = data.get("implementation")
    return (data.get("candidate") == candidate and data.get("state") == "candidate_observed"
            and data.get("reason_codes") == [] and data.get("run_id") == run_id
            and data.get("independently_accepted") is False
            and data.get("native_app_approval") == "not_observed"
            and isinstance(evidence, dict) and evidence.get("run_id") == run_id
            and evidence.get("provider") == "muse" and evidence.get("qualification") == PROOF
            and evidence.get("binding") == "base_snapshot_and_exact_postimages"
            and type(evidence.get("controller_submissions")) is int and evidence["controller_submissions"] == 1
            and all(type(evidence.get(k)) is str and HEX.fullmatch(evidence[k])
                    for k in ("request_digest", "proposal_digest", "patch_sha256")))


def admitted_checkout(source, candidate):
    """Use the plan's checkout, not a path selected by a candidate document."""
    path = Path(source["repository"])
    check(str(path) == candidate["repository"] and candidate["base_commit"] == source["base_commit"]
          and path.is_absolute() and path.is_dir() and path.resolve(strict=True) == path,
          "The Muse candidate does not name the admitted canonical checkout.")
    return path


def scoped_paths(names, scopes):
    check(names.endswith(b"\0"), "Git did not report the frozen candidate paths.")
    try:
        paths = [path_scope(p.decode("utf-8")) for p in names[:-1].split(b"\0")]
    except UnicodeDecodeError as exc:
        raise Refusal("native_evidence", "Muse candidate includes a non-UTF-8 Git path.", 3) from exc
    check(all(any(path.is_relative_to(allowed) for allowed in scopes) for path in paths),
          "Muse candidate changes paths outside the approved scope.")


def prepare(h, settings, root, journal):
    closed(settings, ["state_dir", "run_id", "candidate", "candidate_sha256"], "Muse candidate import")
    ident(settings["run_id"], "Muse run ID")
    state = Path(settings["state_dir"])
    check(state.is_absolute() and state.is_dir() and state.resolve() == state
          and Path(settings["candidate"]).is_absolute(), "Select an existing private Muse state and candidate.")
    raw = freeze(root, "candidate.json", settings["candidate"], settings["candidate_sha256"])
    candidate = validate_candidate(parse(raw), h["source"])
    check(candidate["dirty"] is False and candidate["untracked_sha256"] == sha([])
          and h["task"]["acceptance"] == [MUSE_CODE_CRITERION], "Select one clean Muse proposal candidate.")
    repo = admitted_checkout(h["source"], candidate)
    return {"run_ref": settings["run_id"], "git": executable("git"), "repository": str(repo)}


def launch(h, journal):
    """No provider work: the retained proposal already exists."""


def observe(h, journal, evidence):
    n = h["native"]
    settings, root = n["settings"], Path(n["root"])
    path = root / "candidate.json"
    manifest = read(path)
    check(digest(manifest) == settings["candidate_sha256"], "The frozen Muse candidate manifest changed.")
    candidate = validate_candidate(parse(manifest), h["source"])
    repo = admitted_checkout(h["source"], candidate)
    # A pre-hardening journal may omit this redundant field; rederive from the original plan.
    check(n.get("repository", str(repo)) == str(repo), "The reserved Muse checkout changed.")
    args = ["--state-dir", settings["state_dir"], "candidate-receipt", "--repository", repo,
            "--candidate", path, "--run-id", n["run_ref"], "--json"]
    code, raw = invoke(n["tool"], args, root)
    check(code == 0, "Code Sensei could not verify the saved Muse proposal.")
    msg = command_result(raw, "candidate-receipt")
    check(bound_result(msg, n["run_ref"], candidate), "The Muse receipt did not bind this candidate and run.")
    repo_args = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                 "-C", repo, "diff", "--no-ext-diff", "--no-textconv"]
    revisions = [candidate["base_commit"], candidate["commit"], "--"]
    code, names = invoke(n["git"], [*repo_args, "--name-only", "--no-renames", "-z", *revisions], root)
    scope = [path_scope(p) for p in h["task"]["write_paths"]]
    check(code == 0, "Git could not verify the candidate objects in the admitted checkout.")
    scoped_paths(names, scope)
    code, patch = invoke(n["git"], [*repo_args, "--binary", *revisions], root)
    check(code == 0 and patch and digest(patch) == candidate["diff_sha256"],
          "Git patch differs from the frozen Muse candidate.")
    evidence.add("native_receipt", raw, root / "code.stdout")
    evidence.add("candidate_manifest", manifest, path)
    evidence.add("patch", patch, root / "candidate.patch", media_type="text/x-diff")
    return evidence.receipt("passed", "Saved experimental Muse proposal matches the frozen candidate.",
                            candidate=candidate, criteria={MUSE_CODE_CRITERION: "passed"})
