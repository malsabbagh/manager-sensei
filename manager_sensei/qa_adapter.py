"""QASensei's public candidate/run/export interface and native v1 bundle."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile

from .core import (
    HEX, KEYED_CODE_PROFILE, NATIVE_EVIDENCE, Refusal, behavior_digest, canonical, closed, ident, native_details, parse,
    qa_manifest_entries, replay_receipt, require, sha, validate_candidate,
)
from .qa_install import qualified_build, qualify_installation
from .native import check, digest, fields, file_digest, freeze, invoke, read

COMPONENT = "qa-sensei"
RECEIPT_SECTIONS = ("check_receipts", "effect_trace", "qualification_report")
EXPORT_FIELDS = ("schema", "task_id", "suite", "workflow_id", "candidate_commit", "candidate",
                 "environment_ref", "checks", "coverage", "verdict", "execution_status",
                 "plan_sha256", "native_receipt", "manifest")


def bundle_bytes(bundle, relative):
    """Open each native bundle component relative to its already-open parent."""
    parts = relative.split("/")
    check(all(part and part not in (".", "..") for part in parts) and "\\" not in relative,
          "Invalid QA bundle artifact location.")
    directories = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        parent = os.open(bundle, directories)
        stack.callback(os.close, parent)
        for part in parts[:-1]:
            parent = os.open(part, directories, dir_fd=parent)
            stack.callback(os.close, parent)
        return read(parts[-1], dir_fd=parent)


def completion_marker(bundle, plan_sha256):
    """Read the original commit marker, separately from the manifest's leaves."""
    try:
        raw = bundle_bytes(bundle, "COMPLETE")
    except (OSError, Refusal) as exc:
        raise Refusal("native_evidence", "QASensei has no readable completion marker for this operation.", 3) from exc
    marker = parse(raw)
    closed(marker, ("version", "kind", "state", "plan_sha256"), "QA completion marker")
    check(type(marker["version"]) is int and marker["version"] == 1
          and marker["kind"] == "qa_run_marker" and marker["state"] == "complete"
          and marker["plan_sha256"] == plan_sha256, "The QA completion marker does not commit the reserved plan.")
    return raw


def frozen_plan(raw):
    plan = parse(raw)
    closed(plan, ("version", "kind", "created_at", "spec", "candidate", "checks", "environment"), "QA plan")
    check(type(plan["version"]) is int and plan["version"] == 1 and plan["kind"] == "qa_plan", "Unsupported QASensei plan.")
    spec = plan["spec"]
    closed(spec, ("version", "workflow_id", "repository", "candidate_commit", "checks"), "QA spec")
    check(type(spec["version"]) is int and spec["version"] == 1 and type(spec["checks"]) is list
          and 1 <= len(spec["checks"]) <= 32 and type(plan["checks"]) is list
          and len(plan["checks"]) == len(spec["checks"]), "Incomplete frozen QA inventory.")
    ids = set()
    for item, fingerprint in zip(spec["checks"], plan["checks"]):
        closed(item, ("id", "required", "argv", "expected", "fixtures", "timeout_seconds"), "QA check")
        closed(fingerprint, ("id", "executable", "fixtures"), "QA check fingerprint")
        check(type(item["id"]) is str and item["id"] not in ids and item["id"] == fingerprint["id"]
              and type(item["required"]) is bool and type(item["expected"]) is dict
              and type(item["fixtures"]) is list and type(fingerprint["fixtures"]) is list, "Conflicting QA check inventory.")
        ids.add(item["id"])
        for fixture in fingerprint["fixtures"]:
            closed(fixture, ("path", "sha256", "size"), "QA fixture")
            check(type(fixture["path"]) is str and type(fixture["sha256"]) is str and HEX.fullmatch(fixture["sha256"])
                  and type(fixture["size"]) is int and fixture["size"] >= 0, "Invalid frozen QA fixture.")
        check([f["path"] for f in fingerprint["fixtures"]] == item["fixtures"], "Frozen QA fixtures differ from the check.")
    return plan


