"""Scoped Manager proposals, independent retry policy, and native planning preflight."""
from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from core_snapshot_fixtures import documents, encode, fact, local_repo, repin
from test_planner_orchestrator import CFG, ScriptedTransport, _arch, _delivery, _pm_brief, _request
from manager_sensei.architecture import project_retry_scope
from manager_sensei.cli import main
from manager_sensei.core import Refusal, sha
from manager_sensei.planner_impact import REQUEST_SCHEMA, plan_impact
from manager_sensei.planner_orchestrator import run_model_planner
from manager_sensei.planner_stages import _IMPACT_PROMPT_CLAUSES


def story(sid, repo, path, *, interfaces=(), policies=(), predecessors=(), obligations=("CHECK",),
          assumptions=None, repair=False):
    return {
        "story_id": sid, "edits": [{"repo": repo, "path": path}], "interfaces": list(interfaces),
        "obligations": list(obligations), "policies": list(policies),
        "assumptions": assumptions or {}, "predecessors": list(predecessors), "retry_repair": repair,
    }


def evidence(roots, facts, stories, *, policies=None, observations=None, subject="orchard", prior=None, admitted=()):
    request = {
        "schema": REQUEST_SCHEMA, "subject": {"repo_id": subject, "repository": "example/orchard"},
        "stories": stories, "policies": policies or {}, "observations": observations or {},
        "prior": prior or {}, "admitted": list(admitted),
    }
    snapshot, grant = documents(roots, deepcopy(facts), policy_digest=sha(request["policies"]))
    return {"raw": encode(snapshot), "grant": grant, "roots": roots, "request": request}


def write_impact_bundle(root, inputs):
    (root / "snapshot.json").write_bytes(inputs["raw"])
    for key in ("grant", "roots"):
        (root / f"{key}.json").write_bytes(encode(inputs[key]))
    bundle = root / "bundle.json"
    bundle.write_bytes(encode({"snapshot": "snapshot.json", "grant": "grant.json",
                               "roots": "roots.json", "request": inputs["request"]}))
    return bundle


