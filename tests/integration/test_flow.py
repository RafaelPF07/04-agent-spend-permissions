"""End-to-end flow through the HTTP API. Needs ALL four core modules. xfail until then."""

import uuid

import pytest

from agentspend.demo.agent import SCENARIO, run
from tests.conftest import demo_mandate_json
from tests.plumbing.test_webhooks import sign

pytestmark = [pytest.mark.core, pytest.mark.xfail(reason="core: not implemented yet", strict=False)]


def _setup(c):
    r = c.client.post("/v1/owner/mandates", json=demo_mandate_json(c.agent_id), headers=c.owner_h)
    assert r.status_code == 201, r.text


def pay(c, amount, merchant="tesco", key=None):
    h = {**c.agent_h, "Idempotency-Key": key or str(uuid.uuid4())}
    return c.client.post(
        "/v1/agent/payments",
        headers=h,
        json={"merchant_id": merchant, "amount_minor": amount, "currency": "GBP"},
    )


def test_authorise_capture_and_ledger(full_ctx):
    c = full_ctx
    _setup(c)
    r = pay(c, 850)
    assert r.status_code == 201 and r.json()["status"] == "authorised"
    pid = r.json()["id"]
    cap = c.client.post(
        f"/v1/agent/payments/{pid}/capture", json={"amount_minor": 800}, headers=c.agent_h
    )
    assert cap.status_code == 200 and cap.json()["status"] == "captured"
    bal = {
        b["account"]: b["amount_minor"]
        for b in c.client.get("/v1/owner/balances", headers=c.owner_h).json()
    }
    assert bal[f"agent:{c.agent_id}:holds"] == 0
    assert bal[f"owner:{c.owner_id}:wallet"] == -800  # unfunded wallet: owner owes 8.00
    v = c.client.get("/v1/owner/audit/verify", headers=c.owner_h).json()
    assert v["ok"] and v["checked"] >= 3


def test_idempotent_retry_returns_same_payment(full_ctx):
    c = full_ctx
    _setup(c)
    k = str(uuid.uuid4())
    a, b = pay(c, 850, key=k), pay(c, 850, key=k)
    assert a.json()["id"] == b.json()["id"]
    assert len([x for x in c.provider.calls if x[0] == "create"]) == 1
    assert pay(c, 900, key=k).status_code == 422


def test_missing_idempotency_key_is_400(full_ctx):
    c = full_ctx
    _setup(c)
    r = c.client.post(
        "/v1/agent/payments", headers=c.agent_h, json={"merchant_id": "tesco", "amount_minor": 100}
    )
    assert r.status_code == 400


def test_approval_flow_and_recheck(full_ctx):
    c = full_ctx
    _setup(c)
    r = pay(c, 1800, merchant="sainsburys")
    assert r.status_code == 202
    pid = r.json()["id"]
    ok = c.client.post(f"/v1/owner/payments/{pid}/approve", headers=c.owner_h)
    assert ok.json()["status"] == "authorised"

    r2 = pay(c, 1700)
    c.client.post("/v1/owner/kill-switch", json={"on": True}, headers=c.owner_h)
    denied = c.client.post(f"/v1/owner/payments/{r2.json()['id']}/approve", headers=c.owner_h)
    assert denied.json()["status"] == "denied"  # approval cannot override the kill switch


def test_kill_switch_and_freeze_deny(full_ctx):
    c = full_ctx
    _setup(c)
    c.client.post(f"/v1/owner/agents/{c.agent_id}/freeze", headers=c.owner_h)
    r = pay(c, 500)
    assert r.status_code == 403 and r.json()["reasons"][0] == "kill_switch"


def test_webhook_cancel_releases_hold(full_ctx):
    c = full_ctx
    _setup(c)
    r = pay(c, 1000)
    pid = r.json()["id"]
    ref = c.provider.calls[-1][1]
    body = (
        '{"id":"evt_x","object":"event","type":"payment_intent.canceled",'
        f'"data":{{"object":{{"id":"{ref}","object":"payment_intent"}}}}}}'
    ).encode()
    w = c.client.post("/v1/webhooks/stripe", content=body, headers={"Stripe-Signature": sign(body)})
    assert w.json()["acted"] is True
    got = c.client.get(f"/v1/agent/payments/{pid}", headers=c.agent_h).json()
    assert got["status"] == "voided"


def test_demo_scenario_matches_expectations(full_ctx):
    c = full_ctx
    _setup(c)

    import agentspend.demo.agent as demo

    orig = demo.httpx.Client
    demo.httpx.Client = lambda **kw: _ClientAdapter(c.client, kw["headers"])  # type: ignore
    try:
        outcomes = run("http://test", c.agent_key, SCENARIO)
    finally:
        demo.httpx.Client = orig
    mismatches = [
        (o.step.name, o.status, o.step.expect) for o in outcomes if o.status != o.step.expect
    ]
    assert mismatches == []


class _ClientAdapter:
    def __init__(self, client, headers):
        self.c, self.h = client, headers

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, headers=None, json=None):
        return self.c.post(url, headers={**self.h, **(headers or {})}, json=json)