def witnessed_mismatch(check):
    expected, observed = check["expected"], check["observed"]
    if (check["status"] != "failed" or not expected or observed.keys() != expected.keys()
            or canonical(observed) == canonical(expected)):
        return False
    if check["reported_status"] == "passed":
        return check["reason"] == "expected_mismatch" and check["exit_code"] == 0
    return check["reported_status"] == "failed" and (
        (check["reason"] == "reported_failed" and check["exit_code"] == 0)
        or (check["reason"] == "nonzero_exit" and check["exit_code"] == 1))


def held_failure(journal, intent, receipt):
    """Read a witnessed mismatch independently of an unresolved QA effect."""
    native = native_details(intent)
    failed = {key for key, outcome in receipt["criteria"].items() if outcome == "failed"}
    if (not native or native["component"] != COMPONENT or intent.get("profile_ref") != "cli:qa-sensei"
            or native.get("require_verify_export") is not True or native["settings"].get("expected_verdict") != "passed"
            or not failed or receipt["effects"] != "unknown" or receipt["obligations"] != ["resolve QA evidence or effects"]):
        return False
    # The snapshot checked the retained bytes, including all manifest leaves.
    # Use the original verified check, never a criterion label or the live bundle.
    refs = {a["kind"]: a["sha256"] for a in receipt["artifacts"]}
    required = NATIVE_EVIDENCE["qa"] | {"qa_complete_marker"}
    sections = set(RECEIPT_SECTIONS).intersection(intent["task"]["required_evidence"])
    if (len(refs) != len(receipt["artifacts"]) or refs.keys() != (required | sections)
            or len({refs[k] for k in required}) != len(required)
            or any(refs[k] != refs["native_receipt"] for k in sections)):
        return False
    if not journal._recorded(intent["operation_id"], intent["revision"], "dispatch.v1",
                             task_id=receipt["task_id"], settings=native["settings"]):
        return False
    try:
        report = parse(journal.artifact(refs["native_receipt"]))
        gate = parse(journal.artifact(refs["qa_gate"]))
        if type(report) is not dict:
            return False
        original, recorded = report.get("candidate"), receipt["candidate"]
        if (type(original) is not dict or type(recorded) is not dict
                or any(type(original.get(k)) is not str or original[k] != recorded.get(k)
                       for k in ("repository", "commit", "tree"))):
            return False
        return (gate["evidence_integrity"] == "passed" and gate["execution_status"] == "completed"
                and gate["receipt"]["sha256"] == refs["native_receipt"]
                and gate["manifest"]["sha256"] == refs["qa_bundle_manifest"]
                and gate["verdict"] == report["verdict"] == "failed"
                and report["candidate_unchanged"] is True and report["error"] is None
                and report["plan_sha256"] == native["settings"]["plan_sha256"]
                and report["workflow_id"] == receipt["workflow_id"]
                and any(c["required"] is True and c["id"] in failed and c["timeout"] is False
                        and c["output_capped"] is False and type(c["observed"]) is dict and type(c["expected"]) is dict
                        and witnessed_mismatch(c)
                        for c in report["checks"]))
    except (Refusal, KeyError, TypeError, ValueError, RecursionError):
        return False


def _oracle(plan):
    # Timestamps and the assessed Git revision vary between the two runs.
    # A candidate digest alone omits check IDs, arguments and expected values.
    return canonical([plan["spec"]["checks"], plan["checks"], plan["environment"]])


def _check_keyed_oracle(h, journal, frozen):
    plan = approved_plan(h, journal)
    baselines = [t for t in plan["tasks"] if t["required_capabilities"] == ["qualify_route"]]
    check(len(baselines) == 1 and plan["routes"]["code"]["profile_ref"] == KEYED_CODE_PROFILE,
          "Restore the keyed QA qualification.")
    baseline = baselines[0]
    row = journal._rows()[baseline["task_id"]]
    red = replay_receipt(row, native=True)
    check(row["state"] == "passed" and red and not journal._evidence_blocker(red, baseline, plan, row),
          "Restore the original baseline qualification.")
    manifests = [a for a in red["artifacts"] if a["kind"] == "qa_bundle_manifest"]
    check(len(manifests) == 1, "Restore the original QA manifest.")
    manifest = parse(journal.artifact(manifests[0]["sha256"]))
    operation = journal.operation(red["handoff_operation_id"], kind="dispatch.v1")
    check(operation and manifest["plan_sha256"] == operation["native"]["settings"]["plan_sha256"],
          "Restore the original QA plan.")
    before = frozen_plan(journal.artifact(manifest["plan_sha256"]))
    require(_oracle(before) == _oracle(frozen)
            and all(red["candidate"][k] == h["candidate"][k] for k in ("fixture_sha256", "environment_sha256")),
            "qa_oracle_changed", "Use the exact baseline checks, fixtures, runner and environment.", 3)


