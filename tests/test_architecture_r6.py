"""R6 retry amplification baseline, evidence, report, and trend controls (#142, #145, #146)."""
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

from manager_sensei.architecture import validate_policy
from manager_sensei.architecture_report import _delta_percent, compare, markdown
from manager_sensei.core import Refusal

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


def load_r6(name):
    return json.loads((FIX_R6 / f"{name}.json").read_bytes())


def sign(body):
    body = copy.deepcopy(body)
    body.pop("report_digest", None)
    body["report_digest"] = sha(body)
    return body


def write(path, data):
    path.write_text(json.dumps(data))
    return path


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


def bind_report(template, request, locations, *, partial=False):
    """Adapt a golden R6 report onto disposable Git repos (test helper, no bound math)."""
    pins = {p["repo_id"]: p for p in request["snapshot"]}
    rid = request["repo_id"]
    report = copy.deepcopy(template)
    report.update(
        request_digest=sha(request),
        project_id=request["project_id"],
        repo_id=rid,
        snapshot=request["snapshot"],
        baseline_digest=request["baseline_digest"],
        baseline_revision=request["baseline"]["revision"],
        evaluated_at=request["evaluated_at"],
        mode=request["mode"],
        profile=request["profile"],
        inventory_digest=repo_inventory(locations[rid], pins[rid]["commit"]),
    )
    for row in report["coverage"]:
        if row["evidence"]:
            for anchor in row["evidence"]:
                anchor["blob"] = blob_of(locations[anchor["repo_id"]], pins[anchor["repo_id"]]["commit"], anchor["path"])
    for finding in report["findings"]:
        for anchor in finding["evidence"]:
            anchor["blob"] = blob_of(locations[anchor["repo_id"]], pins[anchor["repo_id"]]["commit"], anchor["path"])
    if partial:
        report["execution"] = "partial"
        report["conclusion"] = "incomplete"
    return sign(report)


def _wrap_report(golden_report, baseline, *, run_id, complete=True, repo_states=None, gaps=None):
    """Build a minimal report() projection dict directly from a golden fixture."""
    states = repo_states or {r["repo_id"]: ("complete" if complete else "partial") for r in baseline["repositories"]}
    return dict(
        schema="sensei.manager.architecture.report/1.0",
        project_id=baseline["project_id"],
        run_id=run_id,
        baseline_revision=baseline["revision"],
        baseline_digest=sha(baseline),
        rules=baseline["rules"],
        exceptions=baseline["exceptions"],
        evaluated_at=golden_report["evaluated_at"],
        expired=[],
        profile=golden_report["profile"],
        mode=golden_report["mode"],
        repositories=[
            dict(
                repo_id=r["repo_id"],
                state=states[r["repo_id"]],
                analyzer_version=golden_report["analyzer_version"],
            )
            for r in baseline["repositories"]
        ],
        coverage=golden_report["coverage"],
        findings=golden_report["findings"],
        retry_assessments=golden_report["retry_assessments"],
        gaps=list(gaps or []),
        complete=complete,
        conclusion=golden_report["conclusion"],
    )


