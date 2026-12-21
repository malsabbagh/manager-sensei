"""Opt-in live-profile admission, freeze/settle wiring, and gate readiness (#9, #17, #18, #19).

Additive companion to ``keyed_policy.py`` (which preserves the synthetic fixture
contract untouched). Invokes only the public ``code-sensei`` CLI surfaces
introduced in ``code-sensei`` PR #105 (``manager-handoff-policy --live-profile``,
``manager-handoff-live``, ``protocol-projection``, ``review-envelope-import``)
without importing any peer package and without authorizing delivery or
publication.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from . import __version__, review_install
from .code_adapter import command_result
from .core import HEX, Refusal, canonical, require, sha
from .native import executable, file_digest, invoke

LIVE_POLICY_SCHEMA = "sensei.manager.live-keyed-policy/1.0"
LIVE_PROFILE_SCHEMA = "code-sensei.live-handoff-profile/1"
LIVE_HANDOFF_SCHEMA = "code-sensei.manager-handoff-live/1"
LIVE_QUALIFICATION = "live_configured"
CODE_POLICY_SCHEMA = "code-sensei.manager-handoff-policy/1"
REVIEW_IMPORT_SCHEMA = "code-sensei.review-envelope-import/1"
REVIEW_REQUEST_ENVELOPE_SCHEMA = "sensei.review.request/1.0"
REVIEW_RESULT_ENVELOPE_SCHEMA = "sensei.review/1.0"
CHECKPOINT_SCHEMA = "code-sensei.provider-checkpoint/1"
TASK_SCHEMA = "sensei.task/1.0"
RESULT_SCHEMA = "sensei.result/1.0"
GATE_SCHEMA = "sensei.gate/1.0"

QUALIFIED_CODE_PROVIDERS = frozenset({"codex", "claude-code", "antigravity"})
QUALIFIED_REVIEW_PROVIDERS = frozenset({"local-ollama", "cloud-ollama", "openrouter", "openai-compatible"})
_REQUIRED_PROFILE_FIELDS = frozenset({
    "schema", "qualification", "code_provider", "code_model",
    "review_provider", "review_model", "review_wheel_sha256",
    "review_policy_sha256", "controller_submissions",
})
_OPTIONAL_PROFILE_FIELDS = frozenset({"excluded_providers"})
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_DISALLOWED_DESTINATIONS = frozenset({"", "unknown", "unapproved", "any", "*"})


def _private_env(root, env_base=None):
    """Construct a minimal environment free of inherited provider secrets or PYTHONPATH."""
    base = os.environ if env_base is None else env_base
    env = {
        "HOME": str(root),
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPYCACHEPREFIX": str(Path(root) / "cache"),
    }
    for key in ("PATH", "LANG", "LC_ALL", "TMPDIR"):
        if key in base:
            env[key] = base[key]
    return env


def _write_json(path, payload):
    path.write_bytes(canonical(payload))
    return path


def _resolve_code_tool(code_tool):
    if code_tool is None:
        return executable("code-sensei")
    require(
        type(code_tool) is dict
        and set(code_tool) == {"path", "sha256"}
        and type(code_tool["path"]) is str
        and bool(code_tool["path"])
        and type(code_tool["sha256"]) is str
        and bool(_HEX64.fullmatch(code_tool["sha256"])),
        "unqualified_code_cli",
        "Expected a resolved code-sensei executable descriptor.",
        3,
    )
    return dict(code_tool)


def _validate_live_profile(live_profile, *, expected_review_wheel_sha256):
    require(
        type(live_profile) is dict,
        "manager_live_profile_invalid",
        "Supply a valid live handoff profile object.",
        3,
    )
    keys = set(live_profile)
    require(
        _REQUIRED_PROFILE_FIELDS <= keys and not (keys - _REQUIRED_PROFILE_FIELDS - _OPTIONAL_PROFILE_FIELDS),
        "manager_live_profile_invalid",
        "Live handoff profile has missing or unexpected fields.",
        3,
    )
    require(
        live_profile["schema"] == LIVE_PROFILE_SCHEMA and live_profile["qualification"] == LIVE_QUALIFICATION,
        "manager_live_profile_invalid",
        "Unsupported live handoff profile schema or qualification.",
        3,
    )
    require(
        type(live_profile["controller_submissions"]) is int and live_profile["controller_submissions"] == 1,
        "manager_live_profile_invalid",
        "Live handoff requires exactly one controller submission.",
        3,
    )
    excluded = live_profile.get("excluded_providers", [])
    require(
        type(excluded) is list and all(type(item) is str and bool(item.strip()) for item in excluded),
        "manager_live_profile_invalid",
        "excluded_providers must be a list of non-empty provider names.",
        3,
    )
    code_provider = live_profile["code_provider"]
    require(
        type(code_provider) is str and bool(code_provider.strip()),
        "route_unavailable",
        "Select an explicit Code provider route.",
        3,
    )
    require(
        code_provider not in excluded,
        "route_excluded",
        f"Code provider '{code_provider}' is excluded and will not be substituted.",
        3,
    )
    require(
        code_provider != "fixture",
        "fixture_in_production",
        "Fixture provider cannot satisfy a live Code route.",
        3,
    )
    require(
        code_provider in QUALIFIED_CODE_PROVIDERS,
        "route_unqualified",
        f"Code provider '{code_provider}' is not qualified for live selection.",
        3,
    )
    review_provider = live_profile["review_provider"]
    require(
        type(review_provider) is str and bool(review_provider.strip()),
        "route_unavailable",
        "Select an explicit Review provider route.",
        3,
    )
    require(
        review_provider != "fixture",
        "fixture_in_production",
        "Fixture provider cannot satisfy a live Review route.",
        3,
    )
    require(
        review_provider in QUALIFIED_REVIEW_PROVIDERS,
        "route_unqualified",
        f"Review provider '{review_provider}' is not qualified for live selection.",
        3,
    )
    require(
        review_provider not in excluded,
        "route_excluded",
        f"Review provider '{review_provider}' is excluded and will not be substituted.",
        3,
    )
    for field in ("code_model", "review_model"):
        require(
            type(live_profile[field]) is str and bool(live_profile[field].strip()),
            "manager_live_profile_invalid",
            f"Live profile requires a non-empty {field}.",
            3,
        )
    require(
        type(live_profile["review_wheel_sha256"]) is str
        and bool(_HEX64.fullmatch(live_profile["review_wheel_sha256"]))
        and live_profile["review_wheel_sha256"] == expected_review_wheel_sha256,
        "review_artifact_mismatch",
        "Live handoff requires the pinned ReviewSensei 0.9.5 wheel.",
        3,
    )
    require(
        type(live_profile["review_policy_sha256"]) is str
        and bool(_HEX64.fullmatch(live_profile["review_policy_sha256"])),
        "manager_live_profile_invalid",
        "Live profile requires a 64-hex review_policy_sha256.",
        3,
    )
    return dict(live_profile)


def _validate_admission_metadata(*, disclosure, requested_context, observed_context, budget, accounting):
    checked = {}
    if disclosure is not None:
        require(
            type(disclosure) is dict and set(disclosure) == {"destination", "approved", "authority_ref"},
            "disclosure_invalid",
            "Disclosure metadata requires exactly destination, approved, and authority_ref.",
            3,
        )
        dest = disclosure["destination"]
        require(
            type(dest) is str and dest.strip().lower() not in _DISALLOWED_DESTINATIONS,
            "disclosure_unapproved",
            "Disclosure destination must be an explicit approved target.",
            3,
        )
        require(
            disclosure["approved"] is True
            and type(disclosure["authority_ref"]) is str
            and bool(disclosure["authority_ref"].strip()),
            "disclosure_unapproved",
            "Disclosure destination lacks explicit approval authority.",
            3,
        )
        checked["disclosure"] = dict(disclosure)
    else:
        checked["disclosure"] = None

    if requested_context is not None or observed_context is not None:
        require(
            type(requested_context) is dict and type(observed_context) is dict,
            "context_mismatch",
            "Supply both requested_context and observed_context objects when checking context scope.",
            3,
        )
        req_sha = requested_context.get("sha256")
        obs_sha = observed_context.get("sha256")
        require(
            type(req_sha) is str and bool(_HEX64.fullmatch(req_sha))
            and type(obs_sha) is str and bool(_HEX64.fullmatch(obs_sha)),
            "context_mismatch",
            "Context digests must be 64-hex SHA-256 values.",
            3,
        )
        narrowed = observed_context.get("narrowed", False)
        reason = observed_context.get("redaction_reason")
        require(type(narrowed) is bool, "context_mismatch", "observed_context.narrowed must be boolean.", 3)
        if obs_sha != req_sha:
            require(
                narrowed is True and type(reason) is str and bool(reason.strip()),
                "context_mismatch",
                "Observed context differs from requested context without an explicit narrowing reason.",
                3,
            )
        checked["context"] = {
            "requested_sha256": req_sha,
            "observed_sha256": obs_sha,
            "exact_match": obs_sha == req_sha,
            "narrowed": narrowed,
        }
    else:
        checked["context"] = None

    if budget is not None:
        require(type(budget) is dict and set(budget) <= {"max_calls", "max_provider_calls", "max_retries", "timeout_seconds"},
                "invalid_budget", "Unexpected budget fields.", 3)
        for key in ("max_calls", "max_provider_calls", "timeout_seconds"):
            if key in budget:
                val = budget[key]
                require(val is None or (type(val) is int and val > 0),
                        "invalid_budget", f"{key} must be a positive integer or null.", 3)
        if "max_retries" in budget:
            val = budget["max_retries"]
            require(val is None or (type(val) is int and val >= 0),
                    "invalid_budget", "max_retries must be a non-negative integer or null.", 3)
        checked["budget"] = dict(budget)
    else:
        checked["budget"] = None

    if accounting is not None:
        require(type(accounting) is dict, "invalid_accounting", "Accounting must be an object or null.", 3)
        for key in ("provider_calls", "input_tokens", "output_tokens", "total_tokens"):
            if key in accounting and accounting[key] is not None:
                val = accounting[key]
                require(type(val) is int and val >= 0,
                        "invalid_accounting", f"accounting.{key} must be a non-negative integer or null.", 3)
        if "cost_usd" in accounting and accounting["cost_usd"] is not None:
            val = accounting["cost_usd"]
            require(type(val) in (int, float) and math.isfinite(val) and val >= 0,
                    "invalid_accounting", "accounting.cost_usd must be finite non-negative or null.", 3)
        checked["accounting"] = dict(accounting)
    else:
        checked["accounting"] = None

    return checked


def _invoke_code_json(code_tool, argv, *, cwd, env, invoke_fn, timeout=30, max_stdout_bytes=262144):
    caller = invoke if invoke_fn is None else invoke_fn
    return caller(code_tool, argv, cwd, env=env, timeout=timeout, max_stdout_bytes=max_stdout_bytes)


def _decode_error_code(raw):
    try:
        msg = json.loads(raw.decode("utf-8"))
        errors = msg.get("errors") if isinstance(msg, dict) else None
        if isinstance(errors, list) and errors and isinstance(errors[0], dict) and isinstance(errors[0].get("code"), str):
            return errors[0]["code"]
    except (ValueError, UnicodeError):
        pass
    return None


def _inspect_live_pair_with_tool(
    live_profile,
    *,
    disclosure=None,
    requested_context=None,
    observed_context=None,
    budget=None,
    accounting=None,
    code_tool=None,
    expected_review_wheel_sha256=None,
    expected_review_payload_sha256=None,
    invoke_fn=None,
    env_base=None,
):
    """Internal helper returning both the policy receipt and verified tool descriptor."""
    wheel_pin = review_install.WHEEL_SHA256 if expected_review_wheel_sha256 is None else expected_review_wheel_sha256
    payload_pin = review_install.PAYLOAD_SHA256 if expected_review_payload_sha256 is None else expected_review_payload_sha256
    checked_profile = _validate_live_profile(live_profile, expected_review_wheel_sha256=wheel_pin)
    admission = _validate_admission_metadata(
        disclosure=disclosure,
        requested_context=requested_context,
        observed_context=observed_context,
        budget=budget,
        accounting=accounting,
    )
    tool = _resolve_code_tool(code_tool)
    before_sha = tool["sha256"]
    with TemporaryDirectory(prefix="manager-live-policy-") as root:
        root_path = Path(root).resolve()
        profile_path = _write_json(root_path / "live-profile.json", checked_profile)
        env = _private_env(root_path, env_base)
        status, raw = _invoke_code_json(
            tool,
            ["manager-handoff-policy", "--live-profile", str(profile_path), "--json"],
            cwd=root_path,
            env=env,
            invoke_fn=invoke_fn,
            timeout=15,
            max_stdout_bytes=16384,
        )
        if code_tool is None:
            current = executable("code-sensei")
            require(
                current == tool,
                "live_installation_changed",
                "The selected code-sensei installation changed during the live policy read.",
                3,
            )
        else:
            require(
                file_digest(tool["path"]) == before_sha,
                "live_installation_changed",
                "The selected code-sensei executable changed during the live policy read.",
                3,
            )
    if status != 0:
        code = _decode_error_code(raw) or "live_reader_unavailable"
        raise Refusal(code, "The Code live policy reader refused the profile.", 3)
    msg = command_result(raw, "manager-handoff-policy")
    require(msg.get("ok") is True and msg.get("errors") == [], "live_reader_mismatch",
            "The Code live policy reader returned an error envelope.", 3)
    data = msg.get("data")
    expected_profile_sha = sha(checked_profile)
    expected_data = {
        "schema": CODE_POLICY_SCHEMA,
        "scope": "reader_requirements",
        "qualification": LIVE_QUALIFICATION,
        "live_supported": True,
        "dispatch_authorized": False,
        "publication": None,
        "receipt_schema": LIVE_HANDOFF_SCHEMA,
        "profile_sha256": expected_profile_sha,
        "code": {
            "provider": checked_profile["code_provider"],
            "requested_model": checked_profile["code_model"],
            "controller_submissions": 1,
        },
        "review": {
            "version": review_install.VERSION,
            "wheel_sha256": wheel_pin,
            "payload_sha256": payload_pin,
            "provider": checked_profile["review_provider"],
            "model": checked_profile["review_model"],
            "policy_sha256": checked_profile["review_policy_sha256"],
            "request_schema": REVIEW_REQUEST_ENVELOPE_SCHEMA,
            "evidence_schema": REVIEW_RESULT_ENVELOPE_SCHEMA,
        },
    }
    require(
        type(data) is dict
        and type(data.get("version")) is str and bool(data["version"].strip())
        and canonical({k: v for k, v in data.items() if k != "version"}) == canonical(expected_data),
        "live_reader_mismatch",
        "The Code live policy reader differs from the approved live handoff contract.",
        3,
    )
    policy = {
        "schema": LIVE_POLICY_SCHEMA,
        "version": __version__,
        "scope": "installed_readers_only",
        "qualification": LIVE_QUALIFICATION,
        "live_supported": True,
        "dispatch_authorized": False,
        "delivery_authorized": False,
        "publication": None,
        "code_tool_sha256": tool["sha256"],
        "profile_sha256": expected_profile_sha,
        "reader": data,
        "reader_sha256": sha(data),
        "admission": admission,
        "model_submissions": 0,
    }
    return policy, tool, checked_profile


def inspect_live_pair(
    live_profile,
    *,
    disclosure=None,
    requested_context=None,
    observed_context=None,
    budget=None,
    accounting=None,
    code_tool=None,
    expected_review_wheel_sha256=None,
    expected_review_payload_sha256=None,
    invoke_fn=None,
    env_base=None,
):
    """Read-only admission check against ``code-sensei manager-handoff-policy --live-profile``.

    Refuses unavailable, excluded, fixture, or wrong-wheel routes and invalid
    disclosure/context/budget metadata before invoking any workflow or dispatch.
    Never authorizes dispatch, delivery, or publication.
    """
    policy, _, _ = _inspect_live_pair_with_tool(
        live_profile,
        disclosure=disclosure,
        requested_context=requested_context,
        observed_context=observed_context,
        budget=budget,
        accounting=accounting,
        code_tool=code_tool,
        expected_review_wheel_sha256=expected_review_wheel_sha256,
        expected_review_payload_sha256=expected_review_payload_sha256,
        invoke_fn=invoke_fn,
        env_base=env_base,
    )
    return policy


def _review_effect_settled(review_import):
    pub = review_import.get("publication_status")
    eff = review_import.get("effect_certainty")
    return (pub == "not_requested" and eff == "none") or (
        pub == "unpublished" and eff == "confirmed"
    )


def _check_projection_doc(doc, *, expected_status, expected_accepted):
    require(
        type(doc) is dict
        and doc.get("schema") == CHECKPOINT_SCHEMA
        and doc.get("checkpoint_status") == expected_status
        and doc.get("publication") is None
        and doc.get("independently_accepted") is expected_accepted
        and doc.get("qa_required_for_delivery") is True
        and type(doc.get("task")) is dict and doc["task"].get("schema") == TASK_SCHEMA
        and type(doc.get("result")) is dict and doc["result"].get("schema") == RESULT_SCHEMA,
        "projection_mismatch",
        f"Expected closed checkpoint '{expected_status}' with publication=null and QA required.",
        3,
    )
    return doc


def _run_code_command(code_tool, state_dir, argv, *, cwd, env, invoke_fn, expected_command, timeout=30):
    full = ["--state-dir", str(state_dir), *argv, "--json"]
    status, raw = _invoke_code_json(code_tool, full, cwd=cwd, env=env, invoke_fn=invoke_fn, timeout=timeout)
    if status != 0:
        code = _decode_error_code(raw) or "code_command_refused"
        raise Refusal(code, f"code-sensei {expected_command} refused (exit {status}).", status if status in (2, 3, 4, 5) else 3)
    msg = command_result(raw, expected_command)
    require(msg.get("ok") is True and msg.get("errors") == [], "code_command_refused",
            f"code-sensei {expected_command} returned a non-ok envelope.", 3)
    return msg["data"]


def read_live_handoff(
    *,
    state_dir,
    run_id,
    code_tool=None,
    invoke_fn=None,
    env_base=None,
):
    """Read back a frozen or settled live handoff receipt without rerunning Code or Review."""
    tool = _resolve_code_tool(code_tool)
    with TemporaryDirectory(prefix="manager-live-read-") as root:
        root_path = Path(root).resolve()
        env = _private_env(root_path, env_base)
        return _run_code_command(
            tool,
            state_dir,
            ["manager-handoff-live", "read", "--run-id", str(run_id)],
            cwd=root_path,
            env=env,
            invoke_fn=invoke_fn,
            expected_command="manager-handoff-live",
        )


def _project_live_checkpoint(
    tool,
    state_dir,
    projection_request,
    *,
    root_path,
    env,
    invoke_fn,
    candidate_receipt=None,
    settled_receipt=None,
):
    req_path = _write_json(root_path / "proj-request.json", projection_request["request"])
    spec_path = _write_json(root_path / "proj-spec.json", projection_request["spec"])
    argv = [
        "protocol-projection",
        "--provider", projection_request["provider"],
        "--request", str(req_path),
        "--key", projection_request["key"],
        "--spec", str(spec_path),
        "--route-mode", "live",
        "--expected-plan-digest", projection_request["expected_plan_digest"],
        "--expected-configuration-digest", projection_request["expected_configuration_digest"],
        "--handoff-digest", projection_request["handoff_digest"],
    ]
    for exc_provider in projection_request.get("excluded_providers", ()):
        argv.extend(["--exclude-provider", exc_provider])
    if candidate_receipt is not None:
        argv.extend(["--candidate-receipt", str(_write_json(root_path / "proj-candidate.json", candidate_receipt))])
    if settled_receipt is not None:
        argv.extend(["--settled-receipt", str(_write_json(root_path / "proj-settled.json", settled_receipt))])
    return _run_code_command(
        tool, state_dir, argv, cwd=root_path, env=env, invoke_fn=invoke_fn, expected_command="protocol-projection"
    )


def freeze_and_settle_live_candidate(
    *,
    state_dir,
    run_id,
    live_profile,
    freeze_packet,
    diff_bytes,
    review_request_envelope,
    review_result_envelope,
    review_result_bytes,
    review_outcome_bytes,
    review_wheel_sha256,
    review_capabilities,
    import_key,
    projection_request=None,
    expected_review_wheel_sha256=None,
    expected_review_payload_sha256=None,
    disclosure=None,
    requested_context=None,
    observed_context=None,
    budget=None,
    accounting=None,
    code_tool=None,
    invoke_fn=None,
    env_base=None,
):
    """Freeze a candidate, import a single #772 Review envelope, and settle via Code (#9, #74, #75, #83).

    Enforces ``candidate_observed`` (``independently_accepted=false``,
    ``publication=null``) before verified Review import and settlement
    (``accepted``, ``independently_accepted=true``, ``publication=null``,
    ``qa_required_for_delivery=true``). Preserves lost-ack replay idempotency
    and never runs Review or Code inference.
    """
    require(
        type(import_key) is str and bool(_KEY_RE.fullmatch(import_key)),
        "invalid_request",
        "Supply a bounded import_key.",
        2,
    )
    require(
        type(diff_bytes) is bytes and type(review_result_bytes) is bytes and type(review_outcome_bytes) is bytes,
        "invalid_request",
        "Raw diff, Review result, and Review outcome bytes are required.",
        2,
    )
    require(
        type(freeze_packet) is dict and "candidate" in freeze_packet and "binding" in freeze_packet,
        "invalid_request",
        "freeze_packet must include binding and candidate.",
        2,
    )
    for forbidden in ("diff_bytes", "result_bytes", "outcome_bytes"):
        require(
            forbidden not in freeze_packet,
            "invalid_request",
            f"freeze_packet must not embed {forbidden}; pass raw bytes separately.",
            2,
        )

    wheel_pin = review_install.WHEEL_SHA256 if expected_review_wheel_sha256 is None else expected_review_wheel_sha256
    payload_pin = review_install.PAYLOAD_SHA256 if expected_review_payload_sha256 is None else expected_review_payload_sha256
    policy, tool, checked_profile = _inspect_live_pair_with_tool(
        live_profile,
        disclosure=disclosure,
        requested_context=requested_context,
        observed_context=observed_context,
        budget=budget,
        accounting=accounting,
        code_tool=code_tool,
        expected_review_wheel_sha256=wheel_pin,
        expected_review_payload_sha256=payload_pin,
        invoke_fn=invoke_fn,
        env_base=env_base,
    )

    with TemporaryDirectory(prefix="manager-live-handoff-") as root:
        root_path = Path(root).resolve()
        env = _private_env(root_path, env_base)
        profile_path = _write_json(root_path / "live-profile.json", checked_profile)
        diff_path = root_path / "candidate.diff"
        diff_path.write_bytes(diff_bytes)

        pre_projection = None
        if projection_request is not None:
            pre_projection = _project_live_checkpoint(
                tool, state_dir, projection_request, root_path=root_path, env=env, invoke_fn=invoke_fn
            )
            _check_projection_doc(pre_projection, expected_status="awaiting_candidate_freeze", expected_accepted=False)

        freeze_path = _write_json(root_path / "freeze-packet.json", freeze_packet)
        frozen = _run_code_command(
            tool,
            state_dir,
            [
                "manager-handoff-live", "freeze",
                "--run-id", str(run_id),
                "--live-profile", str(profile_path),
                "--packet", str(freeze_path),
                "--diff", str(diff_path),
            ],
            cwd=root_path,
            env=env,
            invoke_fn=invoke_fn,
            expected_command="manager-handoff-live",
        )
        require(
            type(frozen) is dict
            and frozen.get("schema") == LIVE_HANDOFF_SCHEMA
            and frozen.get("state") == "candidate_observed"
            and frozen.get("independently_accepted") is False
            and frozen.get("publication") is None
            and frozen.get("qa_required_for_delivery") is True
            and frozen.get("binding") == freeze_packet["binding"]
            and frozen.get("candidate") == freeze_packet["candidate"],
            "manager_handoff_mismatch",
            "Freeze did not return the expected candidate_observed receipt.",
            3,
        )

        observed_projection = None
        if projection_request is not None:
            observed_projection = _project_live_checkpoint(
                tool, state_dir, projection_request, root_path=root_path, env=env, invoke_fn=invoke_fn,
                candidate_receipt=frozen,
            )
            _check_projection_doc(observed_projection, expected_status="candidate_observed", expected_accepted=False)

        req_env_path = _write_json(root_path / "review-request.json", review_request_envelope)
        res_env_path = _write_json(root_path / "review-result.json", review_result_envelope)
        res_bytes_path = root_path / "result.json"
        res_bytes_path.write_bytes(review_result_bytes)
        out_bytes_path = root_path / "outcome.json"
        out_bytes_path.write_bytes(review_outcome_bytes)
        caps_path = _write_json(root_path / "review-caps.json", review_capabilities)
        cand_path = _write_json(root_path / "expected-candidate.json", freeze_packet["candidate"])
        route_path = _write_json(root_path / "expected-route.json", {
            "provider": checked_profile["review_provider"],
            "model": checked_profile["review_model"],
            "mode": "live",
        })

        review_import = _run_code_command(
            tool,
            state_dir,
            [
                "review-envelope-import",
                "--request", str(req_env_path),
                "--result", str(res_env_path),
                "--diff", str(diff_path),
                "--result-bytes", str(res_bytes_path),
                "--outcome-bytes", str(out_bytes_path),
                "--wheel-sha256", review_wheel_sha256,
                "--capabilities", str(caps_path),
                "--expected-candidate", str(cand_path),
                "--expected-policy-sha256", checked_profile["review_policy_sha256"],
                "--expected-route", str(route_path),
                "--import-key", import_key,
            ],
            cwd=root_path,
            env=env,
            invoke_fn=invoke_fn,
            expected_command="review-envelope-import",
        )
        require(
            type(review_import) is dict
            and review_import.get("schema") == REVIEW_IMPORT_SCHEMA
            and review_import.get("accepted") is True
            and review_import.get("zero_inference") is True
            and review_import.get("reviews_started") == 0
            and review_import.get("coverage_complete") is True
            and review_import.get("recovery_state") == "none"
            and _review_effect_settled(review_import)
            and review_import.get("exit_code") == 0
            and review_import.get("verdict") == "approved"
            and review_import.get("obligations") == [],
            "review_import_rejected",
            "Review envelope import did not produce an accepted zero-inference receipt.",
            3,
        )

        frozen_sha = sha(frozen)
        settle_packet = {
            "request_envelope": review_request_envelope,
            "result_envelope": review_result_envelope,
            "wheel_sha256": review_wheel_sha256,
            "capabilities": review_capabilities,
            "frozen_sha256": frozen_sha,
        }
        settle_path = _write_json(root_path / "settle-packet.json", settle_packet)
        settled = _run_code_command(
            tool,
            state_dir,
            [
                "manager-handoff-live", "settle",
                "--run-id", str(run_id),
                "--live-profile", str(profile_path),
                "--packet", str(settle_path),
                "--diff", str(diff_path),
                "--result-bytes", str(res_bytes_path),
                "--outcome-bytes", str(out_bytes_path),
            ],
            cwd=root_path,
            env=env,
            invoke_fn=invoke_fn,
            expected_command="manager-handoff-live",
        )
        require(
            type(settled) is dict
            and settled.get("schema") == LIVE_HANDOFF_SCHEMA
            and settled.get("state") == "accepted"
            and settled.get("independently_accepted") is True
            and settled.get("frozen_sha256") == frozen_sha
            and settled.get("binding") == frozen["binding"]
            and settled.get("candidate") == frozen["candidate"]
            and settled.get("publication") is None
            and settled.get("qa_required_for_delivery") is True
            and type(settled.get("review_import")) is dict
            and settled["review_import"].get("accepted") is True
            and settled["review_import"].get("reviews_started") == 0,
            "manager_handoff_mismatch",
            "Settlement did not return the expected accepted receipt bound to the original freeze.",
            3,
        )

        accepted_projection = None
        if projection_request is not None:
            accepted_projection = _project_live_checkpoint(
                tool, state_dir, projection_request, root_path=root_path, env=env, invoke_fn=invoke_fn,
                candidate_receipt=frozen,
                settled_receipt=settled,
            )
            _check_projection_doc(accepted_projection, expected_status="accepted", expected_accepted=True)

    return {
        "policy": policy,
        "frozen": frozen,
        "review_import": review_import,
        "settled": settled,
        "projections": {
            "awaiting_candidate_freeze": pre_projection,
            "candidate_observed": observed_projection,
            "accepted": accepted_projection,
        },
        "publication": None,
        "delivery_authorized": False,
        "qa_required_for_delivery": True,
        "reviews_started": 0,
    }


def evaluate_live_gate_readiness(
    *,
    workflow_id,
    policy_sha256,
    candidate_sha256,
    code_settled,
    review_import,
    qa_verdict,
    continuity_verified,
    current_candidate_status="verified",
    current_candidate_reason=None,
    unresolved_operations=(),
    verified_failure=False,
    failure_reasons=(),
):
    """Derive a closed four-role ``sensei.gate/1.0`` readiness decision (#19).

    Always preserves ``delivery_authorized: False`` and ``publication: None``.
    Distinguishes ``passed``, ``failed`` (including exit-0 verified failures),
    and ``blocked`` (missing roles, drift/stale checkout, unresolved operations).
    """
    require(type(workflow_id) is str and bool(workflow_id.strip()), "invalid_contract", "workflow_id is required.")
    require(type(policy_sha256) is str and bool(HEX.fullmatch(policy_sha256)), "invalid_contract", "64-hex policy_sha256 required.")
    require(type(candidate_sha256) is str and bool(HEX.fullmatch(candidate_sha256)), "invalid_contract", "64-hex candidate_sha256 required.")

    obligations = []
    evidence = {"candidate_sha256": candidate_sha256, "roles": {}}

    # Code role check.
    code_cand_sha = None
    if type(code_settled) is dict:
        if code_settled.get("publication") is not None:
            raise Refusal("publication_unauthorized", "Code settlement cannot carry publication authority.", 3)
        if isinstance(code_settled.get("candidate"), dict):
            code_cand_sha = sha(code_settled["candidate"])
        if code_cand_sha is not None and code_cand_sha != candidate_sha256:
            obligations.append("code.subject_mismatch")
        elif code_settled.get("state") == "accepted" and code_settled.get("independently_accepted") is True:
            evidence["roles"]["code"] = sha(code_settled)
        else:
            obligations.append("code.not_accepted")
    else:
        obligations.append("code.missing")

    # Review role check.
    if type(review_import) is dict:
        review_cand = review_import.get("candidate")
        if review_import.get("publication_status") == "published":
            raise Refusal("publication_unauthorized", "Review import cannot authorize publication.", 3)
        rev_matches = (
            type(review_cand) is dict
            and type(code_settled) is dict
            and isinstance(code_settled.get("candidate"), dict)
            and review_cand.get("base_sha") == code_settled["candidate"].get("base_commit")
            and review_cand.get("head_sha") == code_settled["candidate"].get("commit")
            and review_cand.get("diff_sha256") == code_settled["candidate"].get("diff_sha256")
        )
        if not rev_matches:
            obligations.append("review.subject_mismatch")
        elif (
            review_import.get("accepted") is True
            and review_import.get("coverage_complete") is True
            and _review_effect_settled(review_import)
            and review_import.get("recovery_state") == "none"
            and review_import.get("exit_code") == 0
            and review_import.get("verdict") == "approved"
            and not review_import.get("obligations")
        ):
            evidence["roles"]["review"] = sha(review_import)
        else:
            obligations.append("review.not_accepted")
    else:
        obligations.append("review.missing")

    # QA role check (including exit-0 verified failures).
    qa_failed = False
    if type(qa_verdict) is dict:
        qa_cand_sha = qa_verdict.get("candidate_sha256")
        subject_matches = qa_cand_sha == candidate_sha256
        if not subject_matches:
            obligations.append("qa.subject_mismatch")
        if qa_verdict.get("verdict") == "failed":
            # Never mask a verified QA failure behind a candidate-digest mismatch (RS-806100).
            qa_failed = True
            obligations.append("qa.verified_failure")
            if subject_matches:
                evidence["roles"]["qa"] = sha(qa_verdict)
        elif subject_matches:
            if (
                qa_verdict.get("verdict") == "passed"
                and qa_verdict.get("execution_status") == "completed"
                and qa_verdict.get("effects") == "confirmed"
                and not qa_verdict.get("obligations")
            ):
                evidence["roles"]["qa"] = sha(qa_verdict)
            else:
                obligations.append("qa.incomplete")
    else:
        obligations.append("qa.missing")

    # Manager continuity role check.
    if continuity_verified is True:
        evidence["roles"]["manager"] = sha({"workflow_id": workflow_id, "candidate_sha256": candidate_sha256, "continuity": True})
    else:
        obligations.append("manager.continuity_unverified")

    # Current checkout freshness / drift check.
    if current_candidate_status != "verified" or current_candidate_reason is not None:
        obligations.append(f"current_candidate.{current_candidate_reason or 'not_verified'}")

    # Unresolved operations hold.
    unresolved = list(unresolved_operations)
    if unresolved:
        obligations.append("unresolved_operations")

    if verified_failure or qa_failed:
        decision = "failed"
        for reason in failure_reasons:
            obligations.append(str(reason))
    elif not obligations and set(evidence["roles"]) == {"code", "review", "qa", "manager"}:
        decision = "passed"
    else:
        decision = "blocked"

    return {
        "schema": GATE_SCHEMA,
        "workflow_id": workflow_id,
        "policy_sha256": policy_sha256,
        "candidate_sha256": candidate_sha256,
        "evidence_sha256": sha(evidence),
        "decision": decision,
        "obligations": sorted(set(obligations)),
        "publication": None,
        "delivery_authorized": False,
    }