def prepare(h, settings, root, journal):
    imported = "bundle" in settings
    fields = ["bundle", "export", "export_sha256"] if imported else ["plan"]
    closed(settings, fields + ["plan_sha256", "suite", "expected_verdict"], "QA dispatch")
    check(h["profile_ref"] == "cli:qa-sensei", "The QA route must select cli:qa-sensei.")
    ident(settings["suite"], "QA suite")
    baseline = "baseline" in h["task"]["inputs"] and "candidate" not in h["task"]["inputs"]
    check(settings["expected_verdict"] == "passed" or (baseline and settings["expected_verdict"] == "failed"),
          "Only a baseline qualification can expect a failed verdict.")
    if imported:
        bundle = Path(settings["bundle"]).resolve()
        exported = parse(freeze(root, "export.json", settings["export"], settings["export_sha256"]))
        closed(exported, EXPORT_FIELDS, "sensei.qa/1.0 export")
        check(exported["schema"] == "sensei.qa/1.0", "Unsupported QA export version.")
        source = bundle / "plan.json"
    else:
        bundle, source = root / "bundle", settings["plan"]
    frozen = frozen_plan(freeze(root, "plan.json", source, settings["plan_sha256"]))
    spec = frozen["spec"]
    candidate = h["candidate"]
    target = h["source"]["base_commit"] if baseline else (candidate or {}).get("commit")
    check(spec["workflow_id"] == h["workflow_id"] and spec["repository"] == h["source"]["repository"]
          and spec["candidate_commit"] == target, "The QA plan belongs to another workflow or candidate.")
    required = {c["id"] for c in spec["checks"] if c["required"] is True}
    check(set(h["task"]["acceptance"]) <= required, "Each QA criterion needs a required native check with its ID.")
    if not baseline and journal._workflow()[0]["routes"]["code"]["profile_ref"] == KEYED_CODE_PROFILE:
        _check_keyed_oracle(h, journal, frozen)
    elif not baseline:
        for previous in journal._rows().values():
            if previous["state"] != "passed":
                continue
            receipt = json.loads(previous["receipt"])
            native = next((r for r in receipt["artifacts"] if r["kind"] == "qa_bundle_manifest"), None)
            if not native:
                continue
            manifest = parse(journal.artifact(native["sha256"]))
            before = frozen_plan(journal.artifact(manifest["plan_sha256"]))
            oracle = {sc["id"]: (sc, pc["fixtures"]) for sc, pc in zip(before["spec"]["checks"], before["checks"])}
            for sc, pc in zip(spec["checks"], frozen["checks"]):
                if sc["id"] in oracle:
                    check(canonical([sc, pc["fixtures"]]) == canonical(oracle[sc["id"]]),
                          "The previously qualified QA check or its fixtures changed.")
    return {"run_ref": str(bundle), "require_verify_export": True}


# Canonical CLI documents from the four-wheel pilot at QA 8e81258c.
# These bind the public behavior surface, independent of the launcher hash.
CAPABILITIES_SHA = "9613bd28954390f738632c8fe0ef45550cff449fb23b42cf38f689816a610ee9"
SCHEMA_SHA = {
    "export": "5ebcbaa73122d1f54bff1231981e0cfd5cec7f9897f350109a32ad30d8d60d0c",
    "candidate": "16b5f8ddafb43d6050261338f4cd0a1700d4852b9506012f1245565b1d73475a",
}


