"""Opt-in source freshness for a complete, retained native pilot."""
from contextlib import closing
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from .core import Journal, MUSE_CODE_PROFILE, Refusal, closed, parse, qa_manifest_entries, sha, validate_candidate
from .native import check, digest, file_digest, invoke, read
from .qa_adapter import COMPONENT, frozen_plan
from .qa_install import qualify_installation


@dataclass(frozen=True)
class QAProof:
    tool: dict
    plan_bytes: bytes
    installation: dict | None = None


def retained_qa_proof(journal, report):
    candidate = report["candidate"]
    proofs = []
    for row in report["tasks"]:
        receipt = row["receipt"]
        operation = row.get("native_operation")
        if (row["role"] != "qa" or row["state"] != "passed" or not operation
                or not receipt or receipt["candidate"] != candidate):
            continue
        h = journal.operation(operation["operation_id"], kind="dispatch.v1")
        check(h is not None and h["dispatch"] == "intent_committed",
              "No original native QA reservation.")
        if h["task"]["required_capabilities"] != ["verify_candidate"]:
            continue
        native = h["native"]
        tool, settings = native["tool"], native["settings"]
        closed(tool, ("path", "sha256"), "retained QA executable")
        check(h["workflow_id"] == report["workflow_id"]
              and h["task_id"] == receipt["task_id"] == row["task_id"]
              and h["operation_id"] == receipt["handoff_operation_id"] == operation["operation_id"]
              and h["attempt_id"] == operation["attempt_id"]
              and h["candidate"] == candidate and h["profile_ref"] == "cli:qa-sensei"
              and native["component"] == operation["component"] == COMPONENT
              and native["run_ref"] == operation["component_run_ref"] == receipt["component_run_ref"]
              and tool["sha256"] == operation["executable_sha256"]
              and sha(settings) == operation["input_sha256"]
              and Path(tool["path"]).is_absolute(),
              "The retained QA proof names another reservation.")
        validate_candidate(candidate, h["source"])
        refs = [a for a in receipt["artifacts"] if a["kind"] == "qa_bundle_manifest"]
        check(len(refs) == 1, "Exactly one native QA bundle is required.")
        manifest = parse(journal.artifact(refs[0]["sha256"]))
        plan_refs = [a for a in qa_manifest_entries(manifest) if a["path"] == "plan.json"]
        check(len(plan_refs) == 1
              and plan_refs[0]["sha256"] == manifest["plan_sha256"] == settings["plan_sha256"],
              "The retained QA plan differs from the reserved plan.")
        raw = journal.artifact(plan_refs[0]["sha256"])
        check(len(raw) == plan_refs[0]["size"], "The retained QA plan length differs from its manifest.")
        plan = frozen_plan(raw)
        check(plan["spec"]["workflow_id"] == h["workflow_id"]
              and plan["spec"]["repository"] == plan["candidate"]["repository"] == candidate["repository"]
              and plan["spec"]["candidate_commit"] == plan["candidate"]["commit"] == candidate["commit"]
              and plan["candidate"]["tree"] == candidate["tree"],
              "The retained QA plan names another candidate.")
        admission = native.get("qa_admission", {})
        identity = admission.get("installation")
        if "installation" in admission:
            check(isinstance(identity, dict), "Invalid retained QA installation.")
        proofs.append(QAProof(tool, raw, identity))
    check(len(proofs) == 1, "A unique passing native candidate QA proof is required.")
    return proofs[0]