class RetryBaselineAndTrends(unittest.TestCase):
    def test_frozen_golden_fixtures_digests_and_ids(self):
        baseline = load_r6("baseline")
        validate_policy(baseline)
        expected_b = sha(baseline)
        for name in ("1", "3", "9", "27", "9_still_violating", "3_resolved", "64", "non_retryable", "unknown_bound"):
            doc = load_r6(name)
            self.assertEqual(doc["baseline_digest"], expected_b, name)
            body = {k: v for k, v in doc.items() if k != "report_digest"}
            self.assertEqual(doc["report_digest"], sha(body), name)
            for f in doc["findings"]:
                self.assertEqual(
                    f["finding_id"],
                    sha([f["rule_id"], f["operation"], f["dependency"], f["obligation"]]),
                    (name, f["obligation"]),
                )

    def test_policy_digest_tracks_all_retry_fields_independently(self):
        base = load_r6("baseline")
        base_digest = sha(base)
        mutations = [
            ("retry_owner", "service"),
            ("unit", None),
            ("max_total_attempts", 5),
            ("max_retry_layers", 2),
            ("require_backoff", False),
            ("require_jitter", False),
        ]
        digests = {base_digest}
        for field, value in mutations:
            candidate = copy.deepcopy(base)
            rp = candidate["rules"][0]["retry_policy"]
            if value is None:
                rp.pop(field)
            else:
                rp[field] = value
            validate_policy(candidate)
            d = sha(candidate)
            self.assertNotIn(d, digests, field)
            digests.add(d)

    def test_invalid_retry_policies_rejected(self):
        base = load_r6("baseline")

        def bad(mutator):
            candidate = copy.deepcopy(base)
            mutator(candidate)
            with self.assertRaises(Refusal):
                validate_policy(candidate)

        bad(lambda b: b["rules"][0].pop("retry_policy"))
        bad(lambda b: b["rules"][0]["retry_policy"].update(extra=True))
        bad(lambda b: b["rules"][0]["retry_policy"].update(unit="retries"))
        bad(lambda b: b["rules"][0]["retry_policy"].update(max_total_attempts=0))
        bad(lambda b: b["rules"][0]["retry_policy"].update(max_total_attempts=True))
        bad(lambda b: b["rules"][0]["retry_policy"].update(max_retry_layers=-1))
        bad(lambda b: b["rules"][0]["retry_policy"].update(require_backoff="yes"))
        bad(lambda b: b["rules"][0]["retry_policy"].update(require_jitter=1))
        bad(lambda b: b["rules"][0]["retry_policy"]["path"][0].update(repo_id="unknown"))
        bad(lambda b: b["rules"][0]["retry_policy"]["path"][0].update(default_unit="seconds"))
        bad(lambda b: b["rules"][0].update(kind="forbidden_import", peer="", target="sdk"))
        bad(lambda b: b["rules"][0].update(peer="gateway"))

    def test_delta_percent_round_half_away_from_zero(self):
        self.assertEqual(_delta_percent(3, 9), 200)
        self.assertEqual(_delta_percent(9, 27), 200)
        self.assertEqual(_delta_percent(27, 9), -67)
        self.assertEqual(_delta_percent(9, 3), -67)
        self.assertEqual(_delta_percent(1, 3), 200)
        self.assertEqual(_delta_percent(1, 64), 6300)
        self.assertEqual(_delta_percent(200, 201), 1)
        self.assertEqual(_delta_percent(200, 199), -1)
        self.assertIsNone(_delta_percent(0, 3))
        self.assertIsNone(_delta_percent(None, 3))

    def test_golden_trend_matrix(self):
        base = load_r6("baseline")
        r3 = _wrap_report(load_r6("3"), base, run_id="r3", complete=True)
        r9 = _wrap_report(load_r6("9"), base, run_id="r9", complete=True)
        r27 = _wrap_report(load_r6("27"), base, run_id="r27", complete=True)
        r9_still = _wrap_report(load_r6("9_still_violating"), base, run_id="r9_still", complete=True)
        r3_res = _wrap_report(load_r6("3_resolved"), base, run_id="r3_res", complete=True)
        r_unk = _wrap_report(
            load_r6("unknown_bound"),
            base,
            run_id="r_unk",
            complete=False,
            repo_states={"gateway": "partial", "service": "complete", "client": "complete"},
            gaps=[{"repo_id": "gateway", "rule_id": "RESILIENCE-001", "scope": "gateway/handler.py", "reason": "unknown_sdk_default:service"}],
        )

        # 3 -> 9: introduced (+200%)
        c_3_9 = compare(r3, r9)
        self.assertEqual(c_3_9["status"], "comparable")
        self.assertEqual(len(c_3_9["new"]), 3)
        self.assertEqual(c_3_9["resolved"], [])
        t = c_3_9["retry_trends"][0]
        self.assertEqual((t["status"], t["trend"], t["delta_percent"], t["introducing_layers"]),
                         ("introduced", "new_drift", 200, ["service"]))

        # 9 -> 27: worsened persistent drift (+200%)
        c_9_27 = compare(r9, r27)
        self.assertEqual(c_9_27["status"], "comparable")
        self.assertEqual(len(c_9_27["persistent"]), 3)
        self.assertEqual(c_9_27["resolved"], [])
        t = c_9_27["retry_trends"][0]
        self.assertEqual((t["status"], t["trend"], t["delta_percent"], t["introducing_layers"]),
                         ("worsened", "worsened_persistent_drift", 200, ["client"]))

        # 27 -> 9: still violating (NOT resolved!)
        c_27_9 = compare(r27, r9_still)
        self.assertEqual(c_27_9["status"], "comparable")
        self.assertEqual(len(c_27_9["persistent"]), 3)
        self.assertEqual(c_27_9["resolved"], [])
        t = c_27_9["retry_trends"][0]
        self.assertEqual((t["status"], t["trend"], t["delta_percent"], t["reason"]),
                         ("unchanged", "still_violating", -67, "still_violating"))

        # 9 -> 3: resolved ONLY with complete evidence
        c_9_3 = compare(r9_still, r3_res)
        self.assertEqual(c_9_3["status"], "comparable")
        self.assertEqual(len(c_9_3["resolved"]), 3)
        t = c_9_3["retry_trends"][0]
        self.assertEqual((t["status"], t["trend"], t["delta_percent"]), ("resolved", "resolved", -67))

        # 9 -> unknown_bound: unknown_delta / coverage gap (NOT resolved!)
        c_9_unk = compare(r9, r_unk)
        self.assertEqual(c_9_unk["status"], "partial")
        self.assertEqual(c_9_unk["resolved"], [])
        t = c_9_unk["retry_trends"][0]
        self.assertEqual((t["status"], t["trend"], t["reason"], t["delta_percent"]),
                         ("unknown_delta", "coverage_gap", "unknown_bound", None))

        # 9 -> 3 with missing peer receipt: MUST NOT resolve!
        r3_no_peer = _wrap_report(
            load_r6("3_resolved"),
            base,
            run_id="r3_no_peer",
            complete=False,
            repo_states={"gateway": "complete", "service": "complete", "client": "ready"},
            gaps=[{"repo_id": "client", "reason": "ready"}],
        )
        c_no_peer = compare(r9, r3_no_peer)
        self.assertEqual(c_no_peer["status"], "partial")
        self.assertEqual(c_no_peer["resolved"], [])
        t = c_no_peer["retry_trends"][0]
        self.assertEqual((t["status"], t["trend"], t["reason"]), ("unknown_delta", "coverage_gap", "missing_peer:client"))

        # Incompatible policy (baseline_digest changed)
        other_base = copy.deepcopy(base)
        other_base["rules"][0]["retry_policy"]["retry_owner"] = "service"
        r3_other = _wrap_report(load_r6("3"), other_base, run_id="r3_other", complete=True)
        c_incompat = compare(r9, r3_other)
        self.assertEqual(c_incompat["status"], "incompatible_baseline_or_profile")
        self.assertEqual(c_incompat["resolved"], [])
        self.assertEqual(c_incompat["retry_trends"][0]["status"], "unknown_delta")

        # Incompatible unit
        r3_bad_unit = copy.deepcopy(r3_res)
        r3_bad_unit["retry_assessments"][0]["unit"] = "retries_per_request"
        c_unit = compare(r9, r3_bad_unit)
        self.assertEqual(c_unit["status"], "partial")
        self.assertEqual(c_unit["resolved"], [])
        self.assertEqual(c_unit["retry_trends"][0]["reason"], "incompatible_unit")

        # RS-737585: inconsistent proven assessment (proven_bound > limit with budget="pass")
        r9_bad_budget = copy.deepcopy(r9)
        r9_bad_budget["retry_assessments"][0]["obligations"]["budget"] = "pass"
        c_incons = compare(r3, r9_bad_budget)
        self.assertEqual(c_incons["status"], "partial")
        self.assertEqual(c_incons["retry_trends"][0]["status"], "unknown_delta")
        self.assertEqual(c_incons["retry_trends"][0]["trend"], "coverage_gap")
        self.assertEqual(c_incons["retry_trends"][0]["reason"], "inconsistent_assessment")

        # RS-737585: non-owner retrying with owner="pass"
        r9_bad_owner = copy.deepcopy(r9)
        r9_bad_owner["retry_assessments"][0]["obligations"]["owner"] = "pass"
        self.assertEqual(compare(r3, r9_bad_owner)["retry_trends"][0]["reason"], "inconsistent_assessment")

        # RS-737585: active_retry_layers > max_retry_layers with retry_layers="pass"
        r9_bad_layers = copy.deepcopy(r9)
        r9_bad_layers["retry_assessments"][0]["obligations"]["retry_layers"] = "pass"
        self.assertEqual(compare(r3, r9_bad_layers)["retry_trends"][0]["reason"], "inconsistent_assessment")

        # RS-88A9B1: bogus introducing_layers overridden by recomputation from ordered_factors
        r9_bogus_layers = copy.deepcopy(r9)
        r9_bogus_layers["retry_assessments"][0]["comparison"]["introducing_layers"] = ["gateway", "client"]
        c_bogus = compare(r3, r9_bogus_layers)
        self.assertEqual(c_bogus["retry_trends"][0]["introducing_layers"], ["service"])

        # RS-90A4FD: partial assessment missing required fields -> unknown_delta (no KeyError)
        for missing_field in ("limit", "unit"):
            r9_partial = copy.deepcopy(r9)
            r9_partial["retry_assessments"][0].pop(missing_field)
            c_miss = compare(r3, r9_partial)
            self.assertEqual(c_miss["status"], "partial")
            self.assertEqual(c_miss["resolved"], [])
            t_miss = c_miss["retry_trends"][0]
            self.assertEqual((t_miss["status"], t_miss["trend"], t_miss["reason"]),
                             ("unknown_delta", "coverage_gap", "missing_assessment_field"))


class RetryCliWorkflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "r6.sqlite"
        self.gateway = self.root / "gateway"
        self.service = self.root / "service"
        self.client = self.root / "client"
        self.locations = {"gateway": self.gateway, "service": self.service, "client": self.client}
        gw_lines = b"\n".join([f"# gw line {i}".encode() for i in range(1, 21)]) + b"\n"
        svc_lines = b"\n".join([f"# svc line {i}".encode() for i in range(1, 21)]) + b"\n"
        cli_lines = b"\n".join([f"# cli line {i}".encode() for i in range(1, 25)]) + b"\n"
        doc_bytes = b"# Resilience ADR\nMax 3 total attempts.\n"
        self.gw_pin = commit(self.gateway, {"gateway/handler.py": gw_lines, "docs/resilience.md": doc_bytes}, "gw-init")
        self.svc_pin = commit(self.service, {"service/billing.py": svc_lines}, "svc-init")
        self.cli_pin = commit(self.client, {"client/ledger.py": cli_lines}, "cli-init")
        self.baseline = load_r6("baseline")
        self.baseline["rules"][0]["document"] = dict(
            repo_id="gateway",
            commit=self.gw_pin["commit"],
            path="docs/resilience.md",
            sha256=hashlib.sha256(doc_bytes).hexdigest(),
        )
        self.manifest_path = self.root / "manifest.json"
        self.manifest = dict(
            schema="sensei.manager.architecture/1.0",
            baseline=self.baseline,
            profile="static-v1",
            locations={"gateway": "gateway", "service": "service", "client": "client"},
            cadence={},
        )
        write(self.manifest_path, self.manifest)

    def cli(self, action, *args, code=0):
        cmd = [MANAGER] if MANAGER else [sys.executable, "-m", "manager_sensei"]
        db = [] if action == "validate" else ["--db", self.db]
        p = subprocess.run([*cmd, "architecture", action, *db, *args],
                           cwd=self.root if MANAGER else ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(p.returncode, code, (action, args, p.stdout[:1800], p.stderr))
        envelope = json.loads(p.stdout)
        return envelope.get("data", envelope.get("error"))

    def approve(self):
        self.cli("approve", "--manifest", self.manifest_path, "--owner", "Architecture Board",
                 "--authority-ref", "board:142", "--approved-baseline", sha(self.baseline))

    def freeze(self, run_id, code=0):
        return self.cli("freeze", "--run-id", run_id, "--at", AT, "--full", code=code)["run"]

    def export_req(self, run_id, rid="gateway"):
        out = self.root / f"{run_id}-{rid}.req.json"
        self.cli("export", "--run-id", run_id, "--repo-id", rid, "--kind", "request", "--output", out)
        return json.loads(out.read_bytes())

    def clean_peer(self, req):
        rid = req["repo_id"]
        pins = {p["repo_id"]: p for p in req["snapshot"]}
        return sign(dict(
            schema="architecture-report/v1",
            request_digest=sha(req),
            project_id=req["project_id"],
            repo_id=rid,
            snapshot=req["snapshot"],
            baseline_digest=req["baseline_digest"],
            baseline_revision=req["baseline"]["revision"],
            evaluated_at=req["evaluated_at"],
            mode=req["mode"],
            profile=req["profile"],
            analyzer_version="1.0.0",
            execution="completed",
            conclusion="aligned",
            coverage=[dict(
                rule_id="_inventory", repo_id=rid, scope="unused", kind="module", status="unknown", reason="unused", evidence=[]
            )],
            findings=[],
            inventory_digest=repo_inventory(self.locations[rid], pins[rid]["commit"]),
        ))

    def import_report(self, run_id, rid, report, code=0):
        path = write(self.root / f"{run_id}-{rid}.rep.json", report)
        return self.cli("import", "--run-id", run_id, "--repo-id", rid, "--receipt", path,
                        "--report-digest", report.get("report_digest", "0" * 64), code=code)

    def test_cli_full_r6_lifecycle_and_qa_separation(self):
        # Candidate cannot self-approve a policy edit or exception (wrong owner or digest,
        # or reusing an already-approved revision).
        tampered = copy.deepcopy(self.manifest)
        tampered["baseline"]["exceptions"].append(dict(
            exception_id="self-waive", rule_id="RESILIENCE-001", repo_id="gateway",
            path="gateway/handler.py", owner="Candidate", rationale="trust me",
            expires_at="2099-01-01T00:00:00Z",
        ))
        tampered_path = write(self.root / "bad.json", tampered)
        self.cli("approve", "--manifest", tampered_path,
                 "--owner", "Candidate", "--authority-ref", "self:1",
                 "--approved-baseline", sha(tampered["baseline"]), code=2)
        self.cli("approve", "--manifest", tampered_path,
                 "--owner", "Architecture Board", "--authority-ref", "board:999",
                 "--approved-baseline", sha(self.baseline), code=2)

        self.approve()
        self.cli("approve", "--manifest", tampered_path,
                 "--owner", "Architecture Board", "--authority-ref", "board:999",
                 "--approved-baseline", sha(tampered["baseline"]), code=2)
        # Run 3: complete aligned
        self.freeze("s3")
        req3 = self.export_req("s3", "gateway")
        r3 = bind_report(load_r6("3"), req3, self.locations)
        out = self.import_report("s3", "gateway", r3, code=3)
        self.assertEqual(out["retry_assessments"][0]["proven_bound"], 3)
        self.assertEqual(out["retry_assessments"][0]["basis"], "static_worst_case_bound")

        # Run 9: service layer introduces retries (distinct commit avoids run aliasing)
        commit(self.gateway, {"gateway/handler.py": b"\n".join([f"# gw v2 {i}".encode() for i in range(1, 21)]) + b"\n"}, "gw-v2")
        self.freeze("s9")
        req9 = self.export_req("s9", "gateway")
        r9 = bind_report(load_r6("9"), req9, self.locations)

        # Validate rejection cases against the unsettled s9 run before importing valid r9
        bad_base = bind_report(load_r6("3"), req9, self.locations)
        # 1) Unknown bound falsely marked assessed/completed
        bad_unk = bind_report(load_r6("unknown_bound"), req9, self.locations)
        bad_unk["coverage"][0].update(status="assessed", reason="", evidence=bad_base["coverage"][0]["evidence"])
        bad_unk.update(execution="completed", conclusion="aligned")
        res = self.import_report("s9", "gateway", sign(bad_unk), code=3)
        self.assertIn("import_error", res)

        # 2) Wrong basis
        bad_basis = copy.deepcopy(bad_base)
        bad_basis["retry_assessments"][0]["basis"] = "qa_runtime_observation"
        self.assertIn("import_error", self.import_report("s9", "gateway", sign(bad_basis), code=3))

        # 3) Mismatched comparison.current_bound
        bad_cmp = copy.deepcopy(bad_base)
        bad_cmp["retry_assessments"][0]["comparison"]["current_bound"] = 99
        self.assertIn("import_error", self.import_report("s9", "gateway", sign(bad_cmp), code=3))

        # 4) Wrong finding_id
        bad_fid = copy.deepcopy(r9)
        bad_fid["findings"][0]["finding_id"] = "a" * 64
        self.assertIn("import_error", self.import_report("s9", "gateway", sign(bad_fid), code=3))

        # 5) Omitted ordered_factors step (RS-DF8B0A)
        bad_factors = copy.deepcopy(r9)
        bad_factors["retry_assessments"][0]["ordered_factors"].pop()
        self.assertIn("import_error", self.import_report("s9", "gateway", sign(bad_factors), code=3))

        # 6) Forged extra anchor outside frozen retry_policy.path (RS-E3C1DE)
        bad_anchor = copy.deepcopy(r9)
        bad_anchor["findings"][0]["evidence"].append(dict(
            repo_id="gateway",
            path="docs/resilience.md",
            blob=blob_of(self.gateway, self.gw_pin["commit"], "docs/resilience.md"),
            line=1,
            end_line=1,
        ))
        self.assertIn("import_error", self.import_report("s9", "gateway", sign(bad_anchor), code=3))

        # 7) Mismatched factor["file"] vs retry_policy.path module (RS-E70068)
        bad_file = copy.deepcopy(r9)
        bad_file["retry_assessments"][0]["ordered_factors"][0]["file"] = "gateway/other.py"
        self.assertIn("import_error", self.import_report("s9", "gateway", sign(bad_file), code=3))

        # 8) Inconsistent is_owner vs retry_policy.retry_owner (RS-E70068)
        bad_owner_flag = copy.deepcopy(r9)
        bad_owner_flag["retry_assessments"][0]["ordered_factors"][1]["is_owner"] = True
        self.assertIn("import_error", self.import_report("s9", "gateway", sign(bad_owner_flag), code=3))

        # 9) Non-empty retry_assessments on a repo without any retry_amplification rule (RS-DAE4EA)
        svc_req = self.export_req("s9", "service")
        svc_bad_ra = self.clean_peer(svc_req)
        svc_bad_ra["retry_assessments"] = copy.deepcopy(r9["retry_assessments"])
        self.assertIn("import_error", self.import_report("s9", "service", sign(svc_bad_ra), code=3))

        # 10) retry_assessments entry with wrong repo_id vs rule["repo_id"] (RS-DAE4EA)
        bad_ra_repo = copy.deepcopy(r9)
        bad_ra_repo["retry_assessments"][0]["repo_id"] = "service"
        self.assertIn("import_error", self.import_report("s9", "gateway", sign(bad_ra_repo), code=3))

        out9 = self.import_report("s9", "gateway", r9, code=3)
        self.assertEqual(out9["counts"], {"confirmed_drift": 3})

        # Render markdown with QA runtime observations strictly separated
        qa_obs_path = write(self.root / "qa_obs.json", [
            dict(operation="POST /v1/payments", dependency="ledger-api", observed_attempts=1, source="qa-load-test")
        ])
        md_path = self.root / "r6.md"
        rep = self.cli("report", "--run-id", "s9", "--previous", "s3",
                       "--qa-observations", qa_obs_path, "--markdown", md_path, code=3)
        self.assertEqual(rep["counts"], {"confirmed_drift": 3})
        self.assertEqual(rep["retry_assessments"][0]["proven_bound"], 9)
        self.assertEqual(rep["retry_assessments"][0]["basis"], "static_worst_case_bound")
        self.assertEqual(rep["qa_runtime_observations"]["basis"], "qa_runtime_observation")
        self.assertTrue(rep["qa_runtime_observations"]["separate_from_static_bounds"])
        self.assertEqual(rep["qa_runtime_observations"]["observations"][0]["observed_attempts"], 1)
        md_text = md_path.read_text()
        self.assertIn("## Retry amplification assessments (static worst-case bounds)", md_text)
        self.assertIn("bound=9 / limit=3 attempts_per_request", md_text)
        self.assertIn("basis=static_worst_case_bound", md_text)
        self.assertIn("## QA runtime attempt observations (separate from static bounds)", md_text)
        self.assertIn("basis=qa_runtime_observation", md_text)
        # Missing peers mean s9 vs s3 stays partial / unknown_delta (never falsely resolved)
        self.assertEqual(rep["comparison"]["retry_trends"][0]["status"], "unknown_delta")
        self.assertIn("missing_peer:", rep["comparison"]["retry_trends"][0]["reason"])

        # RS-534C13: reject malformed --qa-observations payloads
        valid_obs = dict(operation="POST /v1/payments", dependency="ledger-api", observed_attempts=1)
        bad_payloads = [
            ("non_list", {"operation": "POST /v1/payments"}),
            ("unknown_key", [valid_obs | {"extra": "boom"}]),
            ("bool_attempts", [valid_obs | {"observed_attempts": True}]),
            ("neg_attempts", [valid_obs | {"observed_attempts": -1}]),
            ("oversized", [valid_obs] * 1001),
        ]
        for label, payload in bad_payloads:
            bad_path = write(self.root / f"qa_bad_{label}.json", payload)
            err = self.cli("report", "--run-id", "s9", "--qa-observations", bad_path, code=2)
            self.assertEqual(err["code"], "invalid_architecture", label)


if __name__ == "__main__":
    unittest.main()
