"""Regression tests for the problems found in the December 2026 review (docs/DECISIONS.md, D17-D20).

Each test of a bug failed on the code before its fix. The last two cover new features.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from agentspend import cli
from agentspend.api.app import create_app
from agentspend.auth import KeyKind, generate_api_key, hash_api_key
from agentspend.cli import _keep_recovering
from agentspend.config import Settings, get_settings
from agentspend.core.idempotency import LEASE
from agentspend.db import (
    Agent,
    Owner,
    init_db,
    make_engine,
    make_session_factory,
    session_scope,
)
from agentspend.demo.seed import seed
from agentspend.money import Money
from agentspend.payments.provider import ProviderOutcomeUnknownError
from tests.conftest import demo_mandate_json
from tests.integration.test_concurrency import T0, make_world
from tests.integration.test_crash_recovery import Crash, FlakyProvider, cancel_event


@pytest.fixture
def world(tmp_path):
    w = make_world(tmp_path, FlakyProvider())
    yield w
    w.svc.sessions.kw["bind"].dispose()


def add_people(app, owner_id: str, agent_id: str) -> tuple[dict[str, str], dict[str, str]]:
    owner_key, agent_key = generate_api_key(KeyKind.OWNER), generate_api_key(KeyKind.AGENT)
    with session_scope(app.state.sessions) as s:
        s.add(Owner(id=owner_id, name=owner_id, api_key_hash=hash_api_key(owner_key)))
        s.flush()
        s.add(Agent(id=agent_id, owner_id=owner_id, name="a", api_key_hash=hash_api_key(agent_key)))
    app.state.payments.top_up(owner_id, Money(100_000, "GBP"))
    return {"Authorization": f"Bearer {owner_key}"}, {"Authorization": f"Bearer {agent_key}"}


def pay(client, agent, merchant="tesco", amount=500):
    headers = {**agent, "Idempotency-Key": str(uuid.uuid4())}
    body = {"merchant_id": merchant, "amount_minor": amount}
    return client.post("/v1/agent/payments", headers=headers, json=body)


@pytest.fixture
def web(tmp_path):
    app = create_app(
        Settings(
            database_url=f"sqlite:///{(tmp_path / 'web.db').as_posix()}", payment_provider="fake"
        )
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    app.state.engine.dispose()


# ------------------------------------------------------------------ clock
def test_clock_stepping_back_does_not_reset_the_rolling_cap(world):
    """A time sync can move the clock back. Spends then lie in the "future", outside the
    window, and the whole cap was free again."""
    assert [world.pay(1500, f"k{i}")[0] for i in range(3)] == [201] * 3
    world.clock[0] = T0 - timedelta(seconds=1)
    assert world.pay(1500, "after")[1]["reasons"] == ["over_rolling_limit"]
    assert world.pay(500, "fits")[0] == 201


def test_clock_stepping_back_does_not_reset_the_velocity_limit(world):
    a = world.add_agent(velocity_limits=[{"max_attempts": 2, "window": "PT1H"}])
    assert [world.pay(100, f"k{i}", a)[0] for i in range(2)] == [201] * 2
    world.clock[0] = T0 - timedelta(seconds=1)
    assert world.pay(100, "after", a)[1]["reasons"] == ["over_velocity_limit"]


# ------------------------------------------------------------------ tenants
def test_owner_sees_only_their_own_audit_events(web):
    alice, agent_a = add_people(web.app, "ow_alice", "ag_alice")
    bob, _ = add_people(web.app, "ow_bob", "ag_bob")
    body = demo_mandate_json("ag_alice")
    assert web.post("/v1/owner/mandates", json=body, headers=alice).status_code == 201
    pid = pay(web, agent_a).json()["id"]
    web.app.state.payments.recover_in_flight()
    web.post("/v1/owner/kill-switch", json={"on": False}, headers=alice)

    seen = web.get("/v1/owner/audit", headers=bob).json()
    text = str(seen)
    assert "ag_alice" not in text and pid not in text and "ow_alice" not in text
    assert [e["action"] for e in seen] == ["kill_switch.global", "wallet.top_up"]
    assert [e["action"] for e in web.get("/v1/owner/audit", headers=alice).json()] == [
        "kill_switch.global",
        "payment.authorised",
        "payment.authorising",
        "mandate.created",
        "wallet.top_up",
    ]


# ------------------------------------------------------------------ mandate typos
@pytest.mark.parametrize("field", ["blocked_merchants", "allowed_merchants"])
def test_unknown_merchant_in_a_mandate_is_refused(web, field):
    """Blocking "Tesco" (capital T) blocked nothing: the registry id is "tesco"."""
    owner, _ = add_people(web.app, "ow_1", "ag_1")
    body = demo_mandate_json("ag_1", **{field: ["Tesco"]})
    r = web.post("/v1/owner/mandates", json=body, headers=owner)
    assert r.status_code == 422 and "Tesco" in r.text


def test_unencodable_text_is_a_422(web):
    _, agent = add_people(web.app, "ow_1", "ag_1")
    r = web.post(
        "/v1/agent/payments",
        headers={**agent, "Idempotency-Key": "k", "Content-Type": "application/json"},
        content=b'{"merchant_id": "\\ud800", "amount_minor": 500}',
    )
    assert r.status_code == 422


# ------------------------------------------------------------------ webhooks out of order
def test_cancel_webhook_that_arrives_before_we_know_the_hold(world):
    """Crash after the hold, then the provider cancels it, then we recover. The webhook named
    a hold we had not recorded yet, so it was dropped and £8.50 stayed held for good."""
    world.provider.fail["hold"] = ("after", Crash())
    with pytest.raises(Crash):
        world.pay(850, "k")
    ref = world.provider.calls[0][1]
    assert world.svc.on_provider_event(cancel_event(ref)) == (False, False)
    [(pid, status)] = world.svc.recover_in_flight(older_than=timedelta(0))
    assert status == "voided"
    assert world.balances()[f"agent:{world.agent_id}:holds"] == 0
    assert world.pay(850, "k")[1]["id"] == pid
    world.check_books()


# ------------------------------------------------------------------ restart
def test_holds_survive_a_server_restart_with_the_fake_provider(tmp_path):
    """The default provider kept holds in memory: after a restart every open hold answered
    502 to both capture and void, so its money could never be released."""
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'r.db').as_posix()}", payment_provider="fake"
    )
    first = create_app(settings)
    owner, agent = add_people(first, "ow_1", "ag_1")
    with TestClient(first) as c:
        body = demo_mandate_json("ag_1")
        assert c.post("/v1/owner/mandates", json=body, headers=owner).status_code == 201
        a, b = pay(c, agent).json()["id"], pay(c, agent).json()["id"]
    first.state.engine.dispose()

    second = create_app(settings)
    with TestClient(second) as c:
        r = c.post(f"/v1/agent/payments/{a}/capture", json={"amount_minor": 400}, headers=agent)
        assert r.status_code == 200, r.text
        assert c.post(f"/v1/owner/payments/{b}/void", headers=owner).status_code == 200
    second.state.engine.dispose()


def test_percent_encoded_database_url_names_one_folder(tmp_path, monkeypatch):
    """SQLAlchemy decodes "my%20data", our own path handling did not: it made a second folder,
    literally called "my%20data", and put the fake provider's file there."""
    monkeypatch.chdir(tmp_path)
    app = create_app(Settings(database_url="sqlite:///my%20data/a.db", payment_provider="fake"))
    app.state.engine.dispose()
    app.state.provider.close()
    assert [p.name for p in tmp_path.iterdir()] == ["my data"]
    assert (tmp_path / "my data" / "a.db.fake-provider").exists()