class ImpactTests(TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.orchard = local_repo(temp.name, "orchard", {
            "pick.py": b"def pick():\n    return 'pear'\n",
            "label.py": b"def label():\n    return 'fruit'\n",
            "rules.md": b"Picking specifies an orchard zone.\n",
        })
        cls.press = local_repo(temp.name, "press", {
            "press.py": b"def bottle(pick):\n    return pick()\n",
            "test_press.py": b"def check(pick):\n    assert pick()\n",
        })
        cls.roots = {"orchard": cls.orchard, "press": cls.press}
        cls.rules = fact(cls.orchard, "orchard", "rules.md", "orchard.policy", kind="rule")
        cls.facts = [
            fact(cls.orchard, "orchard", "pick.py", "orchard.pick"),
            fact(cls.orchard, "orchard", "label.py", "orchard.label"),
            fact(cls.press, "press", "press.py", "press.bottle"),
            fact(cls.press, "press", "press.py", "press.bottle", target="orchard.pick", kind="call", start=2, end=2),
            fact(cls.press, "press", "test_press.py", "press.check", target="orchard.pick", kind="test"),
            fact(cls.press, "press", "test_press.py", "advisory.alias", target="orchard.pick", kind="hint"),
            cls.rules,
        ]

    def test_independent_parallel_and_affected_callers_tests_and_adrs(self):
        a = story("pick", "orchard", "pick.py", interfaces=["orchard.pick"], policies=["orchard.policy"])
        b = story("label", "orchard", "label.py")
        policies = {"orchard.policy": {"revision": "a" * 64, "adr_fact": self.rules["id"], "retry": None}}
        args = evidence(self.roots, self.facts, [a, b], policies=policies)
        result = plan_impact(**args)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["parallel_batches"], [["label", "pick"]])
        pick = result["stories"]["pick"]
        self.assertEqual(pick["affected_repositories"], ["orchard", "press"])
        self.assertEqual(pick["reverse_callers"][0]["subject"], "press.bottle")
        self.assertEqual(pick["tests"][0]["subject"], "press.check")
        self.assertEqual(pick["adrs"][0]["id"], self.rules["id"])
        self.assertEqual(pick["advisories"][0]["subject"], "advisory.alias")
        self.assertEqual(set(pick["persona_digests"]), {"product", "architect", "tech_lead"})
        self.assertFalse(result["delivery_authorized"])
        self.assertEqual(result, plan_impact(**evidence(self.roots, list(reversed(self.facts)), [b, a],
                                                        policies=policies)))

    def test_reverse_callers_handled_once_for_self_and_mutual_cycles(self):
        with TemporaryDirectory() as temp:
            root = local_repo(temp, "orchard", {
                "pick.py": b"def pick():\n    pick()\n    sort()\n",
                "sort.py": b"def sort():\n    pick()\n",
            })
            definitions = [fact(root, "orchard", f"{name}.py", name) for name in ("pick", "sort")]
            calls = [
                fact(root, "orchard", f"{caller}.py", caller, kind="call", target=callee, start=line, end=line)
                for caller, callee, line in (("pick", "pick", 2), ("pick", "sort", 3), ("sort", "pick", 2))
            ]
            requested = [story("pick", "orchard", "pick.py", interfaces=["pick"])]
            roots = {"orchard": root}
            report = plan_impact(**evidence(roots, definitions + calls, requested))
            projected = report["stories"]["pick"]["reverse_callers"]
            self.assertEqual(report["status"], "ready")
            self.assertCountEqual([row["id"] for row in projected], [row["id"] for row in calls])
            self.assertEqual(report, plan_impact(**evidence(roots, calls[::-1] + definitions[::-1], requested)))

    def test_interface_without_definition_keeps_advisory_but_holds(self):
        requested = story("pick", "orchard", "pick.py", interfaces=["unresolved.api"])
        hint = fact(self.press, "press", "test_press.py", "advisory.api", target="unresolved.api", kind="hint")
        report = plan_impact(**evidence(self.roots, self.facts + [hint], [requested]))
        pick = report["stories"]["pick"]
        self.assertEqual(pick["status"], "hold")
        self.assertIn("unresolved_interface", pick["reasons"])
        self.assertEqual([row["id"] for row in pick["advisories"]].count(hint["id"]), 1)

    def test_overlapping_edits_and_migration_get_stable_ordering(self):
        a = story("pick", "orchard", "pick.py", interfaces=["orchard.pick"])
        b = story("rename", "orchard", "pick.py")
        c = story("press", "press", "press.py")
        result = plan_impact(**evidence(self.roots, self.facts, [a, b, c]))
        conflicts = {(row["kind"], tuple(row["stories"])) for row in result["conflicts"]}
        self.assertIn(("competing_writes", ("pick", "rename")), conflicts)
        self.assertIn(("contract_migration", ("pick", "press")), conflicts)
        self.assertEqual(result["status"], "hold")
        b["predecessors"] = ["pick"]
        c["predecessors"] = ["pick"]
        ordered = plan_impact(**evidence(self.roots, self.facts, [a, b, c]))
        self.assertEqual(ordered["parallel_batches"], [["pick"], ["press", "rename"]])
        self.assertTrue(all(row["ordered"] for row in ordered["conflicts"]))
        b["assumptions"] = {"wire": "binary"}
        a["assumptions"] = {"wire": "text"}
        mismatch = plan_impact(**evidence(self.roots, self.facts, [a, b, c]))
        self.assertIn("incompatible_assumptions", {row["kind"] for row in mismatch["conflicts"]})
        self.assertIn("blocked_predecessor", mismatch["stories"]["press"]["reasons"])

    def test_policy_change_replans_only_dependent_pending_stories(self):
        a = story("pick", "orchard", "pick.py", policies=["orchard.policy"])
        b = story("label", "orchard", "label.py")
        c = story("started", "press", "press.py", policies=["orchard.policy"])
        policies = {"orchard.policy": {"revision": "a" * 64, "adr_fact": self.rules["id"], "retry": None}}
        first = plan_impact(**evidence(self.roots, self.facts, [a, b, c], policies=policies))
        after = deepcopy(policies)
        after["orchard.policy"]["revision"] = "b" * 64
        second = plan_impact(**evidence(self.roots, self.facts, [a, b], policies=after,
                                      prior=first["binding"]["stories"], admitted=["started"]))
        self.assertEqual(second["disposition"],
                         {"label": "preserve_pending", "pick": "replan_pending", "started": "preserve_admitted"})
        for sid in ("label", "started"):
            self.assertEqual(second["binding"]["stories"][sid], first["binding"]["stories"][sid])
        self.assertNotEqual(first["revision_digest"], second["revision_digest"])
        self.assertNotEqual(first["binding"]["stories"]["pick"], second["binding"]["stories"]["pick"])

    def test_changed_reverse_edge_holds_pending_and_retires_removed_story(self):
        picked = story("pick", "orchard", "pick.py", interfaces=["orchard.pick"])
        label = story("label", "orchard", "label.py")
        first = plan_impact(**evidence(self.roots, self.facts, [picked, label]))
        facts = self.facts + [
            fact(self.press, "press", "press.py", "press.bottle", target="unknown.private", kind="call"),
        ]
        second = plan_impact(**evidence(self.roots, facts, [picked], prior=first["binding"]["stories"]))
        self.assertEqual(second["disposition"], {"pick": "replan_pending", "label": "retire_pending"})
        self.assertEqual(second["stories"]["pick"]["reasons"], ["unresolved_dependency"])
        self.assertNotIn("unknown.private", json.dumps(second))

    def test_invalid_request_and_dependency_cycle_refuse_before_git(self):
        first = story("pick", "orchard", "pick.py", predecessors=["label"])
        second = story("label", "orchard", "label.py", predecessors=["pick"])
        cases = (
            evidence(self.roots, self.facts, [first, second]),
            evidence(self.roots, self.facts, [story("pick", "orchard", "pick.py")]) | {"request": {}},
        )
        with patch("manager_sensei.core_snapshot.git") as git_read:
            for inputs in cases:
                with self.assertRaises(Refusal) as refused:
                    plan_impact(**inputs)
                self.assertEqual(refused.exception.code, "invalid_impact_input")
            git_read.assert_not_called()

    def test_hidden_story_path_and_fabricated_adr_do_not_become_authority(self):
        denied = story("opaque", "never-granted", "excluded.py")
        report = plan_impact(**evidence(self.roots, self.facts, [denied]))
        self.assertEqual(report["stories"]["opaque"], {"status": "hold", "reasons": ["outside_scope"]})
        self.assertNotIn("excluded.py", json.dumps(report))
        a = story("pick", "orchard", "pick.py", policies=["orchard.policy"])
        policy = {"orchard.policy": {"revision": "a" * 64, "adr_fact": "a" * 64, "retry": None}}
        report = plan_impact(**evidence(self.roots, self.facts, [a], policies=policy))
        self.assertEqual(report["stories"]["pick"]["reasons"], ["unresolved_adr"])

    def test_unobserved_granted_edit_never_enters_parallel_batches(self):
        requested = [story("label", "orchard", "label.py")]
        observed = [row for row in self.facts if row["path"] != "label.py"]
        hint = fact(self.orchard, "orchard", "label.py", "advisory.label", target="orchard.pick", kind="hint")
        for facts in (observed, observed + [hint]):
            with self.subTest(hint_only=hint in facts):
                inputs = evidence(self.roots, facts, requested)
                # Grant paths may include an edit absent from the signed facts.
                grant = inputs["grant"]
                paths = grant["paths"]
                inputs["grant"] = grant | {"paths": paths | {"orchard": sorted(set(paths["orchard"]) | {"label.py"})}}
                self.assertEqual(inputs["grant"]["snapshot_digest"], json.loads(inputs["raw"])["digest"])
                self.assertIn("label.py", inputs["grant"]["paths"]["orchard"])
                result = plan_impact(**inputs)
                self.assertEqual(result["stories"]["label"]["status"], "hold")
                self.assertEqual(result["stories"]["label"]["reasons"], ["unobserved_edit"])
                self.assertEqual(result["parallel_batches"], [])

    def test_cli_impact_preview_reads_but_does_not_write(self):
        args = evidence(self.roots, self.facts, [story("pick", "orchard", "pick.py")])
        with TemporaryDirectory() as temp:
            root = Path(temp)
            bundle = write_impact_bundle(root, args)
            before = {p: p.read_bytes() for p in root.iterdir()}
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["initiative", "impact", "--input", str(bundle)]), 0)
            self.assertEqual(json.loads(output.getvalue())["data"]["parallel_batches"], [["pick"]])
            self.assertEqual(before, {p: p.read_bytes() for p in root.iterdir()})

    def test_cli_impact_preview_reports_policy_mismatch_and_missing_primary(self):
        args = evidence(self.roots, self.facts, [story("pick", "orchard", "pick.py")])
        request = args["request"]
        cases = (
            ("impact_policy_mismatch", {"policies": {
                "orchard.policy": {"revision": "b" * 64, "adr_fact": None, "retry": None},
            }}),
            ("primary_source_unavailable", {"subject": request["subject"] | {"repo_id": "missing"}}),
        )
        for reason, changes in cases:
            with self.subTest(reason=reason), TemporaryDirectory() as temp:
                root = Path(temp)
                bundle = write_impact_bundle(root, args | {"request": request | changes})
                before = {p: p.read_bytes() for p in root.iterdir()}
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(["initiative", "impact", "--input", str(bundle)]), 3)
                self.assertEqual(json.loads(output.getvalue()), {
                    "schema": "sensei.manager.command/1.0", "command": "initiative", "ok": True,
                    "data": {"schema": "sensei.manager.impact-preview/1.0", "status": "hold", "reason": reason},
                })
                self.assertEqual(before, {p: p.read_bytes() for p in root.iterdir()})


