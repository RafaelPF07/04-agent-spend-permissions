"""Mandate (policy) engine. CORE.

Written by Claude at Rafael's request (docs/DECISIONS.md, D7).

A mandate is the owner's written permission for one agent to spend. Example in words:
"Agent shopper-1 may spend up to £50 per rolling 7 days, groceries only, at Tesco or
Sainsbury's, max £20 per transaction, between 08:00 and 22:00 UK time, until 20 Nov;
anything above £15 needs my approval."

Design rules (see CLAUDE.md, "Domain primer > Mandate evaluation"):
1. Deny by default. No matching active mandate means DENY.
2. Fixed evaluation order, so the first reason reported is stable and explainable:
     kill switch -> amount sanity -> mandate lifecycle (revoked, not yet valid, expired)
     -> currency -> merchant blocklist -> category allowlist -> merchant allowlist
     -> time-of-day window -> per-transaction cap -> velocity limits
     -> rolling window limits -> wallet balance
     -> approval threshold (REQUIRE_APPROVAL instead of APPROVE).
3. Hard denials always beat REQUIRE_APPROVAL. A human cannot approve a request that
   breaks a hard rule; they must edit the mandate instead.
4. Rolling limits count approved spend AND live holds (authorised, not yet captured or
   voided). Otherwise an agent can open many holds in parallel and blow the limit.
5. Pure functions: no database, no clock. The caller passes ``now`` and history.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from agentspend.money import Money, sum_money


class Decision(StrEnum):
    APPROVE = "approve"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"


class Reason(StrEnum):
    """Why a request was denied or escalated. Order here mirrors evaluation order."""

    KILL_SWITCH = "kill_switch"
    NON_POSITIVE_AMOUNT = "non_positive_amount"
    NO_MANDATE = "no_mandate"
    MANDATE_REVOKED = "mandate_revoked"
    MANDATE_NOT_YET_VALID = "mandate_not_yet_valid"
    MANDATE_EXPIRED = "mandate_expired"
    CURRENCY_MISMATCH = "currency_mismatch"
    MERCHANT_BLOCKED = "merchant_blocked"
    CATEGORY_NOT_ALLOWED = "category_not_allowed"
    MERCHANT_NOT_ALLOWED = "merchant_not_allowed"
    OUTSIDE_ACTIVE_HOURS = "outside_active_hours"
    OVER_PER_TRANSACTION_LIMIT = "over_per_transaction_limit"
    OVER_VELOCITY_LIMIT = "over_velocity_limit"
    OVER_ROLLING_LIMIT = "over_rolling_limit"
    INSUFFICIENT_FUNDS = "insufficient_funds"
    ABOVE_APPROVAL_THRESHOLD = "above_approval_threshold"


@dataclass(frozen=True, slots=True)
class RollingLimit:
    """At most ``cap`` across any window of length ``window`` ending at the request time."""

    cap: Money
    window: timedelta


@dataclass(frozen=True, slots=True)
class VelocityLimit:
    """At most ``max_attempts`` payment requests in any window of length ``window``.

    A rolling limit bounds how much is spent; this bounds how often the agent asks. It
    catches one big purchase split into many small ones under the approval threshold.
    """

    max_attempts: int
    window: timedelta


@dataclass(frozen=True, slots=True)
class ActiveHours:
    """Local time-of-day window, e.g. 08:00-22:00 Europe/London, Mon-Sun.

    ``weekdays`` uses Python's convention: Monday=0 ... Sunday=6.
    If ``start > end`` the window wraps past midnight (22:00-02:00).
    """

    start: time
    end: time
    tz: str = "Europe/London"
    weekdays: frozenset[int] = frozenset(range(7))


@dataclass(frozen=True, slots=True)
class Mandate:
    """The owner's grant of spending authority to one agent."""

    id: str
    owner_id: str
    agent_id: str
    currency: str
    valid_from: datetime
    valid_until: datetime
    allowed_categories: frozenset[str]
    per_transaction_max: Money | None = None
    rolling_limits: tuple[RollingLimit, ...] = ()
    allowed_merchants: frozenset[str] | None = None  # None means any merchant in the categories
    blocked_merchants: frozenset[str] = frozenset()
    approval_threshold: Money | None = None  # amounts strictly above this need a human
    active_hours: ActiveHours | None = None
    revoked: bool = False
    velocity_limits: tuple[VelocityLimit, ...] = ()


@dataclass(frozen=True, slots=True)
class SpendRequest:
    """What the agent asks to do."""

    agent_id: str
    merchant_id: str
    merchant_category: str
    amount: Money
    requested_at: datetime
    description: str = ""


@dataclass(frozen=True, slots=True)
class PriorSpend:
    """One earlier approved spend or live hold that counts towards rolling limits."""

    amount: Money
    at: datetime
    mandate_id: str


@dataclass(frozen=True, slots=True)
class PriorAttempt:
    """One earlier request, whatever its outcome. Counts towards velocity limits."""

    at: datetime
    mandate_id: str


