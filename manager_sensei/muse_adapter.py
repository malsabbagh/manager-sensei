"""Bind a previously completed Muse proposal; this adapter never dispatches inference."""
import os
from pathlib import Path

from .code_adapter import command_result
from .core import HEX, MUSE_CODE_CRITERION, Refusal, canonical, closed, ident, parse, path_scope, sha, validate_candidate
from .native import check, digest, executable, freeze, invoke, read

COMPONENT = "code-sensei"
PROOF = "experimental_proposal"
GIT_BINDING = "sensei.manager.muse-git-binding/1.0"


def git_binding(run_id, repository, base, head, tree, diff_sha, manifest_sha, receipt_sha, git_sha):
    return {"schema": GIT_BINDING, "run_id": run_id, "repository": repository,
            "merge_base": base, "head": head, "tree": tree, "diff_sha256": diff_sha,
            "manifest_sha256": manifest_sha, "code_receipt_sha256": receipt_sha, "git_sha256": git_sha}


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


def directory_identity(path, *, label):
    check(path.is_absolute() and path.is_dir() and path.resolve(strict=True) == path,
          f"Select a canonical {label} directory.")
    stat = path.stat()
    return [stat.st_dev, stat.st_ino]


def state_identity(path):
    return directory_identity(path, label="private Muse state")


def prepare(h, settings, root, journal):
    closed(settings, ["state_dir", "run_id", "candidate", "candidate_sha256"], "Muse candidate import")
    ident(settings["run_id"], "Muse run ID")
    state = Path(settings["state_dir"])
    state_binding = state_identity(state)
    check(Path(settings["candidate"]).is_absolute(), "Select an absolute Muse candidate manifest.")
    raw = freeze(root, "candidate.json", settings["candidate"], settings["candidate_sha256"])
    candidate = validate_candidate(parse(raw), h["source"])
    check(candidate["dirty"] is False and candidate["untracked_sha256"] == sha([])
          and h["task"]["acceptance"] == [MUSE_CODE_CRITERION], "Select one clean Muse proposal candidate.")
    repo = admitted_checkout(h["source"], candidate)
    return {"run_ref": settings["run_id"], "git": executable("git"), "repository": str(repo),
            "state_identity": state_binding, "checkout_identity": directory_identity(repo, label="checkout"),
            "git_binding_contract": GIT_BINDING}


def launch(h, journal):
    """No provider work: the retained proposal already exists."""


def local_object_store(git_call):
    """Keep the exact-commit probe inside the admitted, complete Git store."""
    code, raw = git_call("rev-parse", "--path-format=absolute", "--git-common-dir")
    check(code == 0 and raw.endswith(b"\n"), "Git did not report the common metadata directory.")
    common = Path(os.fsdecode(raw[:-1])).resolve(strict=True)
    objects = common / "objects"
    identity = directory_identity(objects, label="Git object store")
    code, raw_objects = git_call("rev-parse", "--path-format=absolute", "--git-path", "objects")
    check(code == 0 and raw_objects == os.fsencode(objects) + b"\n",
          "Git did not select the admitted repository object store.")
    check(not any(p.exists() or p.is_symlink() for p in (
        objects / "info" / "alternates", objects / "info" / "http-alternates",
        common / "info" / "grafts", common / "shallow",
    )), "Muse verification requires local Git history without alternate, grafted, or shallow storage.")
    code, _ = git_call("config", "--includes", "--name-only", "--get-regexp",
                       r"^(extensions\.partialclone|remote\..*\.promisor)$")
    check(code == 1 and not any((objects / "pack").glob("*.promisor")),
          "Muse verification requires a complete local Git object store.")
    return common, identity


def observe_git(h, candidate, root):
    """Re-derive local Git evidence without invoking Code or any model."""
    n = h["native"]
    repo = admitted_checkout(h["source"], candidate)
    checkout_binding = directory_identity(repo, label="checkout")
    check(n.get("repository", str(repo)) == str(repo)
          and n.get("checkout_identity", checkout_binding) == checkout_binding,
          "The reserved Muse checkout changed.")
    git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    def git_call(*args):
        return invoke(n["git"], ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                                "-C", repo, *args], root, env=git_env)
    code, checkout = git_call("rev-parse", "--show-toplevel")
    check(code == 0 and checkout == os.fsencode(repo) + b"\n", "Git did not select the admitted checkout.")
    code, git_root = git_call("rev-parse", "--absolute-git-dir")
    check(code == 0 and git_root.endswith(b"\n"), "Git did not report its object store.")
    git_path = Path(os.fsdecode(git_root[:-1])).resolve(strict=True)
    metadata_identity = directory_identity(git_path, label="Git metadata")
    storage = local_object_store(git_call)
    for oid in (candidate["base_commit"], candidate["commit"]):
        code, resolved = git_call("rev-parse", "--verify", oid + "^{commit}")
        check(code == 0 and resolved == oid.encode() + b"\n",
              "The admitted Git store does not contain the exact base and candidate commits.")
    code, head = git_call("rev-parse", "--verify", "HEAD")
    check(code == 0 and head == candidate["commit"].encode() + b"\n", "The admitted checkout no longer contains the frozen HEAD.")
    code, tree = git_call("rev-parse", "--verify", candidate["commit"] + "^{tree}")
    check(code == 0 and tree == candidate["tree"].encode() + b"\n", "Git tree differs from the frozen candidate.")
    code, ancestor = git_call("merge-base", candidate["base_commit"], candidate["commit"])
    check(code == 0 and ancestor == candidate["base_commit"].encode() + b"\n", "Candidate does not descend from the admitted base.")
    revisions = [candidate["base_commit"], candidate["commit"], "--"]
    diff = ["diff", "--no-ext-diff", "--no-textconv"]
    code, names = git_call(*diff, "--name-only", "--no-renames", "-z", *revisions)
    scope = [path_scope(p) for p in h["task"]["write_paths"]]
    check(code == 0, "Git could not verify the candidate objects in the admitted checkout.")
    scoped_paths(names, scope)
    code, patch = git_call(*diff, "--binary", *revisions)
    check(code == 0 and patch and digest(patch) == candidate["diff_sha256"],
          "Git patch differs from the frozen Muse candidate.")
    code, git_root_after = git_call("rev-parse", "--absolute-git-dir")
    check(code == 0 and git_root_after == git_root
          and directory_identity(repo, label="checkout") == checkout_binding
          and directory_identity(git_path, label="Git metadata") == metadata_identity
          and local_object_store(git_call) == storage,
          "The admitted checkout or Git metadata changed during verification.")
    return patch, {"repository": os.fsdecode(checkout[:-1]), "base": ancestor[:-1].decode("ascii"),
                   "head": head[:-1].decode("ascii"), "tree": tree[:-1].decode("ascii")}


