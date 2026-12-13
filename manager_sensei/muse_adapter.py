"""Bind a previously completed Muse proposal; this adapter never dispatches inference."""
from pathlib import Path

from .code_adapter import command_result
from .core import HEX, MUSE_CODE_CRITERION, closed, ident, parse, path_scope, sha, validate_candidate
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
    return {"run_ref": settings["run_id"], "git": executable("git")}


def launch(h, journal):
    """No provider work: the retained proposal already exists."""


def observe(h, journal, evidence):
    n = h["native"]
    settings, root = n["settings"], Path(n["root"])
    path = root / "candidate.json"
    manifest = read(path)
    check(digest(manifest) == settings["candidate_sha256"], "The frozen Muse candidate manifest changed.")
    candidate = validate_candidate(parse(manifest), h["source"])
    args = ["--state-dir", settings["state_dir"], "candidate-receipt", "--repository", candidate["repository"],
            "--candidate", path, "--run-id", n["run_ref"], "--json"]
    code, raw = invoke(n["tool"], args, root)
    check(code == 0, "Code Sensei could not verify the saved Muse proposal.")
    msg = command_result(raw, "candidate-receipt")
    check(bound_result(msg, n["run_ref"], candidate), "The Muse receipt did not bind this candidate and run.")
    repo_args = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                 "-C", candidate["repository"], "diff", "--no-ext-diff", "--no-textconv"]
    revisions = [candidate["base_commit"], candidate["commit"], "--"]
    code, names = invoke(n["git"], [*repo_args, "--name-only", "--no-renames", "-z", *revisions], root)
    scope = [path_scope(p) for p in h["task"]["write_paths"]]
    check(code == 0 and names.endswith(b"\0") and all(
        any(path_scope(p.decode("utf-8")).is_relative_to(allowed) for allowed in scope)
        for p in names[:-1].split(b"\0")), "Muse candidate changes paths outside the approved scope.")
    code, patch = invoke(n["git"], [*repo_args, "--binary", *revisions], root)
    check(code == 0 and patch and digest(patch) == candidate["diff_sha256"],
          "Git patch differs from the frozen Muse candidate.")
    evidence.add("native_receipt", raw, root / "code.stdout")
    evidence.add("candidate_manifest", manifest, path)
    evidence.add("patch", patch, root / "candidate.patch", media_type="text/x-diff")
    return evidence.receipt("passed", "Saved experimental Muse proposal matches the frozen candidate.",
                            candidate=candidate, criteria={MUSE_CODE_CRITERION: "passed"})
