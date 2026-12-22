import os
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agentspend.config import Settings
from agentspend.money import Money
from agentspend.payments.provider import (
    FakeProvider,
    ProviderError,
    ProviderOutcomeUnknownError,
    StripeProvider,
)

GBP = lambda n: Money(n, "GBP")


def test_fake_hold_capture_flow():
    p = FakeProvider()
    h = p.create_hold(GBP(1000), idempotency_key="k1", metadata={"payment_id": "pay_1"})
    assert h.status == "requires_capture"
    c = p.capture(h.ref, amount=GBP(700), idempotency_key="k2")
    assert c.status == "succeeded" and c.captured == GBP(700)
    with pytest.raises(ProviderError):
        p.capture(h.ref, amount=None, idempotency_key="k3")  # already captured


def test_fake_cancel_and_overcapture():
    p = FakeProvider()
    h = p.create_hold(GBP(1000), idempotency_key="a", metadata={})
    with pytest.raises(ProviderError):
        p.capture(h.ref, amount=GBP(1001), idempotency_key="b")
    assert p.cancel(h.ref, idempotency_key="c").status == "canceled"


def test_fake_idempotent_replay_and_conflict():
    p = FakeProvider()
    h1 = p.create_hold(GBP(500), idempotency_key="same", metadata={"x": "1"})
    h2 = p.create_hold(GBP(500), idempotency_key="same", metadata={"x": "1"})
    assert h1 == h2 and len(p.calls) == 1
    with pytest.raises(ProviderError):
        p.create_hold(GBP(600), idempotency_key="same", metadata={"x": "1"})


def test_fake_decline_rule():
    p = FakeProvider()
    assert p.create_hold(GBP(1099), idempotency_key="d", metadata={}).status == "declined"


def test_stripe_wrapper_refuses_live_keys():
    with pytest.raises(ProviderError):
        StripeProvider("sk_live_abc")
    with pytest.raises(ValidationError):
        Settings(STRIPE_SECRET_KEY="sk_live_abc")  # type: ignore[call-arg]


def test_stripe_wrapper_sends_manual_capture_and_idempotency_key():
    sp = StripeProvider("sk_test_dummy")
    seen = {}

    def create(params, options):
        seen["params"], seen["options"] = params, options
        return SimpleNamespace(id="pi_123", status="requires_capture")

    sp._client = SimpleNamespace(v1=SimpleNamespace(payment_intents=SimpleNamespace(create=create)))
    hold = sp.create_hold(GBP(850), idempotency_key="ag_1:k:hold", metadata={"payment_id": "p"})
    assert hold.ref == "pi_123" and hold.status == "requires_capture"
    assert seen["params"]["capture_method"] == "manual"
    assert seen["params"]["amount"] == 850 and seen["params"]["currency"] == "gbp"
    assert seen["params"]["payment_method"] == "pm_card_visa"
    assert seen["options"] == {"idempotency_key": "ag_1:k:hold"}


@pytest.mark.stripe_live_test
@pytest.mark.skipif(
    not os.environ.get("STRIPE_SECRET_KEY", "").startswith("sk_test_"),
    reason="set STRIPE_SECRET_KEY=sk_test_... to run against Stripe test mode",
)
def test_stripe_test_mode_round_trip():  # pragma: no cover - network
    import uuid

    sp = StripeProvider(os.environ["STRIPE_SECRET_KEY"])
    k = str(uuid.uuid4())
    h = sp.create_hold(GBP(850), idempotency_key=k, metadata={"test": "agentspend"})
    assert h.status == "requires_capture"
    again = sp.create_hold(GBP(850), idempotency_key=k, metadata={"test": "agentspend"})
    assert again.ref == h.ref  # Stripe replayed the first response
    c = sp.capture(h.ref, amount=GBP(700), idempotency_key=k + ":capture")
    assert c.status == "succeeded" and c.captured == GBP(700)


def test_stripe_wrapper_capture_passes_amount_and_key():
    sp = StripeProvider("sk_test_dummy")
    seen = {}

    def capture(ref, params, options):
        seen.update(ref=ref, params=params, options=options)
        return SimpleNamespace(
            id=ref, status="succeeded", amount=1000, amount_received=700, currency="gbp"
        )

    sp._client = SimpleNamespace(
        v1=SimpleNamespace(payment_intents=SimpleNamespace(capture=capture))
    )
    h = sp.capture("pi_1", amount=GBP(700), idempotency_key="pay_1:capture")
    assert seen == {
        "ref": "pi_1",
        "params": {"amount_to_capture": 700},
        "options": {"idempotency_key": "pay_1:capture"},
    }
    assert h.status == "succeeded" and h.captured == GBP(700)


def test_stripe_wrapper_separates_refusals_from_unknown_outcomes():
    """A timeout may hide a hold that was placed; a refusal cannot. Stubbed, no network."""
    import stripe

    sp = StripeProvider("sk_test_dummy")

    def raises(exc):
        def create(params, options):
            raise exc

        intents = SimpleNamespace(create=create)
        sp._client = SimpleNamespace(v1=SimpleNamespace(payment_intents=intents))
        with pytest.raises(ProviderError) as got:
            sp.create_hold(GBP(850), idempotency_key="k", metadata={})
        return type(got.value)

    assert raises(stripe.APIConnectionError("timeout")) is ProviderOutcomeUnknownError
    assert raises(stripe.APIError("oops", http_status=500)) is ProviderOutcomeUnknownError
    assert raises(stripe.IdempotencyError("busy", http_status=409)) is ProviderOutcomeUnknownError
    assert raises(stripe.InvalidRequestError("bad", param="amount")) is ProviderError
