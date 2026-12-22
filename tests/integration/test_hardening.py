"""M6 hardening through the real services: velocity rule, per-agent lock, wallet check."""

from __future__ import annotations

import threading
from collections import Counter
from datetime import timedelta

import pytest

from agentspend.auth import new_id
from agentspend.core.idempotency import LEASE
from agentspend.db import Owner, PaymentAttempt, session_scope
from agentspend.money import Money
from agentspend.services.locks import AgentLocks
from tests.integration.test_concurrency import T0, make_world, race
from tests.integration.test_crash_recovery import Crash, FlakyProvider


@pytest.fixture
def world(tmp_path):
    w = make_world(tmp_path, FlakyProvider())
    yield w
    w.svc.sessions.kw["bind"].dispose()


VELOCITY = {"velocity_limits": [{"max_attempts": 3, "window": "PT1H"}]}


# ------------------------------------------------------------------ velocity
def test_splitting_a_purchase_hits_the_velocity_limit(world):
    a = world.add_agent(**VELOCITY)
    got = [world.pay(400, f"k{i}", a) for i in range(5)]
    assert [g[0] for g in got] == [201, 201, 201, 403, 403]
    assert got[3][1]["reasons"] == ["over_velocity_limit"]
    # The two refusals did not count, so the agent recovers when the first three age out.
    world.clock[0] = T0 + timedelta(hours=1)
    assert world.pay(400, "later", a)[0] == 201


def test_denied_attempts_count_but_retries_of_one_key_do_not(world):
    a = world.add_agent(**VELOCITY)
    assert world.pay(2500, "over-cap", a)[0] == 403
    for _ in range(5):
        assert world.pay(400, "same", a)[0] == 201
    assert world.pay(400, "third", a)[0] == 201
    assert world.pay(400, "fourth", a)[1]["reasons"] == ["over_velocity_limit"]


def test_parallel_burst_cannot_beat_the_velocity_limit(world):
    a = world.add_agent(**VELOCITY)
    out = race(*[lambda i=i: world.pay(100, f"k{i}", a)[0] for i in range(10)])
    assert Counter(out) == {201: 3, 403: 7}


def test_owner_approval_is_not_an_attempt(world):
    a = world.add_agent(**VELOCITY)
    ids = [world.pay(1600, f"k{i}", a)[1]["id"] for i in range(3)]
    assert world.svc.approve(world.owner_id, ids[0])["status"] == "authorised"


# ------------------------------------------------------------------ wallet
@pytest.fixture
def poor(world):
    """A second owner with 20.00 in the wallet and two agents sharing it."""
    owner = new_id("ow")
    with session_scope(world.svc.sessions) as s:
        s.add(Owner(id=owner, name="poor", api_key_hash=owner))
    world.owner_id = owner
    world.svc.top_up(owner, Money(2_000, "GBP"))
    world.agent_id = world.add_agent()
    return world


def test_wallet_cannot_go_negative(poor):
    assert poor.pay(1200, "a")[0] == 201
    status, body = poor.pay(801, "b")
    assert status == 403 and body["reasons"] == ["insufficient_funds"]
    assert poor.pay(800, "c")[0] == 201
    assert poor.balances()[f"owner:{poor.owner_id}:wallet"] == 0


def test_two_agents_cannot_spend_the_same_wallet_twice(poor):
    """Each agent has its own cap and its own lock, but the wallet is shared."""
    b = poor.add_agent()
    out = race(
        *[lambda i=i: poor.pay(900, f"a{i}")[0] for i in range(4)],
        *[lambda i=i: poor.pay(900, f"b{i}", b)[0] for i in range(4)],
    )
    assert Counter(out) == {201: 2, 403: 6}
    assert poor.balances()[f"owner:{poor.owner_id}:wallet"] == 200
    poor.check_books()


def test_money_in_flight_is_not_available(poor):
    poor.provider.fail["hold"] = ("after", Crash())
    with pytest.raises(Crash):
        poor.pay(1400, "lost")
    assert poor.balances().get(f"owner:{poor.owner_id}:wallet") == 2_000  # ledger: untouched
    assert poor.pay(700, "x")[1]["reasons"] == ["insufficient_funds"]
    poor.clock[0] = T0 + LEASE
    poor.svc.recover_in_flight()
    assert poor.pay(600, "y")[0] == 201
    poor.check_books()


def test_approval_rechecks_the_wallet(poor):
    pid = poor.pay(1800, "big")[1]["id"]
    assert poor.pay(500, "small")[0] == 201
    r = poor.svc.approve(poor.owner_id, pid)
    assert r["status"] == "denied" and r["reasons"] == ["insufficient_funds"]


def test_wallet_check_can_be_switched_off(poor):
    poor.svc.require_funded_wallet = False
    assert [poor.pay(1500, f"k{i}")[0] for i in range(3)] == [201] * 3
    assert poor.balances()[f"owner:{poor.owner_id}:wallet"] == -2_500


# ------------------------------------------------------------------ per-agent lock
def test_agent_lock_excludes_the_same_agent_only():
    locks, inside, peak = AgentLocks(), [0], [0]

    def work():
        with locks.hold("a"):
            inside[0] += 1
            peak[0] = max(peak[0], inside[0])
            threading.Event().wait(0.002)
            inside[0] -= 1

    with locks.hold("b"):
        assert not [r for r in race(*[work] * 10) if r]
    assert peak == [1]


def test_agent_lock_is_released_after_an_error():
    locks = AgentLocks()
    with pytest.raises(RuntimeError), locks.hold("a"):
        raise RuntimeError
    with locks.hold("a"):
        pass


def test_payments_wait_for_their_own_agents_lock(world):
    b = world.add_agent()
    done = threading.Event()

    def pay_a():
        world.pay(500, "a")
        done.set()

    with world.svc.locks.hold(world.agent_id):
        t = threading.Thread(target=pay_a)
        t.start()
        assert world.pay(500, "b", b)[0] == 201  # another agent is not held up
        assert not done.wait(0.3)
        assert world.count(PaymentAttempt, PaymentAttempt.agent_id == world.agent_id) == 0
    t.join(10)
    assert done.is_set()
