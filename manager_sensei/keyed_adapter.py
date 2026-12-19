"""A frozen candidate is usable for inspection, not a completed Code task."""
import os
from pathlib import Path
import tempfile

from .code_adapter import command_result
from . import code_install
from .core import HEX, KEYED_CODE_PROFILE, Refusal, canonical, closed, replay_receipt, sha
from .muse_adapter import admitted_checkout, directory_identity, observe_git
from .native import Evidence, check, digest, executable, invoke
from . import review_adapter
from .review_install import qualify_installation
from .typed_review import snapshot, wire
from .review_exchange import bind, journal_identity, original_review, validate_settings

COMPONENT = "code-sensei"


def prepare(h, settings, root, journal):
    c = validate_settings(h["task"], h["source"], settings)
    if "proposal_owner" in settings["admission"]:
        from .proposal import reservation
        ack = reservation(journal)
        check(ack and ack["handoff_operation_id"] == h["operation_id"],
              "Start and observe the original managed proposal before freezing the candidate.")
    repo = admitted_checkout(h["source"], c)
    info = {"run_ref": settings["run_id"], "repository": str(repo), "git": executable("git"),
            "state_identity": directory_identity(Path(settings["state_dir"]), label="Code state"),
            "checkout_identity": directory_identity(repo, label="checkout"),
            "journal_identity": journal_identity(journal.path)}
    patch, _ = observe_git(h | {"native": info}, c, root)
    # Qualify the shared wheel and inventory before spending a handoff. This
    # probe cannot dispatch Review and never reads a product-controlled config.
    tool = executable("review-sensei")
    qualify_installation(tool, typed=True)
    diff = root / "input.diff"
    diff.write_bytes(patch)
    status, raw = review_adapter.isolated_call(tool, ["plan", "--diff", diff, "--json", "--diff-inventory-only"], root, timeout=15)
    check(status == 0, "The shared reviewer cannot inventory this patch.")
    inv = review_adapter.validate_inventory(raw, patch, require_postimages=True)
    files = snapshot(h | {"candidate": c}, root, patch)
    check(set(files) == set(inv["paths"]), "Keyed Code snapshot and inventory paths differ.")
    check({p: digest(text.encode()) for p, text in files.items()}
          == {r["path"]: r["sha256"] for r in settings["admission"]["expectations"]},
          "The frozen postimages differ from the approved developer checks.")
    info.update(review_tool=tool, inventory=inv, snapshot_sha256=digest(wire(files)))
    # Recheck after the subprocess and snapshot: installation drift while
    # the inventory ran must roll back this reservation, not spend it.
    qualify_installation(tool, typed=True)
    journal._store_blob(c["diff_sha256"], patch)
    return info


def launch(h, journal):
    """The configured owner already executed. There is no implementation launch."""


def _data(raw, h):
    msg = command_result(raw, "manager-handoff")
    data = msg["data"]
    check(msg.get("state") == data["state"] and msg.get("run_id") == data["run_id"] == h["native"]["run_ref"]
          and msg.get("disposition") == "observed", "The Code response names a different run.")
    return data


def _common(journal, h, *, implementation=None):
    return {"schema": "code-sensei.manager-handoff/1", "run_id": h["native"]["run_ref"],
            "binding": bind(journal, h, implementation=implementation), "qualification": "synthetic",
            "native_app_approval": "not_observed", "publication": None}


def _frozen(journal, h, raw, evidence):
    data = _data(raw, h)
    n = h["native"]
    c, pin = n["settings"]["candidate"], n["settings"]["admission"]
    impl = data["implementation"]
    closed(impl, ("command_id", "request_digest", "configuration_digest", "provider", "controller_submissions",
                  "reservation_sha256", "native_event_sha256", "proposal_digest", "patch_sha256"), "Code evidence")
    check(impl["provider"] == "codex" and type(impl["controller_submissions"]) is int
          and impl["controller_submissions"] == 1
          and all(impl[k] == pin[k] for k in ("command_id", "configuration_digest", "request_digest"))
          and all(type(impl[k]) is str and HEX.fullmatch(impl[k]) for k in (
              "native_event_sha256", "reservation_sha256", "proposal_digest", "patch_sha256")),
          "The implementation differs from the admitted Code task.")
    checks = {"kind": "approved_postimages", "passed": pin["expectations"]}
    expected = {**_common(journal, h, implementation=impl), "state": "candidate_observed", "independently_accepted": False,
                "implementation": impl, "candidate": c, "developer_checks": checks,
                "snapshot_sha256": n["snapshot_sha256"], "inventory_sha256": sha(n["inventory"])}
    check(canonical(data) == canonical(expected), "The frozen Code evidence is inconsistent.")
    root = Path(n["root"])
    evidence.add("code_freeze", raw, root / "freeze.stdout")
    evidence.add("patch", journal.artifact(c["diff_sha256"]), root / "git.patch", media_type="text/x-diff")
    evidence.add("developer_tests", canonical(checks), root / "checks.json")
    evidence.add("candidate_manifest", canonical(c), root / "candidate.json")
    return evidence.receipt("blocked", "Frozen Code proposal; awaiting the original independent Review.",
                            candidate=c, obligations=["awaiting_independent_review"])


