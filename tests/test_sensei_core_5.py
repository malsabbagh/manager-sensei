"""Native workspace and independent installed-probe fixtures for scoped evidence."""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
import json
import os
import urllib.error

from core_snapshot_fixtures import fact, local_repo
from native_planner_fixture import NativePlannerFixtureCase
from manager_sensei import planner_transport
from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.planner_contracts import PlannerBudget, PlannerDispatchHold
from manager_sensei.planner_evidence import EvidenceRefusal, current_evidence, planner_evidence
from manager_sensei.planner_orchestrator import PLANNER_DRAFT_SCHEMA, run_model_planner
from manager_sensei.planner_stages import source_requirement_digest
from manager_sensei.workspace_adapter import bind_manager_run, resume_manager_run
from manager_sensei.workspace_contract import RUN_MANIFEST_FILENAME
from manager_sensei.workspace_planner_journal import JOURNAL, _write, load_attempts
from test_planner_orchestrator import CFG, _arch, _delivery, _pm_brief, _request
import test_sensei_core_2 as impact_fixtures
from test_sensei_core_2 import evidence, story
from test_sensei_core_3 import PRIVATE_ID, OfflinePrivacy, _HTTPDouble
from test_sensei_core_4 import HTTP, adapters


def planning_fixture(root):
    source_root = local_repo(root, "orchard", {"src/evidence/anchors.py": b"def anchors(): pass\n",
                                               "src/evidence/renames.py": b"def renames(): pass\n"})
    facts = [fact(source_root, "orchard", f"src/evidence/{name}.py", name) for name in ("anchors", "renames")]
    scopes = [story("S1", "orchard", "src/evidence/anchors.py", obligations=["C-R1"]),
              story("S2", "orchard", "src/evidence/renames.py", obligations=["C-R2"], predecessors=["S1"])]
    inputs = evidence({"orchard": source_root}, facts, scopes)
    request = _request(repository="example/orchard", base_commit=inputs["grant"]["repositories"][0]["commit"])
    return inputs, request


def initial_draft(request):
    return {"schema": PLANNER_DRAFT_SCHEMA, "source_requirement_sha256": source_requirement_digest(request),
            "effective_plan_digest": None, "stages": {}, "compiled_plan": None}