def complete_local_git_storage(repository):
    """Refuse promisor configuration instead of letting Git fetch missing objects."""
    git = shutil.which("git") or "/usr/bin/git"
    check(Path(git).is_absolute(), "Use an absolute local Git executable.")
    # Match the QA CLI's local Git config scope, without retrieving any values.
    env = {key: os.environ[key] for key in ("HOME", "PATH") if key in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        result = subprocess.run(
            [git, "--no-optional-locks", "-C", repository, "config", "--includes", "--name-only",
             "--get-regexp", r"^(extensions\.partialclone|remote\..*\.promisor)$"],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise Refusal("native_evidence", "Could not verify the original local Git configuration.", 3) from exc
    check(result.returncode in (0, 1), "Could not verify the original local Git configuration.")
    return result.returncode == 1


def observe_candidate(proof, expected):
    repository = Path(expected["repository"])
    if not (repository.is_absolute() and repository.is_dir()
            and repository.resolve(strict=True) == repository):
        return "checkout_unavailable"
    checkout_before = repository.stat()
    if not complete_local_git_storage(repository):
        return "unsupported_git_storage"
    with TemporaryDirectory(prefix="manager-current-") as scratch:
        root = Path(scratch).resolve()
        tool = proof.tool
        check(Path(tool["path"]).resolve(strict=True) == Path(tool["path"]),
              "The reserved QA executable path changed.")
        if proof.installation is not None:
            check(qualify_installation(tool) == proof.installation, "The retained QA installation changed.")
        # Native invocation caps stdout at 1 MiB and checks the saved executable
        # digest before each call. These are inspection-only QA commands.
        code, response = invoke(tool, ["capabilities", "--json"], root, timeout=5)
        check(code == 0, "The retained QA executable could not report its contract.")
        capabilities = parse(response)
        check(isinstance(capabilities, dict)
              and capabilities.get("schema") == "sensei.qa.capabilities/1.0"
              and capabilities["runner_profile"] == "python-json-check/1"
              and type(capabilities["schemas"]) is list and type(capabilities["operations"]) is list
              and "sensei.candidate/1.0" in capabilities["schemas"]
              and "candidate" in capabilities["operations"],
              "The retained QA executable lacks the qualified candidate interface.")
        if proof.installation is not None:
            check(qualify_installation(tool) == proof.installation, "The retained QA installation changed.")
        plan_path, output = root / "plan.json", root / "candidate.json"
        plan_path.write_bytes(proof.plan_bytes)
        code, response = invoke(tool, ["candidate", "--plan", plan_path, "--base-commit",
                                      expected["base_commit"], "--out", output], root, timeout=30)
        if code != 0:
            return "qa_candidate_refused"
        raw = read(output)
        observed = validate_candidate(parse(raw), expected)
        check(parse(response) == {
            "schema": "sensei.candidate/1.0",
            "candidate": observed,
            "path": str(output),
            "sha256": digest(raw),
        }, "The native candidate document conflicts with its command receipt.")
        check(file_digest(tool["path"]) == tool["sha256"], "The QA executable changed during verification.")
        if proof.installation is not None:
            check(qualify_installation(tool) == proof.installation, "The retained QA installation changed.")
        if observed != expected:
            return "candidate_mismatch"
        checkout_after = repository.stat()
        if ((checkout_before.st_dev, checkout_before.st_ino) != (checkout_after.st_dev, checkout_after.st_ino)
                or repository.resolve(strict=True) != repository or not complete_local_git_storage(repository)):
            return "checkout_changed"
    return None


def retained_muse_git_proof(journal, report):
    """Historical recovery is journal-only; current Muse qualification also probes Git."""
    if report.get("proof_scope") not in {"experimental_muse_candidate", "experimental_muse_with_fixture_review"}:
        return None
    candidate = report["candidate"]
    code_rows = [r for r in report["tasks"] if r["role"] == "code" and r["state"] == "passed"]
    check(len(code_rows) == 1, "A unique completed Code reservation is required.")
    row = code_rows[0]
    receipt = row["receipt"]
    check(receipt["candidate"] == candidate, "The retained Muse receipt names a different candidate.")
    h = journal.operation(row["native_operation"]["operation_id"], kind="dispatch.v1")
    check(h is not None, "The original Code reservation is unavailable.")
    check(h["profile_ref"] == MUSE_CODE_PROFILE, "The current proof is not the original Muse reservation.")
    validate_candidate(candidate, h["source"])
    from .muse_adapter import PROOF
    check(journal._code_qualification(receipt) == PROOF,
          "The retained Muse receipt is not eligible for current proof.")
    kinds = ("patch", "candidate_manifest", "native_receipt", "muse_git_binding")
    refs = {a["kind"]: a["sha256"] for a in receipt["artifacts"] if a["kind"] in kinds}
    return (h, *(journal.artifact(refs[kind]) for kind in kinds))


def verify_current_muse(proof, candidate):
    if proof is None:
        return
    from .muse_adapter import git_binding, observe_git, verify_code_receipt
    handoff, original, manifest, receipt, retained_binding = proof
    verify_code_receipt(handoff, candidate, manifest, receipt)
    # Rebuild the entire evidence binding from the observed checkout, not only
    # the diff, and compare it against the retained observation from settlement.
    with TemporaryDirectory(prefix="sensei-current-git-") as path:
        patch, observed = observe_git(handoff, candidate, Path(path))
    check(patch == original, "The current Git diff differs from the stored Muse evidence.")
    native = handoff["native"]
    binding = git_binding(native["run_ref"], observed["repository"], observed["base"],
                          observed["head"], observed["tree"], digest(patch), digest(manifest),
                          digest(receipt), native["git"]["sha256"])
    check(parse(retained_binding) == binding, "The current Git identity or retained Code evidence differs.")


def current_gate(journal, *, snapshot=None):
    def result(report, status, reason):
        return (report | {"current_candidate": {"status": status, "reason": reason}},
                0 if status == "verified" else 3)

    # A decision already read the original plan and report atomically.
    # Release that read transaction before running the checkout probe.
    if snapshot is None:
        initial = journal.report()
    else:
        plan, initial, original = snapshot
    if initial.get("proof_scope") == "experimental_muse_historical":
        return result(initial, "not_verified", "historical_muse_evidence")
    if not initial["native_evidence_complete"] or not initial["candidate"]:
        return result(initial, "not_verified", "no_complete_native_candidate")
    try:
        stat_before = journal.path.stat() if snapshot is None else original
        proof = retained_qa_proof(journal, initial)
        muse_proof = retained_muse_git_proof(journal, initial)
    except (OSError, Refusal, ValueError, TypeError, KeyError):
        return result(initial, "not_verified", "retained_qa_proof_unavailable")
    try:
        reason = observe_candidate(proof, initial["candidate"])
    except (OSError, Refusal, ValueError, TypeError, KeyError):
        reason = "qa_probe_unavailable"
    if reason is None:
        try:
            verify_current_muse(muse_proof, initial["candidate"])
        except (OSError, Refusal, ValueError, TypeError, KeyError):
            reason = "muse_git_probe_unavailable_or_mismatched"
    try:
        # A fresh connection also rejects replacement of the path, rather than
        # validating a journal that was unlinked while the probe was active.
        with closing(Journal(journal.path)) as fresh:
            if snapshot is None:
                latest = fresh.report()
            else:
                with fresh.snapshot() as (latest_plan, latest):
                    if sha(plan) != sha(latest_plan):
                        return result(latest, "not_verified", "workflow_changed")
            stat_after = fresh.path.stat()
            if ((stat_before.st_dev, stat_before.st_ino) != (stat_after.st_dev, stat_after.st_ino)
                    or initial != latest or proof != retained_qa_proof(fresh, latest)
                    or muse_proof != retained_muse_git_proof(fresh, latest)):
                return result(latest, "not_verified", "workflow_changed")
    except (OSError, Refusal, ValueError, TypeError, KeyError):
        return result(initial, "not_verified", "workflow_unavailable")
    return result(latest, "not_verified" if reason else "verified", reason)
