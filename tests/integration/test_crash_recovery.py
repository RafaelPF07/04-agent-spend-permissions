"""Kill the process (in effect) at each point between transactions, then try to recover.

``Crash`` is a BaseException, so none of the service's ``except Exception`` clean-up runs:
the open transaction rolls back and nothing else happens, as when a process dies. One test
at the bottom does it for real with os._exit.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta

import pytest

from agentspend import cli
from agentspend.config import get_settings
from agentspend.core.idempotency import (
    LEASE,
    RETENTION,
    IdempotencyConflictError,
    RequestInProgressError,
)
from agentspend.db import IdempotencyRow, PaymentAttempt, WebhookEventRow
from agentspend.payments.provider import (
    FakeProvider,
    ProviderError,
    ProviderOutcomeUnknownError,
)
from agentspend.services.payments import InvalidStateError
from tests.integration.test_concurrency import T0, make_world, race


class Crash(BaseException):
    pass


class FlakyProvider(FakeProvider):
    """``fail[op] = (when, exc)`` raises exc before or after the provider really acts."""

    def __init__(self):
        super().__init__()
        self.fail: dict[str, tuple[str, BaseException]] = {}

    def _run(self, op, call):
        when, exc = self.fail.pop(op, ("", None))
        if when == "before":
            raise exc
        result = call()
        if when == "after":
            raise exc
        return result

    def create_hold(self, *a, **kw):
        return self._run("hold", lambda: super(FlakyProvider, self).create_hold(*a, **kw))

    def capture(self, *a, **kw):
        return self._run("capture", lambda: super(FlakyProvider, self).capture(*a, **kw))

    def cancel(self, *a, **kw):
        return self._run("cancel", lambda: super(FlakyProvider, self).cancel(*a, **kw))


@pytest.fixture
def world(tmp_path):
    w = make_world(tmp_path, FlakyProvider())
    yield w
    w.svc.sessions.kw["bind"].dispose()


def test_crash_after_claim_before_reserve(world, monkeypatch):
    def die(*_a, **_kw):
        raise Crash

    with monkeypatch.context() as m:
        m.setattr(type(world.svc), "_reserve", die)
        with pytest.raises(Crash):
            world.pay(850, "k")
    with pytest.raises(RequestInProgressError):
        world.pay(850, "k")
    world.clock[0] = T0 + LEASE
    assert world.pay(850, "k")[0] == 201
    assert world.count(PaymentAttempt) == 1
    world.check_books()


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("how", ["client retry", "recovery job", "both at once"])
def test_crash_around_the_provider_call(world, when, how):
    """Whether or not the hold was placed, the result is one payment and one hold."""
    world.provider.fail["hold"] = (when, Crash())
    with pytest.raises(Crash):
        world.pay(1400, "k")
    assert world.count(PaymentAttempt, PaymentAttempt.status == "authorising") == 1
    # The money is already reserved while nobody knows what happened to it.
    assert [world.pay(1400, f"other{i}")[0] for i in range(3)] == [201, 201, 403]

    world.clock[0] = T0 + LEASE
    if how == "client retry":
        world.pay(1400, "k")
    elif how == "recovery job":
        done = world.svc.recover_in_flight()
        assert [status for _, status in done] == ["authorised"]
    else:
        out = race(
            lambda: world.pay(1400, "k"),
            lambda: world.svc.recover_in_flight(),
            lambda: world.svc.recover_in_flight(),
        )
        assert not [r for r in out if isinstance(r, Exception)], out
    status, body = world.pay(1400, "k")
    assert (status, body["status"]) == (201, "authorised")
    assert world.count(PaymentAttempt, PaymentAttempt.idempotency_key == "k") == 1
    assert len([c for c in world.provider.calls if c[0] == "create"]) == 3
    assert world.balances()[f"agent:{world.agent_id}:holds"] == 4200
    world.check_books()


def test_changed_body_is_still_a_conflict_after_a_crash(world):
    world.provider.fail["hold"] = ("after", Crash())
    with pytest.raises(Crash):
        world.pay(850, "k")
    world.clock[0] = T0 + LEASE
    with pytest.raises(IdempotencyConflictError):
        world.pay(1300, "k")


@pytest.mark.parametrize("when", ["before", "after"])
def test_crash_during_owner_approval(world, when):
    pid = world.pay(1800, "k")[1]["id"]
    world.provider.fail["hold"] = (when, Crash())
    with pytest.raises(Crash):
        world.svc.approve(world.owner_id, pid)
    # A hold may exist, so rejecting now would orphan it.
    with pytest.raises(InvalidStateError):
        world.svc.reject(world.owner_id, pid)
    world.clock[0] = T0 + LEASE
    assert world.svc.recover_in_flight() == [(pid, "authorised")]
    assert world.pay(1800, "k")[0] == 202  # the agent's stored answer does not change
    world.check_books()


@pytest.mark.parametrize("when", ["before", "after"])
def test_crash_during_capture(world, when):
    pid = world.pay(850, "k")[1]["id"]
    world.provider.fail["capture"] = (when, Crash())
    with pytest.raises(Crash):
        world.svc.capture(world.agent_id, pid, 800)
    with pytest.raises(InvalidStateError):
        world.svc.void(world.owner_id, pid)
    world.clock[0] = T0 + LEASE
    assert world.svc.recover_in_flight() == [(pid, "captured")]
    b = world.balances()
    assert b["merchant:tesco:payable"] == 800 and b[f"agent:{world.agent_id}:holds"] == 0
    assert world.attempt(pid).captured_minor == 800
    world.check_books()


@pytest.mark.parametrize("when", ["before", "after"])
def test_crash_during_void(world, when):
    pid = world.pay(850, "k")[1]["id"]
    world.provider.fail["cancel"] = (when, Crash())
    with pytest.raises(Crash):
        world.svc.void(world.owner_id, pid)
    world.clock[0] = T0 + LEASE
    assert world.svc.recover_in_flight() == [(pid, "voided")]
    assert world.balances()[f"agent:{world.agent_id}:holds"] == 0
    world.check_books()


def test_recovery_leaves_fresh_and_very_old_payments_alone(world):
    world.provider.fail["hold"] = ("after", Crash())
    with pytest.raises(Crash):
        world.pay(850, "k")
    assert world.svc.recover_in_flight() == []  # might still be running
    world.clock[0] = T0 + RETENTION  # the provider may have forgotten the key by now
    [(_, status)] = world.svc.recover_in_flight()
    assert "check the provider by hand" in status
    assert len(world.provider.calls) == 1
    assert world.count(PaymentAttempt, PaymentAttempt.status == "authorising") == 1


def test_timeout_is_not_treated_as_a_failure(world):
    """The hold WAS placed but the answer got lost. Calling that 'failed' would orphan it."""
    world.provider.fail["hold"] = ("after", ProviderOutcomeUnknownError("timeout"))
    with pytest.raises(ProviderOutcomeUnknownError):
        world.pay(850, "k")
    world.clock[0] = T0 + LEASE
    assert world.pay(850, "k")[0] == 201
    assert len(world.provider.calls) == 1
    world.check_books()


def test_recovery_survives_a_provider_that_is_still_down(world):
    for op, act in (
        ("capture", lambda p: world.svc.capture(world.agent_id, p, None)),
        ("cancel", lambda p: world.svc.void(world.owner_id, p)),
    ):
        pid = world.pay(500, op)[1]["id"]
        for _ in range(2):
            world.provider.fail[op] = ("before", ProviderOutcomeUnknownError("down"))
            if _ == 0:
                with pytest.raises(ProviderOutcomeUnknownError):
                    act(pid)
            else:
                [(got, status)] = world.svc.recover_in_flight(older_than=timedelta(0))
                assert got == pid and status in ("capturing", "voiding")
        [(_, status)] = world.svc.recover_in_flight(older_than=timedelta(0))
        assert status in ("captured", "voided")
    world.check_books()


def test_refusal_puts_the_payment_back(world):
    pid = world.pay(850, "k")[1]["id"]
    world.provider.fail["capture"] = ("before", ProviderError("nope"))
    with pytest.raises(ProviderError):
        world.svc.capture(world.agent_id, pid, 800)
    world.provider.fail["cancel"] = ("before", ProviderError("nope"))
    with pytest.raises(ProviderError):
        world.svc.void(world.owner_id, pid)
    a = world.attempt(pid)
    assert a.status == "authorised" and a.captured_minor is None
    assert world.svc.capture(world.agent_id, pid, 700)["status"] == "captured"
    world.check_books()


def test_provider_error_on_hold_is_a_stored_failure(world):
    world.provider.fail["hold"] = ("before", ProviderError("bad request"))
    assert world.pay(850, "k")[0] == 402
    assert world.pay(850, "k")[0] == 402 and world.provider.calls == []
    assert world.pay(1099, "declined")[1]["status"] == "failed"
    assert world.pay(1500, "a")[0] == 201  # failed payments give their headroom back
    assert world.pay(1500, "b")[0] == 201
    assert world.pay(1500, "c")[0] == 201
    world.check_books()


def cancel_event(ref: str) -> dict:
    obj = {"id": ref, "object": "payment_intent"}
    return {"id": f"evt_{ref}", "type": "payment_intent.canceled", "data": {"object": obj}}


def test_crash_while_handling_a_webhook_does_not_lose_it(world, monkeypatch):
    pid = world.pay(850, "k")[1]["id"]
    ev = cancel_event(world.attempt(pid).provider_ref)

    def die(*_a, **_kw):
        raise Crash

    with monkeypatch.context() as m:
        m.setattr(type(world.svc), "_release", die)
        with pytest.raises(Crash):
            world.svc.on_provider_event(ev)
    assert world.count(WebhookEventRow) == 0
    assert world.svc.on_provider_event(ev) == (False, True)
    assert world.svc.on_provider_event(ev) == (True, False)
    assert world.attempt(pid).status == "voided"
    world.check_books()


def test_duplicate_webhooks_at_once_release_once(world):
    pid = world.pay(850, "k")[1]["id"]
    ev = cancel_event(world.attempt(pid).provider_ref)
    out = race(*[lambda: world.svc.on_provider_event(ev) for _ in range(6)])
    assert sorted(out) == [(False, True)] + [(True, False)] * 5
    assert world.balances()[f"agent:{world.agent_id}:holds"] == 0
    world.check_books()


def test_webhook_cancel_while_a_void_is_in_flight(world):
    """Our own cancel triggers Stripe's webhook, which may arrive before our call returns."""
    pid = world.pay(850, "k")[1]["id"]
    ref = world.attempt(pid).provider_ref
    entered, go_on = threading.Event(), threading.Event()
    real = world.provider.cancel

    def slow_cancel(*a, **kw):
        result = real(*a, **kw)
        entered.set()
        go_on.wait(5)
        return result

    world.provider.cancel = slow_cancel
    t = threading.Thread(target=lambda: world.svc.void(world.owner_id, pid))
    t.start()
    entered.wait(5)
    assert world.svc.on_provider_event(cancel_event(ref)) == (False, True)
    go_on.set()
    t.join()
    assert world.attempt(pid).status == "voided"
    assert world.balances()[f"agent:{world.agent_id}:holds"] == 0
    world.check_books()


