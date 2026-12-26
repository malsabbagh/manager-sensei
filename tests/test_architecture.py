"""Public R1 exchange and two-real-repository controls, also run against wheels."""
import hashlib
import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "examples/architecture"
HISTORY = runpy.run_path(str(FIX / "repositories.py"))
git, commit = HISTORY["run"], HISTORY["commit"]
MANAGER = os.environ.get("ARCHITECTURE_MANAGER") or os.environ.get("MANAGER_CLI")
REVIEW = os.environ.get("ARCHITECTURE_REVIEW")
AT = "2026-01-01T00:00:00Z"


def sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def fixture(name):
    return json.loads((FIX / (name + ".json")).read_bytes())


def sign(body):
    body.pop("report_digest", None)
    body["report_digest"] = sha(body)
    return body


def write(file, data):
    file.write_text(json.dumps(data))
    return file


class Project(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "project.sqlite"
        self.app = self.root / "app"
        self.peer = self.root / "peer"
        self.clean = commit(self.app, HISTORY["CLEAN"], "clean")
        self.producer = commit(self.peer, {"public/api.txt": b"v2\n"}, "peer")
        self.file = self.root / "manifest.json"
        self.feed = self.root / "events.json"

    def cli(self, action, *args, code=0):
        cmd = [MANAGER] if MANAGER else [sys.executable, "-m", "manager_sensei"]
        db = [] if action == "validate" else ["--db", self.db]
        p = subprocess.run([*cmd, "architecture", action, *db, *args],
                           cwd=self.root if MANAGER else ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(p.returncode, code, (action, args, p.stdout[:1800], p.stderr))
        envelope = json.loads(p.stdout)
        return envelope.get("data", envelope.get("error"))

    def enroll(self, name="clean", *, cadence=None, policy=None):
        b = policy or fixture(name + ".request")["baseline"]
        m = dict(schema="sensei.manager.architecture/1.0", baseline=b, profile="static-v1",
                 locations={r["repo_id"]: r["repo_id"] for r in b["repositories"]}, cadence=cadence or {})
        write(self.file, m)
        self.cli("approve", "--manifest", self.file, "--owner", "Owner", "--authority-ref", "owner:42",
                 "--approved-baseline", sha(b))
        return m

    def freeze(self, name, at=AT, *args, code=0):
        return self.cli("freeze", "--run-id", name, "--at", at, "--full", *args, code=code)["run"]

    def export(self, name, rid="app", kind="request"):
        path = self.root / (name + "-" + rid + "-" + kind)
        self.cli("export", "--run-id", name, "--repo-id", rid, "--kind", kind, "--output", path)
        return path

    def admit(self, name, receipt, rid="app", code=0, expected=None):
        if isinstance(receipt, str):
            path = FIX / (receipt + ".report.json")
            receipt = json.loads(path.read_bytes())
        else:
            path = write(self.root / "receipt.json", receipt)
        return self.cli("import", "--run-id", name, "--repo-id", rid, "--receipt", path,
                        "--report-digest", expected or receipt.get("report_digest", "0"*64), code=code)

    def status(self, name, *args, code=0):
        return self.cli("report", "--run-id", name, *args, code=code)

    def test_owner_revision_and_unresolved_source(self):
        m = self.enroll()
        self.assertFalse(self.cli("due")["due"])
        b = m["baseline"]
        b["rules"][0]["expected"] = "proposal"
        write(self.file, m)
        self.cli("approve", "--manifest", self.file, "--owner", "Owner", "--authority-ref", "new",
                 "--approved-baseline", sha(b), code=2)
        self.cli("approve", "--manifest", self.file, "--owner", "Owner", "--authority-ref", "new",
                 "--approved-baseline", "0"*64, code=2)
        b["rules"] *= 2
        self.cli("validate", "--manifest", write(self.file, m), code=2)
        b["rules"].pop()
        b["revision"] = "r4"
        b["rules"][0]["document"]["sha256"] = "0"*64
        self.enroll(policy=b)
        self.assertEqual(self.freeze("bad", AT, code=3)["gaps"][0]["reason"], "unreadable_adr")
        self.assertFalse(self.status("bad", code=3)["complete"])
        self.app.rename(self.root / "gone")
        self.assertEqual(self.cli("validate", "--manifest", self.file, code=3)["snapshot"], [])

    def test_exact_golden_replay_comparison_and_explicit_approval(self):
        self.enroll()
        self.freeze("clean")
        commit(self.app, {"core/service.py": b"import sdk\n"}, "drift")
        self.assertEqual(json.loads(self.export("clean").read_bytes()), fixture("clean.request"))
        self.assertEqual(self.admit("clean", "clean")["conclusion"], "aligned")
        self.freeze("drift")
        self.admit("drift", "drift")
        self.assertEqual(self.export("drift", kind="report").read_bytes(), (FIX / "drift.report.json").read_bytes())
        md = self.root / "report.md"
        data = self.status("drift", "--previous", "clean", "--markdown", md)
        fid = data["findings"][0]["finding_id"]
        self.assertIn(fid, md.read_text())
        self.assertEqual(data["comparison"]["new"], [fid])
        args = ["--run-id", "drift", "--repo-id", "app", "--role", "code", "--finding", fid,
                "--path", "core/service.py", "--objective", "Remove core SDK dependency"]
        out = self.root / "proposed.json"
        proposal = self.cli("follow-up", *args, "--output", out)
        self.assertIsNone(proposal["approval"])
        self.assertEqual(sha(json.loads(out.read_bytes())["proposal"]), proposal["proposal_sha256"])
        approval = ["--owner", "Owner", "--authority-ref", "explicit-42", "--approve-sha256",
                    proposal["proposal_sha256"]]
        self.cli("follow-up", *args, "--path", "core/service.py", "--output", out, code=2)
        self.cli("follow-up", *args, *approval, "--output", out, code=4)
        self.assertIsNone(json.loads(out.read_bytes())["approval"])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM followup").fetchone()[0], 0)
        self.cli("follow-up", *args, *approval, "--output", self.root / "approved.json")
        commit(self.app, {"core/service.py": None, "core/new.py": b"import sdk\n"}, "rename")
        self.cli("follow-up", *args, *approval, "--output", self.root / "stale.json", code=2)
        self.freeze("renamed")
        self.admit("renamed", "renamed")
        self.assertFalse(self.status("renamed", "--previous", "drift")["comparison"]["resolved"])
        self.enroll("boundary")
        self.freeze("rebaseline")
        delta = self.status("rebaseline", "--previous", "drift", code=3)["comparison"]
        self.assertEqual(delta["status"], "incompatible_baseline_or_profile")
        self.assertEqual(delta["incompatible_fields"], ["baseline_digest"])


    def test_assessed_rule_with_inventory_gap_stays_partial(self):
        b = fixture("boundary.request")["baseline"]
        b["rules"] = b["rules"][:1]
        self.enroll(policy=b)
        commit(self.app, {"core/service.py": b"import sdk\n"}, "drift")
        self.peer.rename(self.root / "missing-peer")
        self.freeze("gap", AT, code=3)
        source = self.export("gap")
        request = json.loads(source.read_bytes())
        if REVIEW:
            native = json.loads(subprocess.check_output([
                REVIEW, "architecture-audit", "--request", source, "--repo", f"app={self.app}",
                "--approved-baseline", sha(b), "--format", "json", "--full"], cwd=self.root))
        else:
            native = fixture("drift.report")
            native.update(request_digest=sha(request), baseline_digest=sha(b), baseline_revision=b["revision"],
                          execution="partial", conclusion="incomplete")
            native["coverage"].insert(0, dict(rule_id="_inventory", repo_id="app", kind="module",
                scope="incomplete_snapshot", status="unknown", reason="incomplete_snapshot", evidence=[]))
            sign(native)
        self.assertEqual({r["rule_id"]: r["status"] for r in native["coverage"]},
                         {"core": "assessed", "_inventory": "unknown"})
        self.assertEqual((native["execution"], native["conclusion"]), ("partial", "incomplete"))
        result = self.admit("gap", native, code=3)
        self.assertEqual(result["repositories"][0]["state"], "partial")
        self.assertEqual(result["assessed"], 1)
        self.assertNotIn("import_error", result)
        self.assertEqual(result["counts"], {"confirmed_drift": 1})
        native.update(execution="completed", conclusion="drift")
        self.assertIn("import_error", self.admit("gap", sign(native), code=3))
        self.assertIsNone(self.cli("ledger")["last_qualified"])

    def test_cache_outside_audited_roots_and_unsupported_git_format(self):
        self.enroll()
        self.freeze("ready")
        self.cli("resume", "--run-id", "ready", "--cache", self.app / "cache",
                 "--review", "missing", code=2)
        self.assertEqual(self.status("ready", code=3)["repositories"][0]["state"], "ready")
        self.assertFalse((self.app / "cache").exists())
        self.app.rename(self.root / "old")
        subprocess.run(["git", "init", "--quiet", "--object-format=sha256", "-b", "main", self.app],
                       check=True)
        subprocess.run(["git", "-C", self.app, "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", "-c",
                        "core.hooksPath=/dev/null", "commit", "--quiet", "--allow-empty", "-m", "empty"],
                       check=True)
        self.assertEqual(self.freeze("unsupported", AT, code=3)["gaps"][0]["reason"],
                         "unsupported_object_format")

    def test_unmatched_scope_requires_an_explicit_gap(self):
        b = fixture("clean.request")["baseline"]
        b["rules"][0]["scope"] = ["absent/*.py"]
        self.enroll(policy=b)
        self.freeze("unmatched")
        source = self.export("unmatched")
        if REVIEW:
            native = json.loads(subprocess.check_output([
                REVIEW, "architecture-audit", "--request", source, "--repo", f"app={self.app}",
                "--approved-baseline", sha(b), "--format", "json", "--full"], cwd=self.root))
        else:
            native = fixture("clean.report")
            native.update(request_digest=sha(json.loads(source.read_bytes())), baseline_digest=sha(b),
                          execution="partial", conclusion="incomplete")
            native["coverage"][0].update(scope="absent/*.py", status="unknown",
                                         reason="unmatched_scope", evidence=[])
            sign(native)
        data = self.admit("unmatched", native, code=3)
        self.assertEqual(data["repositories"][0]["state"], "partial")
        self.assertEqual(data["coverage"][0]["reason"], "unmatched_scope")
        native["coverage"][0].update(status="assessed", reason="",
                                      evidence=fixture("clean.report")["coverage"][0]["evidence"])
        native.update(execution="completed", conclusion="aligned")
        self.assertIn("import_error", self.admit("unmatched", sign(native), code=3))
        self.assertIsNone(self.cli("ledger")["last_qualified"])

    def test_changed_enrollment_and_missing_receipt_digest_are_refused(self):
        self.enroll()
        self.freeze("audit")
        self.admit("audit", "clean")
        with closing(sqlite3.connect(self.db)) as db:
            original = db.execute("SELECT manifest FROM approval").fetchone()[0]
            for key, value in (("locations", {"app": str(self.peer)}), ("cadence", {"calendar": "weekly"})):
                changed = dict(json.loads(original), **{key: value})
                with db:
                    db.execute("UPDATE approval SET manifest=?",
                               (json.dumps(changed, sort_keys=True, separators=(",", ":")).encode(),))
                self.assertEqual(self.cli("due", code=2)["message"], "Changed enrollment manifest.")
                self.status("audit", code=2)
            with db:
                db.execute("UPDATE approval SET manifest=?", (original,))
                db.execute("UPDATE subject SET raw_sha=NULL")
            self.assertEqual(self.status("audit", code=2)["message"], "Corrupt retained receipt.")

    def test_unknown_review_exit_cannot_authorize_retry(self):
        self.enroll()
        self.freeze("unknown")
        tool = self.root / "review"
        count = self.root / "count"
        tool.write_text("#!/bin/sh\nif [ \"$2\" = --help ]; then echo '--request --repo --approved-baseline'; "
                        "exit 0; fi\necho call >> '" + str(count) + "'\nexit 3\n")
        tool.chmod(0o700)
        for _ in range(2):
            data = self.cli("resume", "--run-id", "unknown", "--review", tool, "--retry-incomplete", code=3)
            self.assertEqual(data["gaps"][0]["reason"], "review_exit_3")
        self.assertEqual(count.read_text(), "call\n")
        self.assertTrue(self.admit("unknown", "clean")["complete"])

    def test_offline_discovery_diagnostics(self):
        self.two()
        omitted = self.cli("due", "--at", AT, code=3)
        self.assertEqual([r["reason"] for r in omitted["discovery_gaps"]], ["merge_export_required"] * 2)
        def gaps():
            data = self.cli("due", "--events", self.feed, "--at", AT, code=3)
            return {r["repo_id"]: r["reason"] for r in data["discovery_gaps"]}
        self.assertEqual(set(gaps().values()), {"merge_export_unreadable"})
        write(self.feed, {"schema": "unknown", "repositories": {}})
        self.assertEqual(set(gaps().values()), {"merge_export_malformed"})
        feed = json.loads(self.pages([self.event(1, self.clean)], []).read_bytes())
        del feed["repositories"]["peer"]
        write(self.feed, feed)
        self.assertEqual(gaps(), {"peer": "merge_export_missing_repository"})
        self.assertEqual(self.cli("ledger")["merges"][0]["number"], 1)

    def test_late_native_settlement_preserves_partial_and_new_reservation(self):
        self.enroll("boundary")
        self.freeze("race")
        self.admit("race", "partial", code=3)
        # A stale worker already read the old reservation. Settle once after
        # an intervening import and once after a new attempt took ownership.
        script = """
import sys
from manager_sensei.architecture_adapter import record, settle
from manager_sensei.architecture_store import journal, read_run
db, receipt = sys.argv[1:]
with open(receipt, "rb") as stream:
    raw = stream.read()
settle(db, 'race', 'app', raw, None, reservation=b'{"receipt":"old"}')
"""
        python = Path(MANAGER).with_name("python") if MANAGER else sys.executable
        def stale(extra=""):
            subprocess.run([python, "-c", script + extra, self.db, FIX/"boundary.report.json"],
                           cwd=self.root if MANAGER else ROOT, check=True)
        stale()
        self.assertEqual(self.status("race", code=3)["repositories"][0]["state"], "partial")
        stale("""
with journal(db) as conn:
    record(conn, read_run(conn, 'race'), 'app', 'reserved', {'receipt':'new'})
settle(db, 'race', 'app', raw, None, reservation=b'{"receipt":"old"}')
""")
        self.assertEqual(self.status("race", code=3)["repositories"][0]["state"], "reserved")

    def test_failed_qualification_retains_reservation_for_offline_recovery(self):
        self.enroll()
        self.freeze("fault")
        tool = json.dumps({"receipt": str(FIX / "clean.report.json")}).encode()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE subject SET state='reserved', tool=?", (tool,))
            db.execute("""CREATE TRIGGER fail_qualification BEFORE UPDATE OF qualified ON audit
                       BEGIN SELECT RAISE(ABORT, 'fixture fault'); END""")
        result = self.cli("resume", "--run-id", "fault", "--review", "absent", code=3)
        self.assertEqual(result["repositories"][0]["state"], "reserved")
        self.assertIsNone(self.cli("ledger")["last_qualified"])
        self.assertEqual(result["settlement_errors"], {"app": "settlement_failed"})
        with closing(sqlite3.connect(self.db)) as db, db:
            self.assertEqual(db.execute("SELECT state,reason FROM attempt").fetchall(),
                             [("invalid", "settlement_failed")])
            db.execute("DROP TRIGGER fail_qualification")
        self.assertTrue(self.cli("resume", "--run-id", "fault", "--review", "absent")["complete"])
        self.assertEqual(self.cli("ledger")["last_qualified"], "fault")

    def test_joint_replay_selects_exact_finding_and_unique_paths(self):
        helpers = runpy.run_path(str(ROOT / "tests/qualify_architecture_joint.py"))
        selected, same = helpers["selected_finding"], helpers["same_paths"]
        rows = [{"finding_id": "a"}, {"finding_id": "b"}]
        self.assertEqual(selected(rows, "b"), rows[1])
        for invalid in ([], rows * 2):
            with self.assertRaisesRegex(ValueError, "approved ID"):
                selected(invalid, "a")
        self.assertTrue(same(["a", "b"], ["b", "a"]))
        self.assertFalse(same(["a", "a"], ["a", "a"]))
        self.assertFalse(same(["a"], ["a", "b"]))

    def test_time_replay(self):
        self.enroll("before", cadence={"calendar": "weekly"})
        commit(self.app, {"core/service.py": b"import sdk\n"}, "drift")
        self.freeze("before", "2025-12-31T23:59:59Z")
        first = self.admit("before", "before")
        self.assertEqual(first["counts"], {"approved_exception": 1})
        self.assertEqual(self.cli("due", "--at", AT)["reasons"], ["exception_expiry"])
        self.freeze("expiry")
        self.admit("expiry", "expiry")
        later = self.status("expiry", "--previous", "before")
        self.assertEqual(later["counts"], {"confirmed_drift": 1})
        self.assertFalse(later["comparison"]["resolved"])
        self.assertTrue(later["comparison"]["changed_disposition"])
        self.assertEqual(self.status("before"), first)
        self.assertEqual(self.freeze("before")["evaluated_at"], first["evaluated_at"])

    def test_approval_cannot_reuse_a_different_exception_epoch(self):
        self.enroll("before")
        commit(self.app, {"core/service.py": b"import sdk\n"}, "drift")
        self.freeze("expiry")
        first = self.admit("expiry", "expiry")
        self.assert_epoch_refusal(first, "2025-12-31T23:59:59Z")

    def test_approval_at_exact_expiry_requires_fresh_audit(self):
        b = fixture("before.request")["baseline"]
        b["exceptions"][0]["path"] = "core/other.py"
        self.enroll(policy=b)
        commit(self.app, {"core/service.py": b"import sdk\n"}, "drift")
        at = "2025-12-31T23:59:59Z"
        self.freeze("expiry", at)
        report = fixture("drift.report")
        report.update(evaluated_at=at, baseline_revision=b["revision"], baseline_digest=sha(b),
                      request_digest=sha(json.loads(self.export("expiry").read_bytes())))
        self.assert_epoch_refusal(self.admit("expiry", sign(report)), AT)

    def assert_epoch_refusal(self, first, now):
        args = ["--run-id", "expiry", "--repo-id", "app", "--role", "qa", "--finding",
                first["findings"][0]["finding_id"], "--path", "core/service.py", "--objective", "Verify"]
        proposal = self.cli("follow-up", *args, "--output", self.root / "proposal")
        script = f"""
from manager_sensei import architecture_cli, cli
architecture_cli.instant = lambda: {now!r}
raise SystemExit(cli.main())
"""
        python = Path(MANAGER).with_name("python") if MANAGER else sys.executable
        p = subprocess.run([python, "-c", script, "architecture", "follow-up", "--db", self.db, *args,
                            "--owner", "Owner", "--authority-ref", "decision", "--approve-sha256",
                            proposal["proposal_sha256"], "--output", self.root / "approved"],
                           cwd=self.root if MANAGER else ROOT, capture_output=True, text=True)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("Exception policy changed", json.loads(p.stdout)["error"]["message"])
        self.assertFalse((self.root / "approved").exists())
        self.assertEqual(self.status("expiry"), first)

    def test_missing_peer_stale_tampered_and_unsupported(self):
        self.enroll("boundary")
        self.freeze("partial")
        self.admit("partial", "partial", code=3)
        self.assertIsNone(self.cli("ledger")["last_qualified"])
        self.freeze("wrong")
        for key in ("tree", "blob", "missing", "tamper", "old"):
            bad = fixture("boundary.report")
            if key == "tree":
                bad["snapshot"][1]["tree"] = "a"*40
            elif key == "blob":
                bad["coverage"][1]["evidence"][1]["blob"] = "b"*40
            elif key == "missing":
                bad["coverage"].pop()
            elif key == "old":
                bad = {"version": "0.9.1", "base": "1"*40, "head": "2"*40, "diff_sha256": "0"*64}
            else:
                bad["report_digest"] = "0"*64
            data = self.admit("wrong", bad if key == "tamper" else sign(bad), code=3)
            self.assertIn("import_error", data)
            self.assertEqual(data["conclusion"], "incomplete")
        self.assertEqual(data["import_error"], "unsupported_report")
        data = self.admit("wrong", "boundary", code=3)
        self.assertEqual(data["counts"], {"confirmed_drift": 1})
        self.assertEqual(data["assessed"], 2)
        self.assertIsNone(self.cli("ledger")["last_qualified"])

    def test_interrupted_reservation_held_and_reconciled(self):
        self.enroll()
        self.freeze("lost")
        args = ["--run-id", "lost", "--review"]
        self.assertEqual(self.cli("resume", *args, self.root / "missing", code=3)
                         ["repositories"][0]["state"], "unsupported")
        tool = self.root / "review"
        count = self.root / "count"
        tool.write_text("#!/bin/sh\nif [ \"$2\" = --help ]; then echo '--request --repo --approved-baseline'; "
                        "exit 0; fi\necho attempt >> '" + str(count) + "'\nexit 1\n")
        tool.chmod(0o700)
        for _ in range(2):
            data = self.cli("resume", *args, tool, "--retry-incomplete", code=3)
            self.assertEqual(data["repositories"][0]["state"], "reserved")
        self.admit("lost", "drift", code=3)
        self.admit("lost", "clean")
        self.cli("resume", *args, tool)
        self.assertEqual(count.read_text(), "attempt\n")

    def event(self, n, pin):
        return dict(number=n, state="closed", base="main", merged_at=AT, merge_commit_sha=pin["commit"])

    def pages(self, app, peer):
        def pages(rows):
            return [dict(page=1, more=True, items=rows[:1]), dict(page=2, more=False, items=rows[1:])]
        return write(self.feed, dict(schema="sensei.manager.merges/1.0",
                    repositories={"app": pages(app), "peer": pages(peer)}))

    def two(self):
        b = fixture("boundary.request")["baseline"]
        b["rules"].append(dict(b["rules"][1], repo_id="peer", peer="app", scope=["public/api.txt"],
                               rule_id="reverse", target="api.txt"))
        self.enroll(policy=b, cadence=dict(every=2, since="2025-01-01T00:00:00Z", full="monthly"))

    def test_pagination_month_end_and_concurrent_ticks(self):
        self.two()
        a, b = self.event(1, self.clean), self.event(1, self.producer)
        self.pages([a, a, dict(a, number=2, state="open"), dict(a, number=3, merged_at=None)],
                   [dict(b, base="other")])
        tick = ["--events", self.feed, "--at", AT]
        self.assertEqual(self.cli("due", *tick)["reasons"], ["full"])
        self.pages([a], [b])
        def freeze_one(n):
            return self.cli("freeze", *tick, "--run-id", f"concurrent{n}")["run"]
        with ThreadPoolExecutor(2) as executor:
            first, second = executor.map(freeze_one, range(2))
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["reasons"], ["manual", "full", "threshold"])
        data = json.loads(self.feed.read_bytes())
        data["repositories"]["peer"].pop()
        write(self.feed, data)
        self.assertTrue(self.cli("due", *tick, code=3)["discovery_gaps"])
        self.assertEqual(len(self.cli("ledger")["merges"]), 2)

    def response(self, name, rid, *, partial=False):
        source = self.export(name, rid)
        req = json.loads(source.read_bytes())
        if REVIEW:
            args = [REVIEW, "architecture-audit", "--request", source, "--approved-baseline",
                    req["baseline_digest"], "--repo", f"{rid}={self.root / rid}", "--format", "json"]
            if not partial:
                other = "peer" if rid == "app" else "app"
                args += ["--repo", f"{other}={self.root / other}"]
            return json.loads(subprocess.check_output(args, cwd=self.root))
        # Explicit test double for exact-vector accounting. No production inference.
        body = fixture("boundary.report")
        pins = {p["repo_id"]: p["commit"] for p in req["snapshot"]}
        entries = []
        for line in git(self.root/rid, "ls-tree", "-r", pins[rid]).splitlines():
            meta, path = line.split("\t")
            mode, _, blob = meta.split()
            entries.append([path, mode, blob])
        body.update({k: req[k] for k in ("repo_id", "mode", "evaluated_at", "baseline_digest", "snapshot")})
        body.update(inventory_digest=sha(sorted(entries)), request_digest=sha(req), findings=[],
                    execution="partial" if partial else "completed", conclusion="incomplete" if partial else "aligned")
        boundary = body["coverage"][1]
        if rid == "peer":
            body["coverage"] = [boundary]
            boundary.update(repo_id="peer", scope="public/api.txt", rule_id="reverse")
            boundary["evidence"].reverse()
        for row in body["coverage"]:
            for anchor in row["evidence"]:
                repo = anchor["repo_id"]
                anchor["blob"] = git(self.root/repo, "rev-parse", pins[repo]+":"+anchor["path"])
        if partial:
            boundary.update(evidence=[], status="unknown", reason="missing_peer")
        elif name == "bc":
            f = fixture("boundary.report")["findings"][0]
            f.update(repo_id=rid, scope=boundary["scope"], rule_id=boundary["rule_id"], evidence=boundary["evidence"])
            f["finding_id"] = sha(["demo", rid, f["rule_id"], f["scope"],
                                   [[a["repo_id"], a["path"], 1] for a in f["evidence"]]])
            body.update(findings=[f], conclusion="drift")
        return sign(body)

    def test_late_merge_exact_vector_and_restart(self):
        self.two()
        a = self.event(1, commit(self.app, {"api.txt": b"v2\n"}, "A"))
        self.pages([a], [])
        tick = ["--events", self.feed]
        calendar_run = self.freeze("calendar", AT, *tick)
        self.assertEqual(calendar_run["reasons"], ["manual", "full"])
        b = self.event(1, commit(self.peer, {"public/api.txt": b"v3\n"}, "B"))
        self.pages([a], [b])
        self.assertEqual(len(self.cli("due", "--at", AT, *tick)["eligible"]), 2)
        self.admit("calendar", self.response("calendar", "app"), code=3)
        self.assertEqual(self.admit("calendar", self.response("calendar", "peer"), "peer")["conclusion"], "aligned")
        ledger = self.cli("ledger")
        self.assertEqual([m["covered_by"] for m in ledger["merges"]], ["calendar", None])
        self.assertEqual(ledger["discovery"][1]["head"], b["merge_commit_sha"])
        c = self.event(2, commit(self.app, {"notes.txt": b"C\n"}, "C"))
        self.pages([a, c, c], [b])
        tick += ["--at", "2026-01-02T00:00:00Z"]
        self.assertEqual(self.cli("due", *tick)["reasons"], ["threshold"])
        self.cli("run-if-due", "--run-id", "bc", *tick, "--review", self.root/"absent", code=3)
        self.admit("bc", self.response("bc", "app", partial=True), code=3)
        self.admit("bc", self.response("bc", "peer"), "peer", code=3)
        self.assertEqual([m["covered_by"] for m in self.cli("ledger")["merges"]], ["calendar", None, None])
        if REVIEW:
            self.cli("resume", "--run-id", "bc", "--review", REVIEW, "--retry-incomplete")
        else:
            req_path = self.root/"bc-app-request"
            req_path.rename(self.root/"saved-request")
            self.admit("bc", self.response("bc", "app"))
        after = self.status("bc", "--previous", "calendar")
        self.assertEqual(after["conclusion"], "drift")
        self.assertEqual(len(after["comparison"]["new"]), 2)
        self.assertEqual([m["covered_by"] for m in self.cli("ledger")["merges"]], ["calendar", "bc", "bc"])
        self.assertFalse(self.cli("due", *tick)["due"])
        self.cli("run-if-due", "--run-id", "bc", *tick, "--review", self.root/"absent")
        self.assertFalse(self.cli("run-if-due", "--run-id", "duplicate", *tick)["due"])
        later = self.cli("due", "--at", "2026-01-31T00:00:00Z", "--events", self.feed)
        self.assertEqual(later["reasons"], ["full"])
        self.assertEqual(later["last_full"], "calendar")
        self.assertEqual(later["last_qualified"], "bc")


    def test_invalid_exception_and_time_binding(self):
        policy = fixture("before.request")["baseline"]
        m = self.enroll(policy=policy)
        for k, bad in (("expires_at", None), ("path", "elsewhere.py"), ("path", "core/*.py"), ("owner", ""),
                       ("expires_at", "2026-01-01T00:00:00+04:00"), ("rule_id", "retired")):
            ex = policy["exceptions"][0]
            original = ex[k]
            ex[k] = bad
            self.cli("validate", "--manifest", write(self.file, m), code=2)
            ex[k] = original
        commit(self.app, {"core/service.py": b"import sdk\n"}, "drift")
        for run, at in (("expiry", AT), ("later", "2026-01-01T00:00:01Z")):
            self.freeze(run, at)
            request = json.loads(self.export(run).read_bytes())
            right = fixture("expiry.report")
            right.update(evaluated_at=at, request_digest=sha(request))
            if run == "expiry":
                self.assertEqual(sign(right), fixture("expiry.report"))
            wrong = fixture("before.report")
            wrong.update(evaluated_at=at, request_digest=sha(request))
            rejected = self.admit(run, sign(wrong), code=3)
            self.assertIn("import_error", rejected)
            self.assertEqual(rejected["repositories"][0]["state"], "invalid")
            admitted = self.admit(run, sign(right))
            self.assertEqual(admitted["repositories"][0]["state"], "complete")
            self.assertEqual(admitted["counts"], {"confirmed_drift": 1})


    def test_gh_pagination_wake_and_unavailable_api(self):
        b = fixture("clean.request")["baseline"]
        self.enroll(policy=b, cadence=dict(every=2, since="2025-01-01T00:00:00Z", github={"app":"team/demo"}))
        event = self.event(42, self.clean)
        other = dict(event, number=43)
        # Exercise the real adapter across process boundaries, with a local
        # read-only gh stand-in returning already projected GitHub pages.
        tool = self.root / "gh"
        tool.write_text("#!/bin/sh\n" +
            "test -z \"$GIT_PREFIX\" && test -z \"$PYTHONUNBUFFERED\" || exit 1\n" +
            "test \"$1\" = api && test \"$3\" = --jq || exit 1\n" +
            "case \"$2\" in\n" +
            "  repos/team/demo/pulls*page=1) echo '" + json.dumps([event]*100) + "';;\n" +
            "  repos/team/demo/pulls*page=2) echo '" + json.dumps([other]) + "';;\n" +
            "  *) exit 1;;\nesac\n")
        tool.chmod(0o700)
        with patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                                     "GIT_PREFIX": "unrelated", "PYTHONUNBUFFERED": "0"}):
            self.assertEqual(self.cli("due", "--at", AT)["reasons"], ["threshold"])
            tool.write_text("#!/bin/sh\nexit 1\n")
            held = self.cli("due", "--at", AT, code=3)
            self.assertEqual(held["discovery_gaps"][0]["reason"], "merge_discovery_incomplete")
            self.assertEqual(len(held["merges"]), 2)

    def test_threshold_plus_one_and_history_rewrite(self):
        self.two()
        a = self.event(1, self.clean)
        b = self.event(2, commit(self.app, {"doc": b"b"}, "second"))
        c = self.event(3, commit(self.app, {"doc": b"c"}, "third"))
        self.pages([a, b, c], [])
        args = ["--at", AT, "--events", self.feed]
        tick = self.cli("due", *args)
        self.assertEqual(tick["reasons"].count("threshold"), 1)
        self.assertEqual(len(tick["eligible"]), 3)
        # A disposable enrolled branch is rewound to an earlier known commit.
        git(self.app, "update-ref", "refs/heads/main", self.clean["commit"])
        tick = self.cli("due", *args, code=3)
        self.assertIn("history_reconciliation", tick["reasons"])
        self.assertEqual(tick["mode"], "full")
        self.assertEqual(len(tick["eligible"]), 1)
        self.assertFalse(any(row["covered_by"] for row in tick["merges"]))

    def test_no_policy_no_start_and_canonical_manifest_order(self):
        self.cli("freeze", "--run-id", "empty", code=2)
        b = fixture("boundary.request")["baseline"]
        b["repositories"].reverse()
        self.enroll(policy=b)
        pins = self.freeze("order")["snapshot"]
        self.assertEqual([p["repo_id"] for p in pins], ["app", "peer"])
        self.assertEqual(json.loads(self.export("order").read_bytes())["baseline_digest"], sha(b))


if __name__ == "__main__":
    unittest.main()
