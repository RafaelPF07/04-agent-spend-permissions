"""Tests for core/policy.py."""

from datetime import UTC, datetime, time, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agentspend.core.policy import (
    ActiveHours,
    Decision,
    Mandate,
    PriorAttempt,
    PriorSpend,
    Reason,
    RollingLimit,
    SpendRequest,
    VelocityLimit,
    attempts_in_window,
    evaluate,
    find_overlap,
    select_mandate,
    spent_in_window,
    within_active_hours,
)
from agentspend.money import Money

pytestmark = pytest.mark.core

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


# ------------------------------------------------------------------ added with the implementation
def utc(*a):
    return datetime(*a, tzinfo=UTC)


def test_active_hours_follow_the_clock_change():
    """London clocks go back on Sunday 25 October 2026 at 01:00 UTC (02:00 BST -> 01:00 GMT).

    07:30 UTC is 08:30 local on Saturday (BST) but 07:30 local on Monday (GMT). A fixed
    UTC offset gets one of the two days wrong.
    """
    shop = ActiveHours(time(8), time(22))
    assert within_active_hours(shop, utc(2026, 10, 24, 7, 30))
    assert not within_active_hours(shop, utc(2026, 10, 26, 7, 30))
    # and the other end of the day: 21:30 UTC is 22:30 BST, then 21:30 GMT
    assert not within_active_hours(shop, utc(2026, 10, 24, 21, 30))
    assert within_active_hours(shop, utc(2026, 10, 26, 21, 30))


def test_active_hours_in_the_repeated_and_the_missing_hour():
    one_to_two = ActiveHours(time(1), time(2))
    # Autumn: 01:30 local happens twice, an hour apart in UTC. Both are inside.
    assert within_active_hours(one_to_two, utc(2026, 10, 25, 0, 30))  # 01:30 BST
    assert within_active_hours(one_to_two, utc(2026, 10, 25, 1, 30))  # 01:30 GMT
    assert not within_active_hours(one_to_two, utc(2026, 10, 25, 2, 0))
    # Spring: 29 March 2026 jumps 01:00 GMT -> 02:00 BST, so 01:xx never happens.
    minutes = [utc(2026, 3, 29, 0, 0) + timedelta(minutes=m) for m in range(180)]
    assert not any(within_active_hours(one_to_two, m) for m in minutes)


def test_active_hours_boundaries_and_empty_window():
    shop = ActiveHours(time(8), time(22), tz="UTC")
    assert within_active_hours(shop, utc(2026, 1, 5, 8, 0))
    assert not within_active_hours(shop, utc(2026, 1, 5, 22, 0))
    assert not within_active_hours(ActiveHours(time(8), time(8), tz="UTC"), utc(2026, 1, 5, 8))


def test_wrapped_window_belongs_to_the_day_it_opened():
    friday_night = ActiveHours(time(22), time(2), tz="UTC", weekdays=frozenset({4}))
    assert within_active_hours(friday_night, utc(2026, 1, 9, 23))  # Friday 23:00
    assert within_active_hours(friday_night, utc(2026, 1, 10, 1))  # Saturday 01:00
    assert not within_active_hours(friday_night, utc(2026, 1, 9, 1))  # Friday 01:00
    assert not within_active_hours(friday_night, utc(2026, 1, 10, 23))  # Saturday 23:00


def test_validity_is_half_open():
    m = mandate(valid_from=NOW, valid_until=NOW + timedelta(hours=1))
    assert evaluate([m], req(), [], kill_switch_on=False).decision is Decision.APPROVE
    r = evaluate([m], req(at=NOW + timedelta(hours=1)), [], kill_switch_on=False)
    assert r.reasons == (Reason.MANDATE_EXPIRED,)


def test_select_prefers_the_mandate_in_force_in_any_order():
    old = mandate(id="md_old", valid_from=NOW - timedelta(days=60), valid_until=NOW)
    live = mandate(id="md_live")
    revoked = mandate(id="md_revoked", revoked=True, valid_from=NOW - timedelta(hours=1))
    future = mandate(id="md_future", valid_from=NOW + timedelta(days=1))
    for ms in ([old, live, revoked, future], [future, revoked, live, old]):
        assert select_mandate(ms, req()) is live
        without = [m for m in ms if m is not live]
        assert select_mandate(without, req()) is future


