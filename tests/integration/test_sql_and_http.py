"""The SQL stores and the HTTP layer under load, on a real SQLite file."""

from __future__ import annotations

import shutil
import sqlite3
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from agentspend import cli
from agentspend.api.app import create_app
from agentspend.auth import KeyKind, generate_api_key, hash_api_key
from agentspend.config import Settings, get_settings
from agentspend.core.idempotency import (
    LEASE,
    RETENTION,
    RequestInProgressError,
    StoredResponse,
    begin,
    complete,
)
from agentspend.core.ledger import AccountType, MixedCurrencyError, UnknownAccountError
from agentspend.db import (
    Agent,
    IdempotencyRow,
    Owner,
    PaymentAttempt,
    init_db,
    make_engine,
    make_session_factory,
    session_scope,
)
from agentspend.demo.seed import seed
from agentspend.money import Money
from agentspend.services.stores import SqlIdempotencyStore, SqlLedger, entry, verify_audit
from tests.conftest import demo_mandate_json
from tests.integration.test_concurrency import make_world, race

NOW = datetime(2026, 10, 21, 12, tzinfo=UTC)
FP = "a" * 64


@pytest.fixture
def sessions(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 's.db').as_posix()}")
    init_db(engine)
    yield make_session_factory(engine)
    engine.dispose()


# ------------------------------------------------------------------ idempotency on SQLite
@pytest.mark.parametrize("read_only", [False, True], ids=["write lock", "no write lock"])
@pytest.mark.parametrize("age", [None, LEASE, RETENTION], ids=["new", "dead", "expired"])
def test_one_winner_on_sqlite(sessions, age, read_only):
    """With the write lock: one winner, everyone else a clean 409. Without it, the
    compare-and-swap still allows one winner; the others may get "database is locked"."""
    if age is not None:
        with session_scope(sessions) as s:
            begin(SqlIdempotencyStore(s), scope="s", key="k", request_fingerprint=FP, now=NOW)

    def claim():
        with session_scope(sessions, read_only=read_only) as s:
            store, now = SqlIdempotencyStore(s), NOW + (age or timedelta(0))
            return begin(store, scope="s", key="k", request_fingerprint=FP, now=now).is_new

    out = race(*[claim for _ in range(12)])
    assert out.count(True) == 1
    allowed = (RequestInProgressError, OperationalError) if read_only else RequestInProgressError
    assert all(r is True or isinstance(r, allowed) for r in out), out
    with session_scope(sessions, read_only=True) as s:
        assert s.query(IdempotencyRow).count() == 1


def test_sql_store_round_trip_and_stale_swaps(sessions):
    with session_scope(sessions) as s:
        store = SqlIdempotencyStore(s)
        old = begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW).claim
        assert store.get("s", "k") == old
        new = begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW + LEASE).claim
        assert not store.insert_if_absent(old)
        assert not store.replace_if_unchanged(old, old)
        assert not store.delete_if_unchanged(old)
        assert store.get("s", "k") == new
        complete(store, scope="s", key="k", response=StoredResponse(201, {"id": "p"}))
        r = begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW + LEASE)
        assert r.replay == StoredResponse(201, {"id": "p"})
        # expiry replaces the record and must clear the old response
        begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW + RETENTION)
        fresh = store.get("s", "k")
        assert fresh is not None and fresh.response is None
        assert store.delete_if_unchanged(fresh) and store.get("s", "k") is None


# ------------------------------------------------------------------ ledger
def test_sql_ledger_applies_the_core_account_rules(sessions):
    with session_scope(sessions) as s:
        led = SqlLedger(s)
        led.ensure_account("a", AccountType.LIABILITY, "GBP")
        led.ensure_account("b", AccountType.LIABILITY, "GBP")
        with pytest.raises(UnknownAccountError):
            led.post(entry("1", NOW, "x", None, "a", "nope", Money(1, "GBP")))
        # Append-only: a wrong-currency row could never be removed and would break replay.
        with pytest.raises(MixedCurrencyError):
            led.post(entry("2", NOW, "x", None, "a", "b", Money(1, "EUR")))
        led.post(entry("3", NOW, "x", None, "a", "b", Money(5, "GBP")))
        assert led.load().balance("b") == Money(5, "GBP")


# ------------------------------------------------------------------ tamper test on a COPY
def test_verify_audit_command_catches_a_tampered_copy(tmp_path, monkeypatch, capsys):
    original, copy = tmp_path / "agentspend.db", tmp_path / "copy.db"

    def verify(db) -> tuple[int, str]:
        monkeypatch.setenv("AGENTSPEND_DATABASE_URL", f"sqlite:///{db.as_posix()}")
        get_settings.cache_clear()
        try:
            return cli.main(["verify-audit"]), capsys.readouterr().out
        finally:
            get_settings.cache_clear()

    engine = make_engine(f"sqlite:///{original.as_posix()}")
    init_db(engine)
    seed(make_session_factory(engine))
    with engine.connect() as c:
        c.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    engine.dispose()
    shutil.copy(original, copy)
    assert verify(copy)[0] == 0

    with sqlite3.connect(copy) as db:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("UPDATE audit_events SET payload = '{}' WHERE seq = 1")
        db.execute("DROP TRIGGER trg_audit_events_no_update")
        db.execute(
            """UPDATE audit_events SET payload = '{"amount_minor":1,"currency":"GBP"}'
               WHERE seq = 1"""
        )
    db.close()
    code, out = verify(copy)
    assert code == 1 and "ok=False" in out and "first_bad_seq=1" in out
    assert verify(original)[0] == 0


