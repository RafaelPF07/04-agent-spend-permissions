"""Tests for core/policy.py. xfail until Rafael implements it; then remove the xfail mark."""

from datetime import UTC, datetime, time, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agentspend.core.policy import (
    ActiveHours,
    Decision,
    Mandate,
    PriorSpend,
    Reason,
    RollingLimit,
    SpendRequest,
    evaluate,
    spent_in_window,
    within_active_hours,
)
from agentspend.money import Money

pytestmark = [pytest.mark.core, pytest.mark.xfail(reason="core: not implemented yet", strict=False)]

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=UTC)  # a Wednesday, 13:00 in London (BST)
GBP = lambda n: Money(n, "GBP")


def mandate(**kw) -> Mandate:
    base = dict(
        id="md_1",
        owner_id="ow_1",
        agent_id="ag_1",
        currency="GBP",
        valid_from=NOW - timedelta(days=1),
        valid_until=NOW + timedelta(days=29),
        allowed_categories=frozenset({"groceries"}),
        per_transaction_max=GBP(2000),
        rolling_limits=(RollingLimit(GBP(5000), timedelta(days=7)),),
        allowed_merchants=frozenset({"tesco", "sainsburys"}),
        approval_threshold=GBP(1500),
    )
    base.update(kw)
    return Mandate(**base)


def req(amount=850, merchant="tesco", category="groceries", at=NOW, agent="ag_1", cur="GBP"):
    return SpendRequest(agent, merchant, category, Money(amount, cur), at)


def spend(amount, days_ago, mid="md_1"):
    return PriorSpend(GBP(amount), NOW - timedelta(days=days_ago), mid)


def test_approves_in_policy_request():
    r = evaluate([mandate()], req(), [], kill_switch_on=False)
    assert r.decision is Decision.APPROVE and r.mandate_id == "md_1" and r.reasons == ()
    assert r.trace, "every decision should explain itself"


def test_deny_by_default_without_mandate():
    r = evaluate([], req(), [], kill_switch_on=False)
    assert r.decision is Decision.DENY and r.reasons[0] is Reason.NO_MANDATE


def test_other_agents_mandate_does_not_apply():
    r = evaluate([mandate(agent_id="ag_2")], req(), [], kill_switch_on=False)
    assert r.decision is Decision.DENY and r.reasons[0] is Reason.NO_MANDATE


@pytest.mark.parametrize(
    ("m_kw", "r_kw", "reason"),
    [
        ({}, {"amount": 0}, Reason.NON_POSITIVE_AMOUNT),
        ({"revoked": True}, {}, Reason.MANDATE_REVOKED),
        ({"valid_from": NOW + timedelta(hours=1)}, {}, Reason.MANDATE_NOT_YET_VALID),
        ({"valid_until": NOW - timedelta(seconds=1)}, {}, Reason.MANDATE_EXPIRED),
        ({"blocked_merchants": frozenset({"tesco"})}, {}, Reason.MERCHANT_BLOCKED),
        ({}, {"merchant": "currys", "category": "electronics"}, Reason.CATEGORY_NOT_ALLOWED),
        ({}, {"merchant": "oddbox"}, Reason.MERCHANT_NOT_ALLOWED),
        ({}, {"amount": 2001}, Reason.OVER_PER_TRANSACTION_LIMIT),
        ({"active_hours": ActiveHours(time(8), time(10))}, {}, Reason.OUTSIDE_ACTIVE_HOURS),
    ],
)
def test_each_hard_rule_denies(m_kw, r_kw, reason):
    r = evaluate([mandate(**m_kw)], req(**r_kw), [], kill_switch_on=False)
    assert r.decision is Decision.DENY
    assert r.reasons[0] is reason


def test_kill_switch_beats_everything():
    r = evaluate([mandate()], req(), [], kill_switch_on=True)
    assert r.decision is Decision.DENY and r.reasons[0] is Reason.KILL_SWITCH


def test_currency_mismatch_denied():
    m = mandate(
        currency="EUR",
        per_transaction_max=None,
        approval_threshold=None,
        rolling_limits=(RollingLimit(Money(5000, "EUR"), timedelta(days=7)),),
    )
    r = evaluate([m], req(), [], kill_switch_on=False)
    assert r.decision is Decision.DENY
    assert r.reasons[0] in (Reason.CURRENCY_MISMATCH, Reason.NO_MANDATE)


