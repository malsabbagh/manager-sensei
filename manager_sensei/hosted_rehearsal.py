"""Plan the two live rehearsal roles without credentials, then bind that exact plan."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .core import Refusal, parse, require, sha
from .llm_routing import stage_suffix, validate_registered_stage_overrides
from .outbound_privacy import PrivacyRefusal, current_privacy, require_export_clean
from .planner_contracts import ResolvedStageRoute
from .planner_transport import HttpStageTransport
from .rehearsal_routing import (
    RehearsalCoder, RehearsalRoutes, credential_name, plan_rehearsal_routes, route_evidence,
    selected_credentials,
)

_STAGES = {"stage2": "stage2-coder", "pilot106": "pilot-106-coder"}
_DIGEST = "SENSEI_REHEARSAL_PLAN_SHA256"
_HEAD = "SENSEI_REHEARSAL_HEAD"
_FILES = (".sensei.yml", ".reviewsensei.yml")
_CHILD_KEYS = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "TMP", "TEMP", "SYSTEMROOT",
    "PLAYWRIGHT_BROWSERS_PATH", "XDG_RUNTIME_DIR", "DOCKER_HOST", "DOCKER_DEFAULT_PLATFORM",
)


def child_environment() -> dict[str, str]:
    """Deterministic peers, git, build and probe commands get no inference inputs."""
    return {name: os.environ[name] for name in _CHILD_KEYS if name in os.environ}


def redact_report(value: Any, credentials: tuple[str, ...] = ()) -> Any:
    if isinstance(value, str):
        for key in credentials:
            value = value.replace(key, "<REDACTED>")
        return value.replace(str(Path.home()), "<HOME>")
    if isinstance(value, (list, tuple)):
        return [redact_report(v, credentials) for v in value]
    if isinstance(value, dict):
        return {redact_report(k, credentials): redact_report(v, credentials) for k, v in value.items()}
    return value


def _check(ok: Any) -> None:
    require(ok, "invalid_rehearsal_plan", "Missing, changed or invalid hosted rehearsal plan.", 3)


def _checkout(root: Path, head: str) -> None:
    # A clean index alone would miss untracked, ignored or replaced configuration.
    def git(*args: str) -> bytes:
        return subprocess.check_output(
            ["git", *args], cwd=root, timeout=10, stderr=subprocess.DEVNULL,
            env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                 "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0"},
        )

    try:
        _check((root / ".git").exists() and git("rev-parse", "HEAD").strip() == head.encode())
        tracked = set(git("ls-tree", "-z", head, "--", *_FILES).split(b"\0")) - {b""}
        for name in _FILES:
            path = root / name
            _check(not path.is_symlink())
            if path.exists():
                _check(path.is_file() and path.stat().st_size <= 1 << 20)
                raw = path.read_bytes()
                oid = hashlib.sha1(b"blob %d\0" % len(raw) + raw, usedforsecurity=False).hexdigest()
                item = f"100644 blob {oid}\t{name}".encode()
                _check(item in tracked)
                tracked.remove(item)
        _check(not tracked)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refusal("invalid_rehearsal_plan", "Unable to verify the rehearsal checkout.", 3) from exc


def route_inputs(stage: str, env: Mapping[str, str]) -> dict[str, str]:
    """Mirror the named Actions variable bridge. No ambient context or credential keys."""
    prefixes = ("SENSEI", "SENSEI_MANAGER", f"SENSEI_MANAGER_{stage_suffix(stage)}",
                "SENSEI_REVIEW", "SENSEI_REVIEW_PRIMARY")
    names = [f"{prefix}_{key}" for prefix in prefixes for key in ("PROVIDER", "MODEL", "REASONING")]
    names += ["SENSEI_STAGE_ROUTES", "REVIEWSENSEI_PROVIDER", "REVIEWSENSEI_MODEL"]
    fields = {name: env.get(name, "") for name in names}
    for name, value in fields.items():
        _check(len(value.encode()) <= (16384 if name == "SENSEI_STAGE_ROUTES" else 256))
    raw = fields["SENSEI_STAGE_ROUTES"].strip()
    if raw:
        table = parse(raw.encode())
        # No Code or QA model runs in these two jobs. Other entry points own
        # their own stage registries, including registered planner advice.
        _check(isinstance(table, dict) and set(table) <= {"manager", "review"})
        validate_registered_stage_overrides("manager", _STAGES.values(), {}, fields)
        validate_registered_stage_overrides("review", ("primary",), {}, fields)
    return fields


@dataclass(frozen=True)
class RehearsalPlan:
    routes: RehearsalRoutes
    context_sha256: str

    @property
    def digest(self) -> str:
        return sha({"context": self.context_sha256, "code": route_evidence(self.routes.coder, "manager"),
                    "review": route_evidence(self.routes.review, "review")})

    def outputs(self) -> dict[str, str]:
        return {
            "coder_key": credential_name(self.routes.coder, review=False),
            "review_key": credential_name(self.routes.review, review=True),
            "route_sha256": self.digest,
        }


def plan_hosted(kind: str, root: Path, env: Mapping[str, str]) -> RehearsalPlan:
    head, run = env.get(_HEAD, ""), env.get("GITHUB_RUN_ID", "")
    _check(kind in _STAGES and env.get("GITHUB_ACTIONS") == "true" and env.get("GITHUB_RUN_ATTEMPT") == "1"
           and re.fullmatch(r"[0-9a-f]{40}", head) and re.fullmatch(r"[1-9][0-9]{0,19}", run))
    stage = _STAGES[kind]
    _checkout(root, head)
    fields = route_inputs(stage, env)
    routes = plan_rehearsal_routes(stage, root, env=fields)
    for role in (routes.coder, routes.review):
        _check(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/+-]{0,255}", role.model)
               and "://" not in role.model and not role.model.startswith(("sk-", "ghp_", "github_pat_")))
    context = sha({"schema": 1, "kind": kind, "head": head, "run": run, "attempt": 1, "fields": fields})
    plan = RehearsalPlan(routes, context)
    plan.outputs()  # Validate both credential references before any lookup.
    return plan


@dataclass(frozen=True)
class ReviewInvocation:
    route: ResolvedStageRoute
    _value: str = field(repr=False)

    def __post_init__(self) -> None:
        credential_name(self.route, review=True)
        _check(bool(self._value.strip()))

    def environment(self) -> dict[str, str]:
        if current_privacy() is not None:
            raise PrivacyRefusal()
        return {**child_environment(), credential_name(self.route, review=True): self._value}

    def redact(self, value: Any) -> Any:
        return redact_report(value, (self._value,))


class LiveRehearsal:
    """Capture each selected value once. Only the Review binding goes to the child."""

    def __init__(self, kind: str, root: Path, env: Mapping[str, str] | None = None):
        source = os.environ if env is None else env
        _check(kind in _STAGES)
        if source.get("GITHUB_ACTIONS") == "true" or _DIGEST in source or _HEAD in source:
            plan = plan_hosted(kind, root, source)
            _check(plan.digest == source.get(_DIGEST))
        else:
            routes = plan_rehearsal_routes(_STAGES[kind], root, env=source)
            plan = RehearsalPlan(routes, sha({"kind": kind, "mode": "local"}))
        self.plan = plan
        coder, review = plan.routes.coder, plan.routes.review
        keys = selected_credentials(plan.routes, env=source)
        name = credential_name(coder, review=False)
        self.coder = RehearsalCoder(coder, HttpStageTransport(env={name: keys[name]}))
        self.review = ReviewInvocation(review, keys[credential_name(review, review=True)])
        self._values = tuple(sorted(set(keys.values()), key=len, reverse=True))

    def redact(self, value: Any) -> Any:
        report = redact_report(value, self._values)
        require_export_clean(report, destination="manager:rehearsal-report")
        return report

    def receipt(self) -> dict[str, str]:
        return {"route_sha256": self.plan.digest, "route_context_sha256": self.plan.context_sha256}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=tuple(_STAGES))
    args = parser.parse_args()
    try:
        outputs = plan_hosted(args.kind, Path.cwd(), os.environ).outputs()
    except (Refusal, UnicodeError, RecursionError, ValueError, OSError):
        raise SystemExit("Hosted rehearsal route planning refused.") from None
    # Only literal allowlisted names and a hex digest cross the Actions boundary.
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
        for name, value in outputs.items():
            print(f"{name}={value}", file=out)


if __name__ == "__main__":
    main()
