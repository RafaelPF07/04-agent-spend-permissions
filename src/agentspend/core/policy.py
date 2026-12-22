"""Mandate (policy) engine. CORE: Rafael implements the functions marked NotImplementedError.

A mandate is the owner's written permission for one agent to spend. Example in words:
"Agent shopper-1 may spend up to £50 per rolling 7 days, groceries only, at Tesco or
Sainsbury's, max £20 per transaction, between 08:00 and 22:00 UK time, until 20 Nov;
anything above £15 needs my approval."

Design rules (see CLAUDE.md, "Domain primer > Mandate evaluation"):
1. Deny by default. No matching active mandate means DENY.
2. Fixed evaluation order, so the first reason reported is stable and explainable:
     kill switch -> amount sanity -> mandate lifecycle (revoked, not yet valid, expired)
     -> currency -> merchant blocklist -> category allowlist -> merchant allowlist
     -> time-of-day window -> per-transaction cap -> rolling window limits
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

from agentspend.money import Money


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
    OVER_ROLLING_LIMIT = "over_rolling_limit"
    ABOVE_APPROVAL_THRESHOLD = "above_approval_threshold"


@dataclass(frozen=True, slots=True)
class RollingLimit:
    """At most ``cap`` across any window of length ``window`` ending at the request time."""

    cap: Money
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
class PolicyResult:
    decision: Decision
    mandate_id: str | None
    reasons: tuple[Reason, ...] = ()
    # Human-readable trace of each rule checked, in order. Shown on the dashboard and
    # written to the audit log, so an owner can see exactly why something happened.
    trace: tuple[str, ...] = field(default_factory=tuple)


def spent_in_window(
    history: Sequence[PriorSpend],
    *,
    mandate_id: str,
    window_end: datetime,
    window: timedelta,
    currency: str,
) -> Money:
    """Sum spend for ``mandate_id`` with ``window_end - window < at <= window_end``.

    Rafael: decide and document the boundary rule (is a spend exactly ``window`` ago
    inside or outside?). The tests assume the half-open interval above. All datetimes
    are timezone-aware UTC; raise ValueError on naive datetimes.
    """
    raise NotImplementedError(
        "Rafael: filter history by mandate_id and the half-open window, sum with Money "
        "(never ints of mixed currency). Reject naive datetimes."
    )


def within_active_hours(hours: ActiveHours, at: datetime) -> bool:
    """True if ``at`` (aware UTC) falls inside the local window. Handle wrap past midnight."""
    raise NotImplementedError(
        "Rafael: convert with zoneinfo.ZoneInfo(hours.tz), check weekday, then compare "
        "times. Remember start > end means the window wraps midnight. Think about DST."
    )


def select_mandate(mandates: Sequence[Mandate], request: SpendRequest) -> Mandate | None:
    """Pick the mandate that governs this request, or None.

    Rafael: decide the rule when an agent has several mandates (for example: only one
    active mandate per agent per currency, enforced at creation time, so selection is
    unambiguous). Write the rule down in docs/DECISIONS.md.
    """
    raise NotImplementedError(
        "Rafael: filter by agent_id and currency; decide how to handle overlaps."
    )


def evaluate(
    mandates: Sequence[Mandate],
    request: SpendRequest,
    history: Sequence[PriorSpend],
    *,
    kill_switch_on: bool,
) -> PolicyResult:
    """Decide APPROVE, DENY or REQUIRE_APPROVAL for one spend request.

    Follows the evaluation order in the module docstring. Collects a ``trace`` line per
    rule. On the first hard failure, stop and return DENY with that reason (fail fast
    keeps the explanation short); decide whether to keep checking for extra reasons.
    """
    raise NotImplementedError(
        "Rafael: implement deny-by-default evaluation in the documented order. "
        "Use spent_in_window for each RollingLimit (include the new amount), "
        "within_active_hours for the time rule, select_mandate to choose the mandate."
    )
