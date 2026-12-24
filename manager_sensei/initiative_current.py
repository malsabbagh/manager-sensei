"""Read-only, scoped Git verification for v2 initiative gates."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .core import COMMIT, Refusal, require, sha
from .initiative_profiles import verify_build_provenance
from .muse_adapter import directory_identity, local_object_store
from .native import executable, invoke

Row = dict[str, Any]


def _check(ok: bool, code: str) -> None:
    require(ok, code, "The current initiative candidate could not be verified.", 3)


def _oid(value: Any) -> str:
    _check(type(value) is str and COMMIT.fullmatch(value) is not None, "missing_candidate_binding")
    return value


def _bound_receipt(ev: Row | None, handoffs: dict[str, Row], repo: str) -> tuple[Row, Row]:
    """Only accept the confirmed request and its own unchanged, successful receipt."""
    _check(bool(ev) and ev["outcome"] == "passed", "missing_candidate_binding")
    handoff = handoffs.get(ev["handoff_id"])
    _check(bool(handoff) and handoff["dispatch_state"] == "confirmed" and handoff["state"] == "passed",
           "unconfirmed_candidate")
    request = json.loads(handoff["request_json"])
    receipt = json.loads(ev["receipt_json"])
    _check(type(request) is dict and type(receipt) is dict, "invalid_candidate_evidence")
    # Manager may add derived build verification when promoting a receipt.
    original = {k: v for k, v in receipt.items() if k != "provenance_verification"}
    _check(sha(request) == handoff["request_digest"] and request.get("handoff_id") == ev["handoff_id"]
           and handoff["receipt_sha256"] == ev["receipt_sha256"] in (sha(receipt), sha(original))
           and receipt.get("handoff_id", ev["handoff_id"]) == ev["handoff_id"]
           and receipt.get("role") == request.get("role") == handoff["role"]
           and (receipt.get("outcome") or receipt.get("state")) in ("pass", "passed"),
           "invalid_candidate_evidence")
    expected, observed = request.get("subject"), receipt.get("subject")
    _check(type(expected) is dict and type(observed) is dict and expected.get("repository") == repo
           and observed.get("repository", repo) == repo, "missing_candidate_binding")
    _check(_oid(observed.get("base_commit")) == expected.get("base_commit"), "candidate_subject_mismatch")
    return request, receipt


def _expected_target(plan: Row, selected: set[str], scope: str, latest: dict[str, Row],
                     handoffs: dict[str, Row], checks: dict[str, tuple]) -> tuple[str, str | None]:
    """Bind the requested stage, never a branch tip inferred from the worktree."""
    repo = plan["source"]["repository"]
    obligations = plan["obligations"]
    release = [o for o in obligations if o["gate_stage"] == "release" or o["purpose"] == "verify_release"]
    landed = scope == "release" or (scope == "initiative" and (release or plan["policy_snapshot"].get("release_check_required")))
    if landed:
        _check(bool(release), "missing_landing_binding")
    candidates = [o for o in obligations if o not in release and (landed or o["obligation_id"] in selected)]
    for stage in ("pre-merge", "integration", "story"):
        targets = [o for o in candidates if o["gate_stage"] == stage and o["subject_selection"] in
                   ("candidate", "story_candidate", "integrated_candidate", "pre_merge_candidate")]
        if targets:
            break
    _check(bool(targets), "missing_candidate_binding")

    def subject(ob: Row) -> tuple[str, Row]:
        oid = ob["obligation_id"]
        _check(not any(checks[oid]), "invalid_candidate_evidence")
        req, receipt = _bound_receipt(latest.get(oid), handoffs, repo)
        bound = req["subject"]
        _check(req["step"] == "obligation" and req["obligation_id"] == bound.get("obligation_id") == oid
               and req["role"] == ob["role"] and req["purpose"] == ob["purpose"]
               and bound.get("scope") == ob["owning_scope"] and bound.get("gate_stage") == ob["gate_stage"],
               "candidate_subject_mismatch")
        commit = bound["base_commit"]
        for claim in (receipt.get("candidate_commit", commit), receipt["subject"].get("commit", commit)):
            _check(claim == commit, "candidate_subject_mismatch")
        return commit, receipt

    heads, trees = set(), set()
    for ob in targets:
        commit, receipt = subject(ob)
        heads.add(commit)
        if "tree" in receipt["subject"]:
            trees.add(_oid(receipt["subject"]["tree"]))
        if "build_receipt" in receipt:
            build = receipt["build_receipt"]
            _check(type(build) is dict and build.get("source_commit") == commit, "candidate_subject_mismatch")
            trees.add(_oid(build.get("tree")))
    _check(len(heads) == 1 and len(trees) <= 1, "ambiguous_candidate")
    head = heads.pop()

    if stage == "story":
        # A Code handoff names its starting revision. Its candidate output,
        # must be recorded and agree with the independent story checks.
        for sid in {o["owning_scope"] for o in targets}:
            revision = next((s["story_revision"] for s in plan["stories"] if s["story_id"] == sid), None)
            code = [e for e in latest.values() if e["story_id"] == sid and e["story_revision"] == revision
                    and handoffs.get(e["handoff_id"], {}).get("purpose") == "propose_patch"]
            _check(bool(code), "missing_candidate_binding")
            _, proposal = _bound_receipt(max(code, key=lambda e: e["recorded_seq"]), handoffs, repo)
            candidate = proposal.get("candidate", {})
            _check(type(candidate) is dict and ("candidate_commit" in proposal or "commit" in candidate),
                   "missing_candidate_binding")
            _check(proposal.get("candidate_commit", head) == candidate.get("commit", head) == head,
                   "candidate_subject_mismatch")
            if "tree" in candidate:
                trees.add(_oid(candidate["tree"]))
    if landed:
        _check(len(trees) <= 1, "ambiguous_candidate")
        candidate_tree = next(iter(trees), None)
        landings, trees = set(), set()
        for ob in release:
            commit, receipt = subject(ob)
            landing, build = receipt.get("landing_receipt"), receipt.get("build_receipt")
            _check(type(landing) is dict and type(build) is dict, "missing_landing_binding")
            for keys, expected, reason in (
                (("source_commit", "origin_commit"), head, "landing_source_mismatch"),
                (("b_landed", "landed_commit"), commit, "landing_commit_mismatch"),
            ):
                claims = [landing[k] for k in keys if k in landing]
                _check(bool(claims) and all(c == expected for c in claims), reason)
            proof = verify_build_provenance(build, receipt.get("qa_observation"),
                                            expected_commit=commit, expected_stage="release")
            _check(proof["source_qualified"] and proof["behavioral_outcome"] == "passed", "unverified_landing")
            landings.add(commit)
            build_tree = _oid(build.get("tree"))
            _check(candidate_tree is None or build_tree == candidate_tree, "landing_tree_mismatch")
            trees.add(build_tree)
            if "tree" in receipt["subject"]:
                trees.add(_oid(receipt["subject"]["tree"]))
        _check(len(landings) == 1, "ambiguous_candidate")
        head = landings.pop()
    _check(len(trees) <= 1, "ambiguous_candidate")
    return head, next(iter(trees), None)


def _verify_checkout(repo: Path, base: str, commit: str, expected_tree: str | None) -> None:
    """Use only complete local objects, a real worktree and a non-refreshing index."""
    git = executable("git")
    env = {
        "PATH": os.environ["PATH"], "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "", "GIT_OPTIONAL_LOCKS": "0",
    }

    def run(*args):
        return invoke(git, ["--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false",
                            "-c", f"core.hooksPath={os.devnull}", "-c", "core.untrackedCache=false",
                            "-c", "core.ignoreStat=false", "-C", repo, *args], repo, env=env, timeout=5)

    def read(*args):
        rc, output = run(*args)
        _check(rc == 0, "checkout_inaccessible")
        return output

    def identity():
        root = directory_identity(repo, label="initiative checkout")
        _check(read("rev-parse", "--show-toplevel") == os.fsencode(repo) + b"\n", "checkout_root_mismatch")
        meta = Path(os.fsdecode(read("rev-parse", "--absolute-git-dir").removesuffix(b"\n")))
        git_id = directory_identity(meta, label="Git metadata")
        store = local_object_store(run)
        _check(read("rev-parse", "--verify", "HEAD^{commit}") == commit.encode() + b"\n", "checkout_commit_mismatch")
        # A Git commit pins a single tree even when the receipt has no separate tree field.
        tree = _oid(read("rev-parse", "--verify", commit + "^{tree}").decode("ascii").removesuffix("\n"))
        _check(expected_tree is None or tree == expected_tree, "checkout_tree_mismatch")
        index = (meta / "index").stat()
        return root, git_id, store, tree, index.st_dev, index.st_ino, index.st_size, index.st_mtime_ns

    before = identity()
    rc, _ = run("merge-base", "--is-ancestor", base, commit)
    _check(rc == 0, "checkout_source_mismatch")
    # Never start repository-defined filter processes or trust hidden index entries.
    rc, _ = run("config", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$")
    _check(rc == 1, "unsupported_checkout_filter")
    entries = read("ls-files", "--stage", "-v", "-z").split(b"\0")
    _check(all(e.startswith(b"H ") and not e.startswith(b"H 160000 ") for e in entries if e),
           "unverifiable_index")
    # A new or changed file need not change HEAD or the index. Repeat both
    # observations so a concurrent edit during the first check is visible.
    for _ in range(2):
        _check(not read("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"),
               "dirty_worktree")
        _check(identity() == before, "checkout_identity_changed")


def verify_current(plan: Row, scope: str, selected: set[str], latest: dict[str, Row],
                   handoffs: dict[str, Row], checks: dict[str, tuple]) -> str | None:
    """Return a bounded hold reason; never infer a subject from a convenient checkout."""
    try:
        path = plan["source"].get("repository")
        if type(path) is not str or not path.strip():
            return "missing_checkout"
        # Anchor a relative source to the invocation directory, as for advance.
        repo = Path(path).absolute()
        if not repo.is_dir():
            return "missing_checkout"
        head, tree = _expected_target(plan, selected, scope, latest, handoffs, checks)
        _verify_checkout(repo, _oid(plan["source"]["base_commit"]), head, tree)
    except Refusal as exc:
        return "checkout_inaccessible" if exc.code in ("native_evidence", "native_timeout") else exc.code
    except OSError:
        return "checkout_inaccessible"
    except (TypeError, KeyError, ValueError, AttributeError):
        return "invalid_candidate_evidence"
    return None