def file_state(root):
    """Track bytes and ordinary rewrites that leave the bytes intact."""
    return {str(path.relative_to(root)): (sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            for path in sorted(root.rglob("*")) if path.is_file()}


@contextmanager
def scoped(inputs, load_snapshot, *, integrations=adapters):
    with integrations(), planner_evidence(load_snapshot, lambda: (inputs["grant"], inputs["roots"]),
                                           selection=inputs["request"]):
        yield


class JournalHTTP(_HTTPDouble):
    def __init__(self, path, *responses):
        super().__init__(*responses)
        self.path = path
        self.bindings = []

    def open(self, request, *, timeout):
        state = json.loads(self.path.read_bytes())
        current, = (row for row in state["attempts"].values() if row["state"] == "possibly_sent")
        self.bindings.append(current["checkpoint_intent"])
        if current["checkpoint_intent"]["request_sha256"] != sha256(request.data).hexdigest():
            raise AssertionError("Checkpoint intent must match the outbound request bytes.")
        return super().open(request, timeout=timeout)


def run_workspace(root, inputs, request, *, integrations=adapters, resume=resume_manager_run, evict=None):
    """Replay the completed workspace, optionally after host-owned cache eviction."""
    root = Path(root)
    artifact = root / "snapshot.json"
    artifact.write_bytes(inputs["raw"])
    workspace = root / "ws"
    bound = bind_manager_run(workspace, repository_id=request["repository"], native_run_id="fixture-plan",
                             planner_draft=initial_draft(request), planner_source_request=request)
    run_root = Path(bound["run_dir"])
    journal = run_root / "checkpoints" / JOURNAL
    brief = _pm_brief(request)
    arch = _arch(request, brief)
    server = JournalHTTP(journal, brief, arch, _delivery(request, arch))
    kwargs = {"planner_config": CFG, "replan_changed_stages": True}
    with patch.object(planner_transport.urllib.request, "build_opener", return_value=server):
        with scoped(inputs, artifact.read_bytes, integrations=integrations):
            initial = resume(workspace, bound["run_namespace"], **kwargs)
        if initial["status"] != "ok" or initial["calls_made"] != 3 or len(server.requests) != 3:
            raise AssertionError("Initial fixture planning must complete with three HTTP calls.")
        if {url for url, _, _ in server.requests} != {"http://127.0.0.1:11434/api/chat"}:
            raise AssertionError("Workspace qualification must exercise only the selected offline HTTP route.")
        retained = file_state(workspace)
        if evict is not None:
            evict()
        with scoped(inputs, artifact.read_bytes, integrations=integrations), patch(
            "manager_sensei.planner_impact.plan_impact", side_effect=AssertionError("terminal replay reselected")
        ):
            replay = resume(workspace, bound["run_namespace"], **kwargs)
        if replay["calls_made"] != 0 or len(server.requests) != 3 or file_state(workspace) != retained:
            raise AssertionError("Terminal replay must preserve the original dispatches and files.")
        if replay.keys() != initial.keys() or replay["derived_status"] != initial["derived_status"]:
            raise AssertionError("Terminal replay must retain the workspace resume response and derived view.")
        if replay["approvals_granted"] != 0 or replay["delivery_authorized"] is not False:
            raise AssertionError("Terminal replay must retain the original authority.")
        without = deepcopy(inputs)
        without["grant"]["paths"]["orchard"].pop()
        drifted = deepcopy(inputs)
        drifted["grant"]["repositories"][0]["tree"] = "f" * 40
        for candidate, loader in ((without, artifact.read_bytes), (drifted, artifact.read_bytes),
                                  (inputs, lambda: b"truncated")):
            try:
                with scoped(candidate, loader, integrations=integrations):
                    resume(workspace, bound["run_namespace"], **kwargs)
            except EvidenceRefusal:
                pass
            else:
                raise AssertionError("changed required evidence was accepted")
        try:
            resume(workspace, bound["run_namespace"], **kwargs)
        except EvidenceRefusal:
            pass
        else:
            raise AssertionError("required extension was silently disabled")
        if file_state(workspace) != retained:
            raise AssertionError("Refused replays must preserve the workspace files.")
    expected_pin = inputs["grant"]["snapshot_digest"]
    if {row["stage"] for row in server.bindings} != {"product", "architect", "tech_lead"}:
        raise AssertionError("Every required persona must have a checkpoint intent.")
    if any(row["snapshot_digest"] != expected_pin for row in server.bindings):
        raise AssertionError("All checkpoint intents must retain the original snapshot digest.")
    return {"dispatches": len(server.requests), "replay_dispatches": replay["calls_made"],
            "replay_writes": 0, "approvals": replay["approvals_granted"], "snapshot": expected_pin,
            "intent_digests": [sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                               for doc in server.bindings]}


class WorkspaceEvidenceTests(NativePlannerFixtureCase):
    def seal_before_export(self, workspace, request, scope):
        bound = bind_manager_run(workspace, repository_id=request["repository"], native_run_id="sealed-replay",
                                 planner_draft=initial_draft(request), planner_source_request=request)
        brief = _pm_brief(request)
        arch = _arch(request, brief)
        server = _HTTPDouble(brief, arch, _delivery(request, arch))
        with (
            scope,
            patch.object(planner_transport.urllib.request, "build_opener", return_value=server),
            patch("manager_sensei.workspace_adapter._persist_planner_resume",
                  side_effect=RuntimeError("fixture interruption")),
            self.assertRaisesRegex(RuntimeError, "^fixture interruption$"),
        ):
            resume_manager_run(workspace, bound["run_namespace"], planner_config=CFG, replan_changed_stages=True)
        self.assertEqual(len(server.requests), 3)
        path = Path(bound["run_dir"]) / "checkpoints" / JOURNAL
        self.assertEqual(load_attempts(path)["publication"]["kind"], "compiled_plan")
        return bound["run_namespace"], path

    def test_sealed_standalone_resume_never_selects_fresh_evidence(self):
        with TemporaryDirectory() as directory:
            workspace = Path(directory) / "ws"
            inputs, request = planning_fixture(directory)
            namespace, path = self.seal_before_export(workspace, request, nullcontext())
            saved = load_attempts(path)
            draft = saved["publication"]["draft"]
            self.assertNotIn("checkpoint_evidence", saved)
            self.assertNotIn("checkpoint_evidence", draft)
            self.assertTrue(all(
                not {"checkpoint_evidence_sha256", "outbound_privacy_sha256", "provider_binding_sha256"} & row.keys()
                for row in draft["stages"].values()
            ))
            transport = Mock(spec=planner_transport.HttpStageTransport)
            snapshot = Mock(return_value=inputs["raw"])
            before = file_state(workspace)
            with scoped(inputs, snapshot):
                with self.assertRaises(EvidenceRefusal):
                    resume_manager_run(workspace, namespace, planner_config=CFG, replan_changed_stages=True,
                                       transport=transport)
                self.assertIsNone(current_evidence().record)
            snapshot.assert_not_called()
            transport.call.assert_not_called()
            self.assertEqual(file_state(workspace), before)

            result = resume_manager_run(workspace, namespace, planner_config=CFG, replan_changed_stages=True,
                                        transport=transport)
            self.assertEqual((result["revision"], result["calls_made"]), (2, 0))
            transport.call.assert_not_called()
            self.assertFalse(path.exists())

    def test_sealed_kind_is_checked_before_export_verification(self):
        with TemporaryDirectory() as directory:
            workspace = Path(directory) / "ws"
            _, request = planning_fixture(directory)
            namespace, path = self.seal_before_export(workspace, request, nullcontext())
            saved = load_attempts(path)
            cases = (
                ("held_draft", None, "planner_revision_unsettled"),
                ("held_draft", "outbound_privacy_sha256", "planner_revision_unsettled"),
                ("held_draft", "provider_binding_sha256", "planner_revision_unsettled"),
                ("compiled_plan", "outbound_privacy_sha256", "outbound_privacy_refused"),
                ("compiled_plan", "provider_binding_sha256", "planner_provider_refused"),
            )
            for kind, marker, code in cases:
                with self.subTest(kind=kind, marker=marker):
                    attempt = deepcopy(saved)
                    publication = attempt["publication"]
                    publication["kind"] = kind
                    draft = publication["draft"]
                    if kind == "held_draft":
                        draft["fixture_diagnostic"] = PRIVATE_ID
                    if marker is not None:
                        draft["stages"]["product"][marker] = "b" * 64
                    _write(path, attempt)
                    before = file_state(workspace)
                    transport = Mock(spec=planner_transport.HttpStageTransport)
                    with OfflinePrivacy().scope(), self.assertRaises(Refusal) as caught:
                        resume_manager_run(workspace, namespace, planner_config=CFG, replan_changed_stages=True,
                                           transport=transport)
                    self.assertEqual(caught.exception.code, code)
                    transport.call.assert_not_called()
                    self.assertEqual(file_state(workspace), before)

    def test_sealed_scoped_resume_uses_retained_draft_or_journal_evidence(self):
        for journal_only in (False, True):
            with self.subTest(journal_only=journal_only), TemporaryDirectory() as directory:
                workspace = Path(directory) / "ws"
                inputs, request = planning_fixture(directory)
                snapshot = Mock(return_value=inputs["raw"])
                namespace, path = self.seal_before_export(workspace, request, scoped(inputs, snapshot))
                saved = load_attempts(path)
                retained = saved["checkpoint_evidence"]
                self.assertEqual(saved["publication"]["draft"]["checkpoint_evidence"], retained)
                if journal_only:
                    draft = saved["publication"]["draft"]
                    del draft["checkpoint_evidence"]
                    for row in draft["stages"].values():
                        del row["checkpoint_evidence_sha256"]
                    _write(path, saved)

                snapshot.reset_mock()
                transport = Mock(spec=planner_transport.HttpStageTransport)
                with (
                    scoped(inputs, snapshot),
                    patch("manager_sensei.planner_impact.plan_impact", side_effect=AssertionError("sealed replay reselected")),
                ):
                    result = resume_manager_run(workspace, namespace, planner_config=CFG, replan_changed_stages=True,
                                                transport=transport)
                    self.assertEqual(current_evidence().record, retained)
                snapshot.assert_called_once()
                self.assertEqual((result["revision"], result["calls_made"]), (2, 0))
                transport.call.assert_not_called()
                self.assertFalse(path.exists())

    def test_completed_workspace_replays_read_only_without_cache_eviction(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            inputs, request = planning_fixture(root)

            def resume_without_cache(workspace, namespace, **options):
                self.assertFalse((root / "disposable-index").exists())
                return resume_manager_run(workspace, namespace, **options)

            report = run_workspace(root, inputs, request, resume=resume_without_cache, evict=None)
            self.assertEqual((report["dispatches"], report["replay_dispatches"], report["replay_writes"]), (3, 0, 0))

    def test_workspace_probe_invokes_external_eviction_once_before_terminal_replay(self):
        with TemporaryDirectory() as directory:
            inputs, request = planning_fixture(directory)
            calls = Mock()
            calls.resume.side_effect = resume_manager_run
            run_workspace(directory, inputs, request, resume=calls.resume, evict=calls.evict)
            calls.evict.assert_called_once_with()
            self.assertEqual([call[0] for call in calls.mock_calls[:3]], ["resume", "evict", "resume"])

    def test_lost_acknowledgement_and_read_only_authority_hold(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            inputs, request = planning_fixture(root)
            workspace = root / "workspace"
            bound = bind_manager_run(workspace, repository_id=request["repository"], native_run_id="lost-ack",
                                     planner_draft=initial_draft(request), planner_source_request=request)
            server = HTTP(error=urllib.error.URLError("synthetic acknowledgement lost"))
            with patch.object(planner_transport.urllib.request, "build_opener", return_value=server), scoped(
                inputs, lambda: inputs["raw"]
            ):
                with self.assertRaises(PlannerDispatchHold) as caught:
                    resume_manager_run(workspace, bound["run_namespace"], planner_config=CFG, replan_changed_stages=True)
                self.assertEqual(caught.exception.code, "planner_attempt_uncertain")
                usage = caught.exception.receipt["budget"]["provider_usage"]
                self.assertEqual((usage["receipts"], usage["unsettled"]), (0, 1))
            journal = Path(bound["run_dir"]) / "checkpoints" / JOURNAL
            # A fixed whole-second timestamp also detects same-byte rewrites
            # on filesystems whose mtime cannot distinguish nearby writes.
            os.utime(journal, (946684800, 946684800))
            retained = file_state(workspace)
            with patch.object(planner_transport.urllib.request, "build_opener", return_value=server), scoped(
                inputs, lambda: inputs["raw"]
            ), patch("manager_sensei.planner_impact.plan_impact", side_effect=AssertionError("restart reselected")):
                with self.assertRaises(PlannerDispatchHold) as caught:
                    resume_manager_run(workspace, bound["run_namespace"], planner_config=CFG, replan_changed_stages=True)
                self.assertEqual(caught.exception.code, "planner_attempt_uncertain")
                usage = caught.exception.receipt["budget"]["provider_usage"]
                self.assertEqual((usage["receipts"], usage["unsettled"]), (0, 1))
            self.assertEqual(file_state(workspace), retained)
            self.assertEqual(len(server.sent), 1)
            manifest_file = Path(bound["run_dir"]) / RUN_MANIFEST_FILENAME
            manifest = json.loads(manifest_file.read_bytes())
            manifest["authority_mode"] = "read_only_replica"
            manifest["writer_eligibility"] = "inspect_only"
            manifest_file.write_text(json.dumps(manifest))
            inspect_only = file_state(workspace)
            manifest_path = str(manifest_file.relative_to(workspace))
            self.assertEqual(inspect_only, retained | {manifest_path: inspect_only[manifest_path]})
            with (
                patch.object(planner_transport.urllib.request, "build_opener", return_value=server) as opener,
                scoped(inputs, lambda: inputs["raw"]),
                self.assertRaises(Refusal) as caught,
            ):
                resume_manager_run(workspace, bound["run_namespace"], planner_config=CFG, replan_changed_stages=True)
            self.assertEqual(caught.exception.code, "inspect_only_replica")
            self.assertEqual(file_state(workspace), inspect_only)
            self.assertEqual(len(server.sent), 1)
            opener.assert_not_called()

    def test_resume_counts_unsettled_usage_alongside_a_retained_receipt(self):
        class LostSecondResponse(_HTTPDouble):
            def open(self, request, *, timeout):
                if self.requests:
                    self.requests.append((request.full_url, request.data, request.header_items()))
                    raise urllib.error.URLError("synthetic acknowledgement lost")
                with super().open(request, timeout=timeout) as response:
                    envelope = json.load(response)
                envelope.update(prompt_eval_count=50, eval_count=20)
                return BytesIO(json.dumps(envelope).encode("utf-8"))

        with TemporaryDirectory() as directory:
            root = Path(directory)
            inputs, request = planning_fixture(root)
            workspace = root / "workspace"
            bound = bind_manager_run(workspace, repository_id=request["repository"], native_run_id="partial-usage",
                                     planner_draft=initial_draft(request), planner_source_request=request)
            journal = Path(bound["run_dir"]) / "checkpoints" / JOURNAL
            server = LostSecondResponse(_pm_brief(request))

            def resume_until_hold():
                with scoped(inputs, lambda: inputs["raw"]), self.assertRaises(PlannerDispatchHold) as caught:
                    resume_manager_run(workspace, bound["run_namespace"], planner_config=CFG, replan_changed_stages=True)
                self.assertEqual(caught.exception.code, "planner_attempt_uncertain")
                budget = caught.exception.receipt["budget"]
                self.assertEqual(budget["calls_used"], 2)
                return budget["provider_usage"]

            with patch.object(planner_transport.urllib.request, "build_opener", return_value=server) as opener:
                first_usage = resume_until_hold()
                original = journal.read_bytes()
                retained = json.loads(original)["attempts"]
                self.assertEqual(retained["architect:1"]["state"], "possibly_sent")
                self.assertNotIn("wire", retained["architect:1"])
                self.assertEqual((first_usage["receipts"], first_usage["estimated_tokens"],
                                  first_usage["unsettled"]), (1, 70, 1))
                self.assertEqual(resume_until_hold(), first_usage)
                self.assertEqual(journal.read_bytes(), original)
                self.assertEqual(len(server.requests), 2)
                self.assertEqual(opener.call_count, 2)

                valid_usage = retained["product:1"]["wire"]["provider_usage"]
                for label, malformed in (
                    ("incomplete", {"request_id": valid_usage["request_id"]}),
                    ("token_type", valid_usage | {"total_tokens": "70"}),
                    ("invalid_cost", valid_usage | {"cost_usd": "invalid"}),
                    ("nonfinite_estimate", valid_usage | {"estimated_cost_usd": "NaN"}),
                    ("null_usage", None),
                ):
                    with self.subTest(usage=label):
                        document = json.loads(original)
                        del document["digest"]
                        document["attempts"]["product:1"]["wire"]["provider_usage"] = malformed
                        damaged = canonical(document | {"digest": sha(document)}) + b"\n"
                        journal.write_bytes(damaged)
                        with scoped(inputs, lambda: inputs["raw"]), self.assertRaises(Refusal) as refused:
                            resume_manager_run(workspace, bound["run_namespace"], planner_config=CFG,
                                               replan_changed_stages=True)
                        self.assertEqual(refused.exception.code, "planner_usage_conflict")
                        self.assertEqual(journal.read_bytes(), damaged)
                        self.assertEqual(len(server.requests), 2)
                        self.assertEqual(opener.call_count, 2)

                for label, timing in (
                    ("missing", None), ("null", None), ("bool", True),
                    ("text", "0.125"), ("negative", -0.125), ("unrepresentable_int", 10**400),
                ):
                    with self.subTest(timing=label):
                        document = json.loads(original)
                        del document["digest"]
                        wire = document["attempts"]["product:1"]["wire"]
                        if label == "missing":
                            del wire["elapsed_seconds"]
                        else:
                            wire["elapsed_seconds"] = timing
                        damaged = canonical(document | {"digest": sha(document)}) + b"\n"
                        journal.write_bytes(damaged)
                        with scoped(inputs, lambda: inputs["raw"]), self.assertRaises(Refusal) as refused:
                            resume_manager_run(workspace, bound["run_namespace"], planner_config=CFG,
                                               replan_changed_stages=True)
                        self.assertEqual(refused.exception.code, "planner_attempt_journal_invalid")
                        self.assertEqual(journal.read_bytes(), damaged)
                        self.assertEqual(len(server.requests), 2)
                        self.assertEqual(opener.call_count, 2)

    def test_budget_snapshot_keeps_charged_attempt_with_nonfinite_timing(self):
        for timing in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(timing=timing):
                budget = PlannerBudget(calls_used=1, bytes_sent=8, attempts=[{"elapsed_seconds": timing}])
                result = json.loads(canonical(budget.snapshot()))
                self.assertEqual((result["calls_used"], result["bytes_sent"]), (1, 8))
                self.assertIsNone(result["attempts"][0]["elapsed_seconds"])
                self.assertIsNone(result["observed_call_seconds"])
                self.assertIsNone(result["other_wall_seconds"])

    def test_gateway_residual_and_feasible_control_are_advisory(self):
        for gateway, result in ((3, "residual_violation"), (1, "feasible")):
            with TemporaryDirectory() as directory:
                inputs = impact_fixtures.RetryImpactTests()._setup(directory, gateway, 3)
                from manager_sensei.planner_impact import plan_impact
                preview = plan_impact(**inputs)
                path = preview["stories"]["repair"]["retry"]["retry-policy"]
                self.assertEqual((path["projected"], path["status"]), (gateway * 3, result))
                self.assertFalse(preview["delivery_authorized"])
                if gateway == 3:
                    self.assertEqual(path["followups"][0]["layer"], "gateway")
                    self.assertFalse(path["followups"][0]["scheduled"])
                    self.assertFalse(path["followups"][0]["authorized"])
                    load_snapshot = Mock(return_value=inputs["raw"])
                    with (
                        scoped(inputs, load_snapshot),
                        patch("manager_sensei.planner_orchestrator.resolve_planning_workflow_for_transport") as route,
                        patch.object(planner_transport.urllib.request, "build_opener") as provider,
                    ):
                        report, code = run_model_planner({}, planner_config={})
                    self.assertEqual(code, 3)
                    self.assertEqual(report["receipt"]["status"], "impact_hold")
                    self.assertEqual(report["receipt"]["calls_made"], 0)
                    self.assertIs(report["receipt"]["delivery_authorized"], False)
                    self.assertIsNone(report["plan"])
                    self.assertEqual(report["impact"], preview)
                    load_snapshot.assert_called_once_with()
                    route.assert_not_called()
                    provider.assert_not_called()


class W3QualificationHarnessTests(NativePlannerFixtureCase):
    def test_ast_retry_observer_reads_verified_source_without_hardcoding(self):
        import qualify_sensei_core_install as q
        from manager_sensei.architecture import valid_retry_observation

        with_backoff = (
            b"import random, time\n"
            b"ATTEMPT_LIMIT = 3\n"
            b"def gateway_invoke():\n"
            b"    for _ in range(ATTEMPT_LIMIT):\n"
            b"        try:\n"
            b"            return call()\n"
            b"        except TimeoutError:\n"
            b"            time.sleep(random.uniform(0.001, 0.002))\n"
        )
        obs = q.observe_retry_from_source(with_backoff, "gateway_invoke")
        self.assertEqual(obs, {"attempts": 3, "backoff": True, "jitter": True})
        self.assertTrue(valid_retry_observation(obs))

        no_delay = b"def svc():\n    for _ in range(4):\n        return call()\n"
        self.assertEqual(q.observe_retry_from_source(no_delay, "svc"),
                         {"attempts": 4, "backoff": False, "jitter": False})

        passthrough = b"def gateway_invoke():\n    return service_invoke()\n"
        self.assertEqual(q.observe_retry_from_source(passthrough, "gateway_invoke"),
                         {"attempts": 1, "backoff": None, "jitter": None})

        stale_two = (
            b"import random, time\nATTEMPT_LIMIT = 2\n"
            b"def gateway_invoke():\n    for _ in range(ATTEMPT_LIMIT):\n"
            b"        time.sleep(random.random())\n"
        )
        self.assertEqual(q.observe_retry_from_source(stale_two, "gateway_invoke"),
                         {"attempts": 2, "backoff": True, "jitter": True})

        dynamic = b"def gateway_invoke():\n    for _ in range(get_limit()):\n        pass\n"
        self.assertIsNone(q.observe_retry_from_source(dynamic, "gateway_invoke"))
        self.assertIsNone(q.observe_retry_from_source(passthrough, "missing_entry"))
        self.assertIsNone(q.observe_retry_from_source(b"def broken(:\n", "broken"))

    def test_w3_proof_and_measured_comparison_schema(self):
        import qualify_sensei_core_install as q

        builds = {
            "manager-sensei": {"revision": "a" * 40, "version": "0.1.0a1", "sha256": "1" * 64},
            "sensei-core": {"revision": "b" * 40, "version": "0.1.0", "sha256": "2" * 64},
        }
        projection = {"snapshot_digest": "3" * 64, "extractions": 1, "readers": {"manager-sensei": "verified"},
                      "evidence": "installed_offline"}
        sample_row = {"product": "manager-sensei", "route": "offline", "scenario": "feasible"}
        proof = q._build_proof(
            builds=builds, projection=projection, rows=[sample_row],
            checks={"outside_checkout": True, "standalone_without_core": True, "explicit_opt_in": True},
            unsupported_routes=["native_cli"],
        )
        self.assertEqual(set(proof), {
            "schema", "product", "qualification", "build", "core_build", "projection",
            "evidence", "checks", "rows", "unsupported_routes",
        })
        self.assertEqual((proof["schema"], proof["product"], proof["qualification"], proof["evidence"]),
                         ("sensei.integration-proof/1", "manager-sensei", 174, "installed_offline"))
        self.assertEqual(proof["unsupported_routes"], ["native_cli"])
        self.assertEqual(proof["rows"], [q._digest(sample_row)])

        # Validate an actual constructed observation dict, checks dict, and effects dict against the closed schemas.
        obs = {
            "input_digest": "a" * 64, "decision": "feasible", "attempts": 3, "initial_attempts": 9,
            "findings": [], "tests": [], "required": 3, "covered": 3, "unsafe_omissions": 0,
            "scope_escapes": 0, "leaks": 0, "dispatches": 3, "charges": 3, "parse_count": 3,
            "source_bytes": 500, "wire_bytes": 1000, "work_units": 3, "usage_units": 210,
            "index_units": 0, "first_attempt_success": True, "repair_count": 0,
            "wall_ms": None, "peak_bytes": None, "disk_bytes": None,
            "receipt": "b" * 64, "operation": "c" * 64,
        }
        self.assertEqual(set(obs), set(q.W3_MODE_FIELDS))
        self.assertEqual(set(proof["checks"]), set(q.W3_INSTALL_CHECKS))
        self.assertEqual(set(dict.fromkeys(q.W3_EFFECTS, 0)), {"dispatches", "charges", "tests", "approvals", "writes"})

        before = {**obs, "parse_count": 7, "work_units": 14, "index_units": 7}
        better, regressions = q._check_measured_comparison(before, obs)
        self.assertEqual(regressions, [])
        self.assertEqual(set(better), {"parse_count", "work_units", "total_cost_units"})

    def test_loopback_audit_hook_refuses_non_loopback_socket_events(self):
        import qualify_sensei_core_install as q

        # Loopback targets (including localhost) pass cleanly across realistic event shapes.
        for event in ("socket.connect", "socket.connect_ex", "socket.bind", "socket.sendmsg"):
            q.loopback_only(event, (object(), ("127.0.0.1", 53000)))
            q.loopback_only(event, (object(), ("::1", 53000)))
            q.loopback_only(event, (object(), ("localhost", 53000)))
        for args in (
            (object(), ("127.0.0.1", 53000)),
            (object(), ("localhost", 53000)),
            (object(), b"payload", ("127.0.0.1", 53000)),
            (object(), b"payload", ("localhost", 53000)),
            (object(), b"payload", 0, ("::1", 53000)),
            (object(), b"payload", 0, ("localhost", 53000)),
        ):
            q.loopback_only("socket.sendto", args)
        q.loopback_only("socket.getaddrinfo", ("127.0.0.1", 53000, 0, 0, 0))
        q.loopback_only("socket.getaddrinfo", ("localhost", 53000, 0, 0, 0))
        q.loopback_only("socket.gethostbyaddr", ("127.0.0.1",))
        q.loopback_only("socket.getnameinfo", (("127.0.0.1", 53000), 0))
        q.loopback_only("socket.getnameinfo", (("localhost", 53000), 0))
        q.loopback_only("socket.__new__", (object(), 2, 1, 0))

        # External addresses, non-tuple addresses, missing/None sendmsg address, and unexpected socket events fail closed.
        for event in ("socket.connect", "socket.connect_ex", "socket.bind", "socket.sendmsg"):
            with self.assertRaises(AssertionError):
                q.loopback_only(event, (object(), ("8.8.8.8", 53)))
            with self.assertRaises(AssertionError):
                q.loopback_only(event, (object(), "/tmp/external.sock"))
            with self.assertRaises(AssertionError):
                q.loopback_only(event, (object(),))
            with self.assertRaises(AssertionError):
                q.loopback_only(event, ())
        with self.assertRaises(AssertionError):
            q.loopback_only("socket.sendmsg", (object(), None))
        for bad_sendto in (
            (),
            (object(),),
            (object(), ("8.8.8.8", 53)),
            (object(), b"payload", ("8.8.8.8", 53)),
            (object(), b"payload", 0, ("8.8.8.8", 53)),
            (object(), b"payload", "/tmp/external.sock"),
        ):
            with self.assertRaises(AssertionError):
                q.loopback_only("socket.sendto", bad_sendto)
        with self.assertRaises(AssertionError):
            q.loopback_only("socket.getaddrinfo", ("example.invalid", 443, 0, 0, 0))
        with self.assertRaises(AssertionError):
            q.loopback_only("socket.gethostbyname", ("example.invalid",))
        with self.assertRaises(AssertionError):
            q.loopback_only("socket.gethostbyname", ())
        with self.assertRaises(AssertionError):
            q.loopback_only("socket.getnameinfo", (("8.8.8.8", 53), 0))
        with self.assertRaises(AssertionError):
            q.loopback_only("socket.getnameinfo", ())
        with self.assertRaises(AssertionError):
            q.loopback_only("socket.sethostname", ("external",))

        # Missing install check key in _build_proof fails closed to False instead of KeyError.
        builds = {
            "manager-sensei": {"revision": "a" * 40, "version": "0.1.0a1", "sha256": "1" * 64},
            "sensei-core": {"revision": "b" * 40, "version": "0.1.0", "sha256": "2" * 64},
        }
        proj = {"snapshot_digest": "3" * 64, "extractions": 1, "readers": {}, "evidence": "installed_offline"}
        proof = q._build_proof(
            builds=builds, projection=proj, rows=[], checks={"outside_checkout": True},
            unsupported_routes=["native_cli"],
        )
        self.assertEqual(proof["checks"], {
            "outside_checkout": True, "standalone_without_core": False, "explicit_opt_in": False,
        })

    def test_cli_audit_runners_block_outbound_connections(self):
        import subprocess
        import sys
        import qualify_sensei_core_install as q

        cli_tail = "from manager_sensei import cli\nraise SystemExit(cli.main(sys.argv[1:]))\n"
        self.assertTrue(q._LOOPBACK_CLI_RUNNER.endswith(cli_tail))
        self.assertTrue(q._OFFLINE_CLI_RUNNER.endswith(cli_tail))

        loopback_hook = q._LOOPBACK_CLI_RUNNER[:-len(cli_tail)]
        loopback_probe = loopback_hook + (
            "import socket\n"
            "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
            "try:\n"
            "    s.bind(('127.0.0.1', 0))\n"
            "    addr = s.getsockname()\n"
            "    assert s.sendmsg([b'ok'], [], 0, addr) == 2\n"
            "    assert s.sendto(b'ok', ('localhost', addr[1])) == 2\n"
            "    for action in (\n"
            "        lambda: s.connect(('8.8.8.8', 53)),\n"
            "        lambda: s.sendto(b'x', ('8.8.8.8', 53)),\n"
            "        lambda: s.sendmsg([b'x'], [], 0, ('8.8.8.8', 53)),\n"
            "    ):\n"
            "        try:\n"
            "            action()\n"
            "        except AssertionError:\n"
            "            pass\n"
            "        else:\n"
            "            raise SystemExit('non-loopback socket call was not blocked')\n"
            "finally:\n"
            "    s.close()\n"
        )
        proc = subprocess.run([sys.executable, "-I", "-B", "-c", loopback_probe],
                              capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        offline_hook = q._OFFLINE_CLI_RUNNER[:-len(cli_tail)]
        offline_probe = offline_hook + (
            "import socket\n"
            "try:\n"
            "    socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
            "except AssertionError:\n"
            "    pass\n"
            "else:\n"
            "    raise SystemExit('offline CLI hook allowed socket creation')\n"
            "try:\n"
            "    socket.getaddrinfo('127.0.0.1', 80)\n"
            "except AssertionError:\n"
            "    pass\n"
            "else:\n"
            "    raise SystemExit('offline CLI hook allowed getaddrinfo')\n"
        )
        proc2 = subprocess.run([sys.executable, "-I", "-B", "-c", offline_probe],
                               capture_output=True, text=True, timeout=15)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)

    def test_loopback_audit_hook_empirical_cpython_sendmsg(self):
        import subprocess
        import sys

        tests_dir = str(Path(__file__).resolve().parent)
        probe = (
            "import socket, sys\n"
            f"sys.path.insert(0, {tests_dir!r})\n"
            "import qualify_sensei_core_install as q\n"
            "observed = []\n"
            "def record(ev, args):\n"
            "    if ev == 'socket.sendmsg':\n"
            "        observed.append((len(args), type(args[1]).__name__, args[1]))\n"
            "sys.addaudithook(record)\n"
            "sys.addaudithook(q.loopback_only)\n"
            "sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
            "try:\n"
            "    sock.bind(('127.0.0.1', 0))\n"
            "    addr = sock.getsockname()\n"
            "    sent = sock.sendmsg([b'hi'], [], 0, addr)\n"
            "    assert sent == 2, sent\n"
            "    assert observed == [(2, 'tuple', addr)], observed\n"
            "    try:\n"
            "        sock.sendmsg([b'hi'], [], 0, ('8.8.8.8', 53))\n"
            "    except AssertionError:\n"
            "        pass\n"
            "    else:\n"
            "        raise SystemExit('external sendmsg was not blocked')\n"
            "finally:\n"
            "    sock.close()\n"
        )
        proc = subprocess.run([sys.executable, "-B", "-c", probe], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_verify_repo_pin_handles_symlinked_root_and_rejects_mismatch(self):
        import qualify_sensei_core_install as q
        from core_snapshot_fixtures import git as fixture_git

        with TemporaryDirectory() as directory:
            root = Path(directory)
            repo = Path(local_repo(root, "svc", {"retry_service.py": b"def service_invoke():\n    return 1\n"}))
            commit = fixture_git(repo, "rev-parse", "HEAD")
            tree = fixture_git(repo, "rev-parse", "HEAD^{tree}")
            link = root / "svc-link"
            link.symlink_to(repo)
            self.assertTrue(q._verify_repo_pin(link, {"id": "svc", "commit": commit, "tree": tree}))
            self.assertFalse(q._verify_repo_pin(link, {"id": "svc", "commit": commit, "tree": "0" * 40}))

    def test_loopback_ollama_server_works_with_unpatched_http_transport(self):
        import qualify_sensei_core_install as q
        from manager_sensei.planner_contracts import resolve_planner_routes

        with q._LoopbackOllamaServer({"pm-model": {"ok": True}}) as srv:
            cfg = q._loopback_cfg(srv.endpoint)
            routes, _ = resolve_planner_routes(cfg, env={}, require_credentials=True)
            transport = planner_transport.HttpStageTransport(env={})
            response = transport.call(
                routes["product"],
                [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
                max_response_bytes=4096,
            )
            self.assertEqual(json.loads(response.text), {"ok": True})
            self.assertEqual((response.prompt_tokens, response.completion_tokens, response.total_tokens), (50, 20, 70))
            self.assertEqual(len(srv.requests), 1)
            self.assertEqual(srv.errors, [])