def test_find_overlap():
    m = mandate()
    assert find_overlap([m], mandate(id="new")) is m
    assert find_overlap([], m) is None
    assert find_overlap([mandate(revoked=True)], m) is None
    assert find_overlap([mandate(agent_id="ag_2")], m) is None
    assert find_overlap([mandate(currency="EUR")], m) is None
    after = mandate(valid_from=m.valid_until, valid_until=m.valid_until + timedelta(days=1))
    assert find_overlap([m], after) is None and find_overlap([after], m) is None


def test_mandate_without_optional_rules():
    m = mandate(
        allowed_merchants=None,
        per_transaction_max=None,
        rolling_limits=(),
        approval_threshold=None,
        active_hours=ActiveHours(time(8), time(22)),
    )
    r = evaluate([m], req(9_999_999, merchant="anything"), [], kill_switch_on=False)
    assert r.decision is Decision.APPROVE
    assert any(line.startswith("SKIP merchant_allowlist") for line in r.trace)


def test_currency_mismatch_has_its_own_reason():
    r = evaluate([mandate()], req(cur="EUR"), [], kill_switch_on=False)
    assert r.reasons == (Reason.CURRENCY_MISMATCH,)


def test_trace_ends_at_the_rule_that_failed():
    r = evaluate([mandate()], req(2500), [], kill_switch_on=False)
    assert r.trace[-1].startswith("FAIL over_per_transaction_limit")
    assert all(line.startswith(("PASS", "SKIP")) for line in r.trace[:-1])


def test_every_rolling_limit_must_pass():
    daily = RollingLimit(GBP(1000), timedelta(days=1))
    weekly = RollingLimit(GBP(5000), timedelta(days=7))
    history = [spend(500, 0)]
    for limits in ((daily, weekly), (weekly, daily)):
        r = evaluate([mandate(rolling_limits=limits)], req(501), history, kill_switch_on=False)
        assert r.reasons == (Reason.OVER_ROLLING_LIMIT,)
        r = evaluate([mandate(rolling_limits=limits)], req(500), history, kill_switch_on=False)
        assert r.decision is Decision.APPROVE


def test_naive_request_time_rejected():
    with pytest.raises(ValueError):
        evaluate([mandate()], req(at=datetime(2026, 10, 21, 12)), [], kill_switch_on=False)


# ------------------------------------------------------------------ velocity and wallet (M6)
HOUR = timedelta(hours=1)


def asked(minutes_ago, mid="md_1"):
    return PriorAttempt(NOW - timedelta(minutes=minutes_ago), mid)


def test_velocity_limit_counts_this_request_too():
    m = mandate(velocity_limits=(VelocityLimit(3, HOUR),))
    two, three = [asked(1), asked(59)], [asked(1), asked(2), asked(59)]
    r = evaluate([m], req(100), [], kill_switch_on=False, attempts=two)
    assert r.decision is Decision.APPROVE
    r = evaluate([m], req(100), [], kill_switch_on=False, attempts=three)
    assert r.reasons == (Reason.OVER_VELOCITY_LIMIT,)


def test_velocity_window_is_half_open_and_per_mandate():
    kw = dict(mandate_id="md_1", window_end=NOW, window=HOUR)
    assert attempts_in_window([asked(60), asked(0), asked(5, "md_2")], **kw) == 1
    with pytest.raises(ValueError):
        attempts_in_window([], **{**kw, "window_end": datetime(2026, 1, 1)})


def test_velocity_is_skipped_when_a_human_approves():
    m = mandate(velocity_limits=(VelocityLimit(1, HOUR),))
    r = evaluate([m], req(100), [], kill_switch_on=False, attempts=None)
    assert r.decision is Decision.APPROVE
    assert "SKIP velocity: not checked for approvals" in r.trace


def test_wallet_balance_boundary():
    r = evaluate([mandate()], req(850), [], kill_switch_on=False, available=GBP(850))
    assert r.decision is Decision.APPROVE
    r = evaluate([mandate()], req(850), [], kill_switch_on=False, available=GBP(849))
    assert r.reasons == (Reason.INSUFFICIENT_FUNDS,)
    assert "8.49" not in " ".join(r.trace)  # the agent must not learn the balance


def test_insufficient_funds_beats_asking_a_human():
    r = evaluate([mandate()], req(1800), [], kill_switch_on=False, available=GBP(0))
    assert r.decision is Decision.DENY
