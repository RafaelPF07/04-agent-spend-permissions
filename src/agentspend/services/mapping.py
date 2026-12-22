"""Convert between DB rows, API schemas and core dataclasses. PLUMBING (implemented)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from agentspend.core.policy import ActiveHours, Mandate, PriorSpend, RollingLimit, VelocityLimit
from agentspend.db import MandateRow, PaymentAttempt
from agentspend.money import Money
from agentspend.schemas import MandateSpec, PaymentOut


def spec_to_rules(spec: MandateSpec) -> dict[str, Any]:
    """JSON-safe dict stored in mandates.rules (timedeltas as whole seconds)."""
    data = spec.model_dump(mode="json")
    data["rolling_limits"] = [
        {"cap_minor": r.cap_minor, "window_seconds": int(r.window.total_seconds())}
        for r in spec.rolling_limits
    ]
    data["velocity_limits"] = [
        {"max_attempts": v.max_attempts, "window_seconds": int(v.window.total_seconds())}
        for v in spec.velocity_limits
    ]
    return data


def row_to_mandate(row: MandateRow) -> Mandate:
    r = row.rules
    cur = row.currency

    def money(v: int | None) -> Money | None:
        return None if v is None else Money(int(v), cur)

    hours = None
    if r.get("active_hours"):
        from datetime import time

        ah = r["active_hours"]
        hours = ActiveHours(
            start=time.fromisoformat(ah["start"]),
            end=time.fromisoformat(ah["end"]),
            tz=ah.get("tz", "Europe/London"),
            weekdays=frozenset(ah.get("weekdays", range(7))),
        )
    allowed_merchants = r.get("allowed_merchants")
    return Mandate(
        id=row.id,
        owner_id=row.owner_id,
        agent_id=row.agent_id,
        currency=cur,
        valid_from=row.valid_from,
        valid_until=row.valid_until,
        allowed_categories=frozenset(r["allowed_categories"]),
        per_transaction_max=money(r.get("per_transaction_max_minor")),
        rolling_limits=tuple(
            RollingLimit(Money(int(x["cap_minor"]), cur), timedelta(seconds=x["window_seconds"]))
            for x in r.get("rolling_limits", [])
        ),
        allowed_merchants=None if allowed_merchants is None else frozenset(allowed_merchants),
        blocked_merchants=frozenset(r.get("blocked_merchants", [])),
        approval_threshold=money(r.get("approval_threshold_minor")),
        active_hours=hours,
        revoked=row.revoked,
        velocity_limits=tuple(
            VelocityLimit(int(x["max_attempts"]), timedelta(seconds=x["window_seconds"]))
            for x in r.get("velocity_limits", [])
        ),
    )


# In-flight payments count in full: until the provider answers, assume the money is gone.
IN_FLIGHT_STATUSES = ("authorising", "capturing", "voiding")
COUNTED_STATUSES = ("authorised", "captured", *IN_FLIGHT_STATUSES)


def attempt_to_prior_spend(a: PaymentAttempt, now: datetime) -> PriorSpend:
    amount = a.captured_minor if a.status == "captured" and a.captured_minor else a.amount_minor
    return PriorSpend(
        amount=Money(amount, a.currency),
        # Not created_at: a request approved days later must use up the window it was
        # approved in, or old pending requests would bypass the rolling cap.
        # Never later than now: if the clock was set back since, a spend dated in the future
        # would fall outside every window and the cap would be free again (D17).
        at=min(a.counted_at or a.created_at, now),
        mandate_id=a.mandate_id or "",
    )


def attempt_to_out(a: PaymentAttempt) -> PaymentOut:
    return PaymentOut(
        id=a.id,
        agent_id=a.agent_id,
        mandate_id=a.mandate_id,
        merchant_id=a.merchant_id,
        merchant_category=a.merchant_category,
        amount_minor=a.amount_minor,
        currency=a.currency,
        status=a.status,
        decision=a.decision,
        reasons=list(a.reasons or []),
        trace=list(a.trace or []),
        created_at=a.created_at,
    )
