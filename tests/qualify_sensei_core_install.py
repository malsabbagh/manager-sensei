"""Explicit, offline installed Manager probe. Public unittest discovery skips this entry point."""
from __future__ import annotations

from argparse import ArgumentParser
from contextlib import contextmanager, redirect_stdout
from hashlib import sha256
from importlib import metadata, util
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import platform
import shutil
import subprocess
import sys

# An isolated interpreter omits the script directory. Load only the adjacent
# synthetic fixtures explicitly, and never add a Manager or Core source root.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from manager_sensei import cli
from manager_sensei.core import Refusal, canonical, sha
from manager_sensei.outbound_privacy import PrivacyRefusal, current_privacy, outbound_privacy
from manager_sensei.planner_provider import provider_integration
from test_planner_orchestrator import CFG
from test_sensei_core_2 import RetryImpactTests
from test_sensei_core_5 import planning_fixture, run_workspace


def offline(event, arguments):
    if event.startswith("socket."):
        raise AssertionError("network use in the installed offline probe")


def installed_command(*argv):
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "manager_sensei", *map(str, argv)],
        cwd=Path.cwd(), capture_output=True, text=True, timeout=45,
    )
    return result.returncode, json.loads(result.stdout)


def impact_probe(root, *, run):
    results = []
    for gateway, service in ((3, 3), (1, 3), (1, 1)):
        directory = root / f"gateway-{gateway}-service-{service}"
        directory.mkdir()
        fixture = RetryImpactTests()._setup(directory, gateway, service)
        (directory / "snapshot.json").write_bytes(fixture["raw"])
        for name in ("grant", "roots"):
            (directory / f"{name}.json").write_bytes(canonical(fixture[name]))
        bundle = directory / "input.json"
        bundle.write_bytes(canonical({"snapshot": "snapshot.json", "grant": "grant.json", "roots": "roots.json",
                                      "request": fixture["request"]}))
        code, output = run("initiative", "impact", "--input", bundle)
        decision = output["data"]
        assessment = decision["stories"]["repair"]["retry"]["retry-policy"]
        observed = sum(1 for _gateway in range(gateway) for _service in range(service) for _client in range(3))
        candidate = sum(1 for _gateway in range(gateway) for _client in range(3))
        assert (assessment["before"], assessment["projected"]) == (observed, candidate)
        expected = "residual_violation" if gateway == 3 else ("feasible" if service == 3 else "no_change")
        assert (code, assessment["status"]) == (3 if gateway == 3 else 0, expected)
        assert decision["delivery_authorized"] is False
        followups = assessment["followups"]
        assert [row["layer"] for row in followups] == (["gateway"] if gateway == 3 else [])
        assert all(row["authorized"] is False and row["scheduled"] is False for row in followups)
        results.append({"decision": assessment["status"], "initial_attempts": observed,
                        "candidate_attempts": candidate, "authorized": False, "followups": len(followups)})
    return results


def conflict_probe(root):
    inputs, _ = planning_fixture(root)
    (root / "snapshot.json").write_bytes(inputs["raw"])
    for key in ("grant", "roots"):
        (root / f"{key}.json").write_bytes(canonical(inputs[key]))
    bundle = root / "input.json"
    request = inputs["request"]
    request["stories"][1]["predecessors"] = []
    observations = {}
    for name in ("disjoint", "overlap", "ordered"):
        if name == "overlap":
            request["stories"][1]["edits"] = request["stories"][0]["edits"]
        elif name == "ordered":
            request["stories"][1]["predecessors"] = ["S1"]
        bundle.write_bytes(canonical({"snapshot": "snapshot.json", "grant": "grant.json", "roots": "roots.json",
                                      "request": request}))
        code, output = installed_command("initiative", "impact", "--input", bundle)
        result = output["data"]
        expected = {"disjoint": [["S1", "S2"]], "overlap": [], "ordered": [["S1"], ["S2"]]}[name]
        assert result["parallel_batches"] == expected and code == (3 if name == "overlap" else 0)
        assert result["delivery_authorized"] is False
        observations[name] = {"batches": [len(group) for group in expected], "status": result["status"]}
    return observations


def workspace_cli(config):
    from manager_sensei.planner_evidence import EvidenceRefusal

    def call(workspace, namespace, **options):
        command = ["workspace", "resume", "--sensei-dir", str(workspace), "--run-namespace", namespace,
                   "--planner-config", str(config), "--replan-changed-stages"]
        output = StringIO()
        with redirect_stdout(output):
            code = cli.main(command)
        obj = json.loads(output.getvalue())
        if not obj["ok"]:
            error = obj["error"]
            if error["code"] == "planner_evidence_refused":
                raise EvidenceRefusal()
            raise Refusal(error["code"], error["message"], code)
        return obj["data"]

    return call


