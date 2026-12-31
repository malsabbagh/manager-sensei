"""Explicit routing for Manager's live rehearsal coders and pinned Review child."""
from __future__ import annotations

import os
import time
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .core import MAX_BYTES, Refusal, canonical, require, sha
from .llm_routing import load_repository_config, load_route_yaml, resolve_call_pool, resolve_route_fields
from .planner_contracts import (
    OPENAI_FIRST_PARTY_ENDPOINT, SUPPORTED_PROVIDERS, PlannerBudget, ResolvedStageRoute,
    validate_effective_route,
)
from .outbound_privacy import PrivacyRefusal, UnsentPrivacyRefusal, bind_wire, current_privacy, require_export_clean
from .planner_provider import UnsentProviderRefusal
from .planner_transport import StageTransport, _DeadlineBeforeSend, _build_request_body, compose_packet, prepare_wire
from .privacy_sanitizer import SanitizerSession
from .rehearsal_limits import ProviderBudget, feedback_coverage

_REHEARSAL_STAGES = {"stage2-coder": "REVIEWSENSEI_CLOUD_MODEL", "pilot-106-coder": "PILOT_106_MODEL"}
# The pinned Review children and direct rehearsal bridges support these two
# transports. This is capability validation, not a route/model default.
_REHEARSAL_PROVIDERS = frozenset({"cloud-ollama", "openai-compatible"})


@dataclass(frozen=True)
class RehearsalRoutes:
    coder: ResolvedStageRoute
    review: ResolvedStageRoute


def _review_file_route(root: Path) -> dict[str, Any]:
    path = root / ".reviewsensei.yml"
    if not path.exists():
        return {}
    doc = load_route_yaml(path)
    require(isinstance(doc, dict), "invalid_llm_config", ".reviewsensei.yml must be a mapping.", 2)
    inference = doc.get("inference", {})
    require(isinstance(inference, dict), "invalid_llm_config", ".reviewsensei.yml inference must be a mapping.", 2)
    route = {k: inference[k] for k in ("model", "reasoning", "provider_options") if k in inference}
    if "backend" in inference:
        route["provider"] = inference["backend"]
    # The integration only qualifies provider-owned endpoints. Preserve a
    # native endpoint as evidence for validation rather than silently replacing
    # it; a higher-layer provider change discards that lower-provider endpoint.
    advanced = doc.get("advanced", {})
    require(isinstance(advanced, dict) and isinstance(advanced.get("endpoint", {}), dict),
            "invalid_llm_config", "Expected a Review endpoint mapping.", 2)
    endpoint = advanced.get("endpoint", {})
    if "credential_env" in endpoint:
        provider = route.get("provider")
        require(isinstance(provider, str) and provider in _REHEARSAL_PROVIDERS
                and endpoint["credential_env"] == SUPPORTED_PROVIDERS[provider]["default_api_key_env"],
                "unavailable_route", "The Review child requires its provider's declared credential.", 3)
    if "base_url" in endpoint:
        base_url = endpoint["base_url"]
        require(isinstance(base_url, str) and bool(base_url.strip()),
                "unavailable_route", "The Review child requires a valid provider endpoint.", 3)
        route["endpoint"] = base_url.rstrip("/")
    if route.get("provider") == "openai-compatible":
        base_url = route.get("endpoint")
        route["endpoint"] = (base_url + "/chat/completions") if base_url else OPENAI_FIRST_PARTY_ENDPOINT
    elif route.get("provider") == "cloud-ollama" and route.get("endpoint"):
        route["endpoint"] += "/api/chat"
    return route


