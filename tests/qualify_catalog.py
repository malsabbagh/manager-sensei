"""Offline contract checks against pinned public fixtures and installed CLIs."""
import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from jsonschema import Draft202012Validator

from code_handoff_example import assess
from protocol_examples import (
    code_examples, compare, followup_operation, gate_projection,
    native_effect, qa_example, qa_observation,
)
import qualify_transfer
import test_pilot
from test_native import CLI, QAIndexFixture, pilot, save
from manager_sensei import qa_adapter, review_adapter
from manager_sensei.core import Refusal, build_plan, canonical, parse, sha, validate_candidate, validate_receipt
from manager_sensei.native import Evidence, digest, executable, invoke, read
from manager_sensei.review_install import LOCK_SHA256, PAYLOAD_SHA256, WHEEL_SHA256, qualify_installation
from manager_sensei.typed_review import wire


ROOT = Path(__file__).resolve().parents[1]
PROJECTION_LOCK_SHA256 = "62f8dee0bc4ab3c5f0565fc3f855f2ef9930ff7f723892ee9b2325ad369bce24"
CATALOG_SHA256 = "b28b8686af4e6a72ea0c2da32138b6dd5d49cd02c162f0cca478598816bd7f2a"
# The four-wheel pilot verifies this producer separately from fixture digests.
PILOT_QA_REVISION = "8e81258c45ecf58872321c43bb0cb746b710c0c6"
# QA's archived text diff uses seven-character blob IDs in its index line.
INVOICE_DIFF_SHA256 = "2cbc294b1510b23eb24c2486a2b7e363e09bb1104521547288141327ca650b16"


def pinned(path, expected):
    raw = read(path)
    if digest(raw) != expected:
        raise Refusal("catalog_mismatch", f"Unexpected bytes for {path.name}.", 3)
    return raw


def clean_subject(candidate, source):
    target = validate_candidate(candidate, source)
    for key in ("base_commit", "commit", "tree"):
        if not re.fullmatch("[0-9a-f]{40}", target[key]):
            raise Refusal("catalog_mismatch", f"The catalog requires a 40-hex {key}.", 3)
    if target["dirty"]:
        raise Refusal("catalog_mismatch", "The catalog rejects a dirty subject.", 3)
    if target["untracked_sha256"] != sha([]):
        raise Refusal("catalog_mismatch", "The catalog requires an empty untracked_sha256 inventory.", 3)
    return target


def projection_schema():
    lock = parse(pinned(ROOT / "examples/protocol-v1/projection-lock.json", PROJECTION_LOCK_SHA256))
    schema = parse(pinned(ROOT / "schemas/protocol-v1.schema.json", lock["schema_sha256"]))
    Draft202012Validator.check_schema(schema)
    return lock, Draft202012Validator(schema)


def invoice_reference(root):
    # Run the receipt reader without site packages or the catalog's imports.
    reader = ROOT / "tests/read_invoice.py"
    return json.loads(subprocess.check_output([sys.executable, "-I", "-S", reader, root], timeout=30))


def invoice_summary(receipt, verdict, candidate_pin, receipt_pin):
    return {"candidate_file_sha256": candidate_pin, "candidate_normalized_sha256": sha(receipt["candidate"]),
            "receipt_sha256": receipt_pin, "verdict": verdict,
            "criteria": sorted([key, value] for key, value in receipt["criteria"].items())}


class InstalledObservation(CLI):
    """CLI.setUp gives each test a temporary root, journal path and environment.

    CLI.make_product creates the repo and baseline with CLI.observation_log.
    """
    # Required fields at events[].payload.receipt for these v1 commands.
    COMMON = {"schema", "command_id", "workflow_id", "task_id", "task_revision", "attempt_id",
              "handoff_operation_id", "request_sha256", "handoff_sha256"}
    RETAINED = {
        "native_submit.v1": COMMON | {"acknowledgement", "behavior_digest", "handoff_revision"},
        "native_followup.v1": COMMON | {"submission_id", "action", "outcome", "component", "native_run_id",
                                       "effects", "receipt_sha256", "unresolved", "cancellation_confirmed"},
    }

    def retained_command(self, history, kind, acknowledgment):
        event, = [e for e in history if e["kind"] == kind]
        self.assertLessEqual({"kind", "receipt"}, event["payload"].keys(), kind)
        self.assertEqual(event["payload"]["kind"], kind)
        saved = event["payload"]["receipt"]
        self.assertLessEqual(self.RETAINED[kind], saved.keys(), kind)
        self.assertLessEqual(self.RETAINED[kind] | {"revision"}, acknowledgment.keys(), kind)
        self.assertEqual(event["operation_id"], saved["command_id"])
        self.assertEqual(event["seq"], acknowledgment["revision"])
        for key in sorted(self.RETAINED[kind]):
            self.assertEqual(canonical(saved[key]), canonical(acknowledgment[key]), (kind, key))
        return saved

    def journal_projection(self, submission, followup, receipt):
        # Only the two stored commands, current receipt and journal are available here.
        self.assertEqual(followup["submission_id"], submission["command_id"])
        self.assertEqual(followup["handoff_operation_id"], submission["handoff_operation_id"])
        settings = self.root / "journal-settings.json"
        self.cli("export-artifact", "--sha256", submission["request_sha256"], "--output", settings)
        return canonical(qa_observation(followup, receipt, settings.read_bytes()))

    def test_installed_observe_projection_matches_retained_qa_receipt(self):
        _, validator = projection_schema()
        self.manager = [executable("manager-sensei")["path"]]
        self.env.pop("PYTHONPATH", None)
        self.make_product()
        plan = pilot(str(self.repo), self.base)
        self.init(plan)
        task_revision = 1
        request = self.root / "baseline-settings.json"
        save(request, self.freeze_qa("baseline", workflow_id=plan["workflow_id"]))
        original = request.read_bytes()
        self.assertTrue(original.endswith(b"\n"))
        # Fix the expected projection before submitting the QA settings.
        subject = {"workflow_id": plan["workflow_id"], "task_id": "qualify",
                   "task_revision": task_revision, "role": "qa"}
        expected = {"schema": "sensei.operation/1.0", "command": "observe", "command_id": "inspect-1",
                    "subject": subject, "handoff_operation_id": "baseline-once",
                    "request_sha256": digest(original), "component_run_ref": None, "effects": "confirmed"}
        submitted = self.cli("submit", "--task-id", "qualify", "--task-revision", task_revision,
                             "--command-id", "submit-baseline", "--handoff-operation-id", "baseline-once",
                             "--expected-revision", 1, "--input", request)["data"]
        request.unlink()
        before = self.cli("status")["data"]
        baseline = self.task(before, "qualify")
        self.assertEqual(before["workflow_id"], plan["workflow_id"])
        self.assertEqual((baseline["role"], baseline["state"]), ("qa", "passed"))
        self.assertEqual(baseline["receipt"]["effects"], "confirmed")
        operation = baseline["native_operation"]
        self.assertEqual(baseline["attempts"], 1)
        self.assertEqual(operation["attempt_id"], "qualify.1")
        self.assertEqual(operation["operation_id"], "baseline-once")
        self.assertEqual((self.repo / self.observation_log).read_text(), "-1\n")

        args = ("handoff", "--action", "observe", "--command-id", "inspect-1", "--submission-id", "submit-baseline",
                "--handoff-operation-id", "baseline-once", "--expected-revision", before["revision"])
        observed = self.cli(*args)["data"]
        self.assertEqual(observed["revision"], before["revision"] + 1)

        # Withhold every staged input and the native bundle before any replay.
        offline = self.root / "offline"
        offline.mkdir()
        runs = self.db.with_name(self.db.name + ".runs")
        self.assertTrue(Path(baseline["receipt"]["component_run_ref"]).is_relative_to(runs))
        for path in (self.repo, self.root / "workflow.json", self.root / "baseline", runs):
            path.rename(offline / path.name)
        history = self.cli("events")["data"]["events"]
        handoff, = [e for e in history if e["operation_id"] == "baseline-once"]
        self.assertEqual(handoff["kind"], "dispatch.v1")
        submission = self.retained_command(history, "native_submit.v1", submitted)
        followup = self.retained_command(history, "native_followup.v1", observed)
        after = self.cli("status")["data"]
        self.assertEqual(after, before | {"revision": observed["revision"]})
        self.assertEqual(after["handoffs_used"], 1)
        task = self.task(after, "qualify")
        receipt = task["receipt"]
        self.assertFalse(Path(receipt["component_run_ref"]).exists())

        self.assertEqual(submission["schema"], "sensei.manager.submission/1.0")
        self.assertEqual(submission["acknowledgement"], "reserved")
        self.assertEqual(submission["handoff_revision"], handoff["seq"])
        self.assertEqual(submitted["revision"], handoff["seq"] + 1)
        self.assertEqual(submission["behavior_digest"], before["behavior_digest"])
        self.assertEqual(submission["command_id"], "submit-baseline")
        self.assertEqual(submission["workflow_id"], plan["workflow_id"])
        self.assertEqual(submission["task_id"], "qualify")
        self.assertEqual(submission["task_revision"], task_revision)
        self.assertEqual(submission["attempt_id"], operation["attempt_id"])
        self.assertEqual(submission["handoff_operation_id"], operation["operation_id"])
        self.assertRegex(submission["handoff_sha256"], r"\A[0-9a-f]{64}\Z")
        self.assertEqual(submitted["request_sha256"], digest(original))
        self.assertEqual(observed["request_sha256"], digest(original))
        self.assertEqual(observed["handoff_sha256"], submitted["handoff_sha256"])

        self.assertEqual(followup["workflow_id"], plan["workflow_id"])
        self.assertEqual(followup["task_id"], "qualify")
        self.assertEqual(followup["task_revision"], task_revision)
        self.assertEqual(followup["command_id"], "inspect-1")
        self.assertIs(followup["cancellation_confirmed"], False)
        self.assertEqual(followup["attempt_id"], operation["attempt_id"])
        raw = self.journal_projection(submission, followup, receipt)
        projected = parse(raw)
        validator.validate(projected)
        self.assertEqual(projected["subject"], subject)
        self.assertEqual(projected["component_run_ref"], followup["native_run_id"])
        self.assertEqual(projected["effects"], receipt["effects"])
        self.assertEqual(projected["handoff_operation_id"], receipt["handoff_operation_id"])
        self.assertEqual(raw, canonical(expected))
        # The projected reference must independently recover the original file.
        restored = self.root / "restored.json"
        self.cli("export-artifact", "--sha256", projected["request_sha256"], "--output", restored)
        self.assertEqual(restored.read_bytes(), original)
        self.assertEqual(self.cli(*args)["data"], observed)
        self.assertEqual(self.cli("status")["data"], after)
        self.assertEqual(self.cli("events")["data"]["events"], history)
        self.assertEqual((offline / self.repo.name / self.observation_log).read_text(), "-1\n")