# ------------------------------------------------------------------ over HTTP
@pytest.fixture
def web(tmp_path):
    url = f"sqlite:///{(tmp_path / 'web.db').as_posix()}"
    app = create_app(Settings(database_url=url, payment_provider="fake"))
    owner_key, agent_key = generate_api_key(KeyKind.OWNER), generate_api_key(KeyKind.AGENT)
    with session_scope(app.state.sessions) as s:
        s.add(Owner(id="ow_1", name="o", api_key_hash=hash_api_key(owner_key)))
        s.flush()
        s.add(Agent(id="ag_1", owner_id="ow_1", name="a", api_key_hash=hash_api_key(agent_key)))
    app.state.payments.top_up("ow_1", Money(100_000, "GBP"))
    with TestClient(app) as client:
        client.owner = {"Authorization": f"Bearer {owner_key}"}
        client.agent = {"Authorization": f"Bearer {agent_key}"}
        yield client
    app.state.engine.dispose()


def pay(client, amount=1300, currency="GBP", key=None):
    return client.post(
        "/v1/agent/payments",
        headers={**client.agent, "Idempotency-Key": key or str(uuid.uuid4())},
        json={"merchant_id": "tesco", "amount_minor": amount, "currency": currency},
    )


def test_http_flood_neither_overspends_nor_deadlocks(web):
    """60 purchases, 20 dashboard polls and 10 freeze clicks at once.

    More requests than worker threads or default pool connections: if a request held one
    connection while waiting for another, or a lock while waiting for a thread, this would
    stall for 30 s and then fail.
    """
    assert (
        web.post(
            "/v1/owner/mandates", json=demo_mandate_json("ag_1"), headers=web.owner
        ).status_code
        == 201
    )
    jobs = [lambda: pay(web).status_code for _ in range(60)]
    jobs += [lambda: web.get("/v1/owner/payments", headers=web.owner).status_code] * 20
    jobs += [lambda: web.post("/v1/owner/agents/ag_1/unfreeze", headers=web.owner).status_code] * 10
    got = Counter(race(*jobs))
    assert got == {201: 3, 403: 57, 200: 30}
    with session_scope(web.app.state.sessions) as s:
        assert verify_audit(s).ok
        assert s.query(PaymentAttempt).count() == 60


def test_second_overlapping_mandate_is_refused(web):
    def create(**kw):
        body = demo_mandate_json("ag_1", **kw)
        return web.post("/v1/owner/mandates", json=body, headers=web.owner)

    # Two clicks at once: without the lock both could pass the check.
    got = race(*[lambda: create().status_code for _ in range(4)])
    assert sorted(got) == [201, 409, 409, 409]
    assert create(currency="EUR").status_code == 201
    mid = web.get("/v1/owner/mandates", headers=web.owner).json()[0]["id"]
    web.post(f"/v1/owner/mandates/{mid}/revoke", headers=web.owner)
    assert create().status_code == 201


def test_two_currencies_do_not_share_accounts(web):
    for cur in ("GBP", "EUR"):
        web.app.state.payments.top_up("ow_1", Money(5_000, cur))
        body = demo_mandate_json("ag_1", currency=cur)
        assert web.post("/v1/owner/mandates", json=body, headers=web.owner).status_code == 201
        assert pay(web, 1000, cur).status_code == 201
    r = web.get("/v1/owner/balances", headers=web.owner)
    assert r.status_code == 200
    got = {b["account"]: (b["amount_minor"], b["currency"]) for b in r.json()}
    assert got["owner:ow_1:wallet"] == (104_000, "GBP")
    assert got["owner:ow_1:wallet:EUR"] == (4_000, "EUR")
    assert got["agent:ag_1:holds:EUR"] == (1_000, "EUR")


def test_active_hours_mandate_over_http(web):
    """Fails on Windows without the tzdata package: no time zone database to look in."""
    hours = {"start": "00:00", "end": "23:59:59.999999", "tz": "Europe/London"}
    body = demo_mandate_json("ag_1", active_hours=hours)
    assert web.post("/v1/owner/mandates", json=body, headers=web.owner).status_code == 201
    r = pay(web, 500)
    assert r.status_code == 201 and any("active_hours" in t for t in r.json()["trace"])
    for bad in ({"start": "08:00", "end": "08:00"}, {"start": "08:00+01:00", "end": "09:00"}):
        body = demo_mandate_json("ag_1", active_hours=bad)
        assert web.post("/v1/owner/mandates", json=body, headers=web.owner).status_code == 422


def test_locked_database_is_a_503_not_a_500(web, monkeypatch):
    def locked(*_a, **_kw):
        raise OperationalError("BEGIN IMMEDIATE", {}, sqlite3.OperationalError("locked"))

    monkeypatch.setattr(type(web.app.state.payments), "_reserve", locked)
    r = pay(web, 500)
    assert r.status_code == 503 and r.json()["error"] == "database_busy"


def test_agents_have_separate_caps_and_key_spaces(tmp_path):
    w = make_world(tmp_path)
    other = w.add_agent()
    assert [w.pay(1500, f"a{i}")[0] for i in range(4)] == [201, 201, 201, 403]
    assert w.pay(1500, "a0", other)[0] == 201  # same key string, different agent
    w.check_books()
    w.svc.sessions.kw["bind"].dispose()
