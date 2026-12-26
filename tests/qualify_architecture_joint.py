"""Read-only joint pilot replay on independently pinned synthetic artifacts.

No Code launch. Replay two native Review reports and QA exports against Code's
frozen subject, then independently import both reports into installed Manager.
"""
import argparse
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path


def require(condition, context):
    if not condition:
        raise ValueError(context)


def file_sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digest(obj):
    data = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def pinned(file, expected):
    require(file_sha(file) == expected, file.name)
    return json.loads(file.read_bytes())


def selected_finding(findings, finding_id):
    selected = [f for f in findings if f["finding_id"] == finding_id]
    require(len(selected) == 1, "Expected one finding matching the approved ID")
    return selected[0]


def same_paths(actual, approved):
    return len(set(approved)) == len(approved) and sorted(actual) == sorted(approved)


def verify(args, workspace):
    d = args.evidence
    wrapper = pinned(args.approved, args.approved_sha256)
    proposal = wrapper["proposal"]
    require(wrapper["approval"]["proposal_sha256"] == wrapper["proposal_sha256"] == digest(proposal)
            and proposal["role"] == "code", "Unapproved synthetic scope")
    code = pinned(d / "candidate.json", args.candidate_sha256)
    require(code["state"] == "candidate_frozen" and code["delivery_authorized"] is False
            and code["independently_accepted"] is False and code["publication"] is None
            and code["original_report_sha256"] == proposal["report_sha256"], "Wrong Code candidate")
    before = pinned(d / "request.json", proposal["request_sha256"])
    original = pinned(d / "report.json", proposal["report_sha256"])
    policy = before["baseline"]
    require(proposal["baseline_sha256"] == digest(policy) and proposal["vector_sha256"] == digest(before["snapshot"])
            and policy["project_id"] == proposal["project_id"], "Policy or vector mismatch")
    finding = selected_finding(original["findings"], proposal["finding_id"])
    require(finding["finding_id"] == proposal["finding_id"] and finding["rule_id"] == proposal["rule_id"]
            and finding["disposition"] == "confirmed_drift" and [finding["scope"]] == proposal["paths"],
            "Finding mismatch")
    rid = proposal["repository_id"]
    subject = code["subject"]
    require(subject["repo"] == rid, "Wrong repository")
    for role in ("review", "qa"):
        transfer = code[role]
        handoff = transfer["candidate_handoff"]
        require(transfer["finding"] == finding and transfer["report_digest"] == original["report_digest"]
                and transfer["baseline_digest"] == digest(policy)
                and transfer["approval_sha256"] == code["approval_sha256"]
                and transfer["diff_sha256"] == subject["diff_sha256"]
                and same_paths([item["path"] for item in transfer["scope"]], proposal["paths"])
                and handoff["delivery_authorized"] is False
                and handoff["digest"] == digest({k: v for k, v in handoff.items() if k != "digest"})
                and handoff["subject"] == dict(repo=rid, base=subject["base_commit"],
                    head=subject["candidate_commit"], tree=subject["candidate_tree"],
                    diff_sha256=subject["diff_sha256"]), "Wrong Code handoff")

    def run(*argv):
        return subprocess.check_output(argv, cwd=workspace, timeout=120, stdin=subprocess.DEVNULL)

    def manager(action, *argv):
        return json.loads(run(args.manager, "architecture", action, "--db", workspace / "audit.sqlite", *argv))["data"]

    repo = workspace / "app"
    require(file_sha(args.bundle) == args.bundle_sha256, "Unexpected Git bundle")
    run("git", "init", "-qb", "main", repo)
    run("git", "-C", repo, "fetch", "--quiet", str(args.bundle), "HEAD")
    diff = run("git", "-C", repo, "diff", "--no-ext-diff", "--no-textconv", "--binary",
               subject["base_commit"], subject["candidate_commit"], "--")
    require(hashlib.sha256(diff).hexdigest() == subject["diff_sha256"], "Code diff mismatch")
    changed = run("git", "-C", repo, "diff", "--name-only", "-z", subject["base_commit"],
                  subject["candidate_commit"], "--").decode().rstrip("\0").split("\0")
    require(same_paths(changed, proposal["paths"]), "Candidate outside authorized path")
    manifest = workspace / "project.json"
    manifest.write_text(json.dumps(dict(schema="sensei.manager.architecture/1.0", baseline=policy,
                                        locations={rid: str(repo)}, profile=before["profile"])))
    manager("approve", "--manifest", manifest, "--owner", policy["approved_by"], "--authority-ref",
            "synthetic-replay", "--approved-baseline", proposal["baseline_sha256"])
    verified = []
    for stage, prefix, source, pin in (("before", "", "base", args.before_index),
                                      ("after", "candidate.", "candidate", args.after_index)):
        vector = [dict(repo_id=rid, commit=subject[source + "_commit"], tree=subject[source + "_tree"])]
        snap = d / (stage + ".snapshot.json")
        request, receipt = d / (prefix + "request.json"), d / (prefix + "report.json")
        req = json.loads(request.read_bytes())
        report = json.loads(receipt.read_bytes())
        require(vector == json.loads(snap.read_bytes()) == code["qa"][stage] == code["review"][stage]
                == req["snapshot"] == report["snapshot"], "Cross-role vector mismatch")
        index = d / ("qa-" + stage) / "index.json"
        result = json.loads(run(args.qa, "architecture", "verify", "--index", index, "--index-sha256", pin,
                                "--snapshot", snap, "--stage", "pre_merge", "--frozen-sha256", args.frozen_sha256))
        require(result == pinned(index, pin) and result["baseline_digest"] == digest(policy)
                and result["snapshot"] == vector and result["report_sha256"] == file_sha(receipt),
                "Wrong QA vector or report")
        row, = result["rules"]
        witness = row["evidence"]
        checks = witness["checks"]
        expected = stage == "after"
        require(row["rule_id"] == proposal["rule_id"] and row["repo_id"] == rid and len(checks) == 2
                and {c["check_id"] for c in checks} == {"CoreCLI", "INT-Cold"}
                and row["status"] == ("passed" if expected else "failed")
                and all(c["required"] is True and c["status"] == row["status"]
                        and c["expected"]["ready"] is True and c["observed"]["ready"] is expected
                        and c["reason"] == (None if expected else "expected_mismatch") for c in checks),
                "Mandatory QA observations incomplete")
        verified.append((row["obligation_id"], witness["oracle_sha256"]))
        # Only the disposable repo's reference moves. No checkout or code execution.
        run("git", "-C", repo, "update-ref", "refs/heads/main", vector[0]["commit"])
        run(args.review, "architecture-audit", "--request", request, "--approved-baseline", digest(policy),
            "--repo", f"{rid}={repo}", "--verify", receipt, "--report-digest", report["report_digest"])
        manager("freeze", "--run-id", stage, "--at", req["evaluated_at"], "--full")
        data = manager("import", "--run-id", stage, "--repo-id", rid, "--receipt", receipt,
                       "--report-digest", report["report_digest"])
        require(data["complete"] and data["conclusion"] == ("aligned" if expected else "drift"),
                "Incomplete or unexpected Review result")
    require(verified[0] == verified[1], "QA oracle changed")
    trend = manager("report", "--run-id", "after", "--previous", "before")["comparison"]
    require(trend["resolved"] == [proposal["finding_id"]] and not trend["excluded"], "Not comparable")
    return dict(candidate=subject, oracle=verified[0][1], advisory_comparison=trend,
                delivery_authorized=False, publication=None, execution="relocated_fixture_replay")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("manager", "review", "qa", "evidence", "approved", "bundle"):
        parser.add_argument("--" + key, type=lambda p: Path(p).resolve(strict=True), required=True)
    for key in ("approved-sha256", "candidate-sha256", "bundle-sha256", "frozen-sha256", "before-index", "after-index"):
        parser.add_argument("--" + key, required=True)
    with tempfile.TemporaryDirectory() as root:
        print(json.dumps(verify(parser.parse_args(), Path(root)), sort_keys=True))