def resolve_rehearsal_routes(
    stage: str,
    root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> RehearsalRoutes:
    """Both roles must be valid before the first credential lookup."""
    routes = plan_rehearsal_routes(stage, root, env=env)
    selected_credentials(routes, env=env)
    return routes


def credential_name(role: ResolvedStageRoute, *, review: bool) -> str:
    """Only the two qualified, provider-owned transports may receive credentials."""
    expected = role.stage == "primary" if review else role.stage in _REHEARSAL_STAGES
    require(expected and role.provider in _REHEARSAL_PROVIDERS,
            "unavailable_route", "Unqualified rehearsal role.", 3)
    spec = SUPPORTED_PROVIDERS[role.provider]
    name = role.api_key_env
    require(name and name == spec["default_api_key_env"] and role.protocol == spec["protocol"]
            and role.endpoint == (spec["default_endpoint"] or OPENAI_FIRST_PARTY_ENDPOINT),
            "unavailable_route", "Unqualified rehearsal endpoint or credential reference.", 3)
    return name


def selected_credentials(
    routes: RehearsalRoutes, *, env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Materialize only the symbolic references admitted for this run."""
    source = os.environ if env is None else env
    names = (credential_name(routes.coder, review=False), credential_name(routes.review, review=True))
    selected: dict[str, str] = {}
    for name in dict.fromkeys(names):
        value = (source.get(name) or "").strip()
        require(bool(value) and not any(c in value for c in "\r\n\x00"),
                "missing_credentials", "A required rehearsal credential is unavailable.", 3)
        selected[name] = value
    return selected


def plan_rehearsal_routes(
    stage: str,
    root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> RehearsalRoutes:
    """Resolve both independent routes before Docker, a coder call, or a review."""
    require(stage in _REHEARSAL_STAGES, "invalid_route_stage", "Unknown Manager rehearsal stage.", 3)
    shared = load_repository_config(root)
    coder, coder_sources = resolve_route_fields(
        "manager", stage, repository_config=shared, env=env,
        legacy_stage_model=_REHEARSAL_STAGES[stage],
    )
    review, review_sources = resolve_route_fields(
        "review", "primary", repository_config=shared, env=env,
        native_layers=[(".reviewsensei.yml:inference", _review_file_route(root))],
        # Legacy Review names apply to the child route only.
        legacy_stage_model="REVIEWSENSEI_MODEL",
        legacy_stage_provider="REVIEWSENSEI_PROVIDER",
    )
    require(not ({"reasoning", "provider_options", "max_output_tokens"} & set(review))
            and not review.get("max_retries"), "unsupported_route_option",
            "The pinned Review child cannot apply reasoning, output options or additional retries.", 3)
    require(float(review.get("timeout_seconds", 300)).is_integer(), "invalid_route_option",
            "The Review envelope requires a whole-second timeout.", 3)
    for label, route in ((stage, coder), ("review/primary", review)):
        require(route["provider"] in _REHEARSAL_PROVIDERS, "unavailable_route",
                f"The pinned rehearsal transport does not support the configured provider for {label}.", 3)
        require(route["provider"] != "openai-compatible" or route.get("endpoint") in (None, OPENAI_FIRST_PARTY_ENDPOINT),
                "unavailable_route", f"The pinned rehearsal route for {label} requires the qualified first-party endpoint.", 3)
    # Preserve the current 180-second coder and 300-second Review boundaries.
    # This budget supplies validation settings, not a second charge ledger.
    pool, source = resolve_call_pool("manager", {}, shared, os.environ if env is None else env, None)
    code_limits = PlannerBudget(max_total_seconds=180, stage_timeout_seconds=180,
                                requested_max_calls=pool, requested_calls_source=source)
    return RehearsalRoutes(
        validate_effective_route(stage, coder, coder_sources, budget=code_limits, env=env, require_credentials=False),
        validate_effective_route(
            "primary", review, review_sources,
            budget=PlannerBudget(max_total_seconds=300, stage_timeout_seconds=300), env=env, require_credentials=False,
        ),
    )


def route_evidence(route: ResolvedStageRoute, tool: str) -> dict[str, Any]:
    return {
        "tool": tool,
        "stage": route.stage,
        "provider": route.provider,
        "model": route.model,
        "route_sources": dict(route.route_sources),
        "api_key_env": route.api_key_env,
        "protocol": route.protocol,
        "endpoint": route.endpoint,
        "timeout_seconds": route.timeout_seconds,
        "requested_timeout_seconds": route.requested_timeout_seconds,
        "max_output_tokens": route.options.max_output_tokens,
        "max_calls": route.max_calls, "run_max_calls": route.run_max_calls,
        "max_retries": route.max_retries,
        **route.options.public_summary(),
        **({"discarded_route_options": dict(route.discarded_route_options)} if route.discarded_route_options else {}),
    }


def review_cli_route_args(route: ResolvedStageRoute) -> list[str]:
    """The args come from the Review namespace, not the Manager coder."""
    if current_privacy() is not None:
        raise PrivacyRefusal()
    args = ["--provider", route.provider, "--model", route.model]
    endpoint_suffix = "/chat/completions" if route.protocol == "openai" else "/api/chat"
    return args + ["--base-url", route.endpoint.removesuffix(endpoint_suffix)]


@dataclass(frozen=True, repr=False)
class _CoderPacket:
    messages: list[dict[str, str]]
    receipt: dict[str, Any]
    size: int
    digest: str
    session: SanitizerSession


class RehearsalCoder:
    """One frozen route and task sanitizer for initial attempts and rework."""

    def __init__(self, route: ResolvedStageRoute, transport: StageTransport):
        credential_name(route, review=False)
        self.route = route
        self.transport = transport
        self._privacy = current_privacy()
        self.sanitizer = SanitizerSession.isolated() if self._privacy is not None else SanitizerSession()
        if self._privacy is not None:
            self._privacy.cleanup(lambda: self.sanitizer.clear())
        self.attempts: list[dict[str, Any]] = []

    def _packet(self, system_prompt: str, user_prompt: str, session: SanitizerSession) -> _CoderPacket:
        if current_privacy() is not self._privacy:
            raise PrivacyRefusal()
        # A size probe must not advance the task's session or a sibling probe.
        trial = deepcopy(session)
        packet, receipt = trial.sanitize_outbound_packet(
            system_prompt=system_prompt, method_guidance=None,
            envelope={"user_prompt": user_prompt}, call_path=self.route.stage,
        )
        packet, receipt = compose_packet(packet, receipt, route=self.route)
        if current_privacy() is not None and not isinstance(packet["envelope"].get("user_prompt"), str):
            raise PrivacyRefusal()
        messages = [
            {"role": "system", "content": packet["system_prompt"]},
            {"role": "user", "content": packet["envelope"]["user_prompt"]},
        ]
        body = _build_request_body(self.route, messages)
        return _CoderPacket(messages, receipt, len(canonical(body)), sha(body), trial)

    def call(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        before_send: Callable[[], Callable[[], None] | None],
        label: str,
        max_request_bytes: int | None = None,
        coverage: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        return self._dispatch(
            self._packet(system_prompt, user_prompt, self.sanitizer), before_send=before_send,
            label=label, max_request_bytes=max_request_bytes, coverage=coverage,
        )

    def _dispatch(
        self, packet: _CoderPacket, *, before_send: Callable[[], Callable[[], None] | None], label: str,
        max_request_bytes: int | None, coverage: dict[str, Any] | None,
    ) -> tuple[str, dict[str, Any]]:
        size, digest = packet.size, packet.digest
        require(max_request_bytes is None or size <= max_request_bytes, "budget_exceeded",
                f"Coder request needs {size} bytes, limit {max_request_bytes}. No dispatch.", 3)
        evidence = {
            **route_evidence(self.route, "manager"), "label": label,
            "requested_model": self.route.model, "sanitization": packet.receipt,
            "request_sha256": digest, "request_bytes": size, "max_request_bytes": max_request_bytes,
            "max_response_bytes": MAX_BYTES, "coverage": coverage,
        }
        privacy = current_privacy()
        if privacy is not self._privacy:
            raise PrivacyRefusal()
        if privacy is not None:
            body = _build_request_body(self.route, packet.messages)
            payload = canonical(body)
            if len(payload) != size or sha(body) != digest:
                raise PrivacyRefusal()
            projection = prepare_wire(self.route, self.transport, payload)
        else:
            projection = None
        cancel_unsent = before_send()
        prior_session = self.sanitizer
        self.sanitizer = packet.session
        started = time.monotonic()
        self.attempts.append(evidence)
        transport_returned = False
        try:
            if current_privacy() is not privacy or (privacy is not None and privacy.closed):
                raise UnsentPrivacyRefusal()
            with bind_wire(projection):
                result = self.transport.call(self.route, packet.messages, max_response_bytes=MAX_BYTES)
                transport_returned = True
            evidence.update(result.evidence())
            evidence["attempt_sha256"] = sha({
                "route": route_evidence(self.route, "manager"), "label": label, "request": digest,
                "response": evidence["response_sha256"], "finish": evidence["finish_reason"],
                "coverage": coverage, "max_request_bytes": max_request_bytes, "max_response_bytes": MAX_BYTES,
            })
            result.require_complete(self.route.stage)
            require_export_clean({"response": result.text, "model": result.observed_model,
                                  "provider": result.observed_provider}, destination="manager:rehearsal-response")
            require(time.monotonic() - started <= self.route.timeout_seconds, "budget_exceeded",
                    "Coder response arrived after the dispatch deadline.", 3)
        except Refusal as exc:
            if not transport_returned and isinstance(exc, (_DeadlineBeforeSend, UnsentPrivacyRefusal, UnsentProviderRefusal)):
                self.sanitizer = prior_session
                self.attempts.pop()
                if callable(cancel_unsent):
                    cancel_unsent()
            else:
                evidence.update(status="failed", error_code=exc.code,
                                elapsed_ms=round((time.monotonic() - started) * 1000))
            raise
        elapsed = time.monotonic() - started
        evidence.update({
            "status": "returned",
            "observed_model": result.observed_model,
            "observed_provider": result.observed_provider,
            "elapsed_ms": round(elapsed * 1000),
            "elapsed_seconds": round(elapsed, 3),
            # Historical report keys remain; counts come from normalized transport.
            "prompt_eval_count": result.prompt_tokens,
            "eval_count": result.completion_tokens,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "total_tokens": result.total_tokens,
            "cost_usd": result.cost_usd,
        })
        return result.text, evidence

    def generate_files(
        self, *, label: str, feedback: list[str], budget: ProviderBudget, default_retries: int,
        render: Callable[[list[str], dict[str, str] | None], tuple[str, str]],
        decode: Callable[[str], dict[str, str]],
        verify: Callable[[dict[str, str]], tuple[bool, str]] | None = None,
        previous: dict[str, str] | None = None,
    ) -> tuple[dict[str, str], list[dict[str, Any]]]:
        """Fit complete findings into the existing attempt pool.

        Decoders return a nonempty path-to-source map or signal bad model
        output with ValueError or SyntaxError. Unexpected callback errors
        stop the run without funding another request.
        """
        retries = self.route.max_retries if self.route.max_retries is not None else default_retries
        allowance = min(1 + retries, budget.max_calls)
        attempts: list[dict[str, Any]] = []
        start, error = 0, ""

        def prompts(first: int, end: int) -> tuple[str, str]:
            system, user = render(feedback[first:end], previous)
            if error:
                user += f"\nPrevious attempt failed verification:\n{error}\nFix it."
            return system, user

        def partition(first: int) -> tuple[int, int, _CoderPacket]:
            # Recompute after each replacement. The previous candidate is
            # mandatory context and can change the next packet's capacity.
            limit = budget.max_request_bytes
            session = self.sanitizer
            whole = self._packet(*prompts(first, len(feedback)), session)
            if limit is None or whole.size <= limit:
                return 1, len(feedback), whole
            require(first < len(feedback), "budget_exceeded",
                    "The full source and instructions exceed the configured coder request limit.", 3)
            count = 0
            chosen = None
            while first < len(feedback):
                # The first full range was already measured and rejected.
                left = first
                right = len(feedback) - 1 if chosen is None else len(feedback)
                best = None
                while left < right:
                    mid = (left + right + 1) // 2
                    proposal = self._packet(*prompts(first, mid), session)
                    if proposal.size <= limit:
                        left, best = mid, proposal
                    else:
                        right = mid - 1
                if best is None:
                    raise Refusal("feedback_item_too_large",
                                  f"Complete finding {first + 1} cannot fit with the required source. No partial send.", 3)
                if chosen is None:
                    chosen = (left, best)
                first, session = left, best.session
                count += 1
            assert chosen is not None
            return count, chosen[0], chosen[1]

        # Pending means no accepted replacement yet. A preflight hold must
        # retain the unsent tail just as a rejected attempt does.
        all_feedback = feedback_coverage(feedback)

        def record_progress() -> None:
            budget.hold = {
                **all_feedback, "ids": all_feedback["ids"][:start], "end": start, "continuation": start,
                "pending_ids": all_feedback["ids"][start:], "dispatches": len(attempts),
            } if feedback else None

        def charge(name: str) -> Callable[[], None]:
            budget.consume("code", name)
            if budget.hold is not None:
                budget.hold["dispatches"] += 1

            def cancel_unsent() -> None:
                budget.cancel_unsent_coder()
                record_progress()

            return cancel_unsent

        record_progress()
        for number in range(1, allowance + 1):
            count, end, packet = partition(start)
            require(count == 1 or budget.allow_feedback_batches, "feedback_continuation_required",
                    f"Complete feedback needs {count} batches. Explicitly allow continuation or enlarge the packet.", 3)
            require(count <= allowance - number + 1, "budget_exceeded",
                    "Whole feedback batches would exceed the remaining coder attempts.", 3)
            # Check remaining role and run capacity including reserved
            # subsequent coders, individual reviews and the combined review.
            budget.require_coder_capacity(count)
            coverage = feedback_coverage(feedback, start, end)
            coverage.update(max_manager_dispatches=budget.max_calls, round_attempts=allowance,
                            remaining_dispatches=budget.remaining, reserved_coders=budget.future_code,
                            reserved_reviews=budget.future_review)
            name = f"{label}-a{number}"
            raw, meta = self._dispatch(
                packet, before_send=lambda: charge(name),
                label=name, max_request_bytes=budget.max_request_bytes, coverage=coverage,
            )
            attempts.append(meta)
            meta.update(attempt=number, previous_candidate_sha256=sha(previous) if previous is not None else None)
            try:
                files = decode(raw)
                if not isinstance(files, dict) or not files or not all(
                    isinstance(path, str) and path.strip() and isinstance(content, str)
                    for path, content in files.items()
                ):
                    raise ValueError("Expected a nonempty mapping of file paths to source strings.")
            except (ValueError, SyntaxError) as exc:
                error = str(exc)
                meta.update(ok=False, error_sha256=sha(error))
                continue
            require_export_clean(files, destination="manager:rehearsal-files")
            meta["candidate_sha256"] = sha(files)
            if end < len(feedback):
                previous, start, error = files, end, ""
                record_progress()
                meta.update(ok=True, final_candidate=False)
                continue
            ok, error = verify(files) if verify else (True, "")
            meta.update(ok=ok, final_candidate=ok)
            if ok:
                budget.hold = None
                return files, attempts
            previous = files
            meta["error_sha256"] = sha(error)
        raise Refusal("coder_attempts_exhausted", f"Coder attempts exhausted for {label}, "
                      f"last diagnostic SHA-256 {sha(error)}.", 3)