def read_code_receipt(h, candidate, path):
    """Read the exact reserved run through the pinned Code executable, never Muse."""
    n = h["native"]
    settings = n["settings"]
    repo = admitted_checkout(h["source"], candidate)
    # A pre-hardening journal may omit this redundant field; rederive from the original plan.
    checkout_binding = directory_identity(repo, label="checkout")
    check(n.get("repository", str(repo)) == str(repo)
          and n.get("checkout_identity", checkout_binding) == checkout_binding, "The reserved Muse checkout changed.")
    state = Path(settings["state_dir"])
    checked_state = state_identity(state)
    # The state store can hold multiple runs. The Code receipt must separately
    # bind the run ID to that store's original terminal event and proposal.
    check(n.get("state_identity", checked_state) == checked_state, "The reserved Muse state directory changed.")
    args = ["--state-dir", state, "candidate-receipt", "--repository", repo,
            "--candidate", path, "--run-id", n["run_ref"], "--json"]
    code, raw = invoke(n["tool"], args, path.parent)
    check(code == 0 and state_identity(state) == checked_state,
          "Code Sensei could not verify the saved Muse proposal in the reserved state directory.")
    msg = command_result(raw, "candidate-receipt")
    check(bound_result(msg, n["run_ref"], candidate), "The Muse receipt did not bind this candidate and run.")
    return raw


def pin_code_receipt(h, root):
    """Anchor all Code provenance fields before committing the reservation."""
    path = root / "candidate.json"
    manifest = read(path)
    check(digest(manifest) == h["native"]["settings"]["candidate_sha256"],
          "The frozen Muse candidate manifest changed.")
    candidate = validate_candidate(parse(manifest), h["source"])
    return receipt_identity(read_code_receipt(h, candidate, path))


def receipt_identity(raw):
    return sha(command_result(raw, "candidate-receipt"))


def verify_code_receipt(h, candidate, manifest, retained):
    """Do not accept supplied provenance digests without reopening the original run."""
    from tempfile import TemporaryDirectory
    check(digest(manifest) == h["native"]["settings"]["candidate_sha256"],
          "The retained Muse manifest does not match the reserved digest.")
    check(receipt_identity(retained) == h["native"].get("verified_code_receipt_sha256"),
          "The retained Code receipt differs from the original reserved Muse evidence.")
    with TemporaryDirectory(prefix="sensei-muse-receipt-") as temp:
        path = Path(temp) / "candidate.json"
        path.write_bytes(manifest)
        fresh = read_code_receipt(h, candidate, path)
    check(receipt_identity(fresh) == receipt_identity(retained),
          "The retained Code receipt differs from the original Muse run evidence.")


def observe(h, journal, evidence):
    n = h["native"]
    settings, root = n["settings"], Path(n["root"])
    path = root / "candidate.json"
    manifest = read(path)
    check(digest(manifest) == settings["candidate_sha256"], "The frozen Muse candidate manifest changed.")
    candidate = validate_candidate(parse(manifest), h["source"])
    raw = read_code_receipt(h, candidate, path)
    patch, observed = observe_git(h, candidate, root)
    binding = git_binding(n["run_ref"], observed["repository"], observed["base"],
                          observed["head"], observed["tree"], digest(patch),
                          digest(manifest), digest(raw), n["git"]["sha256"])
    evidence.add("muse_git_binding", canonical(binding), root / "git-binding.json")
    evidence.add("native_receipt", raw, root / "code.stdout")
    evidence.add("candidate_manifest", manifest, path)
    evidence.add("patch", patch, root / "candidate.patch", media_type="text/x-diff")
    return evidence.receipt("passed", "Saved experimental Muse proposal matches the frozen candidate.",
                            candidate=candidate, criteria={MUSE_CODE_CRITERION: "passed"})