def core_snapshot(root, inputs):
    from sensei_core.artifacts import verify_snapshot
    from sensei_core.artifacts.projection import project_graphs
    from sensei_core.knowledge.index import Grant, index

    grant = {k: v for k, v in inputs["grant"].items() if k != "snapshot_digest"}
    grant["producer"] = "sensei-core"
    cache = root / "source-cache"
    cache.mkdir(mode=0o700)
    graphs = {}
    observations = []
    for pin in grant["repositories"]:
        repo = pin["id"]
        options = {
            "commit": pin["commit"], "tree": pin["tree"], "cache_parent": cache,
            "grant": Grant("manager-fixture", repo, grant["policy_digest"], tuple(grant["paths"][repo])),
        }
        cold = index(inputs["roots"][repo], **options)
        warm = index(inputs["roots"][repo], **options)
        assert cold.graph.identity == warm.graph.identity
        assert cold.report["status"] == "stored" and warm.report["status"] == "hit", (
            cold.report["reason"], warm.report["reason"],
        )
        assert warm.report["syntax_misses"] == 0 and warm.report["gaps"] == 0
        observations.append({"cold": cold.report["status"], "warm": warm.report["status"],
                             "warm_syntax_misses": warm.report["syntax_misses"]})
        graphs[repo] = warm.graph
    record = project_graphs(graphs, grant=grant, roots=inputs["roots"])
    raw = canonical(record)
    grant["snapshot_digest"] = record["digest"]
    assert verify_snapshot(raw, grant=grant, roots=inputs["roots"])["status"] == "verified"
    return inputs | {"grant": grant, "raw": raw}, observations, lambda: shutil.rmtree(cache)


class CoreCapabilities:
    """Translate Manager's closed fixture request into the explicitly installed route contract."""
    endpoint = "http://127.0.0.1:11434/api/chat"

    def __init__(self):
        from sensei_core.config import Plan
        from sensei_core.providers import Registry
        self.plan = Plan("local-ollama", "fixture-endpoint", None, None, (), 8, True, "fail_closed", ())
        self.registry = Registry.from_document({
            "version": 1, "profiles": [
                {"provider": "local-ollama", "model": model, "mode": "api", "requires_network": True,
                 "reasoning": [], "schemas": True, "tools": False,
                 "limits": {"max_input_bytes": 1048576, "max_output_bytes": 1048576},
                 "endpoint": {"ref": "fixture-endpoint", "url": self.endpoint}}
                for model in ("pm-model", "arch-model", "tl-model")
            ],
        })

    def confirm(self, request):
        from sensei_core.providers import Selection, resolve_route

        if (request.provider != "local-ollama" or request.transport != "api" or request.protocol != "ollama"
                or request.endpoint_profile != sha(self.endpoint) or request.options
                or set(request.required) != {"bounded_io", "json_object"}):
            return None
        selected = Selection.from_document({
            "version": 1, "mode": "api", "model": request.model, "schemas": True,
            "limits": {"max_input_bytes": request.request_bytes, "max_output_bytes": request.response_bytes},
        })
        route = resolve_route(self.registry, self.plan, selected, trusted_origins=(request.origin,))
        return request.digest if route.profile.endpoint_url == self.endpoint else None


@contextmanager
def core_integrations():
    from sensei_core.privacy import PrivacySession

    session = PrivacySession()
    with outbound_privacy(lambda: session, require_clean=session.require_clean, policy_sha256="a" * 64,
                          check_access=lambda destination, paths: bool(destination)), provider_integration(
        CoreCapabilities(), policy_sha256="b" * 64, task_sha256="c" * 64, authorize=lambda request: True,
    ):
        projected = current_privacy().project({"note": "Contact fixture@example.invalid."},
                                              destination="manager:fixture")
        assert projected.changed and "fixture@example.invalid" not in projected.value["note"]
        session.require_clean(projected.value)
        try:
            current_privacy().verify({"note": "[SENSEI-00000000000000000000000000000000-1]"})
        except PrivacyRefusal:
            pass
        else:
            raise AssertionError("foreign alias accepted")
        yield


def main():
    parser = ArgumentParser()
    parser.add_argument("mode", choices=["standalone", "fixture", "integrated"])
    args = parser.parse_args()
    sys.addaudithook(offline)
    imported = Path(cli.__file__).resolve()
    assert not (Path.cwd() / "manager_sensei").exists() and not (Path.cwd() / ".git").exists()
    assert imported.is_relative_to(Path(sys.prefix).resolve()), "Manager must load from the selected wheel"
    core = util.find_spec("sensei_core")
    assert (core is not None) == (args.mode == "integrated")
    if core is not None:
        assert Path(core.origin).resolve().is_relative_to(Path(sys.prefix).resolve())
    report = {"schema": "sensei.manager.offline-qualification/1", "mode": args.mode,
              "manager": metadata.version("manager-sensei"), "platform": platform.system(),
              "python": platform.python_version(), "outside_checkout": not Path.cwd().is_relative_to(imported.parent),
              "unsupported_routes": ["live_api", "live_native_cli"],
              "core": metadata.version("sensei-core") if core else None}
    with TemporaryDirectory(prefix="manager-174-proof-") as directory:
        root = Path(directory).resolve()
        impacts = root / "impacts"
        impacts.mkdir()
        report["impact"] = impact_probe(impacts, run=installed_command)
        conflicts = root / "conflicts"
        conflicts.mkdir()
        report["conflicts"] = conflict_probe(conflicts)
        if args.mode != "standalone":
            case = root / "workspace-probe"
            case.mkdir()
            inputs, request = planning_fixture(case)
            config = case / "config.json"
            config.write_bytes(canonical(CFG))
            if args.mode == "integrated":
                inputs, report["cache"], evict = core_snapshot(case, inputs)
                report["workspace"] = run_workspace(case, inputs, request, integrations=core_integrations,
                                                    resume=workspace_cli(config), evict=evict)
                report["privacy"] = "installed_task_verifier"
                report["capabilities"] = "installed_local_registry"
                report["transport"] = "manager_http_with_fixture_opener"
            else:
                report["workspace"] = run_workspace(case, inputs, request, resume=workspace_cli(config))
                report["privacy"] = "fixture_only"
                report["capabilities"] = "fixture_only"
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
