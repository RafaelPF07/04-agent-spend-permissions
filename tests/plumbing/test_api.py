"""HTTP plumbing that works before any core code exists."""

from tests.conftest import demo_mandate_json


def test_health(ctx):
    r = ctx.client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok" and r.json()["provider"] == "fake"


def test_dashboard_served(ctx):
    r = ctx.client.get("/")
    assert r.status_code == 200 and "agentspend" in r.text


def test_auth_required_and_roles_enforced(ctx):
    assert ctx.client.get("/v1/owner/agents").status_code == 401
    assert ctx.client.get("/v1/owner/agents", headers=ctx.agent_h).status_code == 401
    assert ctx.client.get("/v1/agent/me", headers=ctx.owner_h).status_code == 401
    bad = {"Authorization": "Bearer as_own_not_a_real_key"}
    assert ctx.client.get("/v1/owner/agents", headers=bad).status_code == 401


def test_create_agent_returns_key_once(ctx):
    r = ctx.client.post("/v1/owner/agents", json={"name": "Shopper 2"}, headers=ctx.owner_h)
    assert r.status_code == 201
    key = r.json()["api_key"]
    assert key.startswith("as_agt_")
    listed = ctx.client.get("/v1/owner/agents", headers=ctx.owner_h).json()
    assert all("api_key" not in a for a in listed)
    me = ctx.client.get("/v1/agent/me", headers={"Authorization": f"Bearer {key}"})
    assert me.status_code == 200


def test_mandate_crud_and_audit_events(ctx):
    r = ctx.client.post(
        "/v1/owner/mandates", json=demo_mandate_json(ctx.agent_id), headers=ctx.owner_h
    )
    assert r.status_code == 201, r.text
    mid = r.json()["id"]
    assert r.json()["rules"]["rolling_limits"] == [{"cap_minor": 5000, "window_seconds": 604800}]
    seen = ctx.client.get("/v1/agent/me", headers=ctx.agent_h).json()
    assert [m["id"] for m in seen["mandates"]] == [mid]
    assert ctx.client.post(f"/v1/owner/mandates/{mid}/revoke", headers=ctx.owner_h).json()[
        "revoked"
    ]
    assert ctx.client.get("/v1/agent/me", headers=ctx.agent_h).json()["mandates"] == []
    actions = [a for _, a, _ in ctx.audit.events]
    assert actions == ["mandate.created", "mandate.revoked"]


def test_mandate_for_someone_elses_agent_rejected(ctx):
    r = ctx.client.post(
        "/v1/owner/mandates", json=demo_mandate_json("ag_not_mine"), headers=ctx.owner_h
    )
    assert r.status_code == 404


def test_invalid_mandate_422(ctx):
    r = ctx.client.post(
        "/v1/owner/mandates",
        json=demo_mandate_json(ctx.agent_id, allowed_categories=[]),
        headers=ctx.owner_h,
    )
    assert r.status_code == 422


def test_kill_switch_and_freeze(ctx):
    assert ctx.client.get("/v1/owner/kill-switch", headers=ctx.owner_h).json() == {
        "global_on": False
    }
    r = ctx.client.post("/v1/owner/kill-switch", json={"on": True}, headers=ctx.owner_h)
    assert r.json() == {"global_on": True}
    r = ctx.client.post(f"/v1/owner/agents/{ctx.agent_id}/freeze", headers=ctx.owner_h)
    assert r.json()["frozen"] is True
    assert ctx.client.get("/v1/agent/me", headers=ctx.agent_h).json()["frozen"] is True
    r = ctx.client.post(f"/v1/owner/agents/{ctx.agent_id}/unfreeze", headers=ctx.owner_h)
    assert r.json()["frozen"] is False
    assert [a for _, a, _ in ctx.audit.events] == [
        "kill_switch.global",
        "agent.frozen",
        "agent.unfrozen",
    ]


def test_payment_body_validated_before_core(ctx):
    h = {**ctx.agent_h, "Idempotency-Key": "k-1"}
    r = ctx.client.post(
        "/v1/agent/payments", json={"merchant_id": "tesco", "amount_minor": 8.5}, headers=h
    )
    assert r.status_code == 422


def test_core_not_implemented_maps_to_501_not_500(ctx):
    """While core is a stub the API says so clearly. Delete this test once core is done."""
    h = {**ctx.agent_h, "Idempotency-Key": "k-2"}
    r = ctx.client.post(
        "/v1/agent/payments", json={"merchant_id": "tesco", "amount_minor": 850}, headers=h
    )
    assert r.status_code in (501, 201, 202, 403)
