"""Read the installed keyed settlement contract without opening a workflow."""

from pathlib import Path
from tempfile import TemporaryDirectory

from . import __version__, code_install, qa_install, review_install
from .code_adapter import command_result
from .core import KEYED_CODE_PROFILE, TYPED_REVIEW_PROFILE, canonical, require, sha
from .native import executable, invoke
from .review_authority import CONFIG, POLICY_SHA, STAGE


def _requirements():
    return {
        "schema": "code-sensei.manager-handoff-policy/1", "version": code_install.CODE.version,
        "scope": "reader_requirements", "qualification": "synthetic",
        "live_supported": False, "dispatch_authorized": False,
        "manager_schema": "sensei.manager.keyed-review/1", "receipt_schema": "code-sensei.manager-handoff/1",
        "code": {"provider": "codex", "requested_model": "synthetic-model", "controller_submissions": 1},
        "review": {"version": review_install.VERSION, "wheel_sha256": review_install.WHEEL_SHA256,
                   "payload_sha256": review_install.PAYLOAD_SHA256,
                   "provider": "fixture", "model": "fixture-v1", "stage": STAGE,
                   "policy_sha256": POLICY_SHA, "config_sha256": CONFIG,
                   "request_schema": "review-sensei.evidence-request/1",
                   "evidence_schema": "review-sensei.evidence/1",
                   "fixture_responses": 1, "retries": 0, "structural_retries": 0},
    }


def _installed():
    tools = {role: executable(role + "-sensei") for role in ("code", "qa", "review")}
    review_install.qualify_installation(tools["review"], typed=True)
    markers = {"review": review_install.provenance(typed=True),
               "qa": qa_install.qualify_installation(tools["qa"]),
               "code": code_install.qualify_installation(tools["code"])}
    return tools, {role: info | {"launcher_sha256": tools[role]["sha256"]} for role, info in markers.items()}


def inspect_pair(*, require_live=False):
    """One read-only Code CLI invocation. No provider, account, State or task input."""
    tools, builds = _installed()
    with TemporaryDirectory() as root:
        # Private empty home. Never inherit a user provider or runtime setting.
        env = {"HOME": root, "PYTHONNOUSERSITE": "1", "PYTHONSAFEPATH": "1",
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": str(Path(root) / "cache")}
        status, raw = invoke(tools["code"], ["manager-handoff-policy", "--json"], root,
                             env=env, timeout=15, max_stdout_bytes=16384)
        current_tools, current_builds = _installed()
        require(tools == current_tools and builds == current_builds, "keyed_installation_changed",
                "The selected installations changed during the policy read.", 3)
    require(status == 0, "keyed_reader_unavailable", "The Code reader could not report its requirements.", 3)
    msg = command_result(raw, "manager-handoff-policy")
    expected = {"command": "manager-handoff-policy", "kind": "command_result", "schema_version": "1.0",
                "ok": True, "data": _requirements(), "disposition": "observed", "errors": [], "extensions": {},
                "next_actions": [], "operation_key": None, "run_id": None, "run_revision": None,
                "state": None, "warnings": []}
    require(canonical(msg) == canonical(expected), "keyed_reader_mismatch",
            "The Code settlement reader differs from the qualified fixture contract.", 3)
    require(not require_live, "keyed_live_unsupported",
            "The installed keyed route requires synthetic Code and typed fixture Review. No dispatch.", 3)
    return {"schema": "sensei.manager.keyed-policy/1.0", "version": __version__,
            "scope": "installed_readers_only", "live_supported": False, "dispatch_authorized": False,
            "profiles": {"code": KEYED_CODE_PROFILE, "review": TYPED_REVIEW_PROFILE, "qa": "cli:qa-sensei"},
            "installations": current_builds, "reader": msg["data"], "reader_sha256": sha(msg["data"]),
            "candidate": None, "model_submissions": 0, "cost": None}
