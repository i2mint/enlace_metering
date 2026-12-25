"""Access-gating policies — the *enforcement* half of metering (deny before spend).

Usage-based systems separate **enforcement** (may this call proceed?) from
**billing/recording** (what did it cost?). The gate runs *before* the ledger ever
sees the event: entitlement/quota checks are a distinct layer from the meter that
records spend (see the package README for the research + sources). This module is
that gate — and it is a **strategy**: whether to let a principal use a resource is a
pure function ``GatePolicy = (GateRequest) -> Decision`` that a host plugs in, with a
library of parameterized constructors for the common credit-based formulas.

Everything here is **pure + dependency-free** (no fastmcp, no storage engine): a
policy reads usage through the small :class:`UsageQuery` protocol (which
:class:`~enlace_metering.ledger.UsageLedger` implements) and returns a
:class:`Decision`. That keeps the formulas unit-testable against a dict and reusable
outside any connector.

Progressive disclosure: default to :func:`unlimited` or a single
:func:`credit_cap`; compose with :func:`require_all` / :func:`per_principal` for
tiered plans (e.g. the owner unlimited, everyone else a monthly cap).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Callable, Collection, Mapping, Optional, Protocol

from .ledger import _as_utc


class UsageQuery(Protocol):
    """The read side a policy needs: a principal's spend / call-count since a time.

    :class:`~enlace_metering.ledger.UsageLedger` implements this; a test can pass any
    object with these two methods. ``since`` is timezone-aware UTC.

    ``lower_bound_at_proposed`` asks ``spend_since`` to count rows flagged
    ``cost_is_lower_bound`` at their call's ``proposed_cost_usd`` instead of their
    recorded figure; ``started_at_proposed`` asks the same for calls under way, whose
    rows have no cost yet. Policies pass each **only when opted in**, so a query object
    that knows neither (two positional arguments) keeps working.
    :func:`~enlace_metering.fuel.prepaid_balance` always asks for the second, and
    :func:`per_page` for more (``origin``): they need a
    :class:`~enlace_metering.ledger.UsageLedger`.
    """

    def spend_since(
        self,
        principal: str,
        since: datetime,
        *,
        lower_bound_at_proposed: bool = False,
        started_at_proposed: bool = False,
    ) -> float: ...

    def count_since(self, principal: str, since: datetime) -> int: ...


@dataclass(frozen=True)
class Decision:
    """A gate outcome. ``allow`` is the verdict; ``reason`` is a human-facing
    explanation (surfaced to the caller on denial, and useful as a remaining-budget
    note on approval). ``remaining_usd`` is set by cap policies when meaningful,
    ``call_too_large`` by one that will refuse this call whenever it is made,
    ``no_credit`` by one that will refuse it until credit is bought, and ``closed`` by
    one that refuses everybody (:func:`only_while`).
    """

    allow: bool
    reason: str = ""
    remaining_usd: Optional[float] = None
    call_too_large: bool = False
    no_credit: bool = False
    closed: bool = False

    def __bool__(self) -> bool:  # so `if policy(req): ...` reads naturally
        return self.allow


@dataclass(frozen=True)
class GateRequest:
    """Everything a policy needs to decide one call.

    ``ledger`` is the usage read-side (:class:`UsageQuery`); ``now`` is injected
    (timezone-aware UTC) so policies are deterministic + testable; ``proposed_cost_usd``
    is this call's *estimated* cost when the host can estimate it (else ``None`` — the
    gate then blocks on already-accumulated usage, the "you've hit your limit" model);
    ``tool`` is the operation name (for logging / per-tool policies); ``origin`` is the
    page the call comes from, where there is one (:func:`per_page`); ``groups`` are the
    names of the groups that the host puts this person in (:func:`per_group`).
    """

    principal: str
    ledger: UsageQuery
    now: datetime
    proposed_cost_usd: Optional[float] = None
    tool: Optional[str] = None
    origin: Optional[str] = None
    groups: Collection[str] = frozenset()

    def __post_init__(self):
        if isinstance(self.groups, str):  # else each letter would be a group
            raise TypeError("groups is a set of names, not one text")


#: A gating strategy: decide whether ``request`` may proceed. Pure — no I/O beyond
#: the injected :class:`UsageQuery`. Host apps register one per connector (or per
#: principal via :func:`per_principal`).
GatePolicy = Callable[[GateRequest], Decision]


def _spent(request: "GateRequest", since: datetime, **options: bool) -> float:
    """The principal's spend since ``since``; an option goes to the ledger only when the
    policy opted in (so a plain two-argument ``UsageQuery`` still works)."""
    chosen = {name: True for name, on in options.items() if on}
    return request.ledger.spend_since(request.principal, since, **chosen)


def _under_way(counted: bool) -> str:
    """What a refusal adds when its sum is more than what was spent, if calls run."""
    return ", calls under way included" if counted else ""


_PERIODS = ("hour", "day", "week", "month")
_ADVERBS = {"hour": "hourly", "day": "daily", "week": "weekly", "month": "monthly"}


def _period_start(now: datetime, period: str) -> datetime:
    """Start of the calendar ``period`` containing ``now`` (UTC).

    ``month`` = first of the month; ``week`` = Monday; ``day`` = midnight; ``hour`` =
    top of the hour. A *calendar* boundary (not a rolling window — that's
    :func:`rolling_window_cap`), so a monthly cap resets on the 1st.
    """
    if period not in _PERIODS:
        raise ValueError(f"period must be one of {_PERIODS}, got {period!r}")
    now = _as_utc(now)  # rows are filed by the month of UTC
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "hour":
        return now.replace(minute=0, second=0, microsecond=0)
    if period == "day":
        return midnight
    if period == "week":
        return midnight - timedelta(days=now.weekday())
    return midnight.replace(day=1)  # month


def unlimited() -> GatePolicy:
    """Always allow — the meter still records, but nothing is gated (e.g. the owner)."""

    def policy(request: GateRequest) -> Decision:
        return Decision(True, "no usage limit")

    return policy


def credit_cap(
    usd_per_period: float,
    *,
    period: str = "month",
    lower_bound_at_proposed: bool = False,
    started_at_proposed: bool = False,
) -> GatePolicy:
    """Deny once spend in the current calendar ``period`` reaches ``usd_per_period``.

    The prepaid-credit / metered-cap formula: a principal gets ``usd_per_period`` of
    spend per calendar period (default monthly), resetting on the boundary. When the
    host supplies ``proposed_cost_usd`` the check is forward-looking (deny a call that
    *would* cross the cap); otherwise it denies the next call once already at/over the
    cap ("you've hit your limit").

    ``lower_bound_at_proposed=True`` counts rows the meter flagged
    ``cost_is_lower_bound`` (an errored or unmetered call, recorded at about 0) at
    their call's ``proposed_cost_usd``, so the cap does not under-count them. Off by
    default: the sum is unchanged.

    ``started_at_proposed=True`` counts the calls under way at their
    ``proposed_cost_usd`` too. **Without it, calls sent side by side are each checked
    against the same sum, and can pass the cap together.** With it they cannot, within
    one process, by more than their estimates were too low; a call without an estimate
    counts once it has ended. A call belongs to the period in which it began. One whose
    process was killed stays under way until
    :func:`~enlace_metering.fuel.settle_abandoned` writes it off. Off by default.

    >>> from datetime import timezone
    >>> from enlace_metering.ledger import UsageLedger
    >>> now, ledger = datetime(2026, 1, 2, tzinfo=timezone.utc), UsageLedger({})
    >>> row = {"principal": "ann", "month": "2026-01", "ts": now.isoformat()}
    >>> _ = ledger.record({**row, "id": "1", "status": "started", "proposed_cost_usd": 4})
    >>> request = GateRequest("ann", ledger, now, proposed_cost_usd=2)
    >>> credit_cap(5)(request).allow
    True
    >>> credit_cap(5, started_at_proposed=True)(request).reason
    'monthly credit cap of $5.00 reached (spent $4.00 this month, calls under way included)'
    """

    if usd_per_period < 0:
        raise ValueError("usd_per_period must be >= 0")

    def policy(request: GateRequest) -> Decision:
        since = _period_start(request.now, period)
        spent = _spent(
            request,
            since,
            lower_bound_at_proposed=lower_bound_at_proposed,
            started_at_proposed=started_at_proposed,
        )
        proposed = request.proposed_cost_usd or 0.0
        remaining = max(0.0, usd_per_period - spent)
        # Deny when the budget is exhausted (spent at/over the cap — the "you've hit
        # your limit" case, incl. proposed=None) OR when this call would cross it.
        if spent >= usd_per_period or spent + proposed > usd_per_period:
            return Decision(
                False,
                f"{period}ly credit cap of ${usd_per_period:.2f} reached "
                f"(spent ${spent:.2f} this {period}{_under_way(started_at_proposed)})",
                remaining_usd=remaining,
                call_too_large=proposed > usd_per_period,
            )
        return Decision(
            True,
            f"${remaining:.2f} of ${usd_per_period:.2f} left this {period}",
            remaining_usd=remaining,
        )

    return policy


def rolling_window_cap(
    usd: float,
    *,
    window: timedelta,
    lower_bound_at_proposed: bool = False,
    started_at_proposed: bool = False,
) -> GatePolicy:
    """Deny once spend in the trailing ``window`` reaches ``usd``.

    A sliding window (e.g. ``$5`` per rolling 24h) rather than a calendar reset —
    smoother rate control. Forward-looking when ``proposed_cost_usd`` is given.

    ``lower_bound_at_proposed=True`` counts rows the meter flagged
    ``cost_is_lower_bound`` (an errored or unmetered call, recorded at about 0) at
    their call's ``proposed_cost_usd``, so the cap does not under-count them. Off by
    default: the sum is unchanged. ``started_at_proposed=True`` counts the calls under
    way so too, as in :func:`credit_cap`; a call belongs to the moment it began, so let
    ``window`` be longer than the longest call.
    """

    if usd < 0:
        raise ValueError("usd must be >= 0")

    def policy(request: GateRequest) -> Decision:
        since = request.now - window
        spent = _spent(
            request,
            since,
            lower_bound_at_proposed=lower_bound_at_proposed,
            started_at_proposed=started_at_proposed,
        )
        proposed = request.proposed_cost_usd or 0.0
        remaining = max(0.0, usd - spent)
        if spent >= usd or spent + proposed > usd:
            return Decision(
                False,
                f"rolling-window cap of ${usd:.2f} / {window} reached "
                f"(spent ${spent:.2f} in the last {window}{_under_way(started_at_proposed)})",
                remaining_usd=remaining,
                call_too_large=proposed > usd,
            )
        return Decision(
            True,
            f"${remaining:.2f} left in this {window} window",
            remaining_usd=remaining,
        )

    return policy


def per_call_cap(usd: float) -> GatePolicy:
    """Deny a single call whose *estimated* cost exceeds ``usd``.

    Needs ``proposed_cost_usd`` (the host must estimate); a call with no estimate is
    allowed (nothing to compare). Pair with a period cap via :func:`require_all` to
    bound both the per-call blast radius and the cumulative spend.
    """
    if usd < 0:
        raise ValueError("usd must be >= 0")

    def policy(request: GateRequest) -> Decision:
        proposed = request.proposed_cost_usd
        if proposed is not None and proposed > usd:
            return Decision(
                False,
                f"this call's estimated ${proposed:.2f} exceeds the "
                f"per-call cap of ${usd:.2f}",
                call_too_large=True,
            )
        return Decision(True, f"within the ${usd:.2f} per-call cap")

    return policy


def call_count_cap(max_calls: int, *, period: str = "day") -> GatePolicy:
    """Deny once the principal has made ``max_calls`` in the current calendar ``period``.

    A count-based quota (no cost model needed) — useful for free/rate-limited tools.
    """
    if max_calls < 0:
        raise ValueError("max_calls must be >= 0")

    def policy(request: GateRequest) -> Decision:
        since = _period_start(request.now, period)
        count = request.ledger.count_since(request.principal, since)
        if count >= max_calls:
            return Decision(
                False,
                f"{period}ly call cap of {max_calls} reached ({count} this {period})",
            )
        return Decision(
            True, f"{max_calls - count} of {max_calls} calls left this {period}"
        )

    return policy


def rolling_window_calls(max_calls: int, *, window: timedelta) -> GatePolicy:
    """Deny once the principal has made ``max_calls`` calls in the trailing ``window``.

    The sliding-window cousin of :func:`call_count_cap` (N checks per 10 minutes
    rather than per calendar day), and the call-count cousin of
    :func:`rolling_window_cap`. It counts the principal's ledger rows, so it holds
    across processes that share the ledger, needs no cost model, and suits free
    tools: pair it with ``metered_tools`` or ``is_free_call`` as needed. The call
    being gated is not yet in the ledger, so ``max_calls`` calls are allowed and
    the next is refused until the oldest leaves the window.
    """
    if max_calls < 0:
        raise ValueError("max_calls must be >= 0")
    if window <= timedelta(0):
        raise ValueError("window must be positive")

    def policy(request: GateRequest) -> Decision:
        count = request.ledger.count_since(request.principal, request.now - window)
        if count >= max_calls:
            return Decision(
                False,
                f"rolling-window call cap of {max_calls} / {window} reached "
                f"({count} in the last {window})",
            )
        return Decision(
            True,
            f"{max_calls - count} of {max_calls} calls left in this {window} window",
        )

    return policy


def balance_gate(get_balance: Callable[[str], float]) -> GatePolicy:
    """Deny when a principal's prepaid balance can't cover the call.

    ``get_balance(principal) -> remaining_usd`` is host-supplied (a credit store).
    Denies if the balance is non-positive, or (when estimable) below the call's
    ``proposed_cost_usd``. This is the true prepaid-credits model — burn-down lives in
    the host's balance store; this only gates.
    """

    def policy(request: GateRequest) -> Decision:
        balance = get_balance(request.principal)
        need = request.proposed_cost_usd or 0.0
        if balance <= 0 or balance < need:
            return Decision(
                False,
                f"insufficient credit: balance ${balance:.2f}"
                + (f", need ${need:.2f}" if need else ""),
                remaining_usd=max(0.0, balance),
                no_credit=True,
            )
        return Decision(True, f"${balance:.2f} credit remaining", remaining_usd=balance)

    return policy


def per_principal(
    policies: Mapping[str, GatePolicy], *, default: Optional[GatePolicy] = None
) -> GatePolicy:
    """Route to a per-principal policy (tiered plans): ``{email: policy, ...}``.

    ``default`` handles principals not in the map (e.g. owner unlimited, everyone else
    a cap: ``per_principal({owner: unlimited()}, default=credit_cap(10))``). With no
    ``default``, an unlisted principal is **denied** (deny-by-default).
    """
    lowered = {k.lower(): v for k, v in policies.items()}

    def policy(request: GateRequest) -> Decision:
        chosen = lowered.get(request.principal.lower(), default)
        if chosen is None:
            return Decision(
                False, f"no usage policy configured for {request.principal!r}"
            )
        return chosen(request)

    return policy


def per_group(
    policies: Mapping[str, GatePolicy], *, default: Optional[GatePolicy] = None
) -> GatePolicy:
    """Route by the groups that the host puts a person in: ``{group: policy, ...}``.

    The **first** group of *policies* that the person is in decides, so write the most
    generous one first. Each person is held to it alone: it is no budget that a group
    shares. ``default`` handles a person in none of them; without one, they are
    **denied**, and so is everybody when nothing says who is in which group.

    >>> policy = per_group({"staff": unlimited(), "friends": per_call_cap(1)})
    >>> def may(*groups):
    ...     request = GateRequest("ann", None, None, 2.0, groups=groups)
    ...     return policy(request).allow
    >>> may("friends", "staff"), may("friends"), may("others"), may()
    (True, False, False, False)
    """
    ordered = tuple(policies.items())

    def policy(request: GateRequest) -> Decision:
        for group, chosen in ordered:
            if group in request.groups:
                return chosen(request)
        if default is not None:
            return default(request)
        return Decision(False, "no usage policy for any group of this account")

    return policy


def total_cap(usd_per_period: float, *, period: str = "month") -> GatePolicy:
    """Deny everybody once all that everybody spent in the current calendar ``period``
    reaches ``usd_per_period``: the most that this ledger lets in, by the prices and
    estimates it is given. (Set a limit at the provider too, if it has one.)

    Give it to the ledger, not to a route: ``UsageLedger(store, overall=total_cap(50))``.
    There it is checked and the call written as one step, whoever calls; as a route's
    policy, the calls of two people could pass it together. Calls under way count at
    their estimate, and one whose cost is not known at the most it can have cost, also
    once it was written off. A person's own cap counts the same way only with
    ``lower_bound_at_proposed=True``: without it, somebody whose calls keep breaking off
    pays little, and can use this up for everybody. The refusal says nothing of what
    others spent.

    It needs a :class:`~enlace_metering.ledger.UsageLedger`, which lists all its rows for
    each call: give it ``remember_settled=True``.
    """
    if not usd_per_period >= 0:
        raise ValueError("usd_per_period must be >= 0")
    if period not in _PERIODS:
        raise ValueError(f"period must be one of {_PERIODS}, got {period!r}")

    def policy(request: GateRequest) -> Decision:
        spent = request.ledger.spend_of_all_since(
            _period_start(request.now, period),
            lower_bound_at_proposed=True,
            started_at_proposed=True,
        )
        proposed = request.proposed_cost_usd or 0.0
        if spent < usd_per_period and spent + proposed <= usd_per_period:
            return Decision(
                True, f"within the {_ADVERBS[period]} limit of this service"
            )
        return Decision(
            False,
            f"the {_ADVERBS[period]} limit of this service is reached",
            call_too_large=proposed > usd_per_period,
        )

    return policy


def only_while(is_on: Callable[[], bool]) -> GatePolicy:
    """A switch: allow only while ``is_on()`` answers exactly ``True``.

    An error, ``None`` or any other answer is off. So let it look for something that says
    *serve*, not for something that says *stop*: ``only_while(Path("serving").exists)``
    is off when the file, its folder or its disk is gone. To stop every route at once,
    give it to the ledger: ``UsageLedger(store, overall=require_all(only_while(is_on),
    total_cap(50)))``. It is asked for each call, and must answer at once: others wait
    for it. A call that is under way goes on to its end.

    >>> only_while(lambda: True)(None).allow, only_while(lambda: "yes")(None).allow
    (True, False)
    """

    def policy(request: GateRequest) -> Decision:
        try:
            on = is_on()
        except Exception:  # noqa: BLE001 - a switch that cannot be read is off
            on = None
        if on is True:
            return Decision(True, "the service is on")
        return Decision(False, "the service is switched off", closed=True)

    return policy


@dataclass(frozen=True)
class _UsageOfPage:
    """The usage of a ledger that came from the pages of one origin."""

    ledger: UsageQuery
    origin: str

    def spend_since(self, principal: str, since: datetime, **options) -> float:
        return self.ledger.spend_since(principal, since, origin=self.origin, **options)

    def count_since(self, principal: str, since: datetime) -> int:
        return self.ledger.count_since(principal, since, origin=self.origin)


def per_page(policy: GatePolicy) -> GatePolicy:
    """*policy* for each page by itself: it sees only what was used from the page's origin.

    So one site cannot use up what a person has for all of them:
    ``require_all(balance_gate(left), per_page(credit_cap(1, period="day")))``. A call that
    comes from no page (an MCP tool) is held against all that the person used.

    A balance is not usage, and is the same for every page.
    """

    def page_policy(request: GateRequest) -> Decision:
        # Inside another ``per_page`` it is the page's already.
        if request.origin is not None and not isinstance(request.ledger, _UsageOfPage):
            seen = _UsageOfPage(request.ledger, request.origin)
            request = replace(request, ledger=seen)
        return policy(request)

    return page_policy


def require_all(*policies: GatePolicy) -> GatePolicy:
    """Allow only if every policy allows; first denial wins (AND / most-restrictive).

    E.g. ``require_all(per_call_cap(2), credit_cap(20))`` — bound both a single call
    and the monthly total. With no policies, allows (vacuous truth).
    """

    def policy(request: GateRequest) -> Decision:
        for p in policies:
            decision = p(request)
            if not decision.allow:
                return decision
        return Decision(True, "all policies satisfied")

    return policy


__all__ = [
    "UsageQuery",
    "Decision",
    "GateRequest",
    "GatePolicy",
    "unlimited",
    "credit_cap",
    "rolling_window_cap",
    "per_call_cap",
    "call_count_cap",
    "rolling_window_calls",
    "balance_gate",
    "per_principal",
    "per_group",
    "total_cap",
    "only_while",
    "per_page",
    "require_all",
]
