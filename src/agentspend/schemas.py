"""Pydantic request/response schemas for the HTTP API. PLUMBING (implemented).

All money crosses the API as integer minor units plus a currency code, the same
convention Stripe uses (amount=1099, currency="gbp" is £10.99).

``MandateSpec`` is the JSON form of the mandate rule language. It validates shape and
obvious nonsense (negative caps, expiry before start). Whether a request satisfies a
mandate is decided in ``agentspend.core.policy`` (core).
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from agentspend.merchants import CATALOGUE, CATEGORIES
from agentspend.money import CURRENCY_EXPONENTS

MinorUnits = Annotated[int, Field(strict=True, ge=0, le=10_000_000)]
PositiveMinorUnits = Annotated[int, Field(strict=True, gt=0, le=10_000_000)]
Currency = Annotated[str, Field(min_length=3, max_length=3)]


def _encodable(v: str) -> str:
    v.encode("utf-8")  # a lone surrogate ("\ud800") is valid JSON but cannot be stored or hashed
    return v


Text = Annotated[str, AfterValidator(_encodable)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _check_currency(v: str) -> str:
    up = v.upper()
    if up not in CURRENCY_EXPONENTS:
        raise ValueError(f"unsupported currency {v}")
    return up


def _aware_utc(v: datetime) -> datetime:
    if v.tzinfo is None:
        raise ValueError("datetime must include a timezone offset")
    return v.astimezone(UTC)


# ---------------------------------------------------------------- mandates
def _window_sane(v: timedelta) -> timedelta:
    # Stored as whole seconds, so half a second would silently become an empty window.
    if v < timedelta(seconds=1) or v > timedelta(days=366) or v.microseconds:
        raise ValueError("window must be whole seconds, between 1 second and 366 days")
    return v


Window = Annotated[timedelta, AfterValidator(_window_sane)]  # "P7D", "PT1H" or seconds


class RollingLimitSpec(_Strict):
    cap_minor: PositiveMinorUnits
    window: Window


class VelocityLimitSpec(_Strict):
    max_attempts: Annotated[int, Field(strict=True, ge=1, le=100_000)]
    window: Window


class ActiveHoursSpec(_Strict):
    start: time
    end: time
    tz: str = "Europe/London"
    # Midnight-wrapping windows belong to the day they open (22:00-02:00 on [4] = Fri night).
    weekdays: list[Annotated[int, Field(ge=0, le=6)]] = Field(
        default_factory=lambda: list(range(7))
    )

    @field_validator("tz")
    @classmethod
    def _tz_exists(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {v}") from exc
        return v

    @model_validator(mode="after")
    def _window_makes_sense(self) -> ActiveHoursSpec:
        if self.start.tzinfo or self.end.tzinfo:
            raise ValueError("start and end are local times; put the zone in tz")
        if self.start == self.end:
            raise ValueError("start equals end, which is an empty window")
        return self


class MandateSpec(_Strict):
    """The mandate rule language, as JSON."""

    agent_id: str
    currency: Currency = "GBP"
    valid_from: datetime | None = None  # default: now
    valid_until: datetime
    allowed_categories: list[str] = Field(min_length=1)
    allowed_merchants: list[str] | None = None
    blocked_merchants: list[str] = Field(default_factory=list)
    per_transaction_max_minor: PositiveMinorUnits | None = None
    rolling_limits: list[RollingLimitSpec] = Field(default_factory=list)
    velocity_limits: list[VelocityLimitSpec] = Field(default_factory=list)
    approval_threshold_minor: MinorUnits | None = None
    active_hours: ActiveHoursSpec | None = None

    _cur = field_validator("currency")(_check_currency)

    @field_validator("valid_from", "valid_until")
    @classmethod
    def _aware(cls, v: datetime | None) -> datetime | None:
        return None if v is None else _aware_utc(v)

    @field_validator("allowed_categories")
    @classmethod
    def _known_categories(cls, v: list[str]) -> list[str]:
        unknown = sorted(set(v) - CATEGORIES)
        if unknown:
            raise ValueError(f"unknown categories {unknown}; known: {sorted(CATEGORIES)}")
        return v

    @field_validator("allowed_merchants", "blocked_merchants")
    @classmethod
    def _known_merchants(cls, v: list[str] | None) -> list[str] | None:
        # A typo in the blocklist would otherwise block nothing, without a word.
        unknown = sorted(set(v or ()) - CATALOGUE.keys())
        if unknown:
            raise ValueError(f"unknown merchants {unknown}; known: {sorted(CATALOGUE)}")
        return v

    @model_validator(mode="after")
    def _coherent(self) -> MandateSpec:
        start = self.valid_from or datetime.now(UTC)
        if self.valid_until <= start:
            raise ValueError("valid_until must be after valid_from")
        if not self.rolling_limits and self.per_transaction_max_minor is None:
            raise ValueError("a mandate needs at least one cap (per-transaction or rolling)")
        if (
            self.per_transaction_max_minor is not None
            and self.approval_threshold_minor is not None
            and self.approval_threshold_minor > self.per_transaction_max_minor
        ):
            raise ValueError("approval threshold above the per-transaction cap is meaningless")
        return self


class MandateOut(BaseModel):
    id: str
    owner_id: str
    agent_id: str
    currency: str
    valid_from: datetime
    valid_until: datetime
    revoked: bool
    rules: dict[str, Any]


# ---------------------------------------------------------------- agents
class AgentCreate(_Strict):
    name: Text = Field(min_length=1, max_length=200)


class AgentCreated(BaseModel):
    id: str
    name: str
    api_key: str  # shown once


class AgentOut(BaseModel):
    id: str
    name: str
    frozen: bool


# ---------------------------------------------------------------- payments
class AuthoriseRequest(_Strict):
    merchant_id: Text = Field(min_length=1, max_length=100)
    amount_minor: PositiveMinorUnits
    currency: Currency = "GBP"
    description: Text = Field(default="", max_length=500)

    _cur = field_validator("currency")(_check_currency)


PaymentStatus = Literal[
    "pending_approval",
    "authorising",
    "authorised",
    "denied",
    "capturing",
    "captured",
    "voiding",
    "voided",
    "failed",
]


class PaymentOut(BaseModel):
    id: str
    agent_id: str
    mandate_id: str | None
    merchant_id: str
    merchant_category: str
    amount_minor: int
    currency: str
    status: PaymentStatus
    decision: str
    reasons: list[str]
    trace: list[str] = Field(default_factory=list)
    created_at: datetime


class CaptureRequest(_Strict):
    amount_minor: PositiveMinorUnits | None = None  # None = capture the full hold


class KillSwitchIn(_Strict):
    on: bool


class KillSwitchOut(BaseModel):
    global_on: bool


class AuditVerifyOut(BaseModel):
    ok: bool
    checked: int
    first_bad_seq: int | None = None
    reason: str | None = None


class BalanceOut(BaseModel):
    account: str
    amount_minor: int
    currency: str


class ErrorOut(BaseModel):
    error: str
    detail: str | None = None
