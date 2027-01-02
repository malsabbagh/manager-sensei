"""Single-turn native Codex stage I/O, with no provider fallback."""
from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
import os
from pathlib import Path
import selectors
import signal
import subprocess
from tempfile import TemporaryDirectory
import time
from typing import Callable, Mapping

from . import planner_cli_profile
from .core import Refusal, parse, require
from .outbound_privacy import (
    PrivacyRefusal, UnsentPrivacyRefusal, check_wire, current_privacy, require_active_privacy,
)
from .planner_cli_profile import (
    HeldMuseCLIProfile, NativeCLIProfile, executable_digest, gemini_cli_credential,
    native_input, parse_codex_version, require_native_model_id,
)
from .planner_contracts import ResolvedStageRoute
from .native_effects import emit_native_event
from .planner_provider import UnsentProviderRefusal, _intent as _active_provider_intent, current_provider, ensure_intent
from .planner_gemini_cli import gemini_home_files, gemini_reply, prepare_gemini_home
from .planner_transport import (
    HttpStageTransport, TransportResponse, _DeadlineBeforeSend, _credential_in_reply,
    wire_destination, wire_route_digest,
)


@dataclass(frozen=True)
class _Capture:
    raw: bytes
    status: int
    failure: str | None = None
    cleanup_confirmed: bool = True


def _clean_process(proc: subprocess.Popen) -> bool:
    """Stop an unfinished owned group, then reap with a bounded wait."""
    group_stopped = True
    try:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                group_stopped = False
                try:
                    proc.kill()
                except OSError:
                    pass
    finally:
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    group_stopped = False
        try:
            proc.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            group_stopped = False
    return group_stopped


def _read_process(
    proc: subprocess.Popen, *, payload: bytes, deadline: float, cap: int,
) -> _Capture:
    read = bytearray()
    pending = memoryview(payload)
    with selectors.DefaultSelector() as selector:
        if proc.stdout is None:
            raise AssertionError("stdout pipe not created")
        os.set_blocking(proc.stdout.fileno(), False)
        selector.register(proc.stdout, selectors.EVENT_READ)
        if proc.stdin is not None:
            os.set_blocking(proc.stdin.fileno(), False)
            selector.register(proc.stdin, selectors.EVENT_WRITE)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _Capture(bytes(read), -1, "interrupted_cli_output")
            for key, event in selector.select(timeout=remaining):
                if time.monotonic() >= deadline:
                    return _Capture(bytes(read), -1, "interrupted_cli_output")
                if event & selectors.EVENT_READ:
                    # Exactly one lookahead byte detects overflow, without
                    # ever making a zero-length read or draining excess output.
                    read_allowance = cap + 1 - len(read)
                    if read_allowance <= 0:
                        return _Capture(bytes(read), -1, "response_byte_limit")
                    try:
                        part = os.read(key.fd, min(65536, read_allowance))
                    except BlockingIOError:
                        continue
                    if not part:
                        selector.unregister(key.fileobj)
                        continue
                    read.extend(part)
                    if len(read) > cap:
                        return _Capture(bytes(read), -1, "response_byte_limit")
                elif event & selectors.EVENT_WRITE:
                    try:
                        written = os.write(key.fd, pending[:65536])
                    except BlockingIOError:
                        time.sleep(max(0, min(0.001, deadline - time.monotonic())))
                        continue
                    except BrokenPipeError:
                        return _Capture(bytes(read), -1, "cli_input_not_delivered")
                    if not written:
                        return _Capture(bytes(read), -1, "cli_input_not_delivered")
                    pending = pending[written:]
                    if not pending:
                        selector.unregister(key.fd)
                        if proc.stdin is not None:
                            proc.stdin.close()
        try:
            status = proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            return _Capture(bytes(read), -1, "interrupted_cli_output")
        return _Capture(bytes(read), status, "cli_input_not_delivered" if pending else None)


