"""Bind explicitly requested hosted rehearsals to the exact PR head and report."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


def check(condition, message):
    if not condition:
        raise SystemExit(message)


def requested_head(kind, env, event):
    check(env["GITHUB_RUN_ATTEMPT"] == "1", "Request a fresh run for the current PR head.")
    name = env["GITHUB_EVENT_NAME"]
    if name == "pull_request":
        pr = event["pull_request"]
        check(kind == "stage2" and event["action"] == "ready_for_review"
              and pr["draft"] is False and pr["head"]["repo"]["full_name"] == env["GITHUB_REPOSITORY"],
              "Only an explicitly prepared same-repository Stage 2 PR may use the ready event.")
        head = pr["head"]["sha"]
        number = str(pr["number"])
        check(any(label["name"] == f"stage2-{head}" for label in pr["labels"]),
              "Missing exact-head Stage 2 label. No live run requested.")
    else:
        check(name == "workflow_dispatch" and env["GITHUB_REF"].startswith("refs/heads/"),
              "Dispatch against the PR branch.")
        head = event["inputs"]["expected_head"]
        number = event["inputs"]["pr_number"]
        check(head == env["GITHUB_SHA"], "Dispatch SHA differs from the requested head.")
    check(re.fullmatch("[1-9][0-9]*", number) and re.fullmatch("[0-9a-f]{40}", head),
          "Expected a PR number and full lowercase commit SHA.")
    return number, head


def verify_head(kind, env, event):
    number, head = requested_head(kind, env, event)
    local = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    check(local == head, "Checkout differs from the requested head.")
    ref = f"refs/pull/{number}/head"
    remote = subprocess.check_output(["git", "ls-remote", "--exit-code", "origin", ref],
                                     timeout=30, text=True).split()
    check(remote == [head, ref], "The pull request moved. Request a new live run.")
    return number, head


def live_evidence(kind, report):
    check(report["delivery_authorized"] is False and report["fabricated_passes"] == 0,
          "Unexpected delivery or fabricated evidence.")
    check(0 < report["metrics"]["provider_calls"] <= report["metrics"]["max_provider_calls"]
          and any(call["status"] == "returned" for call in report["coder_invocations"]),
          "Live coder evidence missing.")
    if kind == "stage2":
        profiles = report["producer_profiles"]
        check(all(profiles[role]["mode"] == "actual" for role in ("code", "review"))
              and set(report["reviews"]) == {"R-S1", "R-S2", "R-int-OB"}
              and all(review["mode"] == "actual" and review["cli_calls"] > 0
                      for review in report["reviews"].values()), "Live Stage 2 reviews missing.")
    else:
        check(report["mode"] == "live" and report["metrics"]["provider_calls_by_role"]["review"] > 0,
              "Live pilot review evidence missing.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=("stage2", "pilot106"))
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    number, head = verify_head(args.kind, os.environ, event)
    print(f"Verified {args.kind} PR #{number} at {head}")
    if args.report:
        raw = args.report.read_bytes()
        live_evidence(args.kind, json.loads(raw))
        receipt = {"head_sha": head, "pr_number": number, "event_sha": os.environ["GITHUB_SHA"],
                   "run_id": os.environ["GITHUB_RUN_ID"], "kind": args.kind,
                   "report_sha256": hashlib.sha256(raw).hexdigest()}
        args.report.with_suffix(".head.json").write_text(json.dumps(receipt, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
