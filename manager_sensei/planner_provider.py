"""Optional provider capability confirmation and Manager-owned dispatch binding."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from decimal import Context, Decimal, InvalidOperation, localcontext
from hashlib import sha256
from sys import int_info
from threading import Lock
from typing import Callable, Protocol
from urllib.parse import urlsplit

from .core import HEX, Refusal, canonical, sha
from .outbound_privacy import _Task, current_privacy

PROVIDER_REFUSAL = "planner_provider_refused"

_REPORTED_COST_MAX = 1_000_000
_REPORTED_COST_SCALE = 18
# Per-million prices can add six fractional places. At the maximum price,
# the sum of two token counts can add one integer digit.
_ESTIMATED_COST_SCALE = _REPORTED_COST_SCALE + 6
_ESTIMATED_COST_INTEGER_DIGITS = int_info.default_max_str_digits + 1
_ESTIMATED_COST_PRECISION = _ESTIMATED_COST_INTEGER_DIGITS + _ESTIMATED_COST_SCALE
_ESTIMATE_TOKEN_LIMIT = 10 ** int_info.default_max_str_digits


class ProviderRefusal(Refusal):
    def __init__(self) -> None:
        super().__init__(PROVIDER_REFUSAL, "The required planner provider binding could not be verified.", 3)


class UnsentProviderRefusal(ProviderRefusal):
    """The local transport can prove it did not call the provider."""


@dataclass(frozen=True, repr=False)
class RouteRequest:
    schema: str
    provider: str
    model: str
    transport: str
    protocol: str
    endpoint_profile: str
    origin: str | None
    options: tuple[tuple[str, str | int], ...]
    required: tuple[str, ...]
    provenance: tuple[tuple[str, str], ...]
    request_bytes: int
    response_bytes: int

    @property
    def digest(self) -> str:
        return sha(asdict(self))


class ProviderCapabilities(Protocol):
    def confirm(self, request: RouteRequest) -> str | None:
        """Return the exact request digest only if all requested capabilities are supported."""
        ...


def _pin(value: str) -> bool:
    return isinstance(value, str) and HEX.fullmatch(value) is not None


@dataclass(frozen=True)
class Price:
    """Immutable USD prices per million tokens for one explicit provider/model."""
    provider: str
    model: str
    version_sha256: str
    input_usd: Decimal
    output_usd: Decimal
    cached_input_usd: Decimal


class _Integration:
    def __init__(self, capabilities, authorize, binding, task, extras, prices):
        self.capabilities = capabilities
        self.authorize = authorize
        self.binding = binding
        self.task = task
        self.extras = extras
        self.prices = prices
        self.closed = False
        self.used: set[str] = set()
        self.lock = Lock()

    def confirm(self, request: RouteRequest) -> None:
        digest = request.digest
        privacy = current_privacy()

        def active() -> bool:
            return (not self.closed and current_provider() is self
                    and privacy is not None and current_privacy() is privacy and not privacy.closed)

        try:
            if (active() and self.capabilities.confirm(request) == digest
                    and request.digest == digest and active()
                    and self.authorize(request) is True and request.digest == digest and active()):
                return
        except Exception:
            pass
        raise ProviderRefusal()

    def reserve(self, request: RouteRequest, operation: str, stage: str, attempt: int,
                wire: bytes, route_sha256: str) -> _Intent:
        privacy = current_privacy()
        if privacy is None or privacy.closed:
            raise UnsentProviderRefusal()
        self.confirm(request)
        operation_digest = sha(operation)
        key = sha([self.task, stage, operation_digest, attempt])
        with self.lock:
            if self.closed or key in self.used:
                raise ProviderRefusal()
            self.used.add(key)
        return _Intent(self, privacy, request, operation_digest, stage, attempt, route_sha256,
                       sha256(wire).hexdigest(), key)


_active: ContextVar[_Integration | None] = ContextVar("manager_planner_provider", default=None)


@contextmanager
def provider_integration(
    capabilities: ProviderCapabilities, *, policy_sha256: str, task_sha256: str,
    authorize: Callable[[RouteRequest], bool], required: tuple[str, ...] = (), prices: tuple[Price, ...] = (),
):
    """Confirm capabilities locally. Manager still owns budget, credentials and I/O."""
    if (_active.get() is not None or not (_pin(policy_sha256) and _pin(task_sha256))
            or not callable(authorize) or not callable(getattr(capabilities, "confirm", None))
            or type(required) is not tuple or any(type(item) is not str or not item or len(item) > 64 for item in required)):
        raise ProviderRefusal()
    extras = tuple(sorted(set(required)))
    price_index = {}
    price_pins = []
    for price in prices:
        if type(price) is not Price or not _pin(price.version_sha256) or not all(
            type(value) is Decimal and decimal_cost(value) is not None
            for value in (price.input_usd, price.output_usd, price.cached_input_usd)
        ):
            raise ProviderRefusal()
        key = (price.provider, price.model)
        if key in price_index:
            raise ProviderRefusal()
        price_index[key] = price
        price_pins.append([*key, price.version_sha256, str(price.input_usd), str(price.output_usd),
                           str(price.cached_input_usd)])
    binding = sha([policy_sha256, task_sha256, extras, sorted(price_pins)])
    selected = _Integration(capabilities, authorize, binding, task_sha256, extras, price_index)
    token = _active.set(selected)
    try:
        yield
    finally:
        with selected.lock:
            selected.closed = True
            selected.used.clear()
        _active.reset(token)


def current_provider() -> _Integration | None:
    return _active.get()


def route_request(route, budget, extras: tuple[str, ...]) -> RouteRequest:
    profile = route.cli_profile
    try:
        url = urlsplit(route.endpoint) if profile is None else None
        if url is not None and (not url.hostname or url.username or url.password or url.query or url.fragment):
            raise ProviderRefusal()
        origin = f"{url.scheme}://{url.netloc}" if url else None
        options = dict(route.options.request_fields)
        if profile is not None and profile.effort is not None:
            options["reasoning_effort"] = profile.effort
        return RouteRequest(
            "sensei.manager.provider-resolution/1", route.provider, route.model, "api" if url else "native_cli",
            route.protocol, sha(route.endpoint if url else profile.route_binding()), origin,
            tuple(sorted(options.items())),
            tuple(sorted({"json_object", "bounded_io", *extras} | ({"workspace_isolation"} if profile else set()))),
            route.route_sources, budget.max_request_bytes, budget.max_response_bytes,
        )
    except (TypeError, ValueError, AttributeError):
        raise ProviderRefusal() from None


@dataclass(repr=False)
class _Intent:
    scope: _Integration
    privacy: _Task
    request: RouteRequest
    operation: str
    stage: str
    attempt: int
    route_sha256: str
    payload_sha256: str
    key: str
    consumed: bool = False

    def binding(self) -> dict:
        return {"schema": "sensei.manager.provider-intent/1", "request_id": self.key,
                "route_request_sha256": self.request.digest, "route_sha256": self.route_sha256,
                "request_sha256": self.payload_sha256, "task_sha256": self.scope.task,
                "operation_sha256": self.operation, "stage": self.stage, "attempt": self.attempt,
                "provider": self.request.provider, "product": "manager-sensei"}

    def cancel_unsent(self) -> None:
        with self.scope.lock:
            self.scope.used.discard(self.key)


_intent: ContextVar[_Intent | None] = ContextVar("manager_provider_intent", default=None)


@contextmanager
def bind_intent(intent: _Intent | None):
    token = _intent.set(intent)
    try:
        yield
    finally:
        _intent.reset(token)


def ensure_intent(route_sha256: str, payload: bytes, response_cap: int, *, consume: bool = False) -> None:
    scope = current_provider()
    intent = _intent.get()
    if scope is None:
        # A bound attempt must not become a standalone send when its scope closes.
        if intent is not None:
            raise UnsentProviderRefusal()
        return
    if (intent is None or intent.scope is not scope or intent.route_sha256 != route_sha256
            or intent.payload_sha256 != sha256(payload).hexdigest() or intent.request.response_bytes != response_cap):
        raise UnsentProviderRefusal()
    privacy = intent.privacy
    if current_privacy() is not privacy or privacy.closed:
        raise UnsentProviderRefusal()
    try:
        scope.confirm(intent.request)
    except ProviderRefusal:
        raise UnsentProviderRefusal() from None
    with scope.lock:
        # A host callback can close either scope during confirmation.
        if (current_provider() is not scope or scope.closed or current_privacy() is not privacy
                or privacy.closed or intent.key not in scope.used or intent.consumed):
            raise UnsentProviderRefusal()
        if consume:
            intent.consumed = True


def require_saved_provider(draft) -> None:
    rows = draft.get("stages") if isinstance(draft, dict) else None
    active = current_provider()
    if isinstance(rows, dict) and any(
        isinstance(row, dict) and "provider_binding_sha256" in row
        and (active is None or row["provider_binding_sha256"] != active.binding)
        for row in rows.values()
    ):
        raise ProviderRefusal()


def decimal_cost(value) -> str | None:
    if type(value) not in (int, float, Decimal):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    if (not amount.is_finite() or amount < 0 or amount > _REPORTED_COST_MAX
            or amount.as_tuple().exponent < -_REPORTED_COST_SCALE):
        return None
    return format(amount, "f")


def usage_record(intent: _Intent, response) -> dict:
    prompt, completion = response.prompt_tokens, response.completion_tokens
    cached, reasoning = response.cached_input_tokens, response.reasoning_tokens
    cost = response.reported_cost_decimal
    total = response.total_tokens
    price = intent.scope.prices.get((intent.request.provider, intent.request.model))
    estimated_cost = None
    if (cost is None and price is not None and prompt is not None and completion is not None
            and max(prompt, completion) < _ESTIMATE_TOKEN_LIMIT
            and response.observed_model == intent.request.model
            and (cached is None or cached <= prompt)
            and (cached is not None or price.cached_input_usd == price.input_usd)):
        reuse = cached or 0
        with localcontext(Context(prec=_ESTIMATED_COST_PRECISION)):
            amount = ((prompt - reuse) * price.input_usd + reuse * price.cached_input_usd
                      + completion * price.output_usd) / Decimal(1_000_000)
        # Reasoning tokens are a subset of billed output on this price schedule.
        estimated_cost = format(amount, "f")
    basis = "measured" if total is not None else "unknown"
    if response.total_is_inferred:
        basis = "estimated"
    return {
        **intent.binding(), "schema": "sensei.manager.provider-usage/1",
        "input_tokens": prompt, "output_tokens": completion, "total_tokens": total,
        "cached_input_tokens": cached if cached is None or prompt is None or cached <= prompt else None,
        "reasoning_tokens": reasoning if reasoning is None or completion is None or reasoning <= completion else None,
        "total_basis": basis, "cost_usd": cost, "cost_basis": "reported" if cost is not None else "unknown",
        "estimated_cost_usd": estimated_cost,
        "price_sha256": price.version_sha256 if estimated_cost is not None else None,
    }


def _usage_conflict() -> Refusal:
    return Refusal("planner_usage_conflict", "Provider usage replay does not match the retained occurrence.", 3)


def _retained_cost(value: str | None, *, estimate: bool = False) -> Decimal | None:
    if value is None:
        return None
    integer_digits = _ESTIMATED_COST_INTEGER_DIGITS if estimate else len(str(_REPORTED_COST_MAX))
    scale = _ESTIMATED_COST_SCALE if estimate else _REPORTED_COST_SCALE
    if type(value) is not str or len(value) > integer_digits + scale + 2:
        raise _usage_conflict()
    # Native receipts store fixed-point strings, including signed zero.
    whole, _, fraction = value.removeprefix("-").partition(".")
    digits = whole + fraction
    if (len(whole) > integer_digits or len(fraction) > scale
            or not digits.isascii() or not digits.isdecimal()):
        raise _usage_conflict()
    amount = Decimal(value)
    if amount < 0 or (not estimate and amount > _REPORTED_COST_MAX):
        raise _usage_conflict()
    return amount


def usage_totals(receipts: list[dict]) -> dict:
    """Count each exact settled occurrence once, keeping unknown money and estimated units separate."""
    unique = {}
    for receipt in receipts:
        if not isinstance(receipt, dict):
            raise _usage_conflict()
        if "provider_usage" not in receipt:
            continue
        usage = receipt["provider_usage"]
        if not isinstance(usage, dict) or not {"total_basis", "total_tokens", "cost_usd", "estimated_cost_usd"} <= usage.keys():
            raise _usage_conflict()
        basis, total = usage["total_basis"], usage["total_tokens"]
        if (basis not in ("measured", "estimated", "unknown") or (basis == "unknown" and total is not None)
                or (basis != "unknown" and (type(total) is not int or total < 0))):
            raise _usage_conflict()
        key = usage.get("request_id")
        if not _pin(key):
            raise _usage_conflict()
        if key in unique:
            try:
                matches = canonical(unique[key]) == canonical(usage)
            except (TypeError, ValueError, RecursionError):
                raise _usage_conflict() from None
            if not matches:
                raise _usage_conflict()
        unique[key] = usage
    rows = list(unique.values())
    measured = sum(row["total_tokens"] for row in rows if row["total_basis"] == "measured")
    estimated = sum(row["total_tokens"] for row in rows if row["total_basis"] == "estimated")
    costs = [_retained_cost(row["cost_usd"]) for row in rows]
    unknown_cost = costs.count(None)
    # Allow the integer carry from adding every distinct, bounded amount.
    precision = _ESTIMATED_COST_PRECISION + len(str(len(rows)))
    with localcontext(Context(prec=precision)):
        reported = sum((cost for cost in costs if cost is not None), Decimal(0))
        estimates = [_retained_cost(row["estimated_cost_usd"], estimate=True)
                     for row in rows if row["estimated_cost_usd"] is not None]
        estimated_cost = format(sum(estimates, Decimal(0)), "f") if estimates else None
    return {"receipts": len(rows), "measured_tokens": measured, "estimated_tokens": estimated,
            "unknown_token_receipts": sum(row["total_basis"] == "unknown" for row in rows),
            "reported_cost_usd": format(reported, "f") if rows and not unknown_cost else None,
            "estimated_cost_usd": estimated_cost, "unknown_cost_receipts": unknown_cost}
