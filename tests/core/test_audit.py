"""Tests for core/audit.py. xfail until implemented."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agentspend.core.audit import (
    GENESIS_HASH,
    append,
    canonical_bytes,
    compute_hash,
    verify_chain,
)

pytestmark = [pytest.mark.core, pytest.mark.xfail(reason="core: not implemented yet", strict=False)]

T0 = datetime(2026, 10, 21, 12, tzinfo=UTC)


def build(n: int):
    chain = []
    for i in range(n):
        chain.append(
            append(
                chain,
                at=T0 + timedelta(seconds=i),
                actor="owner:o",
                action="test.event",
                payload={"i": i, "note": "£5 groceries"},
            )
        )
    return chain


def test_first_event_links_to_genesis():
    ev = build(1)[0]
    assert ev.seq == 0 and ev.prev_hash == GENESIS_HASH and len(ev.hash) == 64


def test_chain_links_and_verifies():
    chain = build(10)
    assert all(chain[i].prev_hash == chain[i - 1].hash for i in range(1, 10))
    r = verify_chain(chain)
    assert r.ok and r.checked == 10 and r.first_bad_seq is None


def test_empty_chain_is_ok():
    assert verify_chain([]).ok


def test_canonical_bytes_ignore_dict_order():
    a = canonical_bytes(
        seq=0, at=T0, actor="x", action="y", payload={"a": 1, "b": 2}, prev_hash=GENESIS_HASH
    )
    b = canonical_bytes(
        seq=0, at=T0, actor="x", action="y", payload={"b": 2, "a": 1}, prev_hash=GENESIS_HASH
    )
    assert a == b


def test_hash_changes_with_every_field():
    base = dict(seq=0, at=T0, actor="x", action="y", payload={"a": 1}, prev_hash=GENESIS_HASH)
    h = compute_hash(**base)
    for k, v in [
        ("seq", 1),
        ("at", T0 + timedelta(microseconds=1)),
        ("actor", "z"),
        ("action", "q"),
        ("payload", {"a": 2}),
        ("prev_hash", "1" * 64),
    ]:
        assert compute_hash(**{**base, k: v}) != h, k


def test_naive_datetime_rejected():
    with pytest.raises(ValueError):
        canonical_bytes(
            seq=0,
            at=datetime(2026, 1, 1),
            actor="x",
            action="y",
            payload={},
            prev_hash=GENESIS_HASH,
        )


def test_edited_payload_detected():
    chain = build(5)
    chain[2] = replace(chain[2], payload={"i": 2, "note": "£500 gift card"})
    r = verify_chain(chain)
    assert not r.ok and r.first_bad_seq == 2


def test_edit_with_recomputed_hash_breaks_next_link():
    chain = build(5)
    e = chain[2]
    forged_payload = {"i": 2, "note": "edited"}
    forged = replace(
        e,
        payload=forged_payload,
        hash=compute_hash(
            seq=e.seq,
            at=e.at,
            actor=e.actor,
            action=e.action,
            payload=forged_payload,
            prev_hash=e.prev_hash,
        ),
    )
    chain[2] = forged
    r = verify_chain(chain)
    assert not r.ok and r.first_bad_seq == 3


def test_deleted_event_detected():
    chain = build(5)
    del chain[1]
    r = verify_chain(chain)
    assert not r.ok and r.first_bad_seq == 2


def test_reordered_events_detected():
    chain = build(5)
    chain[1], chain[2] = chain[2], chain[1]
    assert not verify_chain(chain).ok


def test_truncated_head_is_detected_only_if_genesis_checked():
    chain = build(5)[1:]
    assert not verify_chain(chain).ok


@given(st.integers(min_value=1, max_value=30), st.data())
def test_any_single_payload_edit_is_detected(n, data):
    chain = build(n)
    i = data.draw(st.integers(0, n - 1))
    chain[i] = replace(chain[i], payload={"i": -1})
    r = verify_chain(chain)
    assert not r.ok and r.first_bad_seq == i