def _run(
    argv: list[str], *, cwd: Path, env: Mapping[str, str], payload: bytes,
    deadline: float, cap: int, include_stderr: bool = False,
    verify: Callable[[list[str], Path, Mapping[str, str], bytes], None] | None = None,
) -> _Capture:
    """Preserve the primary bounded result, including on uncertain cleanup."""
    if deadline <= time.monotonic():
        if payload and current_provider() is not None:
            raise UnsentProviderRefusal()
        if payload and verify is not None:
            raise _DeadlineBeforeSend()
        return _Capture(b"", -1, "interrupted_cli_output")
    if verify is not None:
        verify(argv, cwd, env, payload)
        if deadline <= time.monotonic():
            raise UnsentPrivacyRefusal()
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.PIPE if payload else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT if include_stderr else subprocess.DEVNULL,
            start_new_session=True, bufsize=0,
        )
    except OSError as exc:
        if payload and current_provider() is not None:
            raise UnsentProviderRefusal() from None
        raise Refusal("provider_transport_error", "The admitted planning CLI could not start.", 3) from exc
    cleanup_confirmed = False
    try:
        result = _read_process(proc, payload=payload, deadline=deadline, cap=cap)
    except OSError as exc:
        raise Refusal("provider_transport_error", "A native CLI pipe could not be read.", 3) from exc
    finally:
        cleanup_confirmed = _clean_process(proc)
    # A primary limit or interruption is stable even if reaping timed out.
    # A nominal result with unconfirmed cleanup cannot advance the planner.
    if not cleanup_confirmed:
        return replace(result, failure=result.failure or "cli_cleanup_unconfirmed", cleanup_confirmed=False)
    return result


def _native_result(capture: _Capture) -> TransportResponse:
    return TransportResponse(
        "", len(capture.raw), response_sha256=sha256(capture.raw).hexdigest(),
        finish_reason=capture.failure or ("cli_nonzero" if capture.status else "invalid_cli_envelope"),
        process_cleanup_confirmed=capture.cleanup_confirmed,
    )


def _count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _codex_reply(raw: bytes, response: TransportResponse) -> TransportResponse:
    """Accept one completed turn with one final assistant text and no tools."""
    state = "new"
    answer = None
    p_tok = c_tok = None
    try:
        for line in raw.splitlines():
            event = parse(line)
            if not isinstance(event, dict) or state == "complete":
                raise ValueError("invalid event")
            kind = event.get("type")
            if kind == "thread.started" and state == "new" and isinstance(event.get("thread_id"), str):
                state = "thread"
            elif kind == "turn.started" and state == "thread":
                state = "turn"
            elif kind in ("item.started", "item.updated", "item.completed") and state == "turn":
                item = event.get("item")
                if not isinstance(item, dict) or item.get("type") not in ("reasoning", "agent_message"):
                    raise ValueError("non-planning event")
                if kind == "item.completed" and item["type"] == "agent_message":
                    if answer is not None or not isinstance(item.get("text"), str):
                        raise ValueError("ambiguous output")
                    answer = item["text"]
            elif kind == "turn.completed" and state == "turn":
                state = "complete"
                usage = event.get("usage")
                if isinstance(usage, dict):
                    p_tok = _count(usage.get("input_tokens"))
                    c_tok = _count(usage.get("output_tokens"))
            else:
                raise ValueError("invalid lifecycle")
    except (Refusal, ValueError, UnicodeError, RecursionError):
        return replace(response, finish_reason="invalid_cli_envelope")
    if not raw.endswith(b"\n") or state != "complete" or not answer:
        return replace(response, finish_reason="incomplete_cli_turn")
    # Current Codex JSONL identifies the turn, not its actual serving model.
    return replace(response, text=answer, finish_reason="stop", prompt_tokens=p_tok,
                   completion_tokens=c_tok,
                   total_tokens=p_tok + c_tok if p_tok is not None and c_tok is not None else None)