# ------------------------------------------------------------------ timeouts without a client retry
def test_running_server_finishes_an_approval_that_timed_out(world):
    """Approve, capture and void have no idempotency key to retry with. After a timeout they
    answered 409 until somebody restarted the server or ran ``agentspend recover``."""
    pid = world.pay(1800, "k")[1]["id"]
    world.provider.fail["hold"] = ("after", ProviderOutcomeUnknownError("timeout"))
    with pytest.raises(ProviderOutcomeUnknownError):
        world.svc.approve(world.owner_id, pid)
    world.clock[0] = T0 + LEASE
    stop = threading.Event()
    t = threading.Thread(target=_keep_recovering, args=(world.svc, stop, 0.01))
    t.start()
    deadline = time.monotonic() + 10
    while world.attempt(pid).status == "authorising" and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.set()
    t.join()
    assert world.attempt(pid).status == "authorised"
    assert len(world.provider.calls) == 1
    world.check_books()


# ------------------------------------------------------------------ audit anchor and demo command
def test_verify_audit_with_an_anchor_catches_a_cut_tail(tmp_path, monkeypatch, capsys):
    db = tmp_path / "a.db"
    engine = make_engine(f"sqlite:///{db.as_posix()}")
    init_db(engine)
    seed(make_session_factory(engine))
    engine.dispose()
    monkeypatch.setenv("AGENTSPEND_DATABASE_URL", f"sqlite:///{db.as_posix()}")
    get_settings.cache_clear()
    try:
        assert cli.main(["verify-audit"]) == 0
        head = capsys.readouterr().out.split("head=")[1].strip()
        assert cli.main(["verify-audit", "--anchor", head]) == 0
        with contextlib.closing(sqlite3.connect(db)) as raw:
            raw.execute("DROP TRIGGER trg_audit_events_no_delete")
            raw.execute("DELETE FROM audit_events WHERE seq = 1")
            raw.commit()
        assert cli.main(["verify-audit"]) == 0  # a shorter chain is still a valid chain
        capsys.readouterr()
        assert cli.main(["verify-audit", "--anchor", head]) == 1
        assert "cut short" in capsys.readouterr().out
        with pytest.raises(SystemExit):
            cli.main(["verify-audit", "--anchor", "nonsense"])
    finally:
        get_settings.cache_clear()


def test_demo_runs_with_one_command(capsys):
    assert cli.main(["demo"]) == 0
    out = capsys.readouterr().out
    assert "12/12 agent outcomes as expected" in out and "intact: True" in out
