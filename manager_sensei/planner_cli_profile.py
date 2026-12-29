"""Resolve Manager-owned native planning CLI profiles without launching them."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
from typing import Any, Mapping

from .core import Refusal, require, sha


_CODEX_PROTOCOL = "codex-exec-jsonl/1"
_CODEX_CLI_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


def require_native_model_id(model: str, provider: str) -> None:
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", model) is not None,
            "incompatible_model", f"{provider} requires a valid native model ID.", 3)


def configured_cli_version(value: Any, provider: str) -> str:
    require(isinstance(value, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value) is not None,
            "unavailable_route", f"Declare a compatible {provider} CLI version in the route profile.", 3)
    return value


def native_input(messages: list[dict[str, str]]) -> bytes:
    """The exact single prompt sent through stdin, not an HTTP or shell envelope."""
    require(len(messages) == 2 and all(
        isinstance(message, dict) and message.get("role") == role
        and isinstance(message.get("content"), str)
        for message, role in zip(messages, ("system", "user"), strict=True)
    ), "invalid_contract", "Native planning requires one system message and one user message.")
    return (messages[0]["content"].encode("utf-8") + b"\n\n"
            + b"Use only the following input. Return exactly one JSON object, without tools.\n"
            + messages[1]["content"].encode("utf-8") + b"\n")


def executable_digest(path: Path) -> str:
    try:
        with path.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()
    except OSError as exc:
        raise Refusal("unavailable_route", "The configured planning CLI executable is unavailable.", 3) from exc


@dataclass(frozen=True)
class NativeCLIProfile:
    executable: Path
    executable_sha256: str
    version: str
    account_home: Path | None
    effort: str | None

    def public_summary(self) -> dict[str, Any]:
        return {
            "adapter": _CODEX_PROTOCOL,
            "executable_sha256": self.executable_sha256,
            "expected_version": self.version,
            "account_profile": "explicit_codex_home" if self.account_home else "not_configured",
            **({"reasoning_effort": self.effort} if self.effort else {}),
        }

    def execution_binding(self) -> dict[str, Any]:
        return {**self.public_summary(),
                "local_profile_sha256": sha([str(self.executable), str(self.account_home or "")])}

    def require_account(self) -> Path:
        path = self.account_home
        require(path is not None and path.is_dir(), "missing_credentials",
                "The Codex route requires an existing dedicated ChatGPT login via CODEX_HOME or account_home.", 3)
        # Codex reads these even when --ignore-user-config is used. Do not
        # import global user/project instructions into a Manager-owned prompt.
        require(not any(os.path.lexists(path / name) for name in ("AGENTS.md", "AGENTS.override.md", "skills")),
                "unavailable_route",
                "The selected Codex account profile contains instructions/skills. Select a dedicated account home.", 3)
        return path


def resolve_codex_profile(
    model: str, effective: dict[str, Any], env: Mapping[str, str], *, require_credentials: bool,
) -> NativeCLIProfile:
    require(os.name == "posix", "unavailable_route", "The native planner CLI adapter requires POSIX process support.", 3)
    require_native_model_id(model, "Codex")
    require(not ({"endpoint", "api_key_env", "allow_custom_endpoint", "max_output_tokens"} & effective.keys()),
            "unsupported_route_option", "Native Codex does not accept API endpoint, key or output-token overrides.", 3)
    options = effective.get("provider_options", {"codex": {}})
    require(isinstance(options, dict) and set(options) == {"codex"} and isinstance(options["codex"], dict),
            "invalid_route_option", "Native options for the Codex stage must name only codex.", 3)
    native = options["codex"]
    require(set(native) <= {"executable", "version", "account_home", "protocol", "reasoning_effort",
                           "reasoning_efforts"},
            "unsupported_route_option", "The Codex planning profile has an unsupported native option.", 3)
    require(native.get("protocol") == _CODEX_PROTOCOL, "unavailable_route",
            f"Declare compatibility with the {_CODEX_PROTOCOL} adapter in the Codex route profile.", 3)
    version = configured_cli_version(native.get("version"), "Codex")
    supported = native.get("reasoning_efforts", [])
    require(isinstance(supported, list) and all(
        isinstance(value, str) and value in _CODEX_CLI_EFFORTS for value in supported
    ), "unsupported_route_option", "Declare Codex reasoning efforts supported by this model and CLI.", 3)
    effort = effective.get("reasoning", native.get("reasoning_effort"))
    if "reasoning" in effective or "reasoning_effort" in native:
        require(isinstance(effort, str) and effort in supported, "unsupported_route_option",
                "The requested reasoning effort is outside the configured Codex model capabilities.", 3)
        require(native.get("reasoning_effort", effort) == effort, "conflicting_route_options",
                "The Codex native effort conflicts with portable reasoning.", 3)
    program = native.get("executable")
    if program is not None:
        require(isinstance(program, str) and Path(program).is_absolute(),
                "invalid_route_option", "Select an absolute Codex executable path.", 3)
    else:
        program = shutil.which("codex", path=env.get("PATH", os.defpath))
    try:
        executable = Path(program).resolve(strict=True) if program is not None else None
        require(executable is not None and executable.is_file() and os.access(executable, os.X_OK),
                "unavailable_route", "The configured Codex executable is not available.", 3)
    except (OSError, ValueError) as exc:
        raise Refusal("unavailable_route", "The configured Codex executable is not available.", 3) from exc
    account = native.get("account_home", env.get("CODEX_HOME"))
    require(account is None or isinstance(account, str) and Path(account).is_absolute(),
            "invalid_route_option", "Select an absolute dedicated Codex account home.", 3)
    profile = NativeCLIProfile(executable, executable_digest(executable), version,
                               Path(account).resolve() if account is not None else None, effort)
    if require_credentials:
        profile.require_account()
    return profile


def parse_codex_version(raw: bytes) -> str | None:
    match = re.fullmatch(rb"codex-cli ([0-9]+\.[0-9]+\.[0-9]+)\s*", raw)
    return match[1].decode("ascii") if match else None