class PlannerStageTransport:
    """Dispatch per resolved stage; preserve the existing HTTP adapter."""

    def __init__(self, *, env: dict[str, str] | None = None) -> None:
        self._env = os.environ if env is None else env
        self._http = HttpStageTransport(env=env)
        self._checked_profiles: set[tuple[str, Path, str, str, Path | None, str]] = set()

    def _cli_env(self, cwd: Path, account_home: Path) -> dict[str, str]:
        # Closed-set environment: do not pass API credentials, backend overrides, or caller context.
        env = {"PATH": self._env.get("PATH", os.defpath), "HOME": str(cwd),
               "CODEX_HOME": str(account_home), "TMPDIR": str(cwd), "TERM": "dumb",
               "CI": "1", "NO_COLOR": "1"}
        assert not any(
            key.upper().endswith(("_API_KEY", "_TOKEN", "_SECRET")) for key in env
        ), "native CLI environment must not forward credential variables"
        return env

    def _gemini_env(self, cwd: Path) -> dict[str, str]:
        return {"PATH": os.defpath if current_privacy() is not None else self._env.get("PATH", os.defpath),
                "HOME": str(cwd), "GEMINI_CLI_HOME": str(cwd), "GEMINI_CLI_API_KEY": gemini_cli_credential(self._env),
                "TMPDIR": str(cwd), "TERM": "dumb", "CI": "1", "NO_COLOR": "1"}

    def preflight(self, route: ResolvedStageRoute, *, deadline: float) -> None:
        profile = route.cli_profile
        if profile is None:
            return
        if current_privacy() is not None and (
            type(profile) is not NativeCLIProfile or profile.provider != "gemini-cli"
            or profile.live_admission != "admitted"
        ):
            raise PrivacyRefusal()
        if isinstance(profile, HeldMuseCLIProfile):
            planner_cli_profile.require_muse_cli_admission()
        require(profile.provider in ("codex", "gemini-cli"), "unavailable_route",
                "Unsupported native planner CLI provider.", 3)
        require_native_model_id(route.model, profile.provider)
        require(not route.model.startswith("-"), "incompatible_model",
                f"{profile.provider} requires a valid native model ID.", 3)
        is_codex = profile.provider == "codex"
        home = profile.require_account() if is_codex else None
        if profile.live_admission == "held":
            planner_cli_profile.require_gemini_cli_admission()
        if profile.provider == "gemini-cli":
            gemini_cli_credential(self._env)
        require(executable_digest(profile.executable) == profile.executable_sha256,
                "unavailable_route", "The admitted native planner executable has changed.", 3)
        key = (profile.provider, profile.executable, profile.executable_sha256,
               profile.version, home, route.model)
        if key in self._checked_profiles:
            return
        with TemporaryDirectory(prefix="sensei-planner-cli-check-") as tmp:
            cwd = Path(tmp).resolve()
            env = self._cli_env(cwd, home) if home is not None else {
                "PATH": os.defpath if current_privacy() is not None else self._env.get("PATH", os.defpath),
                "HOME": str(cwd), "GEMINI_CLI_HOME": str(cwd), "TMPDIR": str(cwd), "CI": "1",
            }
            version = _run([str(profile.executable), "--version"], cwd=cwd, env=env,
                           payload=b"", deadline=deadline, cap=8192)
            version_matches = (parse_codex_version(version.raw) == profile.version if is_codex
                               else version.raw.strip() == profile.version.encode("ascii"))
            require(version.status == 0 and version.failure is None and version_matches,
                    "unavailable_route", "The installed planner CLI does not match the admitted version.", 3)
            if is_codex:
                login = _run([str(profile.executable), "login", "status"], cwd=cwd, env=env,
                             payload=b"", deadline=deadline, cap=8192, include_stderr=True)
                require(login.status == 0 and login.failure is None and
                        b"Logged in using ChatGPT" in login.raw.splitlines(),
                        "missing_credentials", "The dedicated Codex profile has no verified ChatGPT login.", 3)
        self._checked_profiles.add(key)

    def call(
        self, route: ResolvedStageRoute, messages: list[dict[str, str]], *, max_response_bytes: int,
    ) -> TransportResponse:
        profile = route.cli_profile
        if profile is None:
            return self._http.call(route, messages, max_response_bytes=max_response_bytes)
        if current_privacy() is not None and (
            type(profile) is not NativeCLIProfile or profile.provider != "gemini-cli"
            or profile.live_admission != "admitted"
        ):
            raise PrivacyRefusal()
        if isinstance(profile, HeldMuseCLIProfile):
            planner_cli_profile.require_muse_cli_admission()
        require(profile.provider in ("codex", "gemini-cli"), "unavailable_route",
                "Unsupported native planner CLI provider.", 3)
        require_native_model_id(route.model, profile.provider)
        require(not route.model.startswith("-"), "incompatible_model",
                f"{profile.provider} requires a valid native model ID.", 3)
        home = profile.require_account() if profile.provider == "codex" else None
        require((profile.provider, profile.executable, profile.executable_sha256,
                 profile.version, home, route.model)
                in self._checked_profiles, "unavailable_route",
                "The native planner profile was not admitted before dispatch.", 3)
        deadline = route.dispatch_deadline
        if deadline is None:
            raise AssertionError("native CLI dispatch needs its reserved deadline")
        if profile.provider == "gemini-cli":
            return self._call_gemini(route, messages, deadline=deadline, cap=max_response_bytes)
        assert home is not None
        if current_provider() is not None:
            raise UnsentProviderRefusal()
        with TemporaryDirectory(prefix="sensei-planner-cli-turn-") as tmp:
            cwd = Path(tmp).resolve()
            argv = [str(profile.executable), "exec", "--json", "--ephemeral", "--ignore-user-config",
                    "--ignore-rules", "--skip-git-repo-check", "--sandbox", "read-only",
                    "--color", "never", "-C", str(cwd), "--model", route.model,
                    "-c", 'model_provider="openai"', "-c", 'forced_login_method="chatgpt"',
                    "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
                    "-c", "project_doc_max_bytes=0", "-c", "mcp_servers={}",
                    "--enable", "skip_host_skill_discovery",
                    "--disable", "apps", "--disable", "plugins", "--disable", "hooks",
                    "--disable", "memories", "--disable", "multi_agent", "--disable", "shell_tool"]
            if profile.effort is not None:
                argv += ["-c", f'model_reasoning_effort="{profile.effort}"']
            capture = _run([*argv, "-"], cwd=cwd, env=self._cli_env(cwd, home),
                           payload=native_input(messages), deadline=deadline, cap=max_response_bytes)
        result = _native_result(capture)
        # A terminal frame does not prove a successful process if the
        # executable also exits nonzero. Preserve the digest, not the answer.
        return result if capture.failure or capture.status else _codex_reply(capture.raw, result)

    def _call_gemini(
        self, route: ResolvedStageRoute, messages: list[dict[str, str]], *, deadline: float, cap: int,
    ) -> TransportResponse:
        profile = route.cli_profile
        require(isinstance(profile, NativeCLIProfile) and profile.provider == "gemini-cli",
                "unavailable_route", "Unsupported native planner CLI provider.", 3)
        if profile.live_admission == "held":
            planner_cli_profile.require_gemini_cli_admission()
        require_native_model_id(route.model, profile.provider)
        require(not route.model.startswith("-"), "incompatible_model",
                f"{profile.provider} requires a valid native model ID.", 3)
        payload = native_input(messages)
        privacy = current_privacy()
        ensure_intent(wire_route_digest(route), payload, cap)
        with TemporaryDirectory(prefix="sensei-planner-cli-turn-") as tmp:
            cwd = Path(tmp).resolve()
            prepare_gemini_home(cwd, route.model)
            argv = [str(profile.executable), f"--model={route.model}", "--output-format", "json"]
            env = self._gemini_env(cwd)
            verify = {}
            require_active_privacy(privacy)
            if privacy is not None:
                expected_argv, expected_env = tuple(argv), dict(env)

                def before_spawn(args: list[str], workdir: Path, child_env: Mapping[str, str], payload: bytes) -> None:
                    try:
                        settings = workdir / ".gemini"
                        expected = gemini_home_files(cwd, route.model)
                        require_active_privacy(privacy)
                        if expected_env["GEMINI_CLI_API_KEY"] in payload.decode("utf-8"):
                            raise PrivacyRefusal()
                        check_wire(wire_destination(route), wire_route_digest(route), payload, describe=lambda: {
                            "argv": list(expected_argv), "stdin": payload.decode("utf-8"),
                            "environment": {k: v for k, v in expected_env.items() if k != "GEMINI_CLI_API_KEY"},
                            "workspace": {name: parse(data) for name, data in expected.items()},
                        })
                        ensure_intent(wire_route_digest(route), payload, cap, consume=True)
                        if (tuple(args) != expected_argv or child_env != expected_env
                                or workdir != cwd or workdir.resolve(strict=True) != cwd
                                or set(workdir.iterdir()) != {settings} or settings.is_symlink()
                                or {p.name for p in settings.iterdir()} != set(expected)
                                or executable_digest(profile.executable) != profile.executable_sha256):
                            raise PrivacyRefusal()
                        for name, data in expected.items():
                            path = settings / name
                            if path.is_symlink() or not path.is_file() or path.stat().st_size != len(data):
                                raise PrivacyRefusal()
                            if path.read_bytes() != data:
                                raise PrivacyRefusal()
                        require_active_privacy(privacy)
                    except UnsentProviderRefusal:
                        raise
                    except (OSError, RuntimeError, ValueError, Refusal):
                        raise UnsentPrivacyRefusal() from None

                verify["verify"] = before_spawn
            capture = _run(argv, cwd=cwd, env=env, payload=payload, deadline=deadline, cap=cap, **verify)
        active_intent = _active_provider_intent.get()
        attempt_key = active_intent.key if active_intent is not None else sha256(payload).hexdigest()
        emit_native_event("provider_dispatch", attempt_id=attempt_key, stage=route.stage, detail="cli:gemini-cli")
        emit_native_event(
            "provider_charge",
            attempt_id=attempt_key,
            stage=route.stage,
            dedupe_key=attempt_key,
            cost_basis="unknown",
            settled=not bool(capture.failure or capture.status),
            detail="cli:gemini-cli",
        )
        result = _native_result(capture)
        if capture.failure or capture.status:
            return result
        reply = gemini_reply(capture.raw, route.model, result)
        if current_privacy() is not None:
            credential = env["GEMINI_CLI_API_KEY"]
            if (credential in (reply.observed_model or "")
                    or _credential_in_reply(reply.text, credential, stage=route.stage)):
                return replace(result, finish_reason="privacy_blocked_response")
        return reply