def capabilities(h, *, qualify=False):
    n = h["native"]
    try:
        code, raw = invoke(n["tool"], ["capabilities", "--json"], n["root"])
        response = fields(parse(raw), ("schema", "runner_profile", "schemas", "operations"), "QA capabilities")
    except (Refusal, OSError) as exc:
        if qualify:
            raise Refusal("qa_capabilities_unknown", "Cannot read the QA operation inventory.", 3) from exc
        raise
    if qualify:
        require(code == 0 and all(type(response[k]) is list and all(type(v) is str for v in response[k])
                                  for k in ("schemas", "operations")), "qa_capabilities_unknown",
                "Cannot read the QA operation inventory.", 3)
        require({"candidate", "run", "gate", "export", "verify-export", "schema"} <= set(response["operations"]),
                "qa_unsupported", "The selected QA CLI lacks a required operation.", 3)
        require(sha(response) == CAPABILITIES_SHA, "qa_unqualified",
                "The QA source profile, contract or limits differ from qualification.", 3)
    check(code == 0 and response["schema"] == "sensei.qa.capabilities/1.0"
          and response["runner_profile"] == "python-json-check/1"
          and {"sensei.candidate/1.0", "sensei.qa/1.0"} <= set(response["schemas"])
          and {"candidate", "run", "gate", "export"} <= set(response["operations"]),
          "The selected QASensei CLI does not support the pinned v1 interface.")
    if "schema" in response["operations"]:
        candidate_fields = {"schema", "repository", "base_commit", "commit", "tree", "diff_sha256", "dirty",
                            "untracked_sha256", "fixture_sha256", "environment_sha256"}
        for name, required_fields, version in (("export", set(EXPORT_FIELDS), "sensei.qa/1.0"),
                                      ("candidate", candidate_fields, "sensei.candidate/1.0")):
            try:
                code, raw = invoke(n["tool"], ["schema", name], n["root"])
                schema = parse(raw)
            except (Refusal, OSError) as exc:
                if qualify:
                    raise Refusal("qa_capabilities_unknown", "Cannot read the QA schema.", 3) from exc
                raise
            if qualify:
                require(code == 0 and sha(schema) == SCHEMA_SHA[name], "qa_unqualified",
                        "The QA schema differs from qualification.", 3)
            check(code == 0 and schema["additionalProperties"] is False and set(schema["required"]) == required_fields
                  and schema["properties"]["schema"].get("const") == version,
                  "The installed QA contract needs compatibility qualification.")
    if n.get("require_verify_export") is True:
        check("verify-export" in response["operations"], "Fresh QA work requires native verify-export support.")
    return response if qualify else response["operations"]


def approved_plan(h, journal):
    plan, _ = journal._workflow()
    check(journal._recorded(None, 1, "native_init.v1", plan=plan)
          and behavior_digest(plan) == h["behavior_digest"]
          and h["workflow_id"] == plan["workflow_id"] and h["source"] == plan["source"]
          and h["profile_ref"] == plan["routes"]["qa"]["profile_ref"] == "cli:qa-sensei"
          and any(t["task_id"] == h["task_id"] and canonical(t) == canonical(h["task"]) for t in plan["tasks"]),
          "The original QA authority or plan changed.")
    return plan


LEGACY_ADMISSION = "sensei.manager.qa-admission/1.0"
PINNED_ADMISSION = "sensei.manager.qa-admission/1.1"


def required_installation(h, journal):
    """Select the runtime requirement from the approved plan, even on old journals."""
    n = h["native"]
    if "bundle" in n["settings"]:
        return None
    plan = approved_plan(h, journal)
    if plan["routes"]["code"]["profile_ref"] != KEYED_CODE_PROFILE:
        return None
    expected = qualified_build()
    if "qa_admission" in n:
        saved = n["qa_admission"]
        check(type(saved) is dict, "Damaged QA admission record.")
        if saved.get("schema") == LEGACY_ADMISSION:
            check("installation" not in saved, "Damaged legacy QA admission contains installation evidence.")
        else:
            check(saved.get("schema") == PINNED_ADMISSION, "Unsupported QA admission schema.")
            check(saved.get("installation") == expected, "QA installation evidence is missing or changed.")
    return expected