class RetryImpactTests(TestCase):
    def _setup(self, temp, gateway, service, *, missing_gateway=False, worker_path="worker.py",
               obligations=("CHECK",)):
        attempts = {"entry": gateway, "worker": service, "leaf": 3}
        paths = {"entry": "entry.py", "worker": worker_path, "leaf": "leaf.py"}
        roots = {}
        facts = []
        observations = {}
        for layer, count in attempts.items():
            if missing_gateway and layer == "entry":
                continue
            source = f"def {layer}():\n    return range({count})\n".encode()
            roots[layer] = local_repo(temp, layer, {paths[layer]: source})
            row = fact(roots[layer], layer, paths[layer], layer, end=2)
            facts.append(row)
            # Local fixture observations are supplied by the trusted caller, not the snapshot.
            observations[row["id"]] = {"attempts": count, "backoff": None, "jitter": None}
        policy = {
            "id": "retry-policy", "operation": "read", "dependency": "archive",
            "max_total_attempts": 3, "max_retry_layers": 1, "retry_owner": "client",
            "require_backoff": False, "require_jitter": False,
            "path": [{"layer": layer, "repo_id": repo, "module": paths[repo], "entry": repo}
                     for layer, repo in zip(("gateway", "service", "client"), attempts)],
        }
        policies = {"retry-policy": {"revision": "a" * 64, "adr_fact": None, "retry": policy}}
        work = [story("repair", "worker", worker_path, policies=list(policies), obligations=obligations, repair=True)]
        return evidence(roots, facts, work, policies=policies, observations=observations, subject="worker")

    def test_client_owner_retry_controls(self):
        for gateway, service, expected, status in [(3, 3, (27, 9), "residual_violation"),
                                                    (1, 3, (9, 3), "feasible"),
                                                    (1, 1, (3, 3), "no_change")]:
            with self.subTest(status=status), TemporaryDirectory() as temp:
                args = self._setup(temp, gateway, service)
                report = plan_impact(**args)
                retry = report["stories"]["repair"]["retry"]["retry-policy"]
                self.assertEqual((retry["before"], retry["projected"]), expected)
                self.assertEqual(retry["status"], status)
                self.assertEqual(retry["retry_owner"], "client")
                if status == "residual_violation":
                    self.assertEqual(set(retry["violations"]), {"budget", "owner", "retry_layers"})
                    self.assertEqual(retry["followups"],
                                     [{"layer": "gateway", "repo": "entry", "path": "entry.py",
                                       "proposed_attempts": 1, "authorized": False, "scheduled": False}])
                else:
                    self.assertEqual(retry["followups"], [])
                if status != "feasible":
                    with patch("manager_sensei.planner_orchestrator.resolve_planning_workflow_for_transport") as route:
                        result, code = run_model_planner({}, planner_config={}, impact_input=args)
                        self.assertEqual((code, result["receipt"]["calls_made"]), (3, 0))
                        route.assert_not_called()

    def test_feasible_retry_repair_runs_planner_with_exact_worker_scope(self):
        criteria = ["C-R1", "C-R2"]
        worker_path = "src/worker.py"
        with TemporaryDirectory() as temp:
            inputs = self._setup(temp, 1, 3, worker_path=worker_path, obligations=criteria)
            subject = inputs["request"]["subject"]
            pin = next(row for row in inputs["grant"]["repositories"] if row["id"] == "worker")
            request = _request(
                title="Repair worker retry amplification", slice_mode="single_story",
                repository=subject["repository"], base_commit=pin["commit"], write_paths=[worker_path],
                requirements=["Keep retries owned by the client.", "Limit the retry path to three attempts."],
            )
            brief = _pm_brief(request)
            architecture = _arch(request, brief)
            architecture.update(
                summary="Reduce worker attempts while preserving client retries.",
                modules=[{
                    "module_id": "M-worker", "name": "Worker", "responsibility": "Make one downstream attempt.",
                    "allowed_paths": [worker_path], "criterion_ids": criteria,
                }],
                interfaces=[], dependencies=[],
            )
            delivery = _delivery(request, architecture)
            repair, second = delivery["stories"]
            repair.update(
                story_id="repair", title="Reduce worker attempts", outcome="Only the client retries.",
                module_ids=["M-worker"], criterion_ids=criteria, write_paths=[worker_path],
                independent_checks=repair["independent_checks"] + second["independent_checks"],
            )
            delivery.update(summary="One scoped worker retry repair.", stories=[repair])
            transport = ScriptedTransport([brief, architecture, delivery])
            result, code = run_model_planner(
                request, planner_config=CFG, transport=transport, impact_input=inputs, env={},
            )

        self.assertEqual(code, 0, result["diagnostics"])
        self.assertTrue(result["valid"])
        retry = result["impact"]["stories"]["repair"]["retry"]["retry-policy"]
        self.assertEqual((retry["status"], retry["before"], retry["projected"]), ("feasible", 9, 3))
        self.assertEqual(result["receipt"]["calls_made"], 3)
        self.assertIs(result["receipt"]["delivery_authorized"], False)
        self.assertEqual([call["route"].stage for call in transport.calls], ["product", "architect", "tech_lead"])
        payloads = [json.loads(call["messages"][1]["content"])["envelope"]["payload"] for call in transport.calls]
        self.assertEqual(payloads[0]["selected_criterion_ids"], criteria)
        self.assertEqual(payloads[1]["selected_write_paths"], [worker_path])
        self.assertEqual(payloads[2]["selected_story_scopes"], [{
            "story_id": "repair", "write_paths": [worker_path], "criterion_ids": criteria, "predecessor_story_ids": [],
        }])
        generated, = result["plan"]["stories"]
        self.assertEqual((generated["story_id"], generated["write_paths"]), ("repair", [worker_path]))

    def test_impact_hold_writes_requested_zero_call_receipt(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            bundle = write_impact_bundle(root, self._setup(root, 3, 3))
            intake, receipt, render = (root / name for name in ("intake.json", "receipt.json", "render.md"))
            intake.write_bytes(encode(_request()))
            argv = ["initiative", "plan", "--proposal-source", "model", "--input", str(intake),
                    "--impact-input", str(bundle), "--render-out", str(render)]
            with_receipt = argv + ["--plan-receipt-out", str(receipt)]
            envelope = {"schema": "sensei.manager.command/1.0", "command": "initiative"}

            def artifacts():
                return {path: path.read_bytes() if path.is_file() else None for path in root.rglob("*")}

            before = artifacts()
            with (patch("manager_sensei.planner_orchestrator.resolve_planning_workflow_for_transport") as route,
                  patch("manager_sensei.planner_provider._Integration.reserve") as reserve):
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(with_receipt), 3)
                result = json.loads(output.getvalue())
                held = result["data"]
                self.assertEqual(result, {**envelope, "ok": True, "data": held})
                self.assertIs(held["valid"], False)
                self.assertEqual(held["receipt"]["status"], "impact_hold")
                self.assertEqual(held["receipt"]["calls_made"], 0)
                self.assertIs(held["receipt"]["delivery_authorized"], False)
                self.assertIsNone(held["plan"])
                self.assertEqual(json.loads(receipt.read_bytes()), held["receipt"])
                self.assertFalse(render.exists())
                receipt.unlink()

                output = StringIO()
                with redirect_stdout(output), patch("manager_sensei.initiative_cli.write_render_exclusive") as writer:
                    self.assertEqual(main(argv), 3)
                writer.assert_not_called()
                self.assertEqual(json.loads(output.getvalue()), result)
                self.assertEqual(artifacts(), before)

                output = StringIO()
                with redirect_stdout(output), patch("manager_sensei.initiative_cli.write_render_exclusive",
                                                   side_effect=OSError("fixture")) as writer:
                    self.assertEqual(main(with_receipt), 4)
                writer.assert_called_once()
                self.assertEqual(json.loads(output.getvalue()), {
                    **envelope, "ok": False, "data": held,
                    "error": {"code": "local_operation_failed",
                              "message": "Could not save the plan receipt. Preserve the CLI result."},
                })
                self.assertEqual(artifacts(), before)
                route.assert_not_called()
                reserve.assert_not_called()

    def test_retry_delay_obligations_require_evidence_for_surviving_layers(self):
        with TemporaryDirectory() as temp:
            fixture = self._setup(temp, 1, 3)
        policy = fixture["request"]["policies"]["retry-policy"]["retry"]
        policy.update(require_backoff=True, require_jitter=True)
        observations = {
            "gateway": {"attempts": 1, "backoff": None, "jitter": None},
            "service": {"attempts": 3, "backoff": False, "jitter": False},
            "client": {"attempts": 3, "backoff": True, "jitter": True},
            "unrelated": {"attempts": 99, "backoff": False, "jitter": False},
        }
        edits = {("worker", "worker.py")}
        for delay in (False, None):
            with self.subTest(removed_retry_delay=delay):
                observations["service"].update(backoff=delay, jitter=delay)
                result = project_retry_scope(policy, observations, edits, repair=True)
                self.assertEqual((result["status"], result["projected"], result["violations"]), ("feasible", 3, []))
                self.assertEqual(result["unknown_obligations"], [])
                self.assertEqual([row["layer"] for row in result["factors"]], ["gateway", "service", "client"])

        observations["client"]["jitter"] = None
        result = project_retry_scope(policy, observations, edits, repair=True)
        self.assertEqual((result["status"], result["unknown_obligations"]), ("unknown", ["jitter"]))
        observations.pop("client")
        result = project_retry_scope(policy, observations, edits, repair=True)
        self.assertEqual((result["status"], result["reason"], result["projected"]),
                         ("unknown", "missing_retry_evidence", None))

    def test_unresolved_retry_entry_stays_unknown_and_an_unknown_unit_refuses(self):
        with TemporaryDirectory() as temp:
            args = self._setup(temp, 1, 3)
            policies = args["request"]["policies"]
            worker = policies["retry-policy"]["retry"]["path"][1]
            snapshot = json.loads(args["raw"])

            def pin_policy():
                snapshot["policy_digest"] = sha(policies)
                repin(snapshot)
                args["raw"] = encode(snapshot)
                args["grant"].update(policy_digest=snapshot["policy_digest"], snapshot_digest=snapshot["digest"])

            worker["entry"] = "another_worker"
            pin_policy()
            report = plan_impact(**args)
            retry = report["stories"]["repair"]["retry"]["retry-policy"]
            self.assertEqual((report["status"], retry["status"], retry["reason"]),
                             ("hold", "unknown", "missing_retry_evidence"))

            worker["default_unit"] = "tokens"
            pin_policy()
            with self.assertRaises(Refusal) as refused:
                plan_impact(**args)
            self.assertEqual(refused.exception.code, "invalid_architecture")

    def test_retry_observations_are_bounded_before_projection(self):
        with TemporaryDirectory() as temp:
            inputs = self._setup(temp, 1, 3)
            request = inputs["request"]
            retry = request["policies"]["retry-policy"]["retry"]
            factors = {name: {"attempts": 1, "backoff": None, "jitter": None}
                       for name in ("gateway", "service", "client")}
            observed = next(iter(request["observations"].values()))
            for invalid in (0, -1, True, 1.5, "3", 1_000_002):
                with self.subTest(attempts=invalid):
                    observed["attempts"] = factors["service"]["attempts"] = invalid
                    with self.assertRaises(Refusal) as direct:
                        project_retry_scope(retry, factors, {("worker", "worker.py")}, repair=True)
                    self.assertEqual(direct.exception.code, "invalid_architecture")
                    with self.assertRaises(Refusal) as planner:
                        plan_impact(**inputs)
                    self.assertEqual(planner.exception.code, "invalid_impact_input")
            for limit in (1, 1_000_001):
                factors["service"]["attempts"] = limit
                result = project_retry_scope(retry, factors, set(), repair=False)
                self.assertEqual(result["projected"], limit)

    def test_retry_path_rejects_missing_or_duplicate_layers_and_an_unlisted_owner(self):
        with TemporaryDirectory() as temp:
            original = self._setup(temp, 1, 3)
            facts = json.loads(original["raw"])["facts"]
            request = original["request"]
            for invalid in ("missing_layer", "duplicate_layer", "unlisted_owner"):
                with self.subTest(invalid=invalid):
                    policies = deepcopy(request["policies"])
                    retry = policies["retry-policy"]["retry"]
                    if invalid == "missing_layer":
                        del retry["path"][1]["layer"]
                    elif invalid == "duplicate_layer":
                        retry["path"][1]["layer"] = retry["path"][0]["layer"]
                    else:
                        retry["retry_owner"] = "unlisted"
                    observations = {name: {"attempts": 3, "backoff": True, "jitter": True}
                                    for name in ("gateway", "service", "client")}
                    with self.assertRaises(Refusal) as direct:
                        project_retry_scope(retry, observations, {("worker", "worker.py")}, repair=True)
                    self.assertEqual(direct.exception.code, "invalid_architecture")
                    inputs = evidence(original["roots"], facts, request["stories"], policies=policies,
                                      observations=request["observations"], subject=request["subject"]["repo_id"])
                    with self.assertRaises(Refusal) as refused:
                        plan_impact(**inputs)
                    expected = "invalid_architecture" if invalid == "missing_layer" else "invalid_impact_input"
                    self.assertEqual(refused.exception.code, expected)

    def test_missing_peer_stays_unknown_without_disclosing_name(self):
        with TemporaryDirectory() as temp:
            result = plan_impact(**self._setup(temp, 3, 3, missing_gateway=True))
        retry = result["stories"]["repair"]["retry"]["retry-policy"]
        self.assertEqual((result["status"], retry["status"], retry["projected"]), ("hold", "unknown", None))
        self.assertNotIn("entry.py", json.dumps(result))
        self.assertNotIn("gateway", json.dumps(result))