# ------------------------------------------------------------------ real processes
CHILD = """
import os, sys
from pathlib import Path
from agentspend.db import make_engine, make_session_factory
from agentspend.payments.provider import FakeProvider
from agentspend.schemas import AuthoriseRequest
from agentspend.services.payments import PaymentService
from tests.integration.test_concurrency import T0

mode, url, agent, tag = sys.argv[1:]

class Provider(FakeProvider):
    def create_hold(self, *a, **kw):
        if mode == "die":
            os._exit(42)
        return super().create_hold(*a, **kw)

svc = PaymentService(
    sessions=make_session_factory(make_engine(url)), provider=Provider(), now=lambda: T0
)
codes = []
for i in range(10):
    req = AuthoriseRequest(merchant_id="tesco", amount_minor=700)
    codes.append(svc.authorise(agent, req, f"{tag}-{i}")[0])
print(codes.count(201), codes.count(403))
"""


def child(world, mode: str, tag: str) -> subprocess.Popen:
    url = str(world.svc.sessions.kw["bind"].url)
    return subprocess.Popen(
        [sys.executable, "-c", CHILD, mode, url, world.agent_id, tag],
        stdout=subprocess.PIPE,
        text=True,
    )


def test_two_processes_share_one_cap(world):
    """20 purchases of 7.00 from two processes against a 50.00 cap: exactly 7 fit."""
    kids = [child(world, "pay", "a"), child(world, "pay", "b")]
    results = [k.communicate(timeout=120)[0].split() for k in kids]
    assert [k.returncode for k in kids] == [0, 0]
    assert sum(int(r[0]) for r in results) == 7
    assert sum(int(r[1]) for r in results) == 13
    world.check_books()