def check_installation(native, expected):
    if expected is not None:
        check(qualify_installation(native["tool"]) == expected, "The QA installation changed.")


def admit(h, journal):
    """Qualify a new local QA run. Never execute a product or export a bundle here."""
    n, task = h["native"], h["task"]
    require(task["role"] == "qa" and not task["write_paths"]
            and set(task["permitted_effects"]) == {"read_source", "local_test"},
            "qa_scope", "QA requires read_source and local_test without write authority.", 3)
    plan = approved_plan(h, journal)
    installation = required_installation(h, journal)
    check_installation(n, installation)
    offered = capabilities(h, qualify=True)
    limits = offered["limits"]
    raw = read(Path(n["root"]) / "plan.json")
    check(len(raw) <= limits["plan_bytes"] and digest(raw) == n["settings"]["plan_sha256"],
          "The frozen QA plan changed or exceeds the qualified limit.")
    checks = frozen_plan(raw)["spec"]["checks"]
    check(len(checks) <= limits["checks"] and all(
        type(item["timeout_seconds"]) in (float, int)
        and 1 <= item["timeout_seconds"] <= limits["timeout_seconds_per_check"] for item in checks
    ), "A required QA timeout exceeds the qualified limit.")
    check(file_digest(n["tool"]["path"]) == n["tool"]["sha256"], "The QA launcher changed during admission.")
    check_installation(n, installation)
    identity = {"schema": LEGACY_ADMISSION}
    if installation is not None:
        identity = {"schema": PINNED_ADMISSION, "installation": installation}
    check(canonical(approved_plan(h, journal)) == canonical(plan), "QA authority changed during admission.")
    return {**identity, "status": "supported", "role": "qa",
            "operation": task["required_capabilities"][0], "destination": "trusted_local_process_group",
            "launcher_sha256": n["tool"]["sha256"], "plan_sha256": digest(raw),
            "capabilities_sha256": sha(offered), "schemas_sha256": SCHEMA_SHA.copy(),
            "profile_sha256": sha(plan["routes"]["qa"]), "authority_sha256": sha(plan["approvals"]),
            "policy_sha256": h["behavior_digest"], "runner_profile": offered["runner_profile"],
            "limits": limits, "handoffs": plan["limits"]}


def launch(h, journal):
    n = h["native"]
    root = Path(n["root"])
    settings = n["settings"]
    if "bundle" in settings:
        return
    check(digest(read(root / "plan.json")) == settings["plan_sha256"], "The frozen QA plan changed.")
    candidate_file = root / "candidate.json"
    check(admit(h, journal) == n["qa_admission"], "QA admission changed before candidate selection.")
    code, _ = invoke(n["tool"], ["candidate", "--plan", root / "plan.json", "--base-commit",
                                  h["source"]["base_commit"], "--out", candidate_file], root)
    check(code == 0, "QASensei refused the frozen plan or candidate.")
    shared = validate_candidate(parse(read(candidate_file)), h["source"])
    if "candidate" in h["task"]["inputs"]:
        check(shared == h["candidate"], "QASensei selected another source, fixture or environment.")
    else:
        check(shared["commit"] == h["source"]["base_commit"], "Qualification needs the frozen baseline.")
    check(admit(h, journal) == n["qa_admission"], "QA admission changed before execution.")
    if "candidate" in h["task"]["inputs"] and n["qa_admission"]["schema"] == PINNED_ADMISSION:
        # Recheck the retained authority after the external probes. Do not
        # keep a transaction open across a candidate check or execution.
        with journal._read_transaction():
            raw = read(root / "plan.json")
            check(digest(raw) == settings["plan_sha256"], "The frozen QA plan changed before execution.")
            _check_keyed_oracle(h, journal, frozen_plan(raw))
    invoke(n["tool"], ["run", "--plan", root / "plan.json", "--plan-sha256", settings["plan_sha256"],
                       "--out", n["run_ref"]], root, timeout=2010)