class InstalledMixedInvoice(CLI):
    """Replay the two-check QA #16 invoice using only the installed CLIs."""

    def assert_code_candidate(self, root, subject, candidate):
        # No Code run produced the checkout. Only the QA candidate exists at this point.
        code = executable("code-sensei")["path"]
        reply = parse(self.call([code, "--state-dir", root / "code-state", "candidate-receipt",
                                 "--repository", self.repo, "--candidate", subject, "--json"], expected=3))
        self.assertEqual((reply["kind"], reply["schema_version"], reply["command"]),
                         ("command_result", "1.0", "candidate-receipt"))
        self.assertIs(reply["ok"], True)
        self.assertEqual((reply["disposition"], reply["state"], reply["errors"]), ("observed", "blocked", []))
        data = reply["data"]
        self.assertEqual((data["state"], data["reason_codes"]), ("blocked", ["implementation_run_not_observed"]))
        self.assertIsNone(reply["run_id"])
        self.assertIsNone(data["run_id"])
        self.assertIsNone(data["implementation"])
        self.assertEqual(data["local_review"]["status"], "not_observed")
        self.assertIs(data["independently_accepted"], False)
        self.assertEqual(data["native_app_approval"], "not_observed")
        self.assertEqual(canonical(data["candidate"]), canonical(candidate))
        payload = canonical({key: value for key, value in data.items() if key != "receipt"})
        self.assertEqual((data["receipt"]["sha256"], data["receipt"]["bytes"]), (digest(payload), len(payload)))

    def freeze_invoice(self, root, incomplete, *, timeout_index=None):
        self.repo = root / "product"
        self.repo.mkdir()
        source = Path(os.environ["QA_SENSEI_FIXTURE_SOURCE"]).resolve()
        inputs = parse(pinned(ROOT / "examples/protocol-v1/catalog.json", CATALOG_SHA256))["inputs"]["qa"]
        vectors = "fixtures/manager-m1/v1/vectors.json"
        self.qa_mapping = parse(pinned(source / vectors, inputs[vectors]))["proposed_result"]
        for name in (".gitignore", "cart.json", "invoice.py", "wait_for_interrupt.py"):
            path = "fixtures/invoice-v1/product/" + name
            (self.repo / name).write_bytes(pinned(source / path, inputs[path]))
        # QA #16 uses the product checker with structured diagnostics.
        checker = pinned(source / "fixtures/invoice-v1/product/check_invoice.py",
                         "3ae024c43288aa1519c24578d3eb82a88d15cdbe4e05718abd42b841e97f1a1f")
        (self.repo / "check_invoice.py").write_bytes(checker)
        # Only the new cart checker comes from QA #16. The installed build stays at 8e81258c.
        fixture = os.environ.get("QA_INVOICE_FIXTURE_SOURCE")
        self.assertTrue(fixture, "Set QA_INVOICE_FIXTURE_SOURCE to the QA #16 checkout. See docs/native-catalog.md.")
        fixture = Path(fixture).resolve()
        self.assertEqual(self.call(["git", "-C", fixture, "rev-parse", "HEAD"]).decode().strip(),
                         "a8d961cbe2cfd7d5b235b0330f6d197bcce1b952")
        cart = pinned(fixture / "fixtures/invoice-v1/check_cart.py",
                      "edba6af50543d35585d94f757418ad8b210682923c890b6f8460eca2d882df9c")
        (self.repo / "check_cart.py").write_bytes(cart)
        if incomplete:
            # As in QA's test_verified_incomplete_export_is_not_a_behavioral_pass,
            # the product exits 5. Its unmodified checker reports a blocked observation.
            (self.repo / "invoice.py").write_bytes(b"raise SystemExit(5)\n")
        self.env.update(GIT_AUTHOR_DATE="2025-01-01T00:00:00Z", GIT_COMMITTER_DATE="2025-01-01T00:00:00Z",
                        GIT_AUTHOR_NAME="QA Fixture", GIT_COMMITTER_NAME="QA Fixture",
                        GIT_AUTHOR_EMAIL="qa@example.invalid", GIT_COMMITTER_EMAIL="qa@example.invalid")
        self.git("init", "--object-format=sha1", "-q")
        self.git("add", ".")
        self.git("commit", "-qm", "Baseline invoice and independent cart check")
        base = self.git("rev-parse", "HEAD")
        expected_commit = ("bef86cafc759f2c9b4e328d9fd648f7952525671" if incomplete
                           else "0751da2014166d606a275086a7a53b29440267a8")
        self.assertEqual(base, expected_commit)
        checks = [{"id": "invoice-total", "required": True, "argv": [sys.executable, "check_invoice.py"],
                   "expected": {"printed_total_cents": 725, "stored_total_cents": 725,
                                "preserved_previous_invoices": True, "invoices_added": 1},
                   "fixtures": ["check_invoice.py", "cart.json"], "timeout_seconds": 10},
                  {"id": "cart-total", "required": True, "argv": [sys.executable, "check_cart.py"],
                   "expected": {"cart_cents": 725}, "fixtures": ["check_cart.py", "cart.json"], "timeout_seconds": 10}]
        fixtures = {"check_invoice.py": digest(checker), "cart.json": inputs["fixtures/invoice-v1/product/cart.json"]}
        if timeout_index is None:
            fixtures["check_cart.py"] = digest(cart)
        else:
            checks.pop()  # Replace the cart check with the pinned waiting product.
            checks.insert(timeout_index, {"id": "wait-check", "required": True,
                          "argv": [sys.executable, "wait_for_interrupt.py"], "expected": {"ready": True},
                          "fixtures": ["wait_for_interrupt.py"], "timeout_seconds": 1})
            fixtures["wait_for_interrupt.py"] = inputs["fixtures/invoice-v1/product/wait_for_interrupt.py"]
        spec = {"version": 1, "workflow_id": "cart-pilot", "repository": str(self.repo),
                "candidate_commit": base, "checks": checks}
        plan, subject = root / "plan.json", root / "candidate.json"
        frozen = parse(self.call(["qa-sensei", "plan", "--spec", save(root / "spec.json", spec), "--out", plan]))
        plan_sha = frozen["plan_sha256"]
        reviewed = parse(pinned(plan, plan_sha))
        self.assertEqual(reviewed["spec"], spec)
        manifest = {item["path"]: item["sha256"] for item in reviewed["candidate"]["manifest"]}
        self.assertEqual(manifest["invoice.py"], digest(b"raise SystemExit(5)\n") if incomplete
                         else inputs["fixtures/invoice-v1/product/invoice.py"])
        identity = parse(self.call(["qa-sensei", "candidate", "--plan", plan, "--base-commit", base, "--out", subject]))
        candidate = parse(pinned(subject, identity["sha256"]))
        self.assertEqual(canonical(candidate), canonical(identity["candidate"]))
        self.assertEqual((candidate["commit"], candidate["tree"]), (base, self.git("rev-parse", "HEAD^{tree}")))
        # Only the declared checker inputs contribute to this digest. The product varies above.
        self.assertEqual(candidate["fixture_sha256"], sha(fixtures))
        self.assert_code_candidate(root, subject, candidate)
        self.assertEqual(digest(subject.read_bytes()), identity["sha256"])
        bundle = root / "bundle"
        self.call(["qa-sensei", "run", "--plan", plan, "--plan-sha256", plan_sha, "--out", bundle])
        raw = self.call(["qa-sensei", "export", "--bundle", bundle, "--candidate", subject,
                         "--task-id", "qa", "--suite", "invoice-total"])
        return candidate, identity["sha256"], plan_sha, raw

    def invoice_workflow(self, candidate, *, cart_only=False, wait=False):
        template = pilot(str(self.repo), candidate["base_commit"])
        behavior = {"goal": "Check invoice and cart totals.", "examples": ["The cart totals 725 cents."],
                    "acceptance": {"invoice-total": "Print and store 725 cents.", "cart-total": "Compute 725 cents.",
                                   "continuity": "Resume once."},
                    "non_goals": ["Publication and delivery."], "decision_owner": "fixture owner"}
        if cart_only:
            behavior["goal"] = "Check the cart total."
            del behavior["acceptance"]["invoice-total"]
        elif wait:
            behavior["goal"] = "Check the invoice and wait for readiness."
            del behavior["acceptance"]["cart-total"]
            behavior["acceptance"]["wait-check"] = "Report readiness before the deadline."
        plan = build_plan({"schema": "sensei.manager.request/1.0", "workflow_id": "cart-pilot", "behavior": behavior,
                           "source": template["source"], "limits": template["limits"], "routes": template["routes"],
                           "write_paths": []}, native=True)
        # Preserve the original baseline export's task ID without changing any stage dependencies.
        labels = {"qualify": "qa", "qa": "verify"}
        for task in plan["tasks"]:
            task["task_id"] = labels.get(task["task_id"], task["task_id"])
            task["dependencies"] = [labels.get(key, key) for key in task["dependencies"]]
        return plan

    def verify_invoice(self, verdict, state, effects, *, cart_only=False, timeout_index=None, expected_verdict="passed"):
        self.manager = [executable("manager-sensei")["path"]]
        self.env.pop("PYTHONPATH", None)
        waiting = timeout_index is not None
        expected = ({"invoice-total": "failed", "wait-check": "blocked"} if waiting
                    else {"invoice-total": state, "cart-total": "passed"})
        task_outcomes = {"cart-total": "passed"} if cart_only else expected
        with tempfile.TemporaryDirectory(dir=self.root) as transfer:
            bundle, export = Path(transfer) / "bundle", Path(transfer) / "export.json"
            with tempfile.TemporaryDirectory(dir=self.root) as producer:
                root = Path(producer)
                candidate, candidate_pin, plan_sha, raw = self.freeze_invoice(
                    root, verdict == "incomplete", timeout_index=timeout_index)
                native = parse(raw)
                self.assertEqual((native["execution_status"], native["verdict"]), ("completed", verdict))
                self.assertCountEqual([(c["id"], c["execution"], c["outcome"]) for c in native["checks"]],
                                      [(key, "completed", value) for key, value in expected.items()])
                self.assertEqual(native["candidate"], candidate)
                observed = {c["id"]: c["observed"] for c in native["checks"]}
                receipt = parse(pinned(root / "bundle/receipt.json", native["native_receipt"]["sha256"]))
                if waiting:
                    wait = receipt["checks"][timeout_index]
                    self.assertEqual((wait["id"], wait["status"], wait["reason"]), ("wait-check", "blocked", "timeout"))
                    self.assertIs(wait["timeout"], True)
                    self.assertTrue((self.repo / ".qa-waiting").exists())
                else:
                    self.assertEqual(observed["cart-total"], {"cart_cents": 725})
                reference = invoice_reference(root)
                self.assertEqual(reference["criteria"], sorted([k, v] for k, v in expected.items()))
                invoice, = [c for c in receipt["checks"] if c["id"] == "invoice-total"]
                self.assertEqual(invoice["exit_code"], 0)
                self.assertEqual(invoice["observed"], observed["invoice-total"])
                if verdict == "incomplete":
                    self.assertEqual((invoice["reported_status"], invoice["status"], invoice["reason"]),
                                     ("blocked", "blocked", "reported_blocked"))
                    self.assertEqual(invoice["observed"], {"diagnostic": "invoice command exited 5"})
                    self.assertEqual(invoice["effects"], [])
                    self.assertFalse((self.repo / ".invoices.jsonl").exists())
                else:
                    self.assertEqual((invoice["reported_status"], invoice["status"], invoice["reason"]),
                                     ("passed", "failed", "expected_mismatch"))
                    self.assertEqual(invoice["expected"]["printed_total_cents"], 725)
                    self.assertEqual(observed["invoice-total"]["printed_total_cents"], 325)
                    self.assertEqual(observed["invoice-total"]["stored_total_cents"], 325)
                    self.assertEqual(len((self.repo / ".invoices.jsonl").read_bytes().splitlines()), 1)
                originals = {p.relative_to(root / "bundle"): p.read_bytes()
                             for p in (root / "bundle").rglob("*") if p.is_file()}
                pins = {"bundle/" + path.as_posix(): digest(data) for path, data in originals.items()}
                pins["export.json"] = digest(raw)
                shutil.copytree(root / "bundle", bundle)
                export.write_bytes(raw)

            self.assertFalse(root.exists())
            workflow = self.invoice_workflow(candidate, cart_only=cart_only, wait=waiting)
            self.init(workflow)
            settings = {"suite": "invoice-total", "expected_verdict": expected_verdict, "plan_sha256": plan_sha,
                        "bundle": str(bundle), "export": str(export), "export_sha256": pins["export.json"]}
            report = self.dispatch("qa", settings)["data"]
            task = self.task(report, "qa")
            receipt = task["receipt"]
            self.assertEqual((task["state"], receipt["state"], receipt["effects"]), (state, state, effects))
            self.assertEqual(receipt["criteria"], task_outcomes)
            self.assertEqual((task["attempts"], report["handoffs_used"], report["complete"]), (1, 1, False))
            history = self.cli("events")["data"]
            before = self.cli("gate", "--decision", expected=3)["data"]
            # An unresolved observation needs the original transfer for reconciliation.
            if state == "blocked":
                self.assertEqual(receipt["obligations"], ["resolve QA evidence or effects"])
                self.assertEqual(self.cli("resume")["data"], report)

        # Leave just the closed journal for the new Manager processes.
        shutil.rmtree(self.db.with_name(self.db.name + ".runs"))
        (self.root / "workflow.json").unlink()
        (self.root / "settings.json").unlink()
        self.assertEqual(list(self.root.iterdir()), [self.db])
        if state == "failed":
            self.assertEqual(self.cli("resume")["data"], report)
        retained = self.cli("report")["data"]
        self.assertEqual(retained, report)
        retained_receipt = self.task(retained, "qa")["receipt"]
        task_reference = [row for row in reference["criteria"] if row[0] in task_outcomes]
        self.assertEqual(reference | {"criteria": task_reference},
                         invoice_summary(retained_receipt, native["verdict"], candidate_pin, pins["bundle/receipt.json"]))
        self.assertEqual(self.cli("gate", expected=3)["data"], report)
        decision = self.cli("gate", "--decision", expected=3)["data"]
        self.assertEqual(before | {"evaluated_at": decision["evaluated_at"]}, decision)
        row = self.task(decision, "qa")
        self.assertEqual((row["state"], row["outcomes"], row["effects"]), (state, task_outcomes, effects))
        failure = verdict == "failed" and expected_verdict == "passed"
        self.assertIs(row["verified_failure"], failure)
        self.assertEqual(decision["decision"], "failed" if failure else "needs_decision")
        self.assertEqual(row["receipt_sha256"], sha(retained_receipt))
        self.assertEqual(row["obligation_sha256"], [sha(item) for item in retained_receipt["obligations"]])
        self.assertEqual(retained_receipt["handoff_operation_id"], "op-qa")
        self.assertEqual([(op["task_id"], op["operation_id"]) for op in decision["unresolved_operations"]],
                         [] if state == "failed" else [("qa", "op-qa")])
        self.assertIs(decision["delivery_authorized"], False)
        # Plan, receipt, two stdout logs and one shared empty stderr log.
        rebuilt = self.assert_journal_qa("qa", settings, candidate, raw, entry_count=5, task_state=state, verdict=verdict)
        recovered = {p.relative_to(rebuilt): p.read_bytes() for p in rebuilt.rglob("*") if p.is_file()}
        self.assertEqual(recovered, originals)
        events = self.cli("events")["data"]["events"]
        plans = [e["payload"]["plan"] for e in events if e["kind"] == "native_init.v1"]
        self.assertEqual(plans, [workflow])
        self.assert_invoice_projection(retained_receipt, native, pins,
                                       (rebuilt.parent / "export.json").read_bytes(), recovered, plans[0])
        self.assertEqual(retained_receipt, receipt)
        self.assertEqual(self.cli("events")["data"], history)

    def assert_invoice_projection(self, receipt, native, pins, exported, recovered, manager_plan):
        # Only bytes exported from the journal supply the projection's evidence.
        captured = SimpleNamespace(blobs={digest(data): data for data in [exported, *recovered.values()]})
        mapping = self.qa_mapping
        verdict = native[mapping["fields"]["assessment"]]
        assessment = mapping["by_verdict"][verdict]["assessment"]
        if len(receipt["criteria"]) < len(native["checks"]):
            # The receipt alone cannot explain why a check has no Manager criterion.
            with self.assertRaises(Refusal) as missing_plan:
                qa_example(receipt, captured, {"sha256": pins}, PILOT_QA_REVISION)
            self.assertEqual((missing_plan.exception.code, missing_plan.exception.exit_code), ("native_evidence", 3))

        def project(observation):
            return qa_example(observation, captured, {"sha256": pins}, PILOT_QA_REVISION, manager_plan=manager_plan)

        if verdict == "failed" and receipt["state"] == "blocked":
            # The proposed result mapping has no failed assessment with open obligations.
            with self.assertRaisesRegex(Refusal, "Unmapped QA assessment or obligations") as held:
                project(receipt)
            self.assertEqual((held.exception.code, held.exception.exit_code), ("invalid_projection", 3))
            return

        result = parse(canonical(project(receipt)))
        _, validator = projection_schema()
        validator.validate(result)
        self.assertEqual(result["schema"], mapping["schema"])
        self.assertEqual(result["subject"], {"workflow_id": native["workflow_id"], "task_id": native["task_id"],
                                             "task_revision": 1, "role": mapping["task_role"]})
        self.assertEqual(result["candidate_sha256"], sha(native["candidate"]))
        self.assertEqual(result["execution"], native[mapping["fields"]["execution"]])
        self.assertEqual(result["assessment"], assessment)
        self.assertEqual((result["publication"], result["recovery"]), ("not_requested", "readback_only"))
        blocker = "resolve QA evidence or effects"
        blocker_id = "qa.resolve_evidence_or_effects"
        if verdict == "incomplete":
            self.assertEqual(receipt["reason"], "QA execution, evidence or effects remain inconclusive.")
            self.assertEqual(receipt["obligations"], [blocker])
            self.assertEqual((result["effects"], result["obligations"]), ("unknown", [blocker_id]))
            # The blocker identifies a reason shared across workflows. Keep the original task binding.
            with self.assertRaisesRegex(Refusal, "original Manager QA task"):
                qa_example(receipt, captured, {"sha256": pins}, PILOT_QA_REVISION,
                           manager_plan=manager_plan | {"workflow_id": "other-workflow"})
            invalid = [{"obligations": items} for items in ([], [blocker_id], ["other"], [blocker, "other"])]
            invalid.extend([{"effects": "confirmed"}, {"state": "failed"}])
        else:
            self.assertEqual((result["effects"], result["obligations"]), ("confirmed", []))
            invalid = [{"obligations": [blocker]}, {"obligations": ["other"]}]
        for change in invalid:
            with self.subTest(change=change):
                with self.assertRaises(Refusal) as held:
                    project(receipt | change)
                self.assertEqual((held.exception.code, held.exception.exit_code), ("invalid_projection", 3))
        # A different retained artifact cannot stand in for the original export.
        other = [ref | {"sha256": pins["bundle/receipt.json"]} if ref["kind"] == "qa_export" else ref
                 for ref in receipt["artifacts"]]
        with self.assertRaisesRegex(Refusal, "QA receipt evidence"):
            project(receipt | {"artifacts": other})
        self.assertEqual(result["criteria"], [{"id": c["id"], "role": "qa", "outcome": c["outcome"]}
                                               for c in native["checks"]])
        paths = {"qa_export": "export.json", "qa_bundle_manifest": "bundle/manifest.json",
                 "qa_complete_marker": "bundle/COMPLETE"}
        for i, item in enumerate(parse(recovered[Path("manifest.json")])["artifacts"]):
            paths[f"indexed.{i}"] = "bundle/" + item["path"]
        self.assertEqual([ref["kind"] for ref in result["evidence"]], list(paths))
        for ref in result["evidence"]:
            kind, key = ref["kind"], ref["sha256"]
            self.assertEqual((ref["producer"], ref["producer_revision"]), ("qa-sensei", PILOT_QA_REVISION), kind)
            self.assertIn(key, captured.blobs, f"Missing journal bytes for {kind}")
            self.assertEqual(key, pins[paths[kind]], kind)
            self.assertEqual(ref["bytes"], len(captured.blobs[key]), kind)

    def test_mixed_invoice_failure_survives_journal_replay(self):
        self.verify_invoice("failed", "failed", "confirmed")

    def test_invoice_failure_before_timeout(self):
        self.verify_invoice("failed", "blocked", "unknown", timeout_index=1)

    def test_invoice_failure_after_timeout(self):
        self.verify_invoice("failed", "blocked", "unknown", timeout_index=0)

    def test_expected_invoice_failure_with_timeout_stays_inconclusive(self):
        self.verify_invoice("failed", "blocked", "unknown", timeout_index=1, expected_verdict="failed")

    def test_qa_result_preserves_the_failed_check_outside_the_cart_task(self):
        # The cart criterion passes. The same QA export also reports a failed invoice.
        self.verify_invoice("failed", "failed", "confirmed", cart_only=True)

    def test_incomplete_invoice_keeps_the_passing_cart_on_replay(self):
        self.verify_invoice("incomplete", "blocked", "unknown")

    def test_incomplete_invoice_keeps_the_blocker_outside_the_cart_task(self):
        self.verify_invoice("incomplete", "blocked", "unknown", cart_only=True)


