"""Deterministic local Git source for initiative execution tests."""

import os
import subprocess
from pathlib import Path

from manager_sensei.initiative_schema import with_computed_digests


BASE_COMMIT = "948a7e9e9adeefc596490a4ffbf368310282cd56"
CANDIDATE_COMMIT = "9f1eb2befe2a36d4f6bef0f0fd98a6d7bfb31e29"
INDEPENDENT_COMMIT = "5d953dd7da947b05af743dbef7a50f9eb8dd74ea"


def plan_with_git_source(plan: dict, repository: Path) -> dict:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "Initiative Fixture"
        env[f"GIT_{role}_EMAIL"] = "fixture@example.invalid"
        env[f"GIT_{role}_DATE"] = "2000-01-01T00:00:00Z"

    repository.mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(repository), *args], input=b"", env=env, timeout=5,
        ).decode("ascii").strip()

    git("init", "--quiet", "--template=", "--object-format=sha1", "--initial-branch=main")
    tree = git("mktree")
    base = git("commit-tree", tree, "-m", "Initiative fixture base")
    candidate = git("commit-tree", tree, "-p", base, "-m", "Initiative fixture predecessor output")
    independent = git("commit-tree", tree, "-m", "Independent fixture history")
    assert (base, candidate, independent) == (BASE_COMMIT, CANDIDATE_COMMIT, INDEPENDENT_COMMIT)
    git("update-ref", "refs/heads/main", base)
    git("update-ref", "refs/heads/candidate", candidate)
    git("update-ref", "refs/heads/independent", independent)
    return with_computed_digests(dict(plan, source=dict(plan["source"], repository=str(repository), base_commit=base)))