class NativeImpactTests(TestCase):
    def test_native_route_uses_verified_impact_and_binds_selective_replay(self):
        with TemporaryDirectory() as temp:
            root = local_repo(temp, "orchard", {"src/evidence/anchors.py": b"def anchors(): pass\n",
                                                "src/evidence/renames.py": b"def renames(): pass\n"})
            facts = [fact(root, "orchard", f"src/evidence/{name}.py", name) for name in ("anchors", "renames")]
            work = [
                story("S1", "orchard", "src/evidence/anchors.py", obligations=["C-R1"], policies=["format"]),
                story("S2", "orchard", "src/evidence/renames.py", obligations=["C-R2"], predecessors=["S1"]),
            ]
            policies = {"format": {"revision": "a" * 64, "adr_fact": None, "retry": None}}
            args = evidence({"orchard": root}, facts, work, policies=policies)
            req = _request(repository="example/orchard", base_commit=args["grant"]["repositories"][0]["commit"])
            brief = _pm_brief(req)
            arch = _arch(req, brief)
            delivery = _delivery(req, arch)
            tx = ScriptedTransport([brief, arch, delivery])
            result, code = run_model_planner(req, planner_config=CFG, transport=tx, impact_input=args)
            self.assertEqual((code, result["receipt"]["calls_made"]), (0, 3))
            self.assertEqual(result["draft"]["impact_binding"], result["impact"]["binding"])
            for call, field in zip(tx.calls, ("selected_criterion_ids", "selected_write_paths",
                                              "selected_story_scopes")):
                self.assertIn(_IMPACT_PROMPT_CLAUSES[call["route"].stage], call["messages"][0]["content"])
                payload = json.loads(call["messages"][1]["content"])["envelope"]["payload"]
                self.assertIn(field, payload)
                self.assertNotIn("snapshot_digest", json.dumps(call["messages"]))
            replay, code = run_model_planner(req, planner_config=CFG, transport=tx,
                                             impact_input=args, prior_draft=result["draft"])
            self.assertEqual((code, replay["receipt"]["calls_made"]), (0, 0))
            with self.assertRaises(Refusal) as exc:
                run_model_planner(req, planner_config=CFG, transport=tx, prior_draft=result["draft"])
            self.assertEqual(exc.exception.code, "impact_input_required")

            standalone_transport = ScriptedTransport([brief, arch, delivery])
            standalone, code = run_model_planner(req, planner_config=CFG, transport=standalone_transport)
            self.assertEqual(code, 0)
            for call in standalone_transport.calls:
                self.assertNotIn(_IMPACT_PROMPT_CLAUSES[call["route"].stage], call["messages"][0]["content"])

            changed_clause = _IMPACT_PROMPT_CLAUSES["tech_lead"] + " Ask the owner about conflicts."
            no_dispatch = ScriptedTransport([])
            replan_transport = ScriptedTransport([delivery])
            with patch.dict(_IMPACT_PROMPT_CLAUSES, tech_lead=changed_clause):
                with self.assertRaises(Refusal) as exc:
                    run_model_planner(req, planner_config=CFG, transport=no_dispatch,
                                      impact_input=args, prior_draft=result["draft"])
                self.assertEqual(exc.exception.code, "planner_replay_context_changed")
                self.assertEqual(no_dispatch.calls, [])
                replayed, code = run_model_planner(req, planner_config=CFG, transport=no_dispatch,
                                                   prior_draft=standalone["draft"])
                self.assertEqual((code, replayed["receipt"]["calls_made"]), (0, 0))
                self.assertEqual(no_dispatch.calls, [])
                replanned, code = run_model_planner(
                    req, planner_config=CFG, transport=replan_transport, impact_input=args,
                    prior_draft=result["draft"], replan_changed_stages=True,
                )
            self.assertEqual((code, replanned["receipt"]["calls_made"]), (0, 1))
            self.assertEqual(replanned["receipt"]["reused_stages"], ["product", "architect"])
            (replanned_call,) = replan_transport.calls
            self.assertEqual(replanned_call["route"].stage, "tech_lead")
            self.assertIn(changed_clause, replanned_call["messages"][0]["content"])

            policies["format"]["revision"] = "b" * 64
            revised = evidence({"orchard": root}, facts, work, policies=policies,
                               prior=result["impact"]["binding"]["stories"])
            with self.assertRaises(Refusal) as exc:
                run_model_planner(req, planner_config=CFG, transport=tx,
                                  impact_input=revised, prior_draft=result["draft"])
            self.assertEqual(exc.exception.code, "planner_replay_context_changed")
            updated, code = run_model_planner(req, planner_config=CFG, impact_input=revised,
                                              prior_draft=result["draft"], replan_changed_stages=True,
                                              transport=ScriptedTransport([arch, delivery]))
            self.assertEqual((code, updated["receipt"]["calls_made"]), (0, 2))
            self.assertEqual(updated["receipt"]["reused_stages"], ["product"])
            self.assertEqual(updated["impact"]["disposition"],
                             {"S1": "replan_pending", "S2": "replan_pending"})

    def test_native_delivery_cannot_widen_verified_scope_inside_intake(self):
        with TemporaryDirectory() as temp:
            root = local_repo(temp, "orchard", {
                "src/evidence/anchors.py": b"def anchors(): pass\n",
                "src/evidence/renames.py": b"def renames(): pass\n",
                "src/evidence/extra.py": b"def extra(): pass\n",
            })
            facts = [fact(root, "orchard", f"src/evidence/{name}.py", name) for name in ("anchors", "renames", "extra")]
            work = [
                story("S1", "orchard", "src/evidence/anchors.py", obligations=["C-R1"]),
                story("S2", "orchard", "src/evidence/renames.py", obligations=["C-R2"], predecessors=["S1"]),
            ]
            args = evidence({"orchard": root}, facts, work)
            req = _request(repository="example/orchard", base_commit=args["grant"]["repositories"][0]["commit"])
            brief = _pm_brief(req)
            arch = _arch(req, brief)
            arch["modules"][0]["allowed_paths"].append("src/evidence/extra.py")
            delivery = _delivery(req, arch)
            delivery["stories"][0]["write_paths"].append("src/evidence/extra.py")
            with self.assertRaises(Refusal) as exc:
                run_model_planner(req, planner_config=CFG, impact_input=args,
                                  transport=ScriptedTransport([brief, arch, delivery]))
            self.assertEqual(exc.exception.code, "impact_delivery_mismatch")