@dataclass(frozen=True, slots=True)
class PolicyResult:
    decision: Decision
    mandate_id: str | None
    reasons: tuple[Reason, ...] = ()
    # Human-readable trace of each rule checked, in order. Shown on the dashboard and
    # written to the audit log, so an owner can see exactly why something happened.
    trace: tuple[str, ...] = field(default_factory=tuple)


def _require_aware(at: datetime, name: str) -> None:
    if at.tzinfo is None:
        raise ValueError(f"{name} is a naive datetime; use timezone-aware UTC")


def spent_in_window(
    history: Sequence[PriorSpend],
    *,
    mandate_id: str,
    window_end: datetime,
    window: timedelta,
    currency: str,
) -> Money:
    """Sum spend for ``mandate_id`` with ``window_end - window < at <= window_end``.

    Half-open: a spend exactly ``window`` ago has dropped out, one made this instant
    counts. Consecutive windows therefore never count the same spend twice (D9).
    """
    _require_aware(window_end, "window_end")
    window_start = window_end - window
    amounts: list[Money] = []
    for h in history:
        _require_aware(h.at, "history entry")
        if h.mandate_id == mandate_id and window_start < h.at <= window_end:
            amounts.append(h.amount)
    return sum_money(amounts, currency)


def attempts_in_window(
    attempts: Sequence[PriorAttempt], *, mandate_id: str, window_end: datetime, window: timedelta
) -> int:
    """Count requests under ``mandate_id``, with the same half-open window as spending."""
    _require_aware(window_end, "window_end")
    window_start = window_end - window
    return sum(a.mandate_id == mandate_id and window_start < a.at <= window_end for a in attempts)


def within_active_hours(hours: ActiveHours, at: datetime) -> bool:
    """True if ``at`` (aware UTC) falls inside the local window ``start <= t < end``.

    Converting the UTC instant to local wall-clock time is what makes DST work: 08:00
    in London is 07:00 UTC in summer and 08:00 UTC in winter. The conversion from UTC is
    never ambiguous, even in the hour that happens twice when the clocks go back.

    When the window wraps midnight, the early-morning part belongs to the day the window
    OPENED: Friday 22:00-02:00 covers Saturday 01:00, and not Friday 01:00.
    ``start == end`` is an empty window, not a full day (deny by default).
    """
    _require_aware(at, "at")
    local = at.astimezone(ZoneInfo(hours.tz))
    t = local.time()
    today = local.weekday()
    if hours.start <= hours.end:
        return today in hours.weekdays and hours.start <= t < hours.end
    if t >= hours.start:
        return today in hours.weekdays
    return t < hours.end and (today - 1) % 7 in hours.weekdays


def _in_force(m: Mandate, at: datetime) -> bool:
    return not m.revoked and m.valid_from <= at < m.valid_until


def find_overlap(existing: Sequence[Mandate], new: Mandate) -> Mandate | None:
    """The mandate that ``new`` would clash with, or None.

    Rule (D6): an agent has at most one unrevoked mandate per currency at any instant.
    Checked when a mandate is created, so choosing between two never comes up later.
    Back-to-back periods [a, b) and [b, c) do not overlap.
    """
    for m in existing:
        if (
            not m.revoked
            and m.agent_id == new.agent_id
            and m.currency == new.currency
            and m.valid_from < new.valid_until
            and new.valid_from < m.valid_until
        ):
            return m
    return None


def select_mandate(mandates: Sequence[Mandate], request: SpendRequest) -> Mandate | None:
    """Pick the mandate that governs this request, or None.

    Filter by agent and currency. ``find_overlap`` guarantees at most one is in force; if
    none is, return the most recent one anyway so ``evaluate`` can say WHY it is unusable
    (revoked, expired, not yet valid) instead of a bare "no mandate". The sort key ends
    with the id, so the answer never depends on the order the database returned rows.
    """
    candidates = [
        m
        for m in mandates
        if m.agent_id == request.agent_id and m.currency == request.amount.currency
    ]
    if not candidates:
        return None
    now = request.requested_at
    return max(candidates, key=lambda m: (_in_force(m, now), not m.revoked, m.valid_from, m.id))


@dataclass(slots=True)
class _Trace:
    """Collects one line per rule and builds the final result."""

    mandate_id: str | None = None
    lines: list[str] = field(default_factory=list)

    def ok(self, rule: str, detail: str) -> None:
        self.lines.append(f"PASS {rule}: {detail}")

    def skip(self, rule: str, detail: str) -> None:
        self.lines.append(f"SKIP {rule}: {detail}")

    def deny(self, reason: Reason, detail: str) -> PolicyResult:
        self.lines.append(f"FAIL {reason.value}: {detail}")
        return PolicyResult(Decision.DENY, self.mandate_id, (reason,), tuple(self.lines))


