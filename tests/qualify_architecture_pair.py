"""Installed R1 qualification, including the full standalone control set."""
import json

import test_architecture as controls
from test_architecture import AT, REVIEW, commit


class InstalledArchitecture(controls.Project):
    @classmethod
    def setUpClass(cls):
        if not controls.MANAGER or not REVIEW:
            raise RuntimeError("Set ARCHITECTURE_MANAGER and ARCHITECTURE_REVIEW to installed executables.")

    def test_native_full_clean_drift_recovery_and_resolution(self):
        self.two()
        self.pages([], [])
        commit(self.app, {"api.txt": b"v2\n"}, "match")
        def audit(name, day, *flags):
            return self.cli("run-if-due", "--run-id", name, "--at", day, "--events", self.feed,
                            "--review", REVIEW, "--cache", self.root / "cache", *flags)
        initial = audit("first", AT)
        self.assertEqual(initial["conclusion"], "aligned")
        self.assertEqual(initial["assessed"], 3)
        self.assertTrue(all(r["producer"]["execution_sha256"] for r in initial["repositories"]))
        commit(self.peer, {"public/api.txt": b"v3\n"}, "change contract")
        second = audit("broken", "2026-01-02T00:00:00Z", "--manual")
        self.assertEqual(second["counts"], {"confirmed_drift": 2})
        self.assertEqual(len(self.status("broken", "--previous", "first")["comparison"]["new"]), 2)
        self.freeze("missing", "2026-01-03T00:00:00Z", "--events", self.feed)
        moved = self.root / "unavailable"
        self.peer.rename(moved)
        partial = self.cli("resume", "--run-id", "missing", "--review", REVIEW, code=3)
        self.assertFalse(partial["complete"])
        self.assertFalse(self.status("missing", "--previous", "broken", code=3)["comparison"]["resolved"])
        moved.rename(self.peer)
        self.cli("resume", "--run-id", "missing", "--review", REVIEW, "--retry-incomplete")
        self.assertEqual(len(self.status("missing", "--previous", "broken")["comparison"]["persistent"]), 2)
        commit(self.app, {"api.txt": b"v3\n"}, "restore match")
        self.assertEqual(audit("fixed", "2026-01-04T00:00:00Z", "--manual")["conclusion"], "aligned")
        self.assertEqual(len(self.status("fixed", "--previous", "broken")["comparison"]["resolved"]), 2)
        self.assertEqual(audit("sweep", "2026-02-02T00:00:00Z")["mode"], "full")
        self.assertEqual(self.cli("ledger")["last_full"], "sweep")

    def test_native_same_tree_exception_reuse_and_replay(self):
        self.enroll("before", cadence={"calendar": "weekly"})
        commit(self.app, {"core/service.py": b"import sdk\n"}, "drift")
        def audit(name, t):
            return self.cli("run-if-due", "--run-id", name, "--at", t,
                            "--review", REVIEW, "--cache", self.root/"r4")
        before = audit("before", "2025-12-31T23:59:59Z")
        expiry = audit("expiry", AT)
        self.assertEqual(before["counts"], {"approved_exception": 1})
        self.assertEqual(expiry["counts"], {"confirmed_drift": 1})
        self.assertEqual(audit("before", AT), before)
        executions = [json.loads(p.read_bytes()) for p in self.root.glob("*.runs/*/execution.json")]
        self.assertEqual(len(executions), 2)
        at_expiry = next(e for e in executions if e["evaluated_at"] == AT)
        self.assertTrue(at_expiry["work"][0]["reused"])
        self.assertEqual(at_expiry["provider_calls"], 0)
