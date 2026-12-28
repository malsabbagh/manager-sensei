"""Two-repo R6 retry amplification qualification (#146), runnable against wheels."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIX_R1 = ROOT / "examples/architecture"
FIX_R6 = FIX_R1 / "r6"
HISTORY = runpy.run_path(str(FIX_R1 / "repositories.py"))
git, commit = HISTORY["run"], HISTORY["commit"]
MANAGER = os.environ.get("ARCHITECTURE_MANAGER") or os.environ.get("MANAGER_CLI")
AT = "2026-12-26T00:00:00Z"


def sha(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def sign(body):
    body = copy.deepcopy(body)
    body.pop("report_digest", None)
    body["report_digest"] = sha(body)
    return body


def write(path, data):
    path.write_text(json.dumps(data))
    return path


def load_r6(name):
    return json.loads((FIX_R6 / f"{name}.json").read_bytes())


def repo_inventory(repo_path, oid):
    entries = []
    for line in git(repo_path, "ls-tree", "-r", oid).splitlines():
        if not line:
            continue
        meta, path = line.split("\t", 1)
        mode, _, blob = meta.split()
        entries.append([path, mode, blob])
    return sha(sorted(entries))


def blob_of(repo_path, oid, path):
    return git(repo_path, "rev-parse", f"{oid}:{path}")


def two_repo_baseline(gw_commit, doc_sha256):
    """RESILIENCE-001 across two repos: repo A = gateway (service), repo B = client."""
    return dict(
        schema="architecture-baseline/v1",
        project_id="payments-two-repo",
        revision="r6-two-repo-v1",
        approved_by="Architecture Board",
        repositories=[
            dict(repo_id="client", default_ref="refs/heads/main"),
            dict(repo_id="gateway", default_ref="refs/heads/main"),
        ],
        modules=[],
        rules=[
            dict(
                rule_id="RESILIENCE-001",
                repo_id="gateway",
                kind="retry_amplification",
                scope=["gateway/handler.py"],
                target="ledger-api",
                peer="client",
                document=dict(
                    repo_id="gateway",
                    commit=gw_commit,
                    path="docs/resilience.md",
                    sha256=doc_sha256,
                ),
                expected="At most 3 total attempts per request across gateway -> client for POST /v1/payments -> ledger-api; only gateway may retry with backoff and jitter.",
                retry_policy=dict(
                    id="RESILIENCE-001",
                    operation="POST /v1/payments",
                    dependency="ledger-api",
                    max_total_attempts=3,
                    max_retry_layers=1,
                    retry_owner="gateway",
                    require_backoff=True,
                    require_jitter=True,
                    unit="attempts_per_request",
                    path=[
                        dict(layer="gateway", repo_id="gateway", module="gateway/handler.py",
                             entry="handle_payment", default_unit="retries"),
                        dict(layer="client", repo_id="client", module="client/ledger.py",
                             entry="post_ledger", default_unit="retries"),
                    ],
                ),
            ),
            dict(
                rule_id="CLIENT-NO-RETRY",
                repo_id="client",
                kind="forbidden_import",
                scope=["client/*.py"],
                target="tenacity",
                peer="",
                document=dict(
                    repo_id="gateway",
                    commit=gw_commit,
                    path="docs/resilience.md",
                    sha256=doc_sha256,
                ),
                expected="HTTP client must not import tenacity.",
            ),
        ],
        exceptions=[],
    )


def make_gateway_report(template_name, request, locations):
    """Build a Review-shaped two-repo gateway report from a golden template."""
    pins = {p["repo_id"]: p for p in request["snapshot"]}
    tmpl = load_r6(template_name)
    report = copy.deepcopy(tmpl)
    report.update(
        request_digest=sha(request),
        project_id=request["project_id"],
        repo_id="gateway",
        snapshot=request["snapshot"],
        baseline_digest=request["baseline_digest"],
        baseline_revision=request["baseline"]["revision"],
        evaluated_at=request["evaluated_at"],
        mode=request["mode"],
        profile=request["profile"],
        inventory_digest=repo_inventory(locations["gateway"], pins["gateway"]["commit"]),
    )
    # Keep anchors strictly within the two-repo path (gateway, client).
    for row in report["coverage"]:
        for anchor in row["evidence"]:
            anchor["blob"] = blob_of(locations[anchor["repo_id"]], pins[anchor["repo_id"]]["commit"], anchor["path"])
    def _two_repo_factors(factors):
        # Map the 3-repo golden template (gateway -> service -> client) cleanly
        # onto the 2-repo topology (gateway -> client): when template "9" drops
        # the middle service retry layer, carry its retry configuration onto
        # client so the 2-repo fixture stays internally consistent (3 * 3 = 9).
        kept = [f for f in factors if f["repo"] in ("gateway", "client")]
        if template_name == "9":
            for factor in kept:
                if factor["layer"] == "client":
                    factor.update(
                        raw_value=2,
                        normalized_attempts=3,
                        backoff="enabled",
                        jitter="enabled",
                        budget_scope="local",
                    )
        return kept

    expected = next(r["expected"] for r in request["baseline"]["rules"] if r["rule_id"] == "RESILIENCE-001")
    for finding in report["findings"]:
        finding["expected"] = expected
        finding["evidence"] = [a for a in finding["evidence"] if a["repo_id"] in ("gateway", "client")]
        for anchor in finding["evidence"]:
            anchor["blob"] = blob_of(locations[anchor["repo_id"]], pins[anchor["repo_id"]]["commit"], anchor["path"])
        finding["ordered_factors"] = _two_repo_factors(finding["ordered_factors"])
        if template_name == "9" and isinstance(finding.get("comparison"), dict):
            finding["comparison"]["introducing_layers"] = ["client"]
    for ra in report["retry_assessments"]:
        ra["ordered_factors"] = _two_repo_factors(ra["ordered_factors"])
        if template_name == "9" and isinstance(ra.get("comparison"), dict):
            ra["comparison"]["introducing_layers"] = ["client"]
    return sign(report)


def make_client_report(request, locations):
    pins = {p["repo_id"]: p for p in request["snapshot"]}
    blob = blob_of(locations["client"], pins["client"]["commit"], "client/ledger.py")
    return sign(dict(
        schema="architecture-report/v1",
        request_digest=sha(request),
        project_id=request["project_id"],
        repo_id="client",
        snapshot=request["snapshot"],
        baseline_digest=request["baseline_digest"],
        baseline_revision=request["baseline"]["revision"],
        evaluated_at=request["evaluated_at"],
        mode=request["mode"],
        profile=request["profile"],
        analyzer_version="1.0.0",
        execution="completed",
        conclusion="aligned",
        coverage=[
            dict(
                rule_id="CLIENT-NO-RETRY",
                repo_id="client",
                scope="client/ledger.py",
                kind="module",
                status="assessed",
                reason="",
                evidence=[dict(repo_id="client", path="client/ledger.py", blob=blob, line=1, end_line=1)],
            )
        ],
        findings=[],
        inventory_digest=repo_inventory(locations["client"], pins["client"]["commit"]),
    ))


class TwoRepoRetryQualification(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "two-repo.sqlite"
        self.gateway = self.root / "gateway"
        self.client = self.root / "client"
        self.locations = {"gateway": self.gateway, "client": self.client}
        gw_lines = b"\n".join([f"# gw {i}".encode() for i in range(1, 21)]) + b"\n"
        cli_lines = b"\n".join([f"# cli {i}".encode() for i in range(1, 25)]) + b"\n"
        doc_bytes = b"# Two-repo resilience policy\nMax 3 total attempts.\n"
        self.gw_v1 = commit(self.gateway, {"gateway/handler.py": gw_lines, "docs/resilience.md": doc_bytes}, "gw-3-attempts")
        self.cli_v1 = commit(self.client, {"client/ledger.py": cli_lines}, "cli-no-retry")
        self.baseline = two_repo_baseline(self.gw_v1["commit"], hashlib.sha256(doc_bytes).hexdigest())
        self.manifest = dict(
            schema="sensei.manager.architecture/1.0",
            baseline=self.baseline,
            profile="static-v1",
            locations={"gateway": "gateway", "client": "client"},
            cadence={},
        )
        self.manifest_path = write(self.root / "manifest.json", self.manifest)

    def cli(self, action, *args, code=0):
        cmd = [MANAGER] if MANAGER else [sys.executable, "-m", "manager_sensei"]
        db = [] if action == "validate" else ["--db", self.db]
        p = subprocess.run([*cmd, "architecture", action, *db, *args],
                           cwd=self.root if MANAGER else ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(p.returncode, code, (action, args, p.stdout[:1800], p.stderr))
        envelope = json.loads(p.stdout)
        return envelope.get("data", envelope.get("error"))

    def freeze(self, run_id, at, code=0):
        return self.cli("freeze", "--run-id", run_id, "--at", at, "--full", code=code)["run"]

    def export_req(self, run_id, rid):
        out = self.root / f"{run_id}-{rid}.req.json"
        self.cli("export", "--run-id", run_id, "--repo-id", rid, "--kind", "request", "--output", out)
        return json.loads(out.read_bytes())

    def admit(self, run_id, rid, report, code=0):
        path = write(self.root / f"{run_id}-{rid}.rep.json", report)
        return self.cli("import", "--run-id", run_id, "--repo-id", rid, "--receipt", path,
                        "--report-digest", report["report_digest"], code=code)

    def test_two_repo_r6_qualification_lifecycle(self):
        # 1. Approve frozen baseline and import complete 3-call aligned snapshot.
        self.cli("approve", "--manifest", self.manifest_path, "--owner", "Architecture Board",
                 "--authority-ref", "board:146", "--approved-baseline", sha(self.baseline))
        self.freeze("s3", AT)
        gw_req_3 = self.export_req("s3", "gateway")
        cli_req_3 = self.export_req("s3", "client")
        gw_rep_3 = make_gateway_report("3", gw_req_3, self.locations)
        cli_rep_3 = make_client_report(cli_req_3, self.locations)

        self.admit("s3", "gateway", gw_rep_3, code=3)  # peer receipt not imported yet
        s3 = self.admit("s3", "client", cli_rep_3, code=0)
        self.assertTrue(s3["complete"])
        self.assertEqual(s3["conclusion"], "aligned")
        self.assertEqual(s3["retry_assessments"][0]["proven_bound"], 3)
        self.assertEqual(s3["retry_assessments"][0]["limit"], 3)
        self.assertEqual(s3["retry_assessments"][0]["basis"], "static_worst_case_bound")

        # 2. Change ONLY gateway (service) to produce 9 attempts; client commit unchanged.
        gw_v2_lines = b"\n".join([f"# gw v2 {i}".encode() for i in range(1, 21)]) + b"\n"
        self.gw_v2 = commit(self.gateway, {"gateway/handler.py": gw_v2_lines}, "gw-add-inner-retry-9")
        run_9 = self.freeze("s9", "2026-12-27T00:00:00Z")
        pins_9 = {p["repo_id"]: p["commit"] for p in run_9["snapshot"]}
        self.assertEqual(pins_9["gateway"], self.gw_v2["commit"])
        self.assertEqual(pins_9["client"], self.cli_v1["commit"])

        # 3. Reject reuse of the original s3 vector/receipt for changed s9 subject.
        reused = self.admit("s9", "gateway", gw_rep_3, code=3)
        self.assertIn("import_error", reused)
        self.assertEqual(reused["conclusion"], "incomplete")

        # Import valid 9-call gateway receipt + unchanged client receipt.
        gw_req_9 = self.export_req("s9", "gateway")
        cli_req_9 = self.export_req("s9", "client")
        gw_rep_9 = make_gateway_report("9", gw_req_9, self.locations)
        cli_rep_9 = make_client_report(cli_req_9, self.locations)
        self.admit("s9", "gateway", gw_rep_9, code=3)
        self.admit("s9", "client", cli_rep_9, code=0)
        s9 = self.cli("report", "--run-id", "s9", "--previous", "s3")
        self.assertTrue(s9["complete"])
        self.assertEqual(s9["conclusion"], "drift")
        self.assertEqual(s9["counts"], {"confirmed_drift": 3})
        self.assertEqual(len(s9["comparison"]["new"]), 3)
        trend_9 = s9["comparison"]["retry_trends"][0]
        self.assertEqual((trend_9["status"], trend_9["trend"], trend_9["delta_percent"], trend_9["previous_bound"], trend_9["current_bound"]),
                         ("introduced", "new_drift", 200, 3, 9))

        # 4. Withhold peer receipt on a purported resolution (9 -> 3): explicit coverage gap, NOT resolved!
        self.freeze("s3_withheld", "2026-12-28T00:00:00Z")
        gw_req_w = self.export_req("s3_withheld", "gateway")
        gw_rep_w = make_gateway_report("3_resolved", gw_req_w, self.locations)
        self.admit("s3_withheld", "gateway", gw_rep_w, code=3)
        withheld = self.cli("report", "--run-id", "s3_withheld", "--previous", "s9", code=3)
        self.assertFalse(withheld["complete"])
        self.assertEqual(withheld["conclusion"], "incomplete")
        self.assertEqual(withheld["comparison"]["status"], "partial")
        self.assertEqual(withheld["comparison"]["resolved"], [])
        self.assertEqual(
            (withheld["comparison"]["retry_trends"][0]["status"], withheld["comparison"]["retry_trends"][0]["reason"]),
            ("unknown_delta", "missing_peer:client"),
        )

        # 5. Supply the peer receipt -> NOW resolved with complete evidence (-67%).
        cli_req_w = self.export_req("s3_withheld", "client")
        self.admit("s3_withheld", "client", make_client_report(cli_req_w, self.locations), code=0)
        resolved = self.cli("report", "--run-id", "s3_withheld", "--previous", "s9")
        self.assertTrue(resolved["complete"])
        self.assertEqual(resolved["conclusion"], "aligned")
        self.assertEqual(len(resolved["comparison"]["resolved"]), 3)
        trend_res = resolved["comparison"]["retry_trends"][0]
        self.assertEqual((trend_res["status"], trend_res["trend"], trend_res["delta_percent"]),
                         ("resolved", "resolved", -67))

        # 6. Standalone import with peer absent on disk.
        moved = self.root / "client-absent"
        self.client.rename(moved)
        solo_run = self.freeze("solo", "2026-12-29T00:00:00Z", code=3)
        self.assertEqual(solo_run["gaps"][0]["repo_id"], "client")
        self.assertEqual(solo_run["gaps"][0]["reason"], "unresolved_repository")
        solo_req = self.export_req("solo", "gateway")
        solo_rep = make_gateway_report("3_resolved", solo_req, self.locations)
        solo = self.admit("solo", "gateway", solo_rep, code=3)
        states = {r["repo_id"]: r["state"] for r in solo["repositories"]}
        self.assertEqual(states, {"client": "unavailable", "gateway": "complete"})
        self.assertFalse(solo["complete"])
        self.assertEqual(solo["conclusion"], "incomplete")
        self.assertEqual(solo["retry_assessments"][0]["proven_bound"], 3)
        solo_cmp = self.cli("report", "--run-id", "solo", "--previous", "s9", code=3)
        self.assertEqual(solo_cmp["comparison"]["resolved"], [])
        self.assertEqual(solo_cmp["comparison"]["retry_trends"][0]["status"], "unknown_delta")
        self.assertEqual(solo_cmp["comparison"]["retry_trends"][0]["reason"], "missing_peer:client")


if __name__ == "__main__":
    unittest.main()