class LivePrivacyScopeTests(TestCase):
    def test_original_scope_can_send_a_prepared_stage(self):
        self._assert_dispatch_with_scope(native=False, boundary="reservation", replace_scope=False)

    def test_replaced_scope_cannot_send_a_prepared_stage(self):
        for native in (False, True):
            for boundary in ("confirmation", "reservation", "final_confirmation"):
                with self.subTest(native=native, boundary=boundary):
                    self._assert_dispatch_with_scope(native=native, boundary=boundary)

    def _assert_dispatch_with_scope(self, *, native, boundary, replace_scope=True):
        from test_sensei_core_3 import OfflinePrivacy, _invoke, _route
        from test_sensei_core_4 import HTTP, LocalCapabilities, native_route

        from manager_sensei import planner_cli_transport, planner_transport
        from manager_sensei.outbound_privacy import current_privacy
        from manager_sensei.planner_contracts import PlannerBudget
        from manager_sensei.planner_provider import (
            current_provider,
            provider_integration,
        )
        from manager_sensei.workspace_planner_journal import PlannerAttemptJournal

        with (
            TemporaryDirectory() as directory,
            ExitStack() as original_scope,
            ExitStack() as replacement_scope,
            ExitStack() as mocks,
        ):
            root = Path(directory)
            path = root / "attempts.json"
            original_scope.enter_context(OfflinePrivacy().scope(binding="a"))
            original = current_privacy()
            # The same stable policy digest in a new session is still
            # a different live task and cannot inherit the intent.
            replacement_binding = "a" if boundary == "reservation" else "b"

            def switch_scope():
                original_scope.close()
                replacement_scope.enter_context(OfflinePrivacy().scope(binding=replacement_binding))

            authorizations = 0

            def authorize(_):
                nonlocal authorizations
                authorizations += 1
                if boundary == "confirmation" and authorizations == 1:
                    switch_scope()
                if boundary == "final_confirmation" and authorizations == 4:
                    switch_scope()
                return True

            mocks.enter_context(provider_integration(
                LocalCapabilities(), policy_sha256="c" * 64, task_sha256="d" * 64, authorize=authorize,
            ))
            server = HTTP()
            mocks.enter_context(patch.object(
                planner_transport.urllib.request, "build_opener", return_value=server,
            ))
            launch = mocks.enter_context(patch.object(
                planner_cli_transport.subprocess, "Popen", side_effect=AssertionError("unexpected launch"),
            ))
            route = native_route(root) if native else _route()
            if native:
                transport = planner_cli_transport.PlannerStageTransport(env={"GEMINI_CLI_API_KEY": "fixture-auth"})
                profile = route.cli_profile
                transport._checked_profiles.add((profile.provider, profile.executable,
                                                 profile.executable_sha256, profile.version, None, route.model))
            else:
                transport = planner_transport.HttpStageTransport(env={"FIXTURE_MODEL_KEY": "fixture-auth"})

            budget = PlannerBudget()
            journal = PlannerAttemptJournal(path, binding={}, context_sha="e" * 64)
            journal.bind_workflow("f" * 64, budget)
            begin_dispatch = budget.begin_dispatch

            def observe_reservation(**kwargs):
                window = begin_dispatch(**kwargs)
                self.assertEqual(json.loads(path.read_bytes())["attempts"]["product:1"]["state"],
                                 "possibly_sent")
                self.assertIs(current_privacy(), original)
                self.assertFalse(original.closed)
                if replace_scope:
                    switch_scope()
                return window

            reservation = None
            if boundary == "reservation":
                reservation = mocks.enter_context(patch.object(
                    budget, "begin_dispatch", side_effect=observe_reservation,
                ))

            def invoke():
                artifact, receipt = _invoke(route, transport, {}, budget=budget)
                return artifact, receipt, {}

            if not replace_scope:
                artifact, _, _ = journal.invoke("product", 1, budget, invoke)
                reservation.assert_called_once()
                self.assertIs(current_privacy(), original)
                self.assertFalse(original.closed)
                self.assertEqual(artifact, {"result": "ok"})
                self.assertEqual((len(server.sent), budget.calls_used, journal.new_sends), (1, 1, 1))
                self.assertEqual(budget.bytes_sent, len(server.sent[0]))
                self.assertGreater(budget.bytes_received, 0)
                attempts = json.loads(path.read_bytes())["attempts"]
                self.assertEqual({key: row["state"] for key, row in attempts.items()}, {"product:1": "completed"})
                return

            with self.assertRaises(Refusal) as refusal:
                journal.invoke("product", 1, budget, invoke)
            expected = "outbound_privacy_refused" if boundary == "reservation" else "planner_provider_refused"
            self.assertEqual(refusal.exception.code, expected)
            self.assertTrue(original.closed)
            self.assertIsNot(current_privacy(), original)
            self.assertEqual(current_privacy().binding, replacement_binding * 64)
            self.assertEqual(current_provider().used, set())
            launch.assert_not_called()
            self.assertEqual(server.sent, [])
            self.assertEqual((budget.calls_used, budget.bytes_sent, budget.bytes_received, journal.new_sends),
                             (0, 0, 0, 0))
            self.assertEqual(budget.attempts, [])
            self.assertFalse(path.exists())