def test_approval_threshold_is_strictly_above():
    assert evaluate([mandate()], req(1500), [], kill_switch_on=False).decision is Decision.APPROVE
    r = evaluate([mandate()], req(1501), [], kill_switch_on=False)
    assert r.decision is Decision.REQUIRE_APPROVAL
    assert r.reasons == (Reason.ABOVE_APPROVAL_THRESHOLD,)


def test_hard_deny_beats_require_approval():
    # 25.00 is above the approval threshold AND above the per-transaction cap.
    r = evaluate([mandate()], req(2500), [], kill_switch_on=False)
    assert r.decision is Decision.DENY


def test_rolling_limit_counts_history_and_new_amount():
    history = [spend(2000, 1), spend(2000, 3)]  # 40.00 in the last 7 days
    assert (
        evaluate([mandate()], req(1000), history, kill_switch_on=False).decision is Decision.APPROVE
    )
    r = evaluate([mandate()], req(1001), history, kill_switch_on=False)
    assert r.decision is Decision.DENY and r.reasons[0] is Reason.OVER_ROLLING_LIMIT


def test_rolling_limit_forgets_old_spend():
    history = [spend(2000, 8), spend(2000, 10), spend(2000, 2)]
    assert (
        evaluate([mandate()], req(1000), history, kill_switch_on=False).decision is Decision.APPROVE
    )


def test_rolling_limit_ignores_other_mandates():
    history = [spend(4900, 1, mid="md_other")]
    assert (
        evaluate([mandate()], req(1000), history, kill_switch_on=False).decision is Decision.APPROVE
    )


def test_spent_in_window_half_open_boundary():
    w = timedelta(days=7)
    exactly_at_start = PriorSpend(GBP(100), NOW - w, "md_1")
    just_inside = PriorSpend(GBP(10), NOW - w + timedelta(microseconds=1), "md_1")
    at_end = PriorSpend(GBP(1), NOW, "md_1")
    total = spent_in_window(
        [exactly_at_start, just_inside, at_end],
        mandate_id="md_1",
        window_end=NOW,
        window=w,
        currency="GBP",
    )
    assert total == GBP(11)


def test_spent_in_window_rejects_naive_datetimes():
    with pytest.raises(ValueError):
        spent_in_window(
            [],
            mandate_id="md_1",
            window_end=datetime(2026, 1, 1),
            window=timedelta(days=1),
            currency="GBP",
        )


def test_active_hours_local_time_and_wrap():
    london_13 = NOW  # 12:00 UTC is 13:00 BST
    assert within_active_hours(ActiveHours(time(8), time(22)), london_13)
    assert not within_active_hours(ActiveHours(time(14), time(22)), london_13)
    night = ActiveHours(time(22), time(2))
    assert within_active_hours(night, datetime(2026, 10, 21, 23, 30, tzinfo=UTC))  # 00:30 BST
    assert not within_active_hours(night, NOW)
    weekends = ActiveHours(time(0), time(23, 59), weekdays=frozenset({5, 6}))
    assert not within_active_hours(weekends, NOW)  # Wednesday


@given(st.integers(min_value=1, max_value=10_000_000))
def test_no_mandate_never_approves(amount):
    assert evaluate([], req(amount), [], kill_switch_on=False).decision is Decision.DENY


@given(st.integers(min_value=1, max_value=10_000_000), st.booleans())
def test_kill_switch_never_approves(amount, has_mandate):
    ms = [mandate()] if has_mandate else []
    assert evaluate(ms, req(amount), [], kill_switch_on=True).decision is Decision.DENY


@given(
    st.lists(st.integers(min_value=1, max_value=2000), max_size=20),
    st.integers(min_value=1, max_value=2000),
)
def test_never_approves_past_rolling_cap(past, amount):
    history = [spend(a, 1) for a in past]
    r = evaluate([mandate(approval_threshold=None)], req(amount), history, kill_switch_on=False)
    if sum(past) + amount > 5000:
        assert r.decision is Decision.DENY
    else:
        assert r.decision is Decision.APPROVE
