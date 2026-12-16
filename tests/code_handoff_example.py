"""Test-only interpretation of one proposed handoff. Never dispatch or write a journal."""
from typing import NamedTuple

from manager_sensei.core import canonical, parse, sha, validate_candidate
from manager_sensei.native import check, digest

# This single published fixture represents an already verified application.
# Do not let an edited sender supply both the change and its own expected pair.
PROPOSAL_SHA256 = "66fef5cb76f2e5716f987a40c43216d2960d115d3be6635faa72b701f89ba0e8"
GIT_DIFF_SHA256 = "41ffedc056da67fff6bf8c18e19278d2bfb18c672056e1d0d36d547f4a4d3c63"


class Observation(NamedTuple):
    can_inspect: bool
    code_accepted: bool
    outstanding: frozenset[str]


def matches(actual, expected, name):
    # Python equality alone would allow true in place of revision 1.
    check(canonical(actual) == canonical(expected), f"Conflicting {name}.")


def assess(inputs, frozen, *, review=None, accepted=None, qa=None):
    """Compare proposed projections against separately supplied fixture observations."""
    task, binding = inputs["task"], inputs["binding"]
    check(task["role"] == "code" and task["native_capability"] == "propose_patch"
          and task["intent"] == "implement" and task["publication"] is None,
          "This example covers only a local implementation.")
    observation = parse(frozen)
    check(type(observation) is dict, "Expected an object for the frozen checkpoint.")
    candidate = validate_candidate(observation.get("candidate"), task["source"])
    identity = sha(candidate)
    check(identity == inputs["candidate_sha256"] and candidate["dirty"] is False
          and candidate["untracked_sha256"] == sha([])
          and all(len(candidate[k]) == 40 for k in ("base_commit", "commit", "tree")),
          "Expected one clean local SHA-1 candidate.")
    check(all(type(inputs.get(key)) is str for key in ("proposal", "git_diff")),
          "Expected both original patch representations.")
    proposal = digest(inputs["proposal"].encode("utf-8"))
    check(proposal == PROPOSAL_SHA256, "Unexpected proposal bytes.")
    check(candidate["diff_sha256"] == digest(inputs["git_diff"].encode("utf-8")) == GIT_DIFF_SHA256,
          "Unexpected committed patch.")
    checks = inputs["developer_checks"]
    check(bool(task["check_ids"]), "Developer checks are mandatory.")
    matches(checks, [{"id": name, "candidate_sha256": identity, "exit_code": 0, "outcome": "passed"}
                     for name in task["check_ids"]], "developer checks")
    common = binding | {"publication": None, "effects": "confirmed", "native_app_approval": "not_observed"}
    matches(observation, common | {
        "state": "candidate_observed", "independently_accepted": False, "candidate": candidate,
        "task_sha256": sha(task), "proposal_sha256": proposal, "developer_checks_sha256": sha(checks),
    }, "frozen Code evidence")

    pending = {"code", "review", "qa", "continuity"}
    if review is not None:
        matches(review, {
            "role": "review", "invoker": "manager", "request_id": inputs["review_request_id"],
            "component_run_ref": binding["component_run_ref"], "candidate_sha256": identity,
            "criterion": task["criterion"], "coverage": "complete", "verdict": "passed", "effects": "confirmed",
        }, "independent review")
        pending.remove("review")
    if accepted is not None:
        check(review is not None, "Code needs the independent review result.")
        gate = inputs["code_gate"]
        matches(gate, {
            "component_run_ref": binding["component_run_ref"], "candidate_sha256": identity,
            "review_sha256": sha(review), "developer_checks_sha256": sha(checks),
            "state": "accepted", "independently_accepted": True,
        }, "native Code acceptance")
        matches(parse(accepted), common | {
            "state": "accepted", "independently_accepted": True, "candidate_sha256": identity,
            "frozen_sha256": digest(frozen), "review_sha256": sha(review), "code_gate_sha256": sha(gate),
        }, "settled Code evidence")
        pending.remove("code")
    if qa is not None:
        matches(qa, {"role": "qa", "criterion": task["criterion"], "candidate_sha256": identity,
                     "verdict": "passed", "effects": "confirmed", "exit_code": 0}, "independent QA")
        pending.remove("qa")
    return Observation(True, "code" not in pending, frozenset(pending))
