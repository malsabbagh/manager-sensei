"""Resolve Manager-owned native planning CLI profiles without launching them."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any, Mapping, NoReturn

from .core import Refusal, require, sha


_MUSE_PROTOCOL = "muse.cli.staged-jsonl.v1"
_GEMINI_PROTOCOL = "gemini-headless-json/1"
GEMINI_CLI_CREDENTIAL = "GEMINI_CLI_API_KEY"
_CODEX_PROTOCOL = "codex-exec-jsonl/1"
_CODEX_CLI_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
_ADAPTERS = {"codex": _CODEX_PROTOCOL, "gemini-cli": _GEMINI_PROTOCOL}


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
    configured_account_home: Path | None = None
    account_home_identity: tuple[int, int] | None = None
    provider: str = "codex"
    live_admission: str = "admitted"

    def public_summary(self) -> dict[str, Any]:
        return {
            "adapter": _ADAPTERS[self.provider],
            "executable_sha256": self.executable_sha256,
            "expected_version": self.version,
            "account_profile": (
                GEMINI_CLI_CREDENTIAL if self.provider == "gemini-cli"
                else "explicit_codex_home" if self.account_home else "not_configured"
            ),
            **({"live_admission": self.live_admission, "fixture_credential_binding_required": True}
               if self.live_admission == "held" else {}),
            **({"reasoning_effort": self.effort} if self.effort else {}),
        }

    def route_binding(self) -> dict[str, Any]:
        """Return identity data used to fingerprint the configured route."""
        return {**self.public_summary(),
                "local_profile_sha256": sha([str(self.executable), str(self.account_home or "")])}

    def require_account(self) -> Path:
        configured = self.configured_account_home or self.account_home
        expected = self.account_home
        require(configured is not None and expected is not None, "missing_credentials",
                "The Codex route requires an existing dedicated ChatGPT login via CODEX_HOME or account_home.", 3)
        try:
            resolved = configured.resolve(strict=True)
            st = os.stat(resolved, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise Refusal(
                "missing_credentials",
                "The Codex route requires an existing dedicated ChatGPT login via CODEX_HOME or account_home.",
                3,
            ) from exc
        except (OSError, RuntimeError, ValueError) as exc:
            raise Refusal(
                "unavailable_route",
                "The selected Codex account home could not be verified.",
                3,
            ) from exc
        require(stat.S_ISDIR(st.st_mode), "missing_credentials",
                "The Codex route requires an existing dedicated ChatGPT login via CODEX_HOME or account_home.", 3)
        require(
            resolved == expected
            and not expected.is_symlink()
            and (
                self.account_home_identity is not None
                if self.configured_account_home is not None
                else True
            )
            and (self.account_home_identity is None or (st.st_dev, st.st_ino) == self.account_home_identity),
            "unavailable_route",
            "The dedicated Codex account home changed after route resolution.",
            3,
        )
        # Codex reads these even when --ignore-user-config is used. Do not
        # import global user/project instructions into a Manager-owned prompt.
        require(not any(os.path.lexists(resolved / name) for name in ("AGENTS.md", "AGENTS.override.md", "skills")),
                "unavailable_route",
                "The selected Codex account profile contains instructions/skills. Select a dedicated account home.", 3)
        return resolved


@dataclass(frozen=True)
class HeldMuseCLIProfile:
    """A fixture contract, never an executable or account binding."""

    version: str
    effort: str

    def public_summary(self) -> dict[str, Any]:
        return {"adapter": _MUSE_PROTOCOL, "expected_version": self.version,
                "reasoning_effort": self.effort, "live_admission": "held", "account_profile": "not_admitted"}

    def route_binding(self) -> dict[str, Any]:
        """Return the held fixture binding with an explicit null local fingerprint."""
        return {**self.public_summary(), "local_profile_sha256": None}


def _resolve_executable(command: str, program: Any, env: Mapping[str, str]) -> Path:
    if program is not None:
        require(isinstance(program, str) and Path(program).is_absolute(),
                "invalid_route_option", "Select an absolute native planner executable path.", 3)
    else:
        program = shutil.which(command, path=env.get("PATH", os.defpath))
    try:
        executable = Path(program).resolve(strict=True) if program is not None else None
        require(executable is not None and executable.is_file() and os.access(executable, os.X_OK),
                "unavailable_route", "The configured native planner executable is not available.", 3)
    except (OSError, ValueError) as exc:
        raise Refusal("unavailable_route", "The configured native planner executable is not available.", 3) from exc
    return executable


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
    executable = _resolve_executable("codex", native.get("executable"), env)
    account = native.get("account_home", env.get("CODEX_HOME"))
    require(account is None or isinstance(account, str) and Path(account).is_absolute(),
            "invalid_route_option", "Select an absolute dedicated Codex account home.", 3)
    configured_home = Path(account) if account is not None else None
    resolved_home: Path | None = None
    home_identity: tuple[int, int] | None = None
    if configured_home is not None:
        resolved_home = configured_home.resolve()
        try:
            st = os.stat(resolved_home, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                home_identity = (st.st_dev, st.st_ino)
        except OSError:
            home_identity = None
    profile = NativeCLIProfile(
        executable, executable_digest(executable), version, resolved_home, effort,
        configured_account_home=configured_home, account_home_identity=home_identity,
    )
    if require_credentials:
        profile.require_account()
    return profile


def parse_codex_version(raw: bytes) -> str | None:
    match = re.fullmatch(rb"codex-cli ([0-9]+\.[0-9]+\.[0-9]+)\s*", raw)
    return match[1].decode("ascii") if match else None


def gemini_cli_credential(env: Mapping[str, str]) -> str:
    key = env.get(GEMINI_CLI_CREDENTIAL, "").strip()
    require(bool(key) and not any(c in key for c in "\r\n\0"), "missing_credentials",
            f"Native Gemini CLI needs its own {GEMINI_CLI_CREDENTIAL} environment binding.", 3)
    return key


def require_gemini_cli_admission() -> None:
    raise Refusal("provider_route_qualification_required",
                  "Native Gemini CLI is fixture-qualified only; no process was launched.", 3)


def resolve_gemini_cli_profile(
    model: str, effective: dict[str, Any], env: Mapping[str, str], *, require_credentials: bool,
) -> NativeCLIProfile:
    require(os.name == "posix", "unavailable_route", "The native planner CLI adapter requires POSIX process support.", 3)
    require_native_model_id(model, "Gemini CLI")
    require(not ({"endpoint", "api_key_env", "allow_custom_endpoint", "max_output_tokens", "reasoning"} & effective.keys()),
            "unsupported_route_option", "Native Gemini CLI does not accept endpoint/key/effort/token overrides.", 3)
    options = effective.get("provider_options", {"gemini-cli": {}})
    require(isinstance(options, dict) and set(options) == {"gemini-cli"} and
            isinstance(options["gemini-cli"], dict), "invalid_route_option",
            "Native options for this stage must name only gemini-cli.", 3)
    native = options["gemini-cli"]
    require(set(native) <= {"executable", "protocol", "version"}, "unsupported_route_option",
            "The Gemini CLI planning profile has an unsupported native option.", 3)
    require(native.get("protocol") == _GEMINI_PROTOCOL, "unavailable_route",
            f"Declare the {_GEMINI_PROTOCOL} planning protocol in the Gemini CLI profile.", 3)
    version = configured_cli_version(native.get("version"), "Gemini")
    executable = _resolve_executable("gemini", native.get("executable"), env)
    if require_credentials:
        require_gemini_cli_admission()
        gemini_cli_credential(env)
    return NativeCLIProfile(executable, executable_digest(executable), version,
                            None, None, provider="gemini-cli", live_admission="held")


def require_muse_cli_admission() -> NoReturn:
    raise Refusal("provider_context_exclusion_unsupported",
                  "Native Muse staged planning is fixture-only; no process was launched.", 3)


def resolve_muse_cli_profile(
    model: str, effective: dict[str, Any], _env: Mapping[str, str], *, require_credentials: bool,
) -> HeldMuseCLIProfile:
    require(os.name == "posix", "unavailable_route", "The native planner CLI adapter requires POSIX process support.", 3)
    require_native_model_id(model, "Muse")
    require(not ({"endpoint", "api_key_env", "allow_custom_endpoint", "max_output_tokens"} & effective.keys()),
            "unsupported_route_option", "The native Muse fixture does not accept endpoint/key/token overrides.", 3)
    options = effective.get("provider_options", {"muse": {}})
    require(isinstance(options, dict) and set(options) == {"muse"} and isinstance(options["muse"], dict),
            "invalid_route_option", "Native options for this stage must name only muse.", 3)
    native = options["muse"]
    require(set(native) <= {"protocol", "version", "reasoning_effort"}, "unsupported_route_option",
            "The Muse fixture profile has an unsupported native option.", 3)
    require(native.get("protocol") == _MUSE_PROTOCOL, "unavailable_route",
            "Select the Muse staged-JSONL fixture protocol explicitly.", 3)
    require("reasoning" in effective or "reasoning_effort" in native, "unavailable_route",
            "Declare the Muse fixture reasoning effort explicitly.", 3)
    effort = effective.get("reasoning", native.get("reasoning_effort"))
    require(effort == "high" and native.get("reasoning_effort", effort) == effort,
            "unsupported_route_option", "The Muse staged-JSONL fixture protocol requires explicit high effort.", 3)
    version = configured_cli_version(native.get("version"), "Muse")
    if require_credentials:
        require_muse_cli_admission()
    return HeldMuseCLIProfile(version, effort)