def evaluate(
    mandates: Sequence[Mandate],
    request: SpendRequest,
    history: Sequence[PriorSpend],
    *,
    kill_switch_on: bool,
    attempts: Sequence[PriorAttempt] | None = None,
    available: Money | None = None,
) -> PolicyResult:
    """Decide APPROVE, DENY or REQUIRE_APPROVAL for one spend request.

    Follows the evaluation order in the module docstring and stops at the first hard
    failure, so there is exactly one reason and it is always the same one for the same
    input. APPROVE is reachable only by falling through every rule.

    ``attempts`` are the agent's earlier requests; None when a human approves a payment,
    because that is not the agent asking again. ``available`` is the unreserved wallet
    balance; None when the deployment does not require a funded wallet.
    """
    now = request.requested_at
    _require_aware(now, "requested_at")
    amount = request.amount
    t = _Trace()

    if kill_switch_on:
        return t.deny(Reason.KILL_SWITCH, "global switch on or agent frozen")
    t.ok("kill_switch", "off")

    if not amount.is_positive:
        return t.deny(Reason.NON_POSITIVE_AMOUNT, f"amount {amount}")
    t.ok("amount", f"{amount}")

    m = select_mandate(mandates, request)
    if m is None:
        others = sorted({x.currency for x in mandates if x.agent_id == request.agent_id})
        if others:
            return t.deny(
                Reason.CURRENCY_MISMATCH,
                f"request is in {amount.currency}, mandates are in {', '.join(others)}",
            )
        return t.deny(Reason.NO_MANDATE, "agent has no mandate")
    t.mandate_id = m.id

    if m.revoked:
        return t.deny(Reason.MANDATE_REVOKED, m.id)
    if now < m.valid_from:
        return t.deny(Reason.MANDATE_NOT_YET_VALID, f"starts {m.valid_from.isoformat()}")
    if now >= m.valid_until:
        return t.deny(Reason.MANDATE_EXPIRED, f"ended {m.valid_until.isoformat()}")
    t.ok("mandate", f"{m.id} valid until {m.valid_until.isoformat()}")

    if request.merchant_id in m.blocked_merchants:
        return t.deny(Reason.MERCHANT_BLOCKED, request.merchant_id)
    t.ok("merchant_blocklist", f"{request.merchant_id} not blocked")

    if request.merchant_category not in m.allowed_categories:
        return t.deny(
            Reason.CATEGORY_NOT_ALLOWED,
            f"{request.merchant_category} not in {sorted(m.allowed_categories)}",
        )
    t.ok("category", request.merchant_category)

    if m.allowed_merchants is None:
        t.skip("merchant_allowlist", "any merchant in the allowed categories")
    elif request.merchant_id not in m.allowed_merchants:
        return t.deny(
            Reason.MERCHANT_NOT_ALLOWED,
            f"{request.merchant_id} not in {sorted(m.allowed_merchants)}",
        )
    else:
        t.ok("merchant_allowlist", request.merchant_id)

    if m.active_hours is None:
        t.skip("active_hours", "no time window set")
    else:
        h = m.active_hours
        window = f"{h.start:%H:%M}-{h.end:%H:%M} {h.tz}"
        if not within_active_hours(h, now):
            return t.deny(Reason.OUTSIDE_ACTIVE_HOURS, window)
        t.ok("active_hours", window)

    if m.per_transaction_max is None:
        t.skip("per_transaction_max", "no per-transaction cap")
    elif amount > m.per_transaction_max:
        return t.deny(Reason.OVER_PER_TRANSACTION_LIMIT, f"{amount} > {m.per_transaction_max}")
    else:
        t.ok("per_transaction_max", f"{amount} <= {m.per_transaction_max}")

    if attempts is None or not m.velocity_limits:
        t.skip("velocity", "not checked for approvals" if attempts is None else "no limit set")
    else:
        for v in m.velocity_limits:
            made = attempts_in_window(attempts, mandate_id=m.id, window_end=now, window=v.window)
            detail = f"{made} earlier + this one vs {v.max_attempts} per {v.window}"
            if made + 1 > v.max_attempts:
                return t.deny(Reason.OVER_VELOCITY_LIMIT, detail)
            t.ok("velocity", detail)

    for limit in m.rolling_limits:
        spent = spent_in_window(
            history,
            mandate_id=m.id,
            window_end=now,
            window=limit.window,
            currency=amount.currency,
        )
        detail = f"spent {spent} + {amount} vs cap {limit.cap} per {limit.window}"
        if spent + amount > limit.cap:
            return t.deny(Reason.OVER_ROLLING_LIMIT, detail)
        t.ok("rolling_limit", detail)

    if available is None:
        t.skip("wallet_balance", "a funded wallet is not required")
    elif amount > available:
        # The balance stays out of the trace: the trace goes back to the agent.
        return t.deny(Reason.INSUFFICIENT_FUNDS, f"wallet cannot cover {amount}")
    else:
        t.ok("wallet_balance", f"covers {amount}")

    if m.approval_threshold is not None and amount > m.approval_threshold:
        t.lines.append(f"ASK approval_threshold: {amount} > {m.approval_threshold}")
        return PolicyResult(
            Decision.REQUIRE_APPROVAL, m.id, (Reason.ABOVE_APPROVAL_THRESHOLD,), tuple(t.lines)
        )
    t.ok("approval_threshold", "no human approval needed")
    return PolicyResult(Decision.APPROVE, m.id, (), tuple(t.lines))