class NativeCatalog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # This explicit qualification is outside default test*.py discovery.
        # Its CI result must fail if even one of the required roots is absent.
        cls.roots = {"manager": ROOT}
        for role in ("code", "qa", "review"):
            key = role.upper() + "_SENSEI_FIXTURE_SOURCE"
            value = os.environ.get(key)
            if not value or not Path(value).is_dir():
                raise RuntimeError(f"Set {key} to the pinned checkout. See docs/native-catalog.md.")
            cls.roots[role] = Path(value).resolve()
        cls.catalog = parse(pinned(ROOT / "examples/protocol-v1/catalog.json", CATALOG_SHA256))
        cls.inputs = {role: {name: pinned(cls.roots[role] / name, key) for name, key in files.items()}
                      for role, files in cls.catalog["inputs"].items()}

    def setUp(self):
        base = ROOT / "examples/protocol-v1"
        lock, self.validator = projection_schema()
        self.examples = parse(pinned(base / "projections.json", lock["examples_sha256"]))
        self.normalized = lock["normalized_sha256"]
        self.assertEqual(set(self.examples), set(self.normalized))

    def assert_projection(self, name, expected):
        actual = compare(canonical(self.examples[name]), expected, self.validator)
        self.assertEqual(actual, self.normalized[name])

    def test_proposed_records_cannot_authorize_delivery(self):
        docs = ROOT / "docs/protocol-v1.md"
        description = docs.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"`([0-9a-f]{64})`", description), [PROJECTION_LOCK_SHA256])
        for link in re.findall(r"\]\(([^)]+)\)", description):
            if not link.startswith("https://"):
                self.assertTrue((docs.parent / link.split("#")[0]).is_file(), link)
        records = code_examples(self.inputs, self.catalog["producer_revisions"])
        self.assertEqual(set(records) | {"qa_baseline", "qa_candidate"}, set(self.examples))
        for name, expected in records.items():
            with self.subTest(example=name):
                self.assert_projection(name, expected)
        for invalid in ({}, self.inputs | {"manager": {}}, self.inputs | {"code": None}):
            with self.assertRaises(Refusal):
                code_examples(invalid, self.catalog["producer_revisions"])
        self.assertEqual(records["result"]["assessment"], "pending")
        self.assertEqual(records["result"]["recovery"], "readback_only")
        self.assertFalse(records["gate"]["delivery_authorized"])
        self.assertEqual(records["gate"]["decision"], "blocked")
        self.assertEqual(records["operation"]["effects"], "confirmed")
        self.assertIsNone(records["context"]["included"])
        self.assertIsNone(records["context"]["excluded"])

    def test_schema_alone_does_not_establish_provenance(self):
        e = self.examples
        qa, code = e["qa_candidate"], e["result"]
        changes = (
            ("task", {"base_commit": "0" * 40}), ("task", {"criteria": ["other"]}),
            ("task", {"context_sha256": "0" * 64}), ("task", {"policy_sha256": "f" * 64}),
            ("operation", {"component_run_ref": None}), ("operation", {"effects": "pending"}),
            ("operation", {"request_sha256": "f" * 64}), ("context", {"included": ["task"]}),
            ("artifact", {"producer": "review-sensei"}), ("artifact", {"producer_revision": "e" * 40}),
            ("result", {"criteria": [code["criteria"][0] | {"role": "qa"}]}),
            ("result", {"assessment": "passed"}), ("result", {"obligations": []}),
            ("qa_candidate", {"criteria": [qa["criteria"][0] | {"role": "review"}]}),
            ("qa_candidate", {"subject": qa["subject"] | {"task_revision": 2}}),
            ("qa_candidate", {"evidence": qa["evidence"][:-1]}),
            ("qa_candidate", {"candidate_sha256": e["qa_baseline"]["candidate_sha256"]}),
            ("qa_candidate", e["qa_baseline"]), ("gate", {"decision": "passed"}),
        )
        for name, delta in changes:
            with self.subTest(example=name, fields=tuple(delta)):
                altered = e[name] | delta
                self.validator.validate(altered)
                with self.assertRaises(Refusal):
                    compare(canonical(altered), e[name], self.validator)

    def test_unsupported_state_or_ambiguous_bytes_cannot_be_imported(self):
        for value in ("confirmed", "not_sent", "unknown"):
            self.assertEqual(native_effect(value), value)
        for value in ("pending", "not_requested", None, "succeeded", True):
            with self.subTest(effect=value), self.assertRaises(Refusal):
                native_effect(value)
        result = self.examples["result"]
        # Each variant has a required, unique schema tag. A missing tag
        # matches none. Repeated tags must fail before schema validation.
        variants = self.validator.schema["oneOf"]
        definitions = self.validator.schema["$defs"]
        tags = []
        for variant in variants:
            definition = definitions[variant["$ref"].split("/")[-1]]
            self.assertIn("schema", definition["required"])
            tags.append(definition["properties"]["schema"]["const"])
        self.assertEqual(len(tags), 6)
        self.assertEqual(set(tags), {obj["schema"] for obj in self.examples.values()})
        self.assertFalse(self.validator.is_valid({k: v for k, v in result.items() if k != "schema"}))
        # The Python regex end anchor can match before a final newline.
        artifact = self.examples["artifact"]
        for key in ("kind", "producer_revision", "sha256"):
            changed = artifact | {key: artifact[key] + "\n"}
            with self.subTest(newline=key):
                self.assertEqual(parse(canonical(changed)), changed)
                self.assertFalse(self.validator.is_valid(changed))
        raw = canonical(result)
        for altered in (
            result | {"schema": "sensei.result/2.0"}, result | {"usage": 0},
            result | {"effects": "not_requested"}, result | {"assessment": "success"},
            result | {"criteria": result["criteria"] * 2}, result | {"evidence": []},
            result | {"recovery": "retry"}, result | {"publication": "confirmed"},
            result | {"unexpected": "ignored"},
        ):
            with self.subTest(fields=tuple(altered)):
                self.assertFalse(self.validator.is_valid(altered))
        repeated = b"{" + b"".join(b'"schema":' + canonical(tag) + b"," for tag in tags) + raw[1:]
        for doc in (repeated, b'{"usage":null,' + raw[1:], raw + raw, b"\xff",
                    *(raw.replace(b'"usage":null', b'"usage":' + token)
                      for token in (b"NaN", b"Infinity", b"-Infinity", b"1e999"))):
            with self.subTest(size=len(doc)), self.assertRaises(Refusal):
                compare(doc, result, self.validator)

    def test_raw_identity_and_subject_are_not_interchangeable(self):
        path = ROOT / "examples/code-handoff/frozen.json"
        raw = read(path)
        target = parse(raw)["candidate"]
        source = parse(self.inputs["manager"]["examples/code-handoff/observations.json"])["task"]["source"]
        # File identity and subject policy are distinct checks.
        self.assertIn(CATALOG_SHA256, (ROOT / "docs/native-catalog.md").read_text(encoding="utf-8"))
        with self.assertRaises(Refusal):
            pinned(path, sha(parse(raw)))
        self.assertEqual(clean_subject(target, source), target)
        with self.assertRaises(Refusal):
            validate_candidate(target | {"base_commit": "a" * 40}, source)
        for field, value in (("commit", "e" * 64), ("tree", "f" * 64),
                             ("dirty", True), ("untracked_sha256", "f" * 64)):
            with self.subTest(field=field):
                other = target | {field: value}
                self.assertEqual(validate_candidate(other, source), other)
                with self.assertRaisesRegex(Refusal, field):
                    clean_subject(other, source)

    def test_frozen_and_settled_are_different_observations(self):
        examples = self.inputs["manager"]
        inputs = parse(examples["examples/code-handoff/observations.json"])
        frozen = self.inputs["code"]["tests/fixtures/code-handoff/frozen.json"]
        self.assertEqual(frozen, examples["examples/code-handoff/frozen.json"])
        self.assertEqual(assess(inputs, frozen).outstanding, {"code", "qa", "review", "continuity"})
        state = assess(inputs, frozen, review=inputs["review"], qa=inputs["qa"],
                       accepted=examples["examples/code-handoff/accepted.json"])
        self.assertTrue(state.code_accepted)
        self.assertEqual(state.outstanding, {"continuity"})

    def operator_journal(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tool = executable("manager-sensei")

        def manager(*args, expected=0):
            code, raw = invoke(tool, [*args, "--db", root / "journal.db"], root,
                               env={"PATH": os.environ["PATH"], "HOME": str(root), "PYTHONNOUSERSITE": "1"})
            self.assertEqual(code, expected, raw)
            result = parse(raw)
            self.assertEqual(result["command"], args[0])
            return result["data"] if result["ok"] else result["error"]

        return root, manager

    def test_installed_manager_preserves_code_effects_and_checkpoint_bytes(self):
        root, manager = self.operator_journal()
        # Use the addition task graph in an operator journal. No native dispatch.
        source = "tests/fixtures/code-handoff/frozen.json"
        original = self.inputs["code"][source]
        frozen = parse(original)
        observations = parse(self.inputs["manager"]["examples/code-handoff/observations.json"])
        task = observations["task"]
        request = parse(read(ROOT / "examples/addition-request.json"))
        plan = build_plan(request | {"source": task["source"]}, native=True)
        (root / "plan.json").write_bytes(canonical(plan))
        manager("init", "--plan", "plan.json", "--operation-id", "init")
        unknown = {key: frozen[key] for key in ("workflow_id", "task_id", "handoff_operation_id", "component_run_ref")}
        unknown.update(schema="sensei.manager.receipt/1.0", state="blocked", effects="unknown", candidate=None,
                       criteria={task["criterion"]: "not_run"}, obligations=[], artifacts=[], reason="Fixture readback")
        before = unknown | {"handoff_operation_id": "preflight", "component_run_ref": "fixture:preflight",
                            "effects": "not_sent", "state": "needs_decision"}

        def retain(command, observation, revision, expected=0):
            (root / "receipt.json").write_bytes(canonical(observation))
            return manager(command, "--receipt", "receipt.json", "--operation-id", "retain-" + observation["effects"],
                           "--expected-revision", str(revision), expected=expected)

        def readback(observation, attempts, unresolved):
            report = manager("resume")
            code = next(t for t in report["tasks"] if t["task_id"] == frozen["task_id"])
            self.assertEqual(code["receipt"], observation)
            self.assertEqual(code["state"], observation["state"])
            self.assertEqual(native_effect(code["receipt"]["effects"]), observation["effects"])
            self.assertEqual(report["handoffs_used"], attempts)
            self.assertEqual([op["operation_id"] for op in report["unresolved_operations"]], unresolved)
            self.assertEqual(report["proof_scope"], "operator_attestations")
            self.assertFalse(report["complete"])
            return report

        for effect in ("pending", "not_requested"):
            self.assertEqual(retain("observe", before | {"effects": effect}, 1, expected=2)["code"], "invalid_effects")
        retain("observe", before, 1)
        readback(before, 0, [])
        retain("observe", unknown, 2)
        outstanding = [frozen["handoff_operation_id"]]
        readback(unknown, 1, outstanding)

        path = root / "checkpoint.json"
        artifact = {"kind": "checkpoint", "producer": "code-sensei", "path": str(path),
                    "bytes": len(original), "sha256": digest(original),
                    "media_type": "application/json", "created_at": "fixture"}
        checkpoint = unknown | {"effects": frozen["effects"], "candidate": frozen["candidate"],
                                "obligations": sorted(assess(observations, original).outstanding),
                                "artifacts": [artifact]}
        # Same JSON value and length, different bytes. Only the raw digest distinguishes them.
        path.write_bytes(canonical(frozen).ljust(len(original), b" "))
        self.assertEqual(retain("record", checkpoint, 3, expected=3)["code"], "artifact_integrity")
        path.write_bytes(original)
        retain("record", checkpoint, 3)
        # Leave only the journal for the new processes, including during resume.
        for staged in (path, root / "receipt.json", root / "plan.json"):
            staged.unlink()
        held = readback(checkpoint, 1, outstanding)
        self.assertEqual(manager("gate", expected=3), held)
        self.assertFalse(Path(checkpoint["artifacts"][0]["path"]).exists())
        expected = self.examples["artifact"]["sha256"]
        manager("export-artifact", "--sha256", expected, "--output", "restored.json")
        restored = pinned(root / "restored.json", expected)
        self.assertEqual(restored, original)
        inputs = self.inputs | {"code": {source: restored}}
        for name, record in code_examples(inputs, self.catalog["producer_revisions"]).items():
            self.assert_projection(name, record)
        self.assert_record_projection(manager, held, restored)

    def assert_record_projection(self, manager, resumed, restored):
        # Read the existing operator journal in fresh processes after the inputs are gone.
        event, = [e for e in manager("events")["events"] if e["kind"] == "record"]
        report = manager("status")
        self.assertEqual(report, resumed)
        self.assertEqual(event["seq"], report["revision"])
        code, = [t for t in report["tasks"] if t["task_id"] == "implement"]
        self.assertEqual(event["payload"], {"kind": "record", "receipt": code["receipt"]})
        receipt = event["payload"]["receipt"]
        artifact, = receipt["artifacts"]
        self.assertEqual((artifact["kind"], artifact["sha256"]), ("checkpoint", digest(restored)))
        frozen = parse(restored)
        operation = {
            "schema": "sensei.operation/1.0", "command": event["kind"], "command_id": event["operation_id"],
            "subject": {"workflow_id": receipt["workflow_id"], "task_id": receipt["task_id"],
                        "task_revision": frozen["task_revision"], "role": code["role"]},
            "handoff_operation_id": receipt["handoff_operation_id"], "component_run_ref": receipt["component_run_ref"],
            "request_sha256": frozen["task_sha256"], "effects": native_effect(receipt["effects"]),
        }
        # Only the command identity changes from the independently pinned Code submission.
        expected = self.examples["operation"] | {"command": "record", "command_id": "retain-confirmed"}
        self.assertEqual(compare(canonical(operation), expected, self.validator), sha(expected))

    def test_installed_qa_verification_and_manager_observation(self):
        # Finish the independent CLI run before opening either historical plan or candidate.
        before, after = self.reproduce_invoice()
        # Copy only this public fixture. The absolute producer paths in the
        # export are inert provenance. No original repository is needed.
        prefix = "fixtures/manager-m1/v1/"
        vectors = parse(self.inputs["qa"][prefix + "vectors.json"])
        self.assertEqual(vectors["producer_commit"], self.catalog["producer_revisions"]["qa"])
        bounds = parse(self.inputs["qa"][prefix + "evidence-limits.json"])["native_profile"]
        self.assertEqual((bounds["checks"], bounds["indexed_entries"], bounds["max_bytes_per_indexed_entry"],
                          bounds["max_plan_bytes"], bounds["marker_indexed"]), (32, 66, 1048576, 262144, False))
        self.assertEqual(set(vectors["cases"]), {"baseline", "candidate"})
        original = vectors["cases"]["baseline"]["sha256"]["candidate.json"]
        baseline = parse(pinned(self.roots["qa"] / prefix / "baseline/candidate.json", original))
        verified = {}
        for name, case in vectors["cases"].items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve() / name
                shutil.copytree(self.roots["qa"] / prefix / name, root, symlinks=True)
                files = {k: pinned(root / k, v) for k, v in case["sha256"].items()}
                subject = parse(files["candidate.json"])
                plan = parse(files["bundle/plan.json"])
                target = clean_subject(subject, {"repository": plan["spec"]["repository"],
                                                 "base_commit": baseline["commit"]})
                self.assertEqual(sha(target), case["candidate_normalized_sha256"])
                # Both subjects are assessed as delivery candidates. Asking
                # Manager to expect failure would exercise baseline qualification
                # and turn a witnessed mismatch into a successful qualification.
                self.assertEqual(case["verdict"], "failed" if name == "baseline" else "passed")
                settings = {"suite": vectors["suite"], "bundle": str(root / "bundle"),
                            "plan_sha256": digest(files["bundle/plan.json"]),
                            "export_sha256": digest(files["export.json"]), "expected_verdict": "passed"}
                handoff = {
                    "workflow_id": vectors["workflow_id"], "task_id": vectors["task_id"], "operation_id": "import",
                    "candidate": target, "source": {key: target[key] for key in ("repository", "base_commit")},
                    "task": {"acceptance": [case["check_id"]], "inputs": ["candidate"], "required_evidence": []},
                    "native": {"component": "qa-sensei", "tool": executable("qa-sensei"), "created_at": "fixture",
                               "settings": settings, "run_ref": settings["bundle"], "root": str(root),
                               "require_verify_export": True},
                }
                captured = Evidence(handoff)
                receipt = qa_adapter.observe(handoff, None, captured)
                validate_receipt(receipt)
                self.assertEqual(receipt["candidate"], target)
                self.assertEqual(receipt["state"], case["verdict"])
                self.assertEqual(receipt["criteria"], {case["check_id"]: case["outcome"]})
                self.assertEqual(invoice_reference(root),
                                 invoice_summary(receipt, receipt["state"], case["sha256"]["candidate.json"],
                                                 case["sha256"]["bundle/receipt.json"]))
                report = parse(files["bundle/receipt.json"])
                (check,) = report["checks"]
                self.assertEqual(check["observed"]["printed_total_cents"], case["observed_cents"])
                self.assertEqual(check["exit_code"], 0)
                self.assertEqual(receipt["effects"], "confirmed")
                for path, raw in files.items():
                    if path != "candidate.json":
                        self.assertEqual(captured.blobs[digest(raw)], raw)
                for leaf in parse(files["bundle/manifest.json"])["artifacts"]:
                    self.assertEqual(captured.blobs[leaf["sha256"]],
                                     qa_adapter.bundle_bytes(root / "bundle", leaf["path"]))

                projection = qa_example(receipt, captured, case, self.catalog["producer_revisions"]["qa"])
                self.assertEqual(projection["assessment"], case["verdict"])
                self.assertEqual(projection["recovery"], "readback_only")
                self.assert_projection("qa_" + name, projection)
                producer = self.catalog["producer_revisions"]["qa"]
                for invalid in ((None, captured, case), (receipt, object(), case),
                                (receipt, captured, None), (receipt, captured, {})):
                    with self.assertRaises(Refusal):
                        qa_example(*invalid, producer)
                for path in ("export.json", "bundle/receipt.json", "bundle/manifest.json", "bundle/COMPLETE"):
                    pins = {k: v for k, v in case["sha256"].items() if k != path}
                    with self.subTest(missing=path), self.assertRaises(Refusal):
                        qa_example(receipt, captured, {"sha256": pins}, self.catalog["producer_revisions"]["qa"])
                missing = Evidence(handoff)
                missing.blobs = captured.blobs.copy()
                first_leaf = parse(files["bundle/manifest.json"])["artifacts"][0]
                del missing.blobs[first_leaf["sha256"]]
                with self.assertRaises(Refusal):
                    qa_example(receipt, missing, case, self.catalog["producer_revisions"]["qa"])
                # The evidence store is content-addressed. Replacing bytes
                # under an unchanged key must fail the digest check itself.
                for key in (case["sha256"]["export.json"], case["sha256"]["bundle/manifest.json"],
                            case["sha256"]["bundle/COMPLETE"], first_leaf["sha256"]):
                    changed = Evidence(handoff)
                    changed.blobs = captured.blobs | {key: captured.blobs[key] + b" "}
                    with self.subTest(wrong_bytes=key), self.assertRaisesRegex(Refusal, "Artifact bytes differ"):
                        qa_example(receipt, changed, case, producer)
                # A repinned manifest with the wrong shape must fail before
                # any indexed leaf is used, even when its export also changes.
                for artifacts in ({}, [None], None):
                    manifest = canonical({"artifacts": artifacts})
                    exported = parse(files["export.json"])
                    exported["manifest"].update(sha256=digest(manifest), bytes=len(manifest))
                    raw = canonical(exported)
                    pins = case["sha256"] | {"bundle/manifest.json": digest(manifest), "export.json": digest(raw)}
                    evidence = Evidence(handoff)
                    evidence.blobs = captured.blobs | {digest(manifest): manifest, digest(raw): raw}
                    with self.subTest(artifacts=artifacts), self.assertRaises(Refusal):
                        qa_example(receipt, evidence, {"sha256": pins}, producer)
                # Isolate the projection adapter. Even if a new fixture pins a
                # conflicting export verbatim, it must agree with the observation.
                for fault in ("outcome", "manifest", "receipt", "length", "reference", "missing", "shape"):
                    with self.subTest(conflict=fault):
                        data = parse(files["export.json"])
                        if fault == "outcome":
                            data["checks"][0]["outcome"] = "passed" if name == "baseline" else "failed"
                        elif fault == "manifest":
                            data["manifest"]["sha256"] = case["sha256"]["bundle/receipt.json"]
                        elif fault == "receipt":
                            data["native_receipt"]["sha256"] = case["sha256"]["bundle/manifest.json"]
                        elif fault == "shape":
                            data["checks"] = [None]
                        elif fault == "missing":
                            del data["manifest"]["bytes"]
                        elif fault == "reference":
                            data["checks"][0]["evidence_refs"] = []
                        else:
                            data["manifest"]["bytes"] += 1
                        altered = canonical(data)
                        key = digest(altered)
                        changed = case | {"sha256": case["sha256"] | {"export.json": key}}
                        evidence = Evidence(handoff)
                        evidence.blobs = captured.blobs | {key: altered}
                        with self.assertRaises(Refusal):
                            qa_example(receipt, evidence, changed, self.catalog["producer_revisions"]["qa"])

                # Rebuild from the published references without the original staging paths.
                shutil.rmtree(root)
                self.assertFalse(root.exists())
                verified[name] = self.assert_qa_readback(
                    name, vectors, files["candidate.json"], captured.blobs, handoff["native"]["tool"])

        self.assertEqual(set(verified), {"baseline", "candidate"}, "Both invoice exports must verify")
        self.assertNotEqual(verified["baseline"][1]["candidate"]["manifest"],
                            verified["candidate"][1]["candidate"]["manifest"])
        self.assert_invoice_archive("baseline", verified["baseline"], before)
        self.assert_invoice_archive("candidate", verified["candidate"], after)

    def assert_qa_readback(self, name, vectors, candidate, blobs, tool):
        """Give the native verifier only reconstructed files and the separately pinned candidate."""
        result = self.examples["qa_" + name]
        case = vectors["cases"][name]
        pins = case["sha256"]
        refs = {ref["kind"]: ref for ref in result["evidence"]}
        self.assertEqual(len(refs), len(result["evidence"]))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        bundle = root / "bundle"
        (bundle / "evidence").mkdir(parents=True)

        def restore(kind, target, expected):
            self.assertIn(kind, refs)
            ref = refs.pop(kind)
            self.assertEqual((ref["producer"], ref["producer_revision"]), ("qa-sensei", vectors["producer_commit"]))
            self.assertEqual(ref["sha256"], expected)
            self.assertIn(ref["sha256"], blobs)
            raw = blobs[ref["sha256"]]
            self.assertEqual((digest(raw), len(raw)), (expected, ref["bytes"]))
            target.write_bytes(raw)
            return raw

        original = restore("qa_export", root / "export.json", pins["export.json"])
        manifest = restore("qa_bundle_manifest", bundle / "manifest.json", pins["bundle/manifest.json"])
        restore("qa_complete_marker", bundle / "COMPLETE", pins["bundle/COMPLETE"])
        leaves = parse(manifest)["artifacts"]
        paths = [leaf["path"] for leaf in leaves]
        streams = {}
        for stream in ("stdout", "stderr"):
            pattern = rf"evidence/[0-9a-f]{{64}}\.{stream}\.log"
            matches = [path for path in paths if re.fullmatch(pattern, path)]
            self.assertEqual(len(matches), 1, (stream, paths))
            streams[stream] = matches[0]
        self.assertCountEqual(paths, ["plan.json", "receipt.json", *streams.values()])
        for index, leaf in enumerate(leaves):
            raw = restore(f"indexed.{index}", bundle / leaf["path"], leaf["sha256"])
            self.assertEqual(len(raw), leaf["size"])
        self.assertEqual(refs, {})
        self.assertEqual(digest(candidate), pins["candidate.json"])
        self.assertEqual(sha(parse(candidate)), result["candidate_sha256"])
        (root / "candidate.json").write_bytes(candidate)

        verify = ["verify-export", "--bundle", bundle, "--candidate", root / "candidate.json",
                  "--export", root / "export.json", "--export-sha256", pins["export.json"],
                  "--plan-sha256", pins["bundle/plan.json"], "--task-id", vectors["task_id"],
                  "--suite", vectors["suite"]]
        # QA requires the stderr file even when the check wrote zero bytes.
        stderr = bundle / streams["stderr"]
        self.assertEqual(stderr.read_bytes(), b"")
        stderr.rename(root / "withheld.log")
        code, raw = invoke(tool, verify, root)
        self.assertEqual(code, 2, raw)
        refused = parse(raw)
        self.assertEqual((refused["status"], refused["verdict"]), ("blocked", "blocked"))
        self.assertIn(stderr.name, refused["error"])
        (root / "withheld.log").rename(stderr)
        code, verified = invoke(tool, verify, root)
        self.assertEqual((code, verified), (case["verify_exit"], original))
        code, raw = invoke(tool, ["gate", "--bundle", bundle], root)
        gate = parse(raw)
        self.assertEqual((code, gate["verdict"]), (case["gate_exit"], result["assessment"]))
        self.assertEqual(gate["evidence_integrity"], "passed")
        plan = parse(pinned(bundle / "plan.json", pins["bundle/plan.json"]))
        return parse(verified)["candidate"], plan, candidate

    def invoice_commands(self, root, product):
        git_tool, qa_tool = executable("git"), executable("qa-sensei")
        # Keep the pilot interpreter and standard POSIX utilities available to the installed launchers.
        search = os.pathsep.join((str(Path(sys.executable).parent), str(Path(qa_tool["path"]).parent),
                                  str(Path(git_tool["path"]).parent), os.defpath))
        env = {"PATH": search, "HOME": str(root), "LC_ALL": "C", "TZ": "UTC", "PYTHONNOUSERSITE": "1",
               "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_AUTHOR_DATE": "2025-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2025-01-01T00:00:00Z"}

        def run(tool, directory, *args):
            code, raw = invoke(tool, args, directory, env=env.copy(), timeout=30)
            self.assertEqual(code, 0, (args, raw))
            return raw

        def git(*args):
            return run(git_tool, product, "-c", "core.hooksPath=/dev/null", "-c", "user.name=QA Fixture",
                       "-c", "user.email=qa@example.invalid", *args)

        def qa(*args):
            return run(qa_tool, root, *args)

        return git, qa

    def invoice_subject(self, git, product):
        """Measure the current Git checkout before giving a specification to QA."""
        head, tree = git("rev-parse", "HEAD", "HEAD^{tree}").decode("ascii").splitlines()
        blobs = []
        for entry in git("ls-tree", "-r", "HEAD").decode("ascii").splitlines():
            metadata, path = entry.split("\t", 1)
            mode, kind, oid = metadata.split()
            self.assertEqual((mode, kind), ("100644", "blob"), path)
            raw = git("cat-file", "blob", oid)
            self.assertEqual(raw, read(product / path), path)
            blobs.append({"path": path, "size": len(raw), "sha256": digest(raw)})
        # QA hashes its manifest JSON with a final LF.
        return {"repository": str(product), "commit": head, "tree": tree, "manifest": blobs,
                "manifest_sha256": digest(canonical(blobs) + b"\n")}

    def reproduce_invoice(self):
        """Rebuild from the five public source files and one patch without executing the invoice check."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        product = root / "product"
        product.mkdir()
        git, qa = self.invoice_commands(root, product)

        # The catalog pins these input bytes separately from the two historical plans.
        inputs = self.inputs["qa"]
        files = {
            ".gitignore": inputs["fixtures/invoice-v1/product/.gitignore"],
            "cart.json": inputs["fixtures/invoice-v1/product/cart.json"],
            "check_invoice.py": inputs["fixtures/manager-m1/v1/check_invoice.py"],
            "invoice.py": inputs["fixtures/invoice-v1/product/invoice.py"],
            "wait_for_interrupt.py": inputs["fixtures/invoice-v1/product/wait_for_interrupt.py"],
        }

        def commit(message, staged_paths):
            git("add", "--", *staged_paths)
            staged = git("write-tree").decode("ascii").strip()
            git("commit", "-qm", message)
            committed = self.invoice_subject(git, product)
            self.assertEqual(committed["tree"], staged)
            self.assertEqual([row["path"] for row in committed["manifest"]], sorted(files))
            return committed

        def freeze(name, committed, base, change):
            # Build the public 725-cent check from scratch. No archived paths or plans enter either CLI.
            check = {"id": "invoice-total", "required": True, "timeout_seconds": 10,
                     "argv": [sys.executable, "check_invoice.py"], "fixtures": ["check_invoice.py", "cart.json"],
                     "expected": {"invoices_added": 1, "preserved_previous_invoices": True,
                                  "printed_total_cents": 725, "stored_total_cents": 725}}
            spec = {"version": 1, "workflow_id": "cart-pilot", "repository": str(product),
                    "candidate_commit": committed["commit"], "checks": [check]}
            spec_path, plan_path, subject = (root / f"{name}.{kind}.json" for kind in ("spec", "plan", "candidate"))
            spec_path.write_bytes(canonical(spec))
            frozen = parse(qa("plan", "--spec", spec_path, "--out", plan_path))
            current = parse(pinned(plan_path, frozen["plan_sha256"]))
            self.assertEqual(canonical(current["spec"]), canonical(spec), name)
            self.assertEqual(canonical(current["candidate"]), canonical(committed), name)
            # Relative fixture paths refer to the product, even though QA runs from its parent.
            by_path = {row["path"]: row for row in committed["manifest"]}
            self.assertEqual(current["checks"][0]["fixtures"], [by_path[path] for path in check["fixtures"]])

            reply = parse(qa("candidate", "--plan", plan_path, "--base-commit", base, "--out", subject))
            fresh = parse(pinned(subject, reply["sha256"]))
            self.assertEqual(canonical(fresh), canonical(reply["candidate"]))
            self.assertEqual(fresh["base_commit"], base)
            self.assertEqual(fresh["commit"], committed["commit"])
            self.assertEqual(fresh["tree"], committed["tree"])
            self.assertEqual(fresh["diff_sha256"], digest(change))
            self.assertEqual(fresh["fixture_sha256"], sha({path: digest(files[path]) for path in check["fixtures"]}))
            self.assertEqual(fresh["repository"], str(product))
            self.assertEqual(fresh["environment_sha256"], sha(current["environment"]))
            self.assertEqual(fresh["schema"], "sensei.candidate/1.0")
            self.assertIs(fresh["dirty"], False)
            self.assertEqual(fresh["untracked_sha256"], sha([]))
            return committed, current, fresh

        git("init", "-q", "--object-format=sha1")
        for path, raw in files.items():
            (product / path).write_bytes(raw)
        first = commit("Invoice fixture baseline", files.keys())
        before = freeze("baseline", first, first["commit"], b"")

        edit = inputs["fixtures/invoice-v1/quantity.patch"]
        patch = root / "quantity.patch"
        patch.write_bytes(edit)
        git("apply", "--include=invoice.py", patch)
        second = commit("Multiply each unit price by quantity", ["invoice.py"])
        change = git("diff", "--no-ext-diff", "--no-textconv", "--binary", "--abbrev=7", "--no-color",
                     "--diff-algorithm=myers", "--unified=3", "--src-prefix=a/", "--dst-prefix=b/",
                     first["commit"], second["commit"], "--")
        self.assertEqual(digest(change), INVOICE_DIFF_SHA256)
        self.assertNotEqual(digest(change), digest(edit))
        # Git adds a function label and two blank context lines to the published edit.
        _, header, body = edit.partition(b"@@ -7,5 +7,5 @@\n")
        self.assertTrue(header and body)
        hunk = change.partition(b"+++ b/invoice.py\n")[2]
        self.assertEqual(hunk, b"@@ -5,7 +5,7 @@ import sys\n \n \n" + body)
        after = freeze("candidate", second, first["commit"], change)
        old_rows, new_rows = before[1]["candidate"]["manifest"], after[1]["candidate"]["manifest"]
        self.assertEqual([row["path"] for row in new_rows if row not in old_rows], ["invoice.py"])

        diff = root / "invoice.patch"
        diff.write_bytes(change)
        inventory = {"schema_version": "1.0", "diff_sha256": INVOICE_DIFF_SHA256,
                     "paths": ["invoice.py"], "hunks": [{"index": 1, "path": "invoice.py"}]}
        self.assert_inventory(diff, canonical(inventory))
        self.assertEqual(git("status", "--porcelain", "--ignored"), b"")
        return before, after

    def assert_invoice_archive(self, name, verified, installed):
        """Compare the independent run to one archive with just the local paths and environment rebound."""
        archived, plan, original = verified
        committed, current, fresh = installed
        self.assertEqual(committed["commit"], archived["commit"])
        self.assertEqual(committed["tree"], archived["tree"])
        self.assertEqual(canonical(committed["manifest"]), canonical(plan["candidate"]["manifest"]), name)
        self.assertEqual(plan["spec"]["candidate_commit"], committed["commit"])
        self.assertEqual(plan["spec"]["repository"], archived["repository"])
        self.assertEqual(plan["candidate"]["repository"], archived["repository"])
        checkout = {"repository": committed["repository"]}
        checks = plan["spec"]["checks"]
        self.assertEqual(len(checks), 1, f"Expected one invoice check in the archived {name} plan")
        local_check = checks[0] | {"argv": [sys.executable, *checks[0]["argv"][1:]]}
        self.assertEqual(canonical(current["spec"]), canonical(plan["spec"] | checkout | {"checks": [local_check]}))
        self.assertEqual(current["candidate"].keys(), plan["candidate"].keys())
        for key in sorted(plan["candidate"].keys() - {"repository"}):
            self.assertEqual(canonical(current["candidate"][key]), canonical(plan["candidate"][key]), (name, key))
        self.assertEqual(current["candidate"]["repository"], checkout["repository"])
        self.assertEqual(fresh.keys(), archived.keys())
        for key in sorted(archived.keys() - {"repository", "environment_sha256"}):
            self.assertEqual(canonical(fresh[key]), canonical(archived[key]), (name, key))
        self.assertNotEqual(sha(fresh), sha(archived))
        self.assertNotIn("verdict", fresh)
        self.assertNotIn("assessment", fresh)
        self.assert_archived_candidate(committed["repository"], plan, local_check, archived, original)

    def assert_archived_candidate(self, source, plan, local_check, archived, original):
        """Replay the verified plan at its own commit in a separate local clone."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        product = root / "product"
        product.mkdir()
        git, qa = self.invoice_commands(root, product)
        git("clone", "--quiet", "--local", "--no-hardlinks", "--no-tags", "--no-checkout", source, ".")
        git("checkout", "--quiet", "--detach", archived["commit"])
        checkout = {"repository": str(product)}
        measured = self.invoice_subject(git, product)
        self.assertEqual(measured["commit"], archived["commit"])
        self.assertEqual(measured["tree"], archived["tree"])
        self.assertEqual(canonical(measured), canonical(plan["candidate"] | checkout))

        # Plan again from the archived specification, retaining its original candidate_commit.
        spec_path, fresh_path = root / "spec.json", root / "fresh.json"
        spec_path.write_bytes(canonical(plan["spec"] | checkout | {"checks": [local_check]}))
        reply = parse(qa("plan", "--spec", spec_path, "--out", fresh_path))
        fresh_plan = parse(pinned(fresh_path, reply["plan_sha256"]))
        self.assertEqual(canonical(fresh_plan["candidate"]), canonical(measured))

        # Use the newly measured subject. Retain the archive's original environment as metadata.
        local = plan | {"spec": plan["spec"] | checkout, "candidate": fresh_plan["candidate"]}
        original_path = {"repository": archived["repository"]}
        restored_plan = local | {"spec": local["spec"] | original_path,
                                 "candidate": local["candidate"] | original_path}
        self.assertEqual(canonical(restored_plan), canonical(plan))
        plan_path, output = root / "relocated.json", root / "candidate.json"
        plan_path.write_bytes(canonical(local) + b"\n")
        reply = parse(qa("candidate", "--plan", plan_path, "--base-commit", archived["base_commit"], "--out", output))
        raw = pinned(output, reply["sha256"])
        self.assertEqual(raw, canonical(reply["candidate"]) + b"\n")
        replayed = parse(raw)
        self.assertEqual(replayed["repository"], str(product))
        restored = replayed | original_path
        self.assertEqual(canonical(restored) + b"\n", original)
        self.assertEqual(git("status", "--porcelain", "--ignored"), b"")

    def assert_inventory(self, diff, golden):
        tool = executable("review-sensei")
        qualify_installation(tool, typed=True)
        patch = diff.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            code, raw = review_adapter.isolated_call(tool, ["plan", "--diff", diff, "--json", "--diff-inventory-only"],
                                                     Path(tmp), timeout=15)
            self.assertEqual(code, 0)
            self.assertEqual(canonical(review_adapter.validate_inventory(raw, patch)), canonical(parse(golden)))
            # Inventory is read-only. Compare all input bytes directly.
            self.assertEqual(diff.read_bytes(), patch)
            return raw

    def assert_review_capabilities(self, core):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        env = {"PATH": os.environ["PATH"], "HOME": str(root), "PYTHONNOUSERSITE": "1",
               "PYTHONDONTWRITEBYTECODE": "1"}

        def output(name, *args):
            code, raw = invoke(executable(name), args, root, timeout=15, env=env)
            self.assertEqual(code, 0, (name, args, raw))
            return raw

        def data(name, command):
            result = parse(output(name, command, "--json"))
            self.assertEqual(result["command"], command)
            self.assertIs(result["ok"], True)
            return result["data"]

        version = core["version"]
        self.assertEqual(output("review-sensei", "--version").strip(), version.encode())
        manager = data("manager-sensei", "capabilities")
        owner = data("code-sensei", "manager-handoff-policy")["review"]
        self.assertEqual(manager["qualified_review_versions"],
                         {"independent": version, "code_sensei_fixture": version})
        shared = {"version": version, "wheel_sha256": core["sha256"], "payload_sha256": PAYLOAD_SHA256}
        self.assertEqual({key: owner[key] for key in shared}, shared)
        wheel = shared | {"lock_sha256": LOCK_SHA256}
        self.assertEqual(manager["review_wheel"], wheel)
        self.assertEqual(manager["typed_fixture_wheel"], wheel | {"qualification": "typed-v1-offline"})

    def test_published_inventory(self):
        inputs = self.inputs["review"]
        lock = inputs["docs/validation/review-0.9.5.lock.json"]
        self.assertEqual(digest(lock), LOCK_SHA256)
        release = parse(lock)
        self.assertEqual(release["core"]["sha256"], WHEEL_SHA256)
        hashes = release["fixture_sha256"]
        patch = parse(inputs["tests/fixtures/diff-inventory/ordinary-text.json"])["diff_utf8"].encode()
        self.assertEqual(digest(patch), hashes["ordinary-text.patch"])
        golden = self.roots["review"] / "tests/fixtures/schemas/golden/diff-inventory.json"
        diff = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "input.patch"
        diff.write_bytes(patch)
        self.assert_inventory(diff, pinned(golden, hashes["diff-inventory.json"]))
        self.assert_review_capabilities(release["core"])

    def review_readback(self, files, *, candidate, producer, operation_id, run_ref, effects, obligations):
        """Retain one fixture in its own blocked operator journal."""
        root, manager = self.operator_journal()
        draft = parse(read(ROOT / "examples/g34-request.json"))
        source = {key: candidate[key] for key in ("repository", "base_commit")}
        plan = build_plan(draft | {"source": source})
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            stage = Path(tmp)
            (stage / "plan.json").write_bytes(canonical(plan))
            manager("init", "--plan", stage / "plan.json", "--operation-id", "init")
            artifacts = []
            types = {".patch": "text/x-diff", ".yml": "application/yaml", ".json": "application/json"}
            for name, raw in files.items():
                path = stage / name
                path.write_bytes(raw)
                artifacts.append({"kind": name, "producer": producer, "path": str(path),
                                  "sha256": digest(raw), "bytes": len(raw), "media_type": types[path.suffix],
                                  "created_at": "fixture"})
            observation = {
                "schema": "sensei.manager.receipt/1.0", "workflow_id": plan["workflow_id"], "task_id": "review",
                "handoff_operation_id": operation_id, "component_run_ref": run_ref,
                "state": "blocked", "candidate": candidate, "effects": effects, "obligations": obligations,
                "criteria": {"result-retained": "passed", "candidate-aligned": "not_run"},
                "artifacts": artifacts, "reason": "Review fixture qualification only",
            }
            (stage / "observation.json").write_bytes(canonical(observation))
            manager("observe", "--receipt", stage / "observation.json", "--operation-id", "retain",
                    "--expected-revision", "1")

        self.assertFalse(stage.exists())
        report = manager("resume")
        task = next(t for t in report["tasks"] if t["task_id"] == "review")
        self.assertEqual(task["receipt"], observation)
        self.assertEqual(task["state"], "blocked")
        self.assertEqual(report["proof_scope"], "operator_attestations")
        self.assertFalse(report["complete"])
        self.assertEqual(report["handoffs_used"], 1)
        pending = [operation_id] if obligations else []
        self.assertEqual([op["operation_id"] for op in report["unresolved_operations"]], pending)
        self.assertEqual(task["next_action"], "reconcile_existing_component" if pending else "none")
        self.assertEqual(manager("gate", expected=3), report)
        restored = root / "restored"
        restored.mkdir()
        for ref in task["receipt"]["artifacts"]:
            target = restored / ref["kind"]
            manager("export-artifact", "--sha256", ref["sha256"], "--output", target)
            self.assertEqual(pinned(target, ref["sha256"]), files[ref["kind"]])
        return restored

    def test_installed_review_round_trip_preserves_producer_and_obligations(self):
        review = self.roots["review"]
        samples = review / "tests/fixtures/review-protocol/v1"
        catalog = parse(self.inputs["review"]["tests/fixtures/review-protocol/v1/catalog.json"])
        schemas = {}
        for name, key in catalog["schema_sha256"].items():
            schema = parse(pinned(review / "docs/protocol/review/v1" / name, key))
            Draft202012Validator.check_schema(schema)
            schemas[name] = Draft202012Validator(schema)

        def document(path, pin, kind):
            raw = pinned(path, pin["sha256"])
            value = parse(raw)
            schemas[kind + ".schema.json"].validate(value)
            self.assertEqual(digest(wire(value)), pin["normalized_sha256"])
            return raw, value

        native = {name: pinned(review / "tests/fixtures/review-correspondence/v1" / name, key)
                  for name, key in catalog["native_sha256"].items()}
        old = parse(pinned(review / "docs/validation/review-0.9.4.lock.json", catalog["producer_lock_sha256"]))["core"]
        self.assertEqual(old["commit"], self.catalog["producer_revisions"]["review"])
        native["request.json"], request = document(samples / "request.json", catalog["request"], "request")
        self.assertEqual(request["producer"], {"name": old["name"], "version": old["version"],
                         "wheel_sha256": old["sha256"], "inventory_capability": "diff-inventory/1.0"})
        self.assertEqual(request["purpose"], "qualification")
        for key in ("candidate", "inventory"):
            raw = native[key + ".json"]
            self.assertEqual(request[key + "_sha256"], digest(raw))
            self.assertEqual(canonical(request[key]), canonical(parse(raw)))
        for key, path in (("config", "config.yml"), ("context", "context.json"), ("snapshot", "snapshot.json")):
            native[path] = pinned(samples / path, request[key + "_sha256"])
        native_candidate = parse(native["candidate.json"])
        target = clean_subject(request["candidate"], {"base_commit": request["merge_base_sha"],
                                                           "repository": native_candidate["repository"]})
        self.assertEqual(target["commit"], parse(native["outcome.json"])["head_sha"])
        self.assertEqual(target["diff_sha256"], digest(native["candidate.patch"]))

        self.assertEqual(set(catalog["examples"]), {"clean", "finding"})
        for name, expected in catalog["examples"].items():
            clean = name == "clean"
            result = native["result.json"] if clean else read(samples / "finding/result.json")
            review_path = samples / ("review.json" if clean else "finding/review.json")
            review_bytes, receipt = document(review_path, expected, "review")
            files = native | {"review.json": review_bytes, "result.json": result}
            self.assertEqual(receipt["request_sha256"], catalog["request"]["sha256"])
            self.assertEqual(receipt["invocation_id"], request["invocation_id"])
            self.assertEqual(receipt["result_sha256"], digest(result))
            self.assertEqual(receipt["outcome_sha256"], digest(native["outcome.json"]))
            self.assertEqual(parse(native["outcome.json"])["provider_calls"], 0)
            self.assertEqual((receipt["exit_code"], receipt["execution_effect"], receipt["publication"]),
                             (0, "confirmed", "not_requested"))
            self.assertEqual(bool(receipt["findings"]), not clean)
            self.assertEqual(receipt["obligations"], [] if clean else ["review.finding.1"])
            self.assertEqual(expected["status"], "consistent" if clean else "held")
            if not clean:
                (finding,) = receipt["findings"]
                for path, key in (("finding-1.json", "candidate_finding_sha256"),
                                  ("verification-1.json", "verification_result_sha256")):
                    files[path] = pinned(samples / "finding" / path, finding[key])

            with self.subTest(example=name):
                self.assertEqual(len(files), 10 if clean else 12)
                restored = self.review_readback(
                    files, candidate=request["candidate"], producer=request["producer"]["name"],
                    operation_id=request["operation_id"], run_ref=receipt["invocation_id"],
                    effects=native_effect(receipt["execution_effect"]), obligations=receipt["obligations"])
                # Feed Manager's exported patch directly to the current inventory reader.
                original = read(restored / "inventory.json")
                raw = self.assert_inventory(restored / "candidate.patch", original)
                self.assertEqual(raw, original)
                inventory = parse(raw)
                assessment = parse(read(restored / "review.json"))
                result_doc = parse(read(restored / "result.json"))
                coverage = result_doc["coverage"]
                self.assertEqual(digest(wire(coverage)), assessment["coverage_sha256"])
                self.assertEqual(digest(wire(result_doc["review_verdict"])), assessment["verdict_sha256"])
                self.assertEqual(coverage["enumerated_paths"], inventory["paths"])
                self.assertEqual(coverage["hunks"], [h | {"outcome": "reviewed"} for h in inventory["hunks"]])

    def run_empty_review(self, tool, candidate, inputs, partial):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name, raw in inputs.items():
                (root / name).write_bytes(raw)
            args = ["--diff", "candidate.patch", "--config", "config.yml", "--provider", "fixture",
                    "--model", "fixture-v1", "--fixture-response", "fixture.json",
                    "--base-sha", candidate["base_commit"], "--head-sha", candidate["commit"],
                    "--format", "json", "--exit-semantics", "review", "--no-learning-proposals",
                    "--output", "result.json", "--outcome", "outcome.json"]
            if partial:
                # Review's test_local_cli_contract.py summary stage produces a real partial outcome.
                (root / "stages").mkdir()
                stage = {"name": "Summary only", "outputs": ["summary"], "prompt_template": "{diff}"}
                (root / "stages/01-summary.json").write_bytes(json.dumps(stage).encode())
                args.extend(["--stages-dir", "stages"])
            env = {"PATH": os.environ["PATH"], "HOME": str(root), "PYTHONNOUSERSITE": "1",
                   "PYTHONSAFEPATH": "1", "PYTHONDONTWRITEBYTECODE": "1"}
            code, _ = invoke(tool, args, root, env=env, timeout=30)
            self.assertEqual(code, 2 if partial else 0)
            self.assertEqual({name: read(root / name) for name in inputs}, inputs)
            # Only the exit and bytes leave this context. Cleanup precedes Manager readback.
            return code, {"candidate.patch": inputs["candidate.patch"], "result.json": read(root / "result.json"),
                          "outcome.json": read(root / "outcome.json")}

    def test_installed_empty_review_requires_complete_coverage(self):
        fixtures = self.roots["review"] / "tests/fixtures"
        native = fixtures / "review-correspondence/v1"
        catalog = parse(self.inputs["review"]["tests/fixtures/review-protocol/v1/catalog.json"])
        protocol = fixtures / "review-protocol/v1"
        request = parse(pinned(protocol / "request.json", catalog["request"]["sha256"]))
        patch = pinned(native / "candidate.patch", catalog["native_sha256"]["candidate.patch"])
        candidate = request["candidate"]
        self.assertEqual(digest(patch), candidate["diff_sha256"])
        inventory = review_adapter.validate_inventory(pinned(native / "inventory.json", request["inventory_sha256"]), patch)
        tool = executable("review-sensei")
        qualify_installation(tool, typed=True)
        # Reuse the public inputs, never the historical result, outcome or invocation.
        inputs = {"candidate.patch": patch, "config.yml": pinned(protocol / "config.yml", request["config_sha256"]),
                  "fixture.json": json.dumps({"summary": "No findings", "comments": []}).encode()}
        for partial in (False, True):
            with self.subTest(partial=partial):
                code, files = self.run_empty_review(tool, candidate, inputs, partial)
                operation = "empty-partial" if partial else "empty-complete"
                restored = self.review_readback(files, candidate=candidate, producer="review-sensei",
                                                operation_id=operation, run_ref=operation, effects="confirmed",
                                                obligations=[])
                result, outcome = (parse(read(restored / name)) for name in ("result.json", "outcome.json"))
                self.assertEqual((result["provider"], result["model"], result["evidence_policy"]),
                                 ("fixture", "fixture-v1", "legacy"))
                self.assertEqual((result["comments"], result.get("finding_lifecycles", [])), ([], []))
                self.assertEqual(result["review_verdict"]["selected_comments_sha256"], digest(b"[]"))
                self.assertIs(type(outcome["provider_calls"]), int)
                self.assertEqual(outcome["provider_calls"], 1)
                stage = "Summary only" if partial else "Default Review Stage"
                self.assertEqual(outcome["stage_summary"], {stage: "complete"})
                self.assertEqual((outcome["base_sha"], outcome["head_sha"]),
                                 (candidate["base_commit"], candidate["commit"]))
                self.assertEqual((result["review_status"], outcome["status"], outcome["diagnostic"]),
                                 ("summary-only", "partial", "partial_coverage") if partial
                                 else ("complete", "reviewed", None))
                coverage = result["coverage"]
                self.assertIs(coverage["enumeration_complete"], True)
                self.assertIs(coverage["fully_reviewed"], not partial)
                self.assertEqual(coverage["enumerated_paths"], inventory["paths"])
                mark = {"outcome": "unsupported", "reason": "no-review-stage"} if partial else {"outcome": "reviewed"}
                self.assertCountEqual(coverage["files"], [{"path": path, **mark} for path in inventory["paths"]])
                self.assertEqual(canonical(coverage["hunks"]), canonical([h | mark for h in inventory["hunks"]]))
                self.check_review_capture(restored, candidate, operation, code, partial)

    def check_review_capture(self, restored, candidate, operation, code, partial):
        # Model only the capture lookup. Supply the actual exit and unmodified CLI exports
        # to the installed legacy reader. Never insert a native operation into the journal.
        handoff = {"workflow_id": "fixture", "task_id": "review", "operation_id": operation,
                   "candidate": candidate, "task": {"acceptance": ["coverage"]},
                   "native": {"component": "review-sensei", "provider": "fixture", "root": str(restored),
                              "created_at": "fixture", "run_ref": operation}}
        outputs = {name: read(restored / (name + ".json")) for name in ("result", "outcome")}
        blobs = {digest(raw): raw for raw in outputs.values()}
        patch = pinned(restored / "candidate.patch", candidate["diff_sha256"])
        artifacts = blobs | {digest(patch): patch}

        def artifact(key):
            if key not in artifacts:
                self.fail(f"Unexpected Review artifact digest for {operation}: {key!r}")
            return artifacts[key]

        capture = Mock(spec=["operation", "artifact"])
        capture.operation.return_value = {"exit_code": code, **{name: digest(raw) for name, raw in outputs.items()}}
        capture.artifact.side_effect = artifact
        evidence = Evidence(handoff)
        if partial:
            with self.assertRaisesRegex(Refusal, "did not cover every candidate file and hunk") as refused:
                review_adapter.observe(handoff, capture, evidence)
            self.assertEqual((refused.exception.code, refused.exception.exit_code), ("native_evidence", 3))
        else:
            receipt = review_adapter.observe(handoff, capture, evidence)
            self.assertEqual((receipt["state"], receipt["candidate"]), ("passed", candidate))
        capture.operation.assert_called_once_with("capture." + sha(operation), kind="native_capture.v1")
        self.assertEqual(evidence.blobs, blobs)


class InstalledQAResult(QAIndexFixture):
    def test_full_qa_result_restores_all_69_references(self):
        # The four-wheel qualification builds QA from this checkout.
        expected = PILOT_QA_REVISION
        source = os.environ.get("QA_SENSEI_FIXTURE_SOURCE")
        self.assertTrue(source, f"Set QA_SENSEI_FIXTURE_SOURCE to the QA checkout at {expected}.")
        revision = self.call(["git", "-C", Path(source).resolve(), "rev-parse", "HEAD"]).decode().strip()
        self.assertEqual(revision, expected, f"QA_SENSEI_FIXTURE_SOURCE must be at {expected}, got {revision}.")
        limits = parse(self.call(["qa-sensei", "capabilities", "--json"]))["limits"]
        self.assertEqual((limits["checks"], limits["combined_output_bytes_per_check"]),
                         (32, self.COMBINED_OUTPUT_BYTES), "Installed QA limits differ from the pinned fixture")
        self.make_indexed_product(full_logs=True)
        plan, subject, ids = self.make_indexed_plan()
        self.assertEqual(len(set(ids)), 32)
        candidate = subject.read_bytes()
        plan_digest = digest(plan.read_bytes())
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            receipt, captured, pins, originals = self.capture_qa_result(
                Path(directory), plan, plan_digest, subject, candidate, ids)
            original_bundle = Path(receipt["component_run_ref"])
            self.assertEqual(original_bundle, Path(directory) / "bundle")
        # Only the retained blobs can supply the projected files during readback.
        self.assertFalse(original_bundle.exists())
        result = parse(canonical(qa_example(receipt, captured, {"sha256": pins}, revision)))
        _, validator = projection_schema()
        validator.validate(result)
        self.assertEqual(result["subject"], {"workflow_id": "addition-pilot", "task_id": "qualify",
                                             "task_revision": 1, "role": "qa"})
        self.assertEqual(result["candidate_sha256"], sha(parse(candidate)))
        self.assertEqual((result["execution"], result["assessment"]), ("completed", "failed"))
        self.assertEqual((result["effects"], result["publication"], result["recovery"]),
                         ("confirmed", "not_requested", "readback_only"))
        self.assertEqual(result["criteria"], [{"role": "qa", "id": key, "outcome": "failed"} for key in ids])
        self.assert_full_qa_readback(result, originals, captured.blobs, revision, candidate, plan_digest)
        self.assertEqual((self.repo / self.observation_log).read_text().splitlines(), list(map(str, range(32))))

    def capture_qa_result(self, root, plan, plan_digest, subject, candidate, ids):
        bundle = root / "bundle"
        self.call(["qa-sensei", "run", "--plan", plan, "--plan-sha256", plan_digest, "--out", bundle])
        binding = ["--candidate", subject, "--task-id", "qualify", "--suite", "addition"]
        exported = self.call(["qa-sensei", "export", "--bundle", bundle, *binding])
        (root / "export.json").write_bytes(exported)
        report = parse((bundle / "receipt.json").read_bytes())
        self.assertEqual(report["verdict"], "failed")
        self.assertEqual([row["id"] for row in report["checks"]], ids)
        for i, row in enumerate(report["checks"]):
            self.assertEqual((row["status"], row["reason"]), ("failed", "expected_mismatch"))
            self.assertEqual(row["expected"], {"sum": 5, "index": i})
            self.assertEqual(row["observed"], {"sum": -1, "index": i})
        # Use the delivery expectation so the 32 witnessed mismatches remain failures.
        settings = {"suite": "addition", "bundle": str(bundle), "plan_sha256": plan_digest,
                    "export_sha256": digest(exported), "expected_verdict": "passed"}
        handoff = {
            "workflow_id": "addition-pilot", "task_id": "qualify", "operation_id": "import",
            "candidate": parse(candidate), "source": {"repository": str(self.repo), "base_commit": self.base},
            "task": {"acceptance": ids, "inputs": ["candidate"], "required_evidence": []},
            "native": {"component": "qa-sensei", "tool": executable("qa-sensei"), "created_at": "fixture",
                       "settings": settings, "run_ref": str(bundle), "root": str(root),
                       "require_verify_export": True},
        }
        pins = {name: digest((root / name).read_bytes()) for name in (
            "export.json", "bundle/manifest.json", "bundle/receipt.json", "bundle/COMPLETE")}
        entries = parse((bundle / "manifest.json").read_bytes())["artifacts"]
        self.assertEqual(len(entries), 66)
        paths = [item["path"] for item in entries]
        self.assertEqual(len(set(paths)), 66)
        self.assertIn("plan.json", paths)
        self.assertIn("receipt.json", paths)
        for stream in ("stdout", "stderr"):
            pattern = rf"evidence/[0-9a-f]{{64}}\.{stream}\.log"
            self.assertEqual(sum(bool(re.fullmatch(pattern, path)) for path in paths), 32)
        originals = {"qa_export": exported, "qa_bundle_manifest": (bundle / "manifest.json").read_bytes(),
                     "qa_complete_marker": (bundle / "COMPLETE").read_bytes()}
        originals.update({f"indexed.{i}": (bundle / path).read_bytes() for i, path in enumerate(paths)})
        captured = Evidence(handoff)
        receipt = qa_adapter.observe(handoff, None, captured)
        return receipt, captured, pins, originals

    def assert_full_qa_readback(self, result, originals, blobs, revision, candidate, plan_digest):
        refs = result["evidence"]
        self.assertEqual(len(refs), 69)
        self.assertEqual(len({ref["sha256"] for ref in refs}), 69)
        self.assertEqual([ref["kind"] for ref in refs], list(originals))
        restored = {}
        for ref in refs:
            kind = ref["kind"]
            raw = blobs[ref["sha256"]]
            self.assertEqual((ref["producer"], ref["producer_revision"]), ("qa-sensei", revision))
            self.assertEqual((ref["bytes"], ref["sha256"]), (len(raw), digest(raw)), kind)
            self.assertEqual(raw, originals[kind], kind)
            restored[kind] = raw
        root = self.root / "replay"
        bundle = root / "bundle"
        log_dir = bundle / "evidence"
        log_dir.mkdir(parents=True)
        (bundle / "manifest.json").write_bytes(restored["qa_bundle_manifest"])
        (bundle / "COMPLETE").write_bytes(restored["qa_complete_marker"])
        for i, item in enumerate(parse(restored["qa_bundle_manifest"])["artifacts"]):
            (bundle / item["path"]).write_bytes(restored[f"indexed.{i}"])
        # Measure the restored logs themselves. The allowance is per check,
        # shared by stdout and stderr, and excludes the bundle metadata.
        self.assertTrue(log_dir.is_dir(), f"Missing restored QA logs at {log_dir}")
        sizes = {path.relative_to(bundle).as_posix(): path.stat().st_size for path in log_dir.iterdir()}
        self.assertEqual(len(sizes), 64)
        checks = parse((bundle / "receipt.json").read_bytes())["checks"]
        self.assertEqual(len(checks), 32)
        for row in checks:
            total = 0
            for stream in ("stdout", "stderr"):
                path = row[stream]["path"]
                self.assertIn(path, sizes, row["id"])
                total += sizes.pop(path)
            self.assertEqual(total, self.COMBINED_OUTPUT_BYTES, row["id"])
        self.assertFalse(sizes)
        output = root / "export.json"
        output.write_bytes(restored["qa_export"])
        subject = root / "candidate.json"
        subject.write_bytes(candidate)
        exported = originals["qa_export"]
        verified = self.call(["qa-sensei", "verify-export", "--bundle", bundle, "--export", output,
                              "--export-sha256", digest(exported), "--plan-sha256", plan_digest,
                              "--candidate", subject, "--task-id", "qualify", "--suite", "addition"])
        self.assertEqual(verified, exported)
        gate = parse(self.call(["qa-sensei", "gate", "--bundle", bundle], expected=1))
        self.assertEqual((gate["evidence_integrity"], gate["verdict"]), ("passed", result["assessment"]))


class InstalledFollowupProjections(CLI):
    """Project installed sensei.manager.followup/1.0 records for observe, cancel and reconcile."""

    def setUp(self):
        super().setUp()
        self.make_product()
        self.init(pilot(str(self.repo), self.base))
        self.settings = self.freeze_qa("baseline")
        test_pilot.InstalledPilot.instrument(self)
        self.request = save(self.root / "settings.json", self.settings)
        self.args = ["submit", "--task-id", "qualify", "--task-revision", "1",
                     "--command-id", "submit", "--handoff-operation-id", "qa-once",
                     "--expected-revision", "1", "--input", self.request]

    def follow(self, action, command, revision, *, expected=0):
        return self.cli("handoff", "--action", action, "--command-id", command,
                        "--handoff-operation-id", "qa-once", "--submission-id", "submit",
                        "--expected-revision", revision, expected=expected)

    def test_installed_cancel_and_reconcile_projections_preserve_uncertainty(self):
        _, validator = projection_schema()
        self.env["PILOT_LOSE_ACK"] = "qa-sensei"
        try:
            self.call([*self.manager, *self.args, "--db", self.db], expected=-signal.SIGKILL)
        finally:
            self.env.pop("PILOT_LOSE_ACK")
        pending = self.cli("status")["data"]
        submitted = self.cli(*self.args)["data"]
        exported = self.root / "exported-settings.json"
        self.cli("export-artifact", "--sha256", submitted["request_sha256"], "--output", exported)
        request_bytes = exported.read_bytes()

        seen = self.follow("observe", "inspect", pending["revision"])["data"]
        cancel = self.follow("cancel", "stop", seen["revision"], expected=3)["data"]
        reconcile = self.follow("reconcile", "readback", cancel["revision"])["data"]
        recovered = self.cli("status")["data"]
        settled = self.task(recovered, "qualify")["receipt"]
        already = self.follow("reconcile", "readback-2", recovered["revision"])["data"]

        self.assertEqual(cancel["outcome"], "cancellation_unsupported")
        self.assertIs(cancel["cancellation_confirmed"], False)
        self.assertEqual(reconcile["outcome"], "reconciliation_requested")
        self.assertEqual(already["outcome"], "already_recorded")
        self.assertIs(already["unresolved"], False)

        history = self.cli("events")["data"]["events"]
        by_cmd = {e["operation_id"]: e["payload"]["receipt"]
                  for e in history if e["kind"] == "native_followup.v1"}
        for cmd, action, receipt, effects in (
            ("inspect", "observe", None, "unknown"),
            ("stop", "cancel", None, "unknown"),
            ("readback", "reconcile", None, "unknown"),
            ("readback-2", "reconcile", settled, "confirmed"),
        ):
            with self.subTest(command=cmd, action=action):
                doc = by_cmd[cmd]
                self.assertIs(doc["cancellation_confirmed"], False)
                projected = followup_operation(doc, receipt, request_bytes, role="qa", expected_action=action)
                validator.validate(projected)
                self.assertEqual(projected["command"], action)
                self.assertEqual(projected["command_id"], cmd)
                self.assertEqual(projected["handoff_operation_id"], "qa-once")
                self.assertIsNone(projected["component_run_ref"])
                self.assertEqual(projected["effects"], effects)
                self.assertEqual(projected["request_sha256"], digest(request_bytes))
                # Tampering cancellation_confirmed must fail projection validation.
                with self.assertRaises(Refusal):
                    followup_operation(doc | {"cancellation_confirmed": True}, receipt,
                                       request_bytes, role="qa", expected_action=action)

        # Contrast proven not_sent (missing Code journal) with unknown dispatch above: both lack run IDs.
        missing = self.root / "absent.db"
        reply = parse(self.call(["code-sensei", "--state-dir", self.root / "empty", "--json",
                                 "manager-handoff", "freeze", "--run-id", "00000000-0000-4000-8000-000000000018",
                                 "--journal", missing, "--operation-id", "absent"], expected=3))
        self.assertIsNone(reply["run_id"])
        self.assertEqual(reply["errors"][0]["effect_outcome"], "not_sent")
        not_sent = by_cmd["stop"] | {"effects": "not_sent"}
        projected_not_sent = followup_operation(not_sent, None, request_bytes, role="qa", expected_action="cancel")
        validator.validate(projected_not_sent)
        self.assertEqual(projected_not_sent["effects"], "not_sent")
        self.assertIsNone(projected_not_sent["component_run_ref"])


class InstalledKeyedFollowupProjections(qualify_transfer.TransferFixture):
    """Project Code cancel and reconcile follow-ups while retaining the bound run ID."""

    def test_code_cancel_and_reconcile_projections_preserve_run_id(self):
        _, validator = projection_schema()
        self.prepare()
        before = self.cli("status")["data"]
        submitted = self.cli("submit", "--task-id", "implement", "--task-revision", "1",
                             "--command-id", "implement-once", "--handoff-operation-id", "op-implement",
                             "--expected-revision", before["revision"],
                             "--input", save(self.root / "implementation.json", self.settings))["data"]
        exported = self.root / "exported-impl.json"
        self.cli("export-artifact", "--sha256", submitted["request_sha256"], "--output", exported)
        request_bytes = exported.read_bytes()
        receipt = self.task(self.cli("status")["data"], "implement")["receipt"]
        for action in ("cancel", "reconcile"):
            revision = self.cli("status")["data"]["revision"]
            self.cli("handoff", "--action", action, "--command-id", "check-" + action,
                     "--handoff-operation-id", "op-implement", "--submission-id", "implement-once",
                     "--expected-revision", revision, expected=3 if action == "cancel" else 0)
        history = self.cli("events")["data"]["events"]
        by_cmd = {e["operation_id"]: e["payload"]["receipt"]
                  for e in history if e["kind"] == "native_followup.v1"}
        for action in ("cancel", "reconcile"):
            doc = by_cmd["check-" + action]
            projected = followup_operation(doc, receipt, request_bytes, role="code", expected_action=action)
            validator.validate(projected)
            self.assertEqual(projected["command"], action)
            self.assertEqual(projected["component_run_ref"], self.run)
            self.assertEqual(projected["effects"], "confirmed")
            self.assertEqual(projected["subject"]["role"], "code")


class InstalledGateProjection(qualify_transfer.TransferFixture):
    """Project one common-subject passing sensei.gate/1.0 from the full four-wheel workflow."""

    def test_passing_common_subject_gate_projection_and_drift_refusal(self):
        _, validator = projection_schema()
        self.prepare()
        self.dispatch("implement", self.settings)
        self.dispatch("review", self.review)
        self.cli("resume")
        self.dispatch("qa", self.qa)
        self.dispatch("continuity", {})
        report = self.cli("gate")["data"]
        plan = parse((self.root / "workflow.json").read_bytes())
        decision = self.cli("gate", "--require-current", "--decision")["data"]

        projected = gate_projection(decision, report, plan)
        validator.validate(projected)
        self.assertEqual(projected["schema"], "sensei.gate/1.0")
        self.assertEqual(projected["workflow_id"], plan["workflow_id"])
        self.assertEqual(projected["candidate_sha256"], sha(self.candidate))
        self.assertEqual(projected["evidence_sha256"], sha(report))
        self.assertEqual(projected["policy_sha256"], decision["policy_sha256"])
        self.assertEqual(projected["decision"], "passed")
        self.assertEqual(projected["obligations"], [])
        self.assertIs(projected["delivery_authorized"], False)

        # Delivery authorization can never be flipped to true.
        with self.assertRaises(Refusal):
            gate_projection(decision | {"delivery_authorized": True}, report, plan)

        # Checkout drift turns the projected gate blocked without altering prior evidence.
        (self.repo / "unexpected").write_text("unexpected input\n")
        drift_decision = self.cli("gate", "--decision", "--require-current", expected=3)["data"]
        drift_gate = gate_projection(drift_decision, report, plan)
        validator.validate(drift_gate)
        self.assertEqual(drift_gate["decision"], "blocked")
        self.assertEqual(drift_gate["obligations"], ["current_candidate"])
        self.assertEqual(drift_gate["evidence_sha256"], sha(report))
        self.assertIs(drift_gate["delivery_authorized"], False)