def _freeze_bytes(journal, receipt):
    ref, = [a for a in receipt["artifacts"] if a["kind"] == "code_freeze"]
    return journal.artifact(ref["sha256"])


def checked_freeze(journal, h, receipt):
    raw = _freeze_bytes(journal, receipt)
    frozen = _frozen(journal, h, raw, Evidence(h))
    record = journal.operation("receipt." + sha(frozen), kind="native_receipt.v1")
    check(record and record["receipt_digest"] == sha(frozen) and record["revision"] > h["revision"]
          and journal._recorded("receipt." + sha(frozen), record["revision"], "native_receipt.v1", receipt=frozen),
          "The original freeze is not retained.")
    return sha(_data(raw, h)), record["revision"]


def review_freeze(journal, tool, fixture_sha256):
    """Read the original freeze digest or None for a non-keyed route."""
    plan, _ = journal._workflow()
    if plan["routes"]["code"]["profile_ref"] != KEYED_CODE_PROFILE:
        return None
    code = next(t for t in plan["tasks"] if t["role"] == "code")
    row = journal._rows()[code["task_id"]]
    h = journal.operation(row["active_operation"], kind="dispatch.v1")
    check(journal._frozen(plan, code, row) and h["native"]["review_tool"] == tool
          and h["native"]["settings"]["admission"]["fixture_sha256"] == fixture_sha256,
          "The reviewer must use the previously approved fixture.")
    frozen, _ = checked_freeze(journal, h, replay_receipt(row, native=True))
    return frozen


def _settled(journal, h, raw, original, evidence):
    frozen_sha, revision = checked_freeze(journal, h, original)
    review = original_review(journal, h, frozen_sha, revision)
    expected = {**_common(journal, h), "state": "accepted", "independently_accepted": True,
                "frozen_sha256": frozen_sha, "review": review}
    check(canonical(_data(raw, h)) == canonical(expected), "Code did not settle this exact independent observation.")
    _frozen(journal, h, _freeze_bytes(journal, original), evidence)
    evidence.add("native_receipt", raw, Path(h["native"]["root"]) / "settle.stdout")
    return evidence.receipt("passed", "Code verified the original independent typed fixture review.",
                            candidate=h["native"]["settings"]["candidate"],
                            criteria=dict.fromkeys(h["task"]["acceptance"], "passed"))


def matches(journal, h, receipt, *, settled, recording=False):
    """Reconstruct the entire receipt from the journal, without inspecting current files."""
    try:
        if settled:
            ref, = [a for a in receipt["artifacts"] if a["kind"] == "native_receipt"]
            expected = _settled(journal, h, journal.artifact(ref["sha256"]), receipt, Evidence(h))
        else:
            expected = _frozen(journal, h, _freeze_bytes(journal, receipt), Evidence(h))
            if not recording:
                checked_freeze(journal, h, receipt)
        return canonical(receipt) == canonical(expected)
    except (Refusal, OSError, TypeError, KeyError, AttributeError, ValueError, RecursionError):
        return False


def observe(h, journal, evidence):
    n = h["native"]
    s = n["settings"]
    plan, _ = journal._workflow()
    rows = journal._rows()
    row = rows[h["task_id"]]
    pending = journal._frozen(plan, h["task"], row)
    previous = replay_receipt(row, native=True)
    phase = "freeze"
    if pending:
        if not any(t["role"] == "review" and rows[t["task_id"]]["state"] == "passed" for t in plan["tasks"]):
            # Re-reading a pending operation must not consume its one execution.
            return _frozen(journal, h, _freeze_bytes(journal, previous), evidence)
        phase = "settle"

    def check_directories():
        check(directory_identity(Path(s["state_dir"]), label="Code state") == n["state_identity"]
              and directory_identity(Path(n["repository"]), label="checkout") == n["checkout_identity"]
              and journal_identity(journal.path) == n["journal_identity"], "An admitted directory changed.")

    check_directories()
    with tempfile.TemporaryDirectory(dir=journal.path.parent) as root:
        observe_git(h, s["candidate"], root)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "GIT_"))}
        env.update(PYTHONNOUSERSITE="1", PYTHONSAFEPATH="1", PYTHONDONTWRITEBYTECODE="1",
                   PYTHONPYCACHEPREFIX=str(Path(root) / "cache"),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_NO_REPLACE_OBJECTS="1",
                   GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
        check(code_install.qualify_installation(n["tool"]) == n.get("code_installation"),
              "Use the original qualified Code installation for this pending handoff.")
        code, raw = invoke(n["tool"], ["--state-dir", s["state_dir"], "--json", "manager-handoff", phase,
                                       "--run-id", s["run_id"], "--journal", journal.path,
                                       "--operation-id", h["operation_id"]], root, env=env)
    check(code_install.qualify_installation(n["tool"]) == n.get("code_installation"),
          "The Code installation changed during observation.")
    check_directories()
    check(code == 0, "Code could not verify the original run or typed Review. Preserve both stores.")
    if pending:
        return _settled(journal, h, raw, previous, evidence)
    return _frozen(journal, h, raw, evidence)
