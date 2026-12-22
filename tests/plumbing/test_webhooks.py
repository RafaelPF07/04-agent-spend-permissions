import hashlib
import hmac
import json
import time

import pytest

from agentspend.payments.webhooks import WebhookVerificationError, verify_and_parse
from tests.conftest import WEBHOOK_SECRET


def sign(payload: bytes, secret: str = WEBHOOK_SECRET, ts: int | None = None) -> str:
    """Build a Stripe-Signature header the way Stripe documents it: t=..,v1=HMAC(t.body)."""
    ts = int(time.time()) if ts is None else ts
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def event(event_id="evt_1", type_="payment_intent.canceled", obj_id="pi_x") -> bytes:
    return json.dumps(
        {
            "id": event_id,
            "object": "event",
            "type": type_,
            "data": {"object": {"id": obj_id, "object": "payment_intent"}},
        }
    ).encode()


def test_valid_signature():
    body = event()
    ev = verify_and_parse(body, sign(body), WEBHOOK_SECRET)
    assert ev["id"] == "evt_1" and ev["type"] == "payment_intent.canceled"


def test_tampered_body_rejected():
    body = event()
    header = sign(body)
    with pytest.raises(WebhookVerificationError):
        verify_and_parse(body.replace(b"pi_x", b"pi_y"), header, WEBHOOK_SECRET)


def test_wrong_secret_rejected():
    body = event()
    with pytest.raises(WebhookVerificationError):
        verify_and_parse(body, sign(body, secret="whsec_other"), WEBHOOK_SECRET)


def test_stale_timestamp_rejected():
    body = event()
    with pytest.raises(WebhookVerificationError):
        verify_and_parse(body, sign(body, ts=int(time.time()) - 3600), WEBHOOK_SECRET)


def test_missing_header_or_secret():
    with pytest.raises(WebhookVerificationError):
        verify_and_parse(event(), None, WEBHOOK_SECRET)
    with pytest.raises(WebhookVerificationError):
        verify_and_parse(event(), "t=1,v1=x", "")


def test_endpoint_dedupes_by_event_id(ctx):
    body = event(event_id="evt_dupe", type_="payment_intent.succeeded")
    h = {"Stripe-Signature": sign(body), "Content-Type": "application/json"}
    r1 = ctx.client.post("/v1/webhooks/stripe", content=body, headers=h)
    r2 = ctx.client.post("/v1/webhooks/stripe", content=body, headers=h)
    assert r1.status_code == 200 and r1.json()["duplicate"] is False
    assert r2.status_code == 200 and r2.json()["duplicate"] is True


def test_endpoint_rejects_bad_signature(ctx):
    body = event()
    r = ctx.client.post(
        "/v1/webhooks/stripe", content=body, headers={"Stripe-Signature": "t=1,v1=deadbeef"}
    )
    assert r.status_code == 400