def observe(h, journal, evidence):
    n = h["native"]
    root, bundle = Path(n["root"]), Path(n["run_ref"])
    settings = n["settings"]
    candidate_file = root / "candidate.json"
    marker_raw = completion_marker(bundle, settings["plan_sha256"])
    imported = "bundle" in settings
    if imported:
        # Retained imports keep the pinned export; they never regenerate it.
        raw = read(root / "export.json")
        check(digest(raw) == settings["export_sha256"], "The retained native export changed.")
    # Recheck before export even when resuming a completed producer. Older
    # reservations without the requirement retain their original read path.
    installation = required_installation(h, journal)
    check_installation(n, installation)
    if not imported and "qa_admission" in n:
        current = admit(h, journal)
        if installation is not None and n["qa_admission"]["schema"] == LEGACY_ADMISSION:
            # Compare only the old fields after checking today's build. The
            # original reservation cannot acquire historical package evidence.
            current.pop("installation")
            current["schema"] = LEGACY_ADMISSION
        check(current == n["qa_admission"], "QA admission changed before export.")
        verify_export = True  # The qualified inventory requires native verification.
    else:
        operations = capabilities(h) if imported or n.get("require_verify_export") is True else ()
        verify_export = "verify-export" in operations
    if not imported:
        code, raw = invoke(n["tool"], ["export", "--bundle", bundle, "--candidate", candidate_file,
                                       "--task-id", h["task_id"], "--suite", settings["suite"]], root)
        check(code == 0, "QASensei could not verify and export the reserved bundle.")
    if verify_export:
        data = parse(raw)
        expected = h["candidate"] if "candidate" in h["task"]["inputs"] else data["candidate"]
        with tempfile.TemporaryDirectory(dir=root) as scratch:
            directory = Path(scratch)
            target, original = directory / "expected.json", directory / "original.json"
            target.write_bytes(canonical(expected))
            original.write_bytes(raw)
            check_installation(n, installation)
            code, verified = invoke(n["tool"], ["verify-export", "--bundle", bundle, "--export", original,
                "--export-sha256", digest(raw), "--plan-sha256", settings["plan_sha256"],
                "--candidate", target, "--suite", settings["suite"], "--task-id", h["task_id"]], root)
        check(code == 0 and verified == raw, "QASensei could not reproduce the pinned native export bytes.")
    check_installation(n, installation)
    gate_code, gate_raw = invoke(n["tool"], ["gate", "--bundle", bundle], root)
    check_installation(n, installation)
    gate = parse(gate_raw)
    data = parse(raw)
    closed(data, EXPORT_FIELDS, "sensei.qa/1.0 export")
    fields(gate, ("execution_status", "evidence_integrity", "verdict", "receipt", "manifest"), "QA gate")
    check(gate["verdict"] in ("passed", "failed", "incomplete"), "Unrecognized native QA gate verdict.")
    for ref in (gate["receipt"], gate["manifest"], data["native_receipt"], data["manifest"]):
        closed(ref, ("path", "bytes", "sha256", "media_type", "producer", "created_at"), "QA artifact reference")
    candidate = validate_candidate(data["candidate"], h["source"])
    check(gate["execution_status"] == "completed" and gate["evidence_integrity"] == "passed"
          and gate["verdict"] == data["verdict"] and gate_code == {"passed": 0, "failed": 1, "incomplete": 2}[gate["verdict"]]
          and gate["receipt"]["sha256"] == data["native_receipt"]["sha256"]
          and gate["manifest"]["sha256"] == data["manifest"]["sha256"], "Native QA gate conflicts with the export.")
    check(data["schema"] == "sensei.qa/1.0" and data["execution_status"] == "completed"
          and data["workflow_id"] == h["workflow_id"] and data["task_id"] == h["task_id"]
          and data["suite"] == settings["suite"] and data["plan_sha256"] == settings["plan_sha256"]
          and ("bundle" in settings or candidate == parse(read(candidate_file))) and data["candidate_commit"] == candidate["commit"]
          and data["environment_ref"] == candidate["environment_sha256"]
          and (candidate["commit"] != candidate["base_commit"] or candidate["diff_sha256"] == digest(b"")), "QA export identity mismatch.")
    target = h["candidate"]
    check(candidate == target if "candidate" in h["task"]["inputs"] else candidate["commit"] == h["source"]["base_commit"],
          "QA export differs from the reserved candidate.")
    receipt_path, manifest_path = bundle / "receipt.json", bundle / "manifest.json"
    receipt_raw, manifest_raw = bundle_bytes(bundle, "receipt.json"), bundle_bytes(bundle, "manifest.json")
    receipt, manifest = parse(receipt_raw), parse(manifest_raw)
    closed(receipt, ("version", "kind", "producer", "workflow_id", "started_at", "ended_at", "candidate",
                     "candidate_unchanged", "plan_sha256", "runner_sha256", "environment", "checks",
                     "artifact_manifest", "counts", "verdict", "error"), "native QA receipt")
    closed(manifest, ("version", "kind", "plan_sha256", "receipt_sha256", "artifacts"), "native QA manifest")
    native_digest = digest(receipt_raw)
    origin = Path(data["native_receipt"]["path"])
    check(origin.is_absolute() and Path(data["manifest"]["path"]) == origin.with_name("manifest.json")
          and data["native_receipt"]["created_at"] == data["manifest"]["created_at"] == receipt["ended_at"],
          "Native ArtifactRef provenance conflicts with its receipt.")
    check(receipt["version"] == 1 and receipt["kind"] == "qa_report" and receipt["producer"] == "qasensei"
          and receipt["plan_sha256"] == settings["plan_sha256"] and receipt["workflow_id"] == h["workflow_id"]
          and receipt["candidate"]["commit"] == candidate["commit"] and receipt["candidate"]["tree"] == candidate["tree"]
          and sha(receipt["environment"]) == candidate["environment_sha256"]
          and manifest["version"] == 1 and manifest["kind"] == "qa_bundle_manifest"
          and manifest["receipt_sha256"] == native_digest and manifest["plan_sha256"] == settings["plan_sha256"],
          "The native receipt, manifest and export disagree.")
    # Keep the transitive bytes referenced by the *native* manifest (up to 32 two-stream checks).
    paths = {}
    transitive = {}
    for item in qa_manifest_entries(manifest):
        check(item["path"] not in paths, "Duplicate QA bundle artifact location.")
        content = bundle_bytes(bundle, item["path"])
        key = digest(content)
        check(item["sha256"] == key and type(item["size"]) is int and item["size"] == len(content),
              "QA manifest binds different bytes.")
        transitive[key] = content
        paths[item["path"]] = key
    check(paths.get("receipt.json") == native_digest and paths.get("plan.json") == settings["plan_sha256"],
          "QA manifest omits required native evidence.")
    frozen = frozen_plan(transitive[paths["plan.json"]])
    fixtures = {item["path"]: item["sha256"] for c in frozen["checks"] for item in c["fixtures"]}
    check(frozen["candidate"] == receipt["candidate"] and candidate["repository"] == receipt["candidate"]["repository"]
          and candidate["dirty"] is False and candidate["untracked_sha256"] == sha([])
          and candidate["fixture_sha256"] == sha(fixtures), "The exported shared candidate differs from the QA plan.")
    spec = frozen["spec"]
    checks = receipt["checks"]
    check(type(checks) is list and type(data["checks"]) is list
          and len(checks) == len(spec["checks"]) == len(data["checks"]), "Incomplete QA check inventory.")
    outcomes = {}
    for rc, sc, exported in zip(checks, spec["checks"], data["checks"]):
        closed(rc, ("check_spec_sha256", "id", "required", "argv", "cwd", "started_at", "ended_at", "elapsed_seconds",
                    "exit_code", "timeout", "output_capped", "expected", "observed", "effects", "reported_status",
                    "status", "reason", "stdout", "stderr"), "native QA check receipt")
        check(type(rc["effects"]) is list and type(rc["observed"]) is dict and type(rc["timeout"]) is bool
              and type(rc["output_capped"]) is bool, "Invalid native QA check observations.")
        for stream in ("stdout", "stderr"):
            closed(rc[stream], ("path", "sha256", "size"), "native QA check stream")
        status = rc["status"]
        check(rc["id"] == sc["id"] and rc["required"] is sc["required"] and rc["id"] not in outcomes
              and status in {"passed", "failed", "blocked", "skipped", "flaky", "not_run"}
              and rc["check_spec_sha256"] == digest(canonical(sc) + b"\n")
              and canonical(rc["expected"]) == canonical(sc["expected"])
              and all(paths.get(rc[k]["path"]) == rc[k]["sha256"] for k in ("stdout", "stderr")),
              "A QA check differs from its frozen specification or evidence.")
        projection = {"id": rc["id"], "execution": "completed" if rc["exit_code"] is not None else "not_run",
                      "outcome": status, "expected": rc["expected"], "observed": rc["observed"],
                      "check_spec_sha256": rc["check_spec_sha256"], "evidence_refs": [native_digest],
                      "effects": rc["effects"]}
        check(canonical(exported) == canonical(projection), "A QA check conflicts with its native receipt.")
        outcomes[rc["id"]] = status
    expected_coverage = {"required": sum(c["required"] for c in checks),
                         "executed": sum(c["exit_code"] is not None for c in checks),
                         "not_run": sum(c["exit_code"] is None for c in checks)}
    verdict = data["verdict"]
    check(canonical(data["coverage"]) == canonical(expected_coverage) and verdict == receipt["verdict"]
          and verdict in {"passed", "failed", "incomplete"}, "QA verdict or coverage conflict.")
    check(completion_marker(bundle, settings["plan_sha256"]) == marker_raw,
          "The QA completion marker changed while collecting evidence.")
    evidence.add("qa_export", raw, root / "export.stdout")
    evidence.add("qa_gate", gate_raw, root / "gate.stdout")
    evidence.add("qa_bundle_manifest", manifest_raw, manifest_path, ref=data["manifest"])
    evidence.add("qa_complete_marker", marker_raw, bundle / "COMPLETE")
    evidence.blobs.update(transitive)
    evidence.add("native_receipt", receipt_raw, receipt_path, ref=data["native_receipt"])
    # Older approved plans request these sections of the same native document.
    for kind in RECEIPT_SECTIONS:
        if kind in h["task"]["required_evidence"]:
            evidence.add(kind, receipt_raw, receipt_path, ref=data["native_receipt"])
    criteria = {name: outcomes[name] for name in h["task"]["acceptance"]}
    # v1 check effects are free-form observations. It defines no settlement protocol.
    counted = all(isinstance(effect, dict) and set(effect) == {"kind", "count"}
                  and isinstance(effect["kind"], str) and bool(effect["kind"])
                  and type(effect["count"]) is int and effect["count"] >= 0
                  for c in checks for effect in c["effects"])
    inconclusive = (not counted or verdict == "incomplete" or receipt["candidate_unchanged"] is not True
                    or receipt["error"] is not None or any(c["timeout"] or c["output_capped"] for c in checks))
    if inconclusive:
        return evidence.receipt("blocked", "QA execution, evidence or effects remain inconclusive.", candidate=candidate,
                                criteria=criteria, effects="unknown", obligations=["resolve QA evidence or effects"])
    if settings["expected_verdict"] == "failed":
        witnessed = {c["id"] for c in checks if witnessed_mismatch(c)}
        passed = verdict == "failed" and set(criteria) <= witnessed and all(
            c["status"] == "passed" or c["id"] in witnessed for c in checks if c["required"])
        criteria = dict.fromkeys(criteria, "passed" if passed else "failed")
    else:
        passed = verdict == "passed"
        check(not passed or all(c["status"] == "passed" and c["exit_code"] == 0
                 and c["reported_status"] == "passed" and canonical(c["observed"]) == canonical(c["expected"])
                 for c in checks if c["required"]), "QA pass conflicts with a required check.")
    return evidence.receipt("passed" if passed else "failed", f"Native QA verdict {verdict}.",
                            candidate=candidate, criteria=criteria)
