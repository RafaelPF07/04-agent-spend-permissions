"""Attempts to break the payment flow with parallel requests, on a real SQLite file.

Every test here uses a database FILE: an in-memory database has one shared connection, so
it cannot show a race. The provider sleeps to hold the race window open.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from agentspend.auth import new_id
from agentspend.core import policy
from agentspend.core.idempotency import RequestInProgressError
from agentspend.db import (
    Agent,
    MandateRow,
    Owner,
    PaymentAttempt,
    init_db,
    make_engine,
    make_session_factory,
    session_scope,
)
from agentspend.money import Money
from agentspend.payments.provider import FakeProvider
from agentspend.schemas import AuthoriseRequest, MandateSpec
from agentspend.services.mapping import spec_to_rules
from agentspend.services.payments import InvalidStateError, PaymentService
from agentspend.services.stores import SqlLedger, verify_audit

T0 = datetime(2026, 10, 21, 12, tzinfo=UTC)


class SlowProvider(FakeProvider):
    def create_hold(self, *a, **kw):
        time.sleep(0.02)
        return super().create_hold(*a, **kw)

    def capture(self, *a, **kw):
        time.sleep(0.02)
        return super().capture(*a, **kw)

    def cancel(self, *a, **kw):
        time.sleep(0.02)
        return super().cancel(*a, **kw)


@dataclass
class World:
    svc: PaymentService
    provider: FakeProvider
    owner_id: str
    agent_id: str
    clock: list[datetime]

    def add_agent(self, **rules) -> str:
        agent_id = new_id("ag")
        spec = MandateSpec(
            **{
                "agent_id": agent_id,
                "valid_from": T0 - timedelta(hours=1),
                "valid_until": T0 + timedelta(days=60),
                "allowed_categories": ["groceries"],
                "per_transaction_max_minor": 2000,
                "rolling_limits": [{"cap_minor": 5000, "window": "P7D"}],
                "approval_threshold_minor": 1500,
                **rules,
            }
        )
        with session_scope(self.svc.sessions) as s:
            s.add(Agent(id=agent_id, owner_id=self.owner_id, name="a", api_key_hash=agent_id))
            s.flush()
            s.add(
                MandateRow(
                    id=new_id("md"),
                    owner_id=self.owner_id,
                    agent_id=agent_id,
                    currency="GBP",
                    rules=spec_to_rules(spec),
                    valid_from=spec.valid_from,
                    valid_until=spec.valid_until,
                )
            )
        return agent_id

    def pay(self, amount: int, key: str, agent_id: str | None = None):
        req = AuthoriseRequest(merchant_id="tesco", amount_minor=amount)
        return self.svc.authorise(agent_id or self.agent_id, req, key)

    def balances(self) -> dict[str, int]:
        with session_scope(self.svc.sessions) as s:
            return {k: v.amount for k, v in SqlLedger(s).load().trial_balance().items()}

    def count(self, model, *where) -> int:
        with session_scope(self.svc.sessions) as s:
            return s.scalar(select(func.count()).select_from(model).where(*where)) or 0

    def attempt(self, payment_id: str) -> PaymentAttempt:
        with session_scope(self.svc.sessions) as s:
            a = s.get(PaymentAttempt, payment_id)
            assert a is not None
            return a

    def check_books(self) -> None:
        """Holds in the ledger equal open holds in the table; the audit chain is intact."""
        with session_scope(self.svc.sessions) as s:
            assert verify_audit(s).ok
            open_holds = s.scalar(
                select(func.coalesce(func.sum(PaymentAttempt.amount_minor), 0)).where(
                    PaymentAttempt.status == "authorised"
                )
            )
        held = sum(v for k, v in self.balances().items() if k.endswith(":holds"))
        assert held == open_holds


def make_world(path, provider: FakeProvider | None = None) -> World:
    engine = make_engine(f"sqlite:///{(path / 'race.db').as_posix()}")
    init_db(engine)
    sessions = make_session_factory(engine)
    provider = provider or SlowProvider()
    clock = [T0]
    owner_id = new_id("ow")
    with session_scope(sessions) as s:
        s.add(Owner(id=owner_id, name="o", api_key_hash=owner_id))
    svc = PaymentService(sessions=sessions, provider=provider, now=lambda: clock[0])
    svc.top_up(owner_id, Money(100_000, "GBP"))
    w = World(svc, provider, owner_id, "", clock)
    w.agent_id = w.add_agent()
    return w


@pytest.fixture
def world(tmp_path):
    w = make_world(tmp_path)
    yield w
    w.svc.sessions.kw["bind"].dispose()


def race(*jobs: Callable[[], object]) -> list[object]:
    """Run the jobs at the same moment; return each result or the exception it raised."""
    barrier = threading.Barrier(len(jobs))
    out: list[object] = [None] * len(jobs)

    def run(i: int) -> None:
        barrier.wait()
        try:
            out[i] = jobs[i]()
        except Exception as exc:
            out[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(jobs))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def test_parallel_payments_cannot_overspend_the_cap(world):
    """Twelve different £13.00 purchases at once against a £50.00 cap: exactly 3 fit."""
    out = race(*[lambda i=i: world.pay(1300, f"k{i}") for i in range(12)])
    assert Counter(r[0] if isinstance(r, tuple) else repr(r) for r in out) == {201: 3, 403: 9}
    assert len(world.provider.calls) == 3
    assert world.balances()[f"agent:{world.agent_id}:holds"] == 3900
    world.check_books()


def test_two_requests_that_decide_at_the_same_moment(world, monkeypatch):
    """The exact overspend interleaving, forced rather than hoped for.

    Both requests must finish evaluate() before either writes. If nothing serialises them,
    they meet at the barrier, both see £40.00 spent and both approve. With the write lock
    the second cannot reach evaluate(), so the barrier times out and the first proceeds.
    """
    world.pay(1400, "a")
    world.pay(1400, "b")
    world.pay(1200, "c")
    real, meeting = policy.evaluate, threading.Barrier(2)

    def evaluate_then_wait(*args, **kw):
        result = real(*args, **kw)
        with contextlib.suppress(threading.BrokenBarrierError):
            meeting.wait(timeout=1)
        return result

    monkeypatch.setattr(policy, "evaluate", evaluate_then_wait)
    out = race(lambda: world.pay(1000, "x"), lambda: world.pay(1000, "y"))
    assert sorted(r[0] for r in out) == [201, 403]
    world.check_books()


def test_same_key_race_places_one_hold(world):
    out = race(*[lambda: world.pay(850, "same") for _ in range(12)])
    bodies = [r[1]["id"] for r in out if isinstance(r, tuple)]
    others = [r for r in out if not isinstance(r, tuple)]
    assert len(set(bodies)) == 1
    assert all(isinstance(e, RequestInProgressError) for e in others), others
    assert world.count(PaymentAttempt) == 1 and len(world.provider.calls) == 1
    assert world.pay(850, "same")[1]["id"] == bodies[0]


def test_parallel_approvals_cannot_overspend_the_cap(world):
    """Five pending £18.00 purchases approved at once: only two fit under £50.00."""
    ids = [world.pay(1800, f"k{i}")[1]["id"] for i in range(5)]
    out = race(*[lambda p=p: world.svc.approve(world.owner_id, p) for p in ids])
    assert Counter(r["status"] if isinstance(r, dict) else repr(r) for r in out) == {
        "authorised": 2,
        "denied": 3,
    }
    world.check_books()


def test_double_click_on_approve(world):
    pid = world.pay(1800, "k")[1]["id"]
    out = race(*[lambda: world.svc.approve(world.owner_id, pid) for _ in range(6)])
    assert sum(isinstance(r, dict) for r in out) == 1
    assert all(isinstance(r, (dict, InvalidStateError)) for r in out), out
    assert len(world.provider.calls) == 1
    world.check_books()


def test_parallel_captures_post_the_ledger_once(world):
    pid = world.pay(850, "k")[1]["id"]
    out = race(*[lambda: world.svc.capture(world.agent_id, pid, 800) for _ in range(6)])
    assert sum(isinstance(r, dict) for r in out) == 1
    assert all(isinstance(r, (dict, InvalidStateError)) for r in out), out
    b = world.balances()
    assert b[f"agent:{world.agent_id}:holds"] == 0 and b["merchant:tesco:payable"] == 800
    assert b[f"owner:{world.owner_id}:wallet"] == 100_000 - 800


def test_capture_and_void_race_has_one_winner(world):
    for i in range(5):
        pid = world.pay(500, f"k{i}")[1]["id"]
        out = race(
            lambda p=pid: world.svc.capture(world.agent_id, p, None),
            lambda p=pid: world.svc.void(world.owner_id, p),
        )
        assert sum(isinstance(r, dict) for r in out) == 1, out
        assert world.balances()[f"agent:{world.agent_id}:holds"] == 0
    world.check_books()


def test_late_approval_counts_from_when_the_money_was_committed(world):
    """Requests from 8 days ago, approved today, must use up TODAY's 7-day window."""
    ids = [world.pay(1800, f"k{i}")[1]["id"] for i in range(4)]
    world.clock[0] = T0 + timedelta(days=8)
    got = [world.svc.approve(world.owner_id, p)["status"] for p in ids]
    assert got == ["authorised", "authorised", "denied", "denied"]
    assert world.pay(1401, "new")[0] == 403  # 36.00 already committed; 14.00 left
    assert world.pay(1400, "new2")[0] == 201