def test_a_process_that_really_dies(world):
    k = child(world, "die", "x")
    k.communicate(timeout=120)
    assert k.returncode == 42
    assert world.count(IdempotencyRow, IdempotencyRow.state == "in_progress") == 1
    world.clock[0] = T0 + LEASE
    assert world.pay(700, "x-0")[0] == 201
    assert world.count(PaymentAttempt) == 1
    world.check_books()


def test_recover_command(world, monkeypatch, capsys):
    """The CLI uses the real clock, so the crash is dated ten minutes before now."""
    world.clock[0] = datetime.now(UTC) - timedelta(minutes=10)
    a = world.add_agent(
        valid_from=world.clock[0] - timedelta(days=1),
        valid_until=world.clock[0] + timedelta(days=9),
    )
    world.provider.fail["hold"] = ("before", Crash())
    with pytest.raises(Crash):
        world.pay(850, "k", a)
    monkeypatch.setenv("AGENTSPEND_DATABASE_URL", str(world.svc.sessions.kw["bind"].url))
    monkeypatch.setenv("AGENTSPEND_PAYMENT_PROVIDER", "fake")
    get_settings.cache_clear()
    try:
        assert cli.main(["recover"]) == 0
    finally:
        get_settings.cache_clear()
    out = capsys.readouterr().out
    assert "-> authorised" in out and "1 stuck payment(s) found" in out
    world.check_books()
