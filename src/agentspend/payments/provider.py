"""Payment provider interface, an offline fake, and a Stripe TEST MODE wrapper. PLUMBING.

The flow is authorise-then-capture ("manual capture"):
    create_hold  -> Stripe PaymentIntent with capture_method=manual, confirmed with a
                    test PaymentMethod (pm_card_visa). Status becomes requires_capture.
    capture      -> POST /v1/payment_intents/{id}/capture (optionally amount_to_capture).
    cancel       -> POST /v1/payment_intents/{id}/cancel releases the hold.

Every call that creates or changes something passes an idempotency key to Stripe, so a
network retry cannot double-charge. Our own idempotency layer (core/idempotency.py)
protects our API; this protects the hop to Stripe. They are separate keys.

The Stripe wrapper refuses to start with anything except a test key.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol

from agentspend.auth import new_id
from agentspend.money import Money

HoldStatus = Literal["requires_capture", "succeeded", "canceled", "declined"]


@dataclass(frozen=True, slots=True)
class ProviderHold:
    ref: str  # provider id, e.g. "pi_..." for Stripe
    status: HoldStatus
    amount: Money
    captured: Money | None = None
    decline_code: str | None = None


class ProviderError(Exception):
    """The provider refused, and nothing happened there."""


class ProviderOutcomeUnknownError(ProviderError):
    """Timeout, dropped connection or 5xx: the provider may or may not have acted.

    Never treat this as a failure. Repeat the call with the SAME idempotency key to find out.
    """


class PaymentProvider(Protocol):
    name: str

    def create_hold(
        self, amount: Money, *, idempotency_key: str, metadata: Mapping[str, str]
    ) -> ProviderHold: ...

    def capture(self, ref: str, *, amount: Money | None, idempotency_key: str) -> ProviderHold: ...

    def cancel(self, ref: str, *, idempotency_key: str) -> ProviderHold: ...


class FakeProvider:
    """Deterministic in-memory provider for tests, the demo, and offline work.

    - amount ending in ...99 minor units is declined (simulates an issuer decline).
    - Same idempotency key + same arguments returns the same result (like Stripe).
    - Same idempotency key + different arguments raises ProviderError.
    """

    name = "fake"

    def __init__(self) -> None:
        self._holds: dict[str, ProviderHold] = {}
        self._idem: dict[str, tuple[tuple[Any, ...], ProviderHold]] = {}
        self._lock = threading.Lock()
        self.calls: list[tuple[str, str]] = []  # (operation, ref) for assertions

    def _replay(self, key: str, args: tuple[Any, ...]) -> ProviderHold | None:
        if key in self._idem:
            prev_args, result = self._idem[key]
            if prev_args != args:
                raise ProviderError("idempotency key reused with different parameters")
            return result
        return None

    def create_hold(
        self, amount: Money, *, idempotency_key: str, metadata: Mapping[str, str]
    ) -> ProviderHold:
        args = ("create", amount, tuple(sorted(metadata.items())))
        with self._lock:
            if (r := self._replay(idempotency_key, args)) is not None:
                return r
            ref = new_id("pi_fake")
            if amount.amount % 100 == 99:
                hold = ProviderHold(ref, "declined", amount, decline_code="card_declined")
            else:
                hold = ProviderHold(ref, "requires_capture", amount)
            self._holds[ref] = hold
            self._idem[idempotency_key] = (args, hold)
            self.calls.append(("create", ref))
            return hold

    def capture(self, ref: str, *, amount: Money | None, idempotency_key: str) -> ProviderHold:
        args = ("capture", ref, amount)
        with self._lock:
            if (r := self._replay(idempotency_key, args)) is not None:
                return r
            hold = self._holds.get(ref)
            if hold is None:
                raise ProviderError(f"no such hold {ref}")
            if hold.status != "requires_capture":
                raise ProviderError(f"cannot capture a hold in status {hold.status}")
            to_capture = amount or hold.amount
            if to_capture > hold.amount:
                raise ProviderError("capture exceeds authorised amount")
            new = replace(hold, status="succeeded", captured=to_capture)
            self._holds[ref] = new
            self._idem[idempotency_key] = (args, new)
            self.calls.append(("capture", ref))
            return new

    def cancel(self, ref: str, *, idempotency_key: str) -> ProviderHold:
        args = ("cancel", ref)
        with self._lock:
            if (r := self._replay(idempotency_key, args)) is not None:
                return r
            hold = self._holds.get(ref)
            if hold is None:
                raise ProviderError(f"no such hold {ref}")
            if hold.status != "requires_capture":
                raise ProviderError(f"cannot cancel a hold in status {hold.status}")
            new = replace(hold, status="canceled")
            self._holds[ref] = new
            self._idem[idempotency_key] = (args, new)
            self.calls.append(("cancel", ref))
            return new


def assert_test_key(api_key: str) -> None:
    if not (api_key.startswith("sk_test_") or api_key.startswith("rk_test_")):
        raise ProviderError("refusing to start: Stripe key is not a TEST key")


class StripeProvider:
    """Stripe PaymentIntents with manual capture. TEST MODE ONLY.

    ``test_payment_method`` defaults to Stripe's documented test PaymentMethod
    ``pm_card_visa``. Use ``pm_card_visa_chargeDeclined`` to see a decline, or
    ``pm_card_authenticationRequired`` to see a 3DS/SCA requirement.
    """

    name = "stripe"

    def __init__(self, api_key: str, *, test_payment_method: str = "pm_card_visa") -> None:
        assert_test_key(api_key)
        import stripe  # imported lazily so the fake path never needs network config

        self._stripe = stripe
        self._client = stripe.StripeClient(api_key)
        self._pm = test_payment_method

    def _error(self, exc: Exception) -> ProviderError:
        unclear = (self._stripe.APIConnectionError, self._stripe.APIError)
        if isinstance(exc, unclear) or getattr(exc, "http_status", None) in (409, 429):
            return ProviderOutcomeUnknownError(str(exc))
        return ProviderError(str(exc))

    def _to_hold(self, pi: Any, amount: Money) -> ProviderHold:
        status = pi.status
        if status == "requires_capture":
            return ProviderHold(pi.id, "requires_capture", amount)
        if status == "succeeded":
            received = Money(int(pi.amount_received), amount.currency)
            return ProviderHold(pi.id, "succeeded", amount, captured=received)
        if status == "canceled":
            return ProviderHold(pi.id, "canceled", amount)
        # requires_action (3DS) or requires_payment_method (declined) and anything else
        return ProviderHold(pi.id, "declined", amount, decline_code=str(status))

    def create_hold(
        self, amount: Money, *, idempotency_key: str, metadata: Mapping[str, str]
    ) -> ProviderHold:
        try:
            pi = self._client.v1.payment_intents.create(
                params={
                    "amount": amount.amount,
                    "currency": amount.currency.lower(),
                    "capture_method": "manual",
                    "payment_method": self._pm,
                    "allowed_payment_method_types": ["card"],
                    "confirm": True,
                    "metadata": dict(metadata),
                },
                options={"idempotency_key": idempotency_key},
            )
        except self._stripe.CardError as exc:
            pi_obj = getattr(exc, "payment_intent", None) or {}
            ref = pi_obj.get("id", "unknown") if isinstance(pi_obj, dict) else "unknown"
            return ProviderHold(ref, "declined", amount, decline_code=exc.code)
        except self._stripe.StripeError as exc:
            raise self._error(exc) from exc
        return self._to_hold(pi, amount)

    def capture(self, ref: str, *, amount: Money | None, idempotency_key: str) -> ProviderHold:
        params: Any = {}  # stripe's TypedDict; Any keeps this simple
        if amount is not None:
            params["amount_to_capture"] = amount.amount
        try:
            pi = self._client.v1.payment_intents.capture(
                ref, params=params, options={"idempotency_key": idempotency_key}
            )
        except self._stripe.StripeError as exc:
            raise self._error(exc) from exc
        return self._to_hold(pi, Money(int(pi.amount), str(pi.currency)))

    def cancel(self, ref: str, *, idempotency_key: str) -> ProviderHold:
        try:
            pi = self._client.v1.payment_intents.cancel(
                ref, options={"idempotency_key": idempotency_key}
            )
        except self._stripe.StripeError as exc:
            raise self._error(exc) from exc
        return self._to_hold(pi, Money(int(pi.amount), str(pi.currency)))
