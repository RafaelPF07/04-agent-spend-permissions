"""Tests for core/idempotency.py. xfail until implemented."""

import threading
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agentspend.core.idempotency import (
    IdempotencyConflictError,
    IdempotencyError,
    InMemoryIdempotencyStore,
    InvalidKeyError,
    RecordState,
    RequestInProgressError,
    StoredResponse,
    abandon,
    begin,
    complete,
    fingerprint,
    validate_key,
)

pytestmark = [pytest.mark.core, pytest.mark.xfail(reason="core: not implemented yet", strict=False)]

NOW = datetime(2026, 10, 21, 12, tzinfo=UTC)
FP = "a" * 64


def test_validate_key():
    assert (
        validate_key("3f0e6b5c-6a7d-4d27-9b3e-1d3b0a1e0c11")
        == "3f0e6b5c-6a7d-4d27-9b3e-1d3b0a1e0c11"
    )
    for bad in (None, "", "   ", " padded", "x" * 256):
        with pytest.raises(InvalidKeyError):
            validate_key(bad)
    assert validate_key("x" * 255)


def test_fingerprint_ignores_key_order_but_not_values():
    a = fingerprint("POST", "/p", {"amount_minor": 850, "merchant_id": "tesco"})
    b = fingerprint("POST", "/p", {"merchant_id": "tesco", "amount_minor": 850})
    c = fingerprint("POST", "/p", {"merchant_id": "tesco", "amount_minor": 851})
    d = fingerprint("POST", "/other", {"merchant_id": "tesco", "amount_minor": 850})
    assert a == b and a != c and a != d and len(a) == 64


@given(st.dictionaries(st.text(max_size=5), st.integers(), max_size=6))
def test_fingerprint_is_deterministic(body):
    reordered = dict(reversed(list(body.items())))
    assert fingerprint("POST", "/p", body) == fingerprint("POST", "/p", reordered)


def test_new_then_replay():
    store = InMemoryIdempotencyStore()
    r1 = begin(store, scope="agent:a", key="k", request_fingerprint=FP, now=NOW)
    assert r1.is_new and r1.replay is None
    resp = StoredResponse(201, {"id": "pay_1"})
    complete(store, scope="agent:a", key="k", response=resp)
    r2 = begin(
        store, scope="agent:a", key="k", request_fingerprint=FP, now=NOW + timedelta(minutes=1)
    )
    assert not r2.is_new and r2.replay == resp


def test_stored_errors_are_replayed_too():
    store = InMemoryIdempotencyStore()
    begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW)
    complete(store, scope="s", key="k", response=StoredResponse(403, {"status": "denied"}))
    assert (
        begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW).replay.status_code == 403
    )


def test_same_key_different_body_conflicts():
    store = InMemoryIdempotencyStore()
    begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW)
    complete(store, scope="s", key="k", response=StoredResponse(201, {}))
    with pytest.raises(IdempotencyConflictError):
        begin(store, scope="s", key="k", request_fingerprint="b" * 64, now=NOW)


def test_in_progress_is_409():
    store = InMemoryIdempotencyStore()
    begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW)
    with pytest.raises(RequestInProgressError):
        begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW)


def test_keys_are_scoped_per_caller():
    store = InMemoryIdempotencyStore()
    assert begin(store, scope="agent:a", key="k", request_fingerprint=FP, now=NOW).is_new
    assert begin(store, scope="agent:b", key="k", request_fingerprint=FP, now=NOW).is_new


def test_expired_record_counts_as_new():
    store = InMemoryIdempotencyStore()
    begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW)
    complete(store, scope="s", key="k", response=StoredResponse(201, {}))
    later = NOW + timedelta(hours=24, seconds=1)
    r = begin(store, scope="s", key="k", request_fingerprint="c" * 64, now=later)
    assert r.is_new
    rec = store.get("s", "k")
    assert rec is not None and rec.state is RecordState.IN_PROGRESS and rec.fingerprint == "c" * 64


def test_abandon_frees_the_key():
    store = InMemoryIdempotencyStore()
    begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW)
    abandon(store, scope="s", key="k")
    assert begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW).is_new


def test_abandon_does_not_delete_completed():
    store = InMemoryIdempotencyStore()
    begin(store, scope="s", key="k", request_fingerprint=FP, now=NOW)
    complete(store, scope="s", key="k", response=StoredResponse(201, {}))
    abandon(store, scope="s", key="k")
    assert store.get("s", "k") is not None


def test_complete_without_begin_raises():
    with pytest.raises((IdempotencyError, KeyError, LookupError)):
        complete(InMemoryIdempotencyStore(), scope="s", key="k", response=StoredResponse(1, {}))


def test_only_one_concurrent_winner():
    store = InMemoryIdempotencyStore()
    winners, losers, errors = [], [], []
    barrier = threading.Barrier(16)

    def worker():
        barrier.wait()
        try:
            if begin(store, scope="s", key="race", request_fingerprint=FP, now=NOW).is_new:
                winners.append(1)
        except RequestInProgressError:
            losers.append(1)
        except Exception as exc:  # surfaced below instead of dying silently in a thread
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    assert len(winners) == 1 and len(losers) == 15
