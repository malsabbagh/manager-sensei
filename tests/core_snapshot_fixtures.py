"""Build original synthetic pinned source and interchange documents locally."""
import hashlib
import json
import os
import subprocess
from pathlib import Path


def encode(row):
    return json.dumps(row, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def identity(row, key):
    return hashlib.sha256(encode({k: v for k, v in row.items() if k != key})).hexdigest()


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
               GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          env=env, timeout=15, stdin=subprocess.DEVNULL).stdout.decode().strip()


def commit(root):
    git(root, "add", ".")
    git(root, "commit", "-qm", "Synthetic input")
    return git(root, "rev-parse", "HEAD")


def local_repo(parent, repo, files):
    root = Path(parent) / repo
    root.mkdir()
    git(root, "init", "-q")
    for path, content in files.items():
        local = root / path
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(content)
    commit(root)
    return str(root)


def fact(root, repo, path, subject, *, target="", kind="symbol", start=1, end=1):
    blob = git(root, "rev-parse", f"HEAD:{path}")
    origin, confidence = {
        "rule": ("declared", "exact"), "hint": ("generated", "advisory")
    }.get(kind, ("observed", "exact"))
    result = {
        "repo": repo, "path": path, "blob": blob, "start": start, "end": end, "kind": kind,
        "subject": subject, "target": target, "origin": origin, "confidence": confidence,
        "evidence_digest": hashlib.sha256((Path(root) / path).read_bytes()).hexdigest(),
    }
    return result | {"id": identity(result, "id")}


def repin(snapshot):
    for row in snapshot["facts"]:
        row["id"] = identity(row, "id")
    snapshot["facts"].sort(key=lambda row: row["id"])
    snapshot["digest"] = identity(snapshot, "digest")


def documents(roots, facts, *, policy_digest="b" * 64):
    snapshot = {
        "schema": "sensei.knowledge/1", "producer": "fixture-index", "extractor": "python-ast.v1",
        "scope_digest": "a" * 64, "policy_digest": policy_digest,
        "repositories": [{"id": repo, "commit": git(root, "rev-parse", "HEAD"),
                          "tree": git(root, "rev-parse", "HEAD^{tree}")}
                         for repo, root in sorted(roots.items())],
        "coverage": "complete", "redaction": "passed", "omissions": 0, "facts": facts,
    }
    repin(snapshot)
    binding = {k: snapshot[k] for k in ("producer", "extractor", "scope_digest", "policy_digest",
                                        "repositories")}
    grant = binding | {"snapshot_digest": snapshot["digest"],
                       "paths": {repo: sorted({f["path"] for f in facts if f["repo"] == repo})
                                 for repo in roots}}
    return snapshot, grant
