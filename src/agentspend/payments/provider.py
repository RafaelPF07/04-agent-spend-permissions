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

import json
import sqlite3
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from agentspend.auth import new_id
from agentspend.money import Money

Row = tuple[Any, ...]  # one line of the fake provider's holds table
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
    """Deterministic stand-in for tests, the demo, and offline work.

    - amount ending in ...99 minor units is declined (simulates an issuer decline).
    - Same idempotency key + same arguments returns the same result (like Stripe).
    - Same idempotency key + different arguments raises ProviderError.

    It keeps its own SQLite database, separate from ours, because a real provider remembers
    its holds when our server restarts. ``path`` defaults to memory, for tests.
    """

    name = "fake"

    def __init__(self, path: str = ":memory:") -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        # Survives a killed process, not a power cut. Enough for a fake, and it costs no fsync.
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=OFF")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS holds (ref TEXT PRIMARY KEY, status TEXT, "
            "amount INTEGER, currency TEXT, captured INTEGER, decline_code TEXT)"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS idem (key TEXT PRIMARY KEY, args TEXT, result TEXT)"
        )
        self.calls: list[tuple[str, str]] = []  # (operation, ref) for assertions

    def close(self) -> None:
        self._db.close()

    __del__ = close  # tests drop hundreds of these without closing them

    def _once(self, key: str, op: str, args: list[Any], act: Callable[[], Row]) -> ProviderHold:
        """Run ``act`` and save its hold, or return what this key returned before."""
        said = json.dumps([op, *args], sort_keys=True)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")  # other processes may share the file
            try:
                old = self._db.execute(
                    "SELECT args, result FROM idem WHERE key = ?", (key,)
                ).fetchone()
                if old is not None and old[0] != said:
                    raise ProviderError("idempotency key reused with different parameters")
                row: Row = tuple(json.loads(old[1])) if old else act()
                if old is None:
                    self._db.execute("INSERT OR REPLACE INTO holds VALUES (?,?,?,?,?,?)", row)
                    self._db.execute(
                        "INSERT INTO idem VALUES (?,?,?)", (key, said, json.dumps(row))
                    )
                    self.calls.append((op, row[0]))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        ref, status, amount, currency, captured, decline_code = row
        return ProviderHold(
            ref,
            status,
            Money(amount, currency),
            None if captured is None else Money(captured, currency),
            decline_code,
        )

    def _open_hold(self, ref: str, verb: str) -> Row:
        row: Row | None = self._db.execute("SELECT * FROM holds WHERE ref = ?", (ref,)).fetchone()
        if row is None:
            raise ProviderError(f"no such hold {ref}")
        if row[1] != "requires_capture":
            raise ProviderError(f"cannot {verb} a hold in status {row[1]}")
        return row

    def create_hold(
        self, amount: Money, *, idempotency_key: str, metadata: Mapping[str, str]
    ) -> ProviderHold:
        def act() -> Row:
            declined = amount.amount % 100 == 99
            status, code = ("declined", "card_declined") if declined else ("requires_capture", None)
            return new_id("pi_fake"), status, amount.amount, amount.currency, None, code

        args = [amount.amount, amount.currency, dict(metadata)]
        return self._once(idempotency_key, "create", args, act)

    def capture(self, ref: str, *, amount: Money | None, idempotency_key: str) -> ProviderHold:
        def act() -> Row:
            _, _, held, currency, _, _ = self._open_hold(ref, "capture")
            wanted = amount or Money(held, currency)
            if wanted > Money(held, currency):
                raise ProviderError("capture exceeds authorised amount")
            return ref, "succeeded", held, currency, wanted.amount, None

        args = [ref, None if amount is None else [amount.amount, amount.currency]]
        return self._once(idempotency_key, "capture", args, act)

    def cancel(self, ref: str, *, idempotency_key: str) -> ProviderHold:
        def act() -> Row:
            _, _, held, currency, _, _ = self._open_hold(ref, "cancel")
            return ref, "canceled", held, currency, None, None

        return self._once(idempotency_key, "cancel", [ref], act)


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
