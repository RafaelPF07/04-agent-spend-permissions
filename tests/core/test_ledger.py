"""Tests for core/ledger.py, including property tests."""

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agentspend.core.ledger import (
    Account,
    AccountType,
    Direction,
    DuplicateEntryError,
    EmptyEntryError,
    JournalEntry,
    Ledger,
    LedgerError,
    MixedCurrencyError,
    NonPositivePostingError,
    Posting,
    UnbalancedEntryError,
    UnknownAccountError,
    net_by_direction,
    reversal_of,
    signed_amount,
    validate_entry,
)
from agentspend.money import Money

pytestmark = pytest.mark.core

T0 = datetime(2026, 10, 1, tzinfo=UTC)
GBP = lambda n: Money(n, "GBP")
D, C = Direction.DEBIT, Direction.CREDIT

ACCOUNTS = [
    Account("platform:stripe_clearing", AccountType.ASSET, "GBP"),
    Account("owner:o:wallet", AccountType.LIABILITY, "GBP"),
    Account("agent:a:holds", AccountType.LIABILITY, "GBP"),
    Account("merchant:tesco:payable", AccountType.LIABILITY, "GBP"),
    Account("platform:fees", AccountType.INCOME, "GBP"),
    Account("eur:wallet", AccountType.LIABILITY, "EUR"),
]
CODES = [a.code for a in ACCOUNTS if a.currency == "GBP"]


def je(id_, *postings, at=T0):
    return JournalEntry(id_, at, "test", tuple(Posting(a, d, m) for a, d, m in postings))


def test_valid_entry_passes():
    validate_entry(
        je("e1", ("platform:stripe_clearing", D, GBP(100)), ("owner:o:wallet", C, GBP(100)))
    )


@pytest.mark.parametrize(
    ("entry", "err"),
    [
        (je("e"), EmptyEntryError),
        (je("e", ("owner:o:wallet", D, GBP(100))), EmptyEntryError),
        (
            je("e", ("owner:o:wallet", D, GBP(0)), ("agent:a:holds", C, GBP(0))),
            NonPositivePostingError,
        ),
        (
            je("e", ("owner:o:wallet", D, GBP(-5)), ("agent:a:holds", C, GBP(-5))),
            NonPositivePostingError,
        ),
        (
            je("e", ("owner:o:wallet", D, GBP(100)), ("eur:wallet", C, Money(100, "EUR"))),
            MixedCurrencyError,
        ),
        (
            je("e", ("owner:o:wallet", D, GBP(100)), ("agent:a:holds", C, GBP(99))),
            UnbalancedEntryError,
        ),
        (
            je("e", ("owner:o:wallet", D, GBP(100)), ("agent:a:holds", D, GBP(100))),
            UnbalancedEntryError,
        ),
    ],
)
def test_invalid_entries_rejected(entry, err):
    with pytest.raises(err):
        validate_entry(entry)


def test_three_leg_entry_balances():
    # capture 10.00 with a 0.30 platform fee: holds -> merchant 9.70 + fees 0.30
    validate_entry(
        je(
            "e",
            ("agent:a:holds", D, GBP(1000)),
            ("merchant:tesco:payable", C, GBP(970)),
            ("platform:fees", C, GBP(30)),
        )
    )


def test_post_and_derive_balances():
    led = Ledger(ACCOUNTS)
    led.post(
        je(
            "topup",
            ("platform:stripe_clearing", D, GBP(10_000)),
            ("owner:o:wallet", C, GBP(10_000)),
        )
    )
    led.post(je("auth", ("owner:o:wallet", D, GBP(850)), ("agent:a:holds", C, GBP(850))))
    led.post(je("cap", ("agent:a:holds", D, GBP(850)), ("merchant:tesco:payable", C, GBP(850))))
    assert led.balance("platform:stripe_clearing") == GBP(10_000)  # debit-normal asset
    assert led.balance("owner:o:wallet") == GBP(9_150)  # credit-normal liability
    assert led.balance("agent:a:holds") == GBP(0)
    assert led.balance("merchant:tesco:payable") == GBP(850)


def test_balance_as_of():
    led = Ledger(ACCOUNTS)
    led.post(
        je("a", ("platform:stripe_clearing", D, GBP(100)), ("owner:o:wallet", C, GBP(100)), at=T0)
    )
    led.post(
        je(
            "b",
            ("platform:stripe_clearing", D, GBP(50)),
            ("owner:o:wallet", C, GBP(50)),
            at=T0 + timedelta(days=1),
        )
    )
    assert led.balance("owner:o:wallet", as_of=T0) == GBP(100)
    assert led.balance("owner:o:wallet") == GBP(150)


def test_post_rejects_unknown_account_duplicate_id_and_wrong_currency():
    led = Ledger(ACCOUNTS)
    with pytest.raises(UnknownAccountError):
        led.post(je("x", ("nope", D, GBP(1)), ("owner:o:wallet", C, GBP(1))))
    led.post(je("dup", ("platform:stripe_clearing", D, GBP(1)), ("owner:o:wallet", C, GBP(1))))
    with pytest.raises(DuplicateEntryError):
        led.post(je("dup", ("platform:stripe_clearing", D, GBP(1)), ("owner:o:wallet", C, GBP(1))))
    with pytest.raises(LedgerError):
        led.post(je("cur", ("eur:wallet", D, GBP(1)), ("owner:o:wallet", C, GBP(1))))


def test_failed_post_leaves_ledger_unchanged():
    led = Ledger(ACCOUNTS)
    with pytest.raises(LedgerError):
        led.post(je("bad", ("owner:o:wallet", D, GBP(2)), ("agent:a:holds", C, GBP(1))))
    assert led.entries == ()


def test_entries_cannot_be_mutated_through_the_api():
    led = Ledger(ACCOUNTS)
    led.post(je("a", ("platform:stripe_clearing", D, GBP(1)), ("owner:o:wallet", C, GBP(1))))
    entries = led.entries
    assert isinstance(entries, tuple)
    with pytest.raises(AttributeError):
        entries[0].description = "edited"  # type: ignore[misc]


def test_reversal_cancels_out():
    led = Ledger(ACCOUNTS)
    e = je("a", ("owner:o:wallet", D, GBP(500)), ("agent:a:holds", C, GBP(500)))
    led.post(e)
    led.post(reversal_of(e, new_id="a-rev", at=T0, reason="void"))
    assert led.balance("owner:o:wallet") == GBP(0)
    assert led.balance("agent:a:holds") == GBP(0)


# ------------------------------------------------------------------ properties
@st.composite
def balanced_entries(draw):
    """A random balanced entry: 1-3 debit legs, 1-3 credit legs, plus one balancing leg."""
    debits = draw(st.lists(st.integers(1, 100_000), min_size=1, max_size=3))
    credits = draw(st.lists(st.integers(1, 100_000), min_size=1, max_size=3))
    gap = sum(debits) - sum(credits)
    if gap > 0:
        credits.append(gap)
    elif gap < 0:
        debits.append(-gap)
    acct = st.sampled_from(CODES)
    postings = [Posting(draw(acct), D, GBP(a)) for a in debits]
    postings += [Posting(draw(acct), C, GBP(a)) for a in credits]
    return JournalEntry(f"e{draw(st.integers(0, 10**9))}", T0, "prop", tuple(postings))


def _signed_total(led: Ledger) -> int:
    """Debit-minus-credit across all accounts, using the account's normal side."""
    total = 0
    for code, bal in led.trial_balance().items():
        t = led.accounts[code].type
        sign = 1 if t in (AccountType.ASSET, AccountType.EXPENSE) else -1
        total += sign * bal.amount
    return total


@settings(max_examples=200)
@given(st.lists(balanced_entries(), max_size=25, unique_by=lambda e: e.id))
def test_trial_balance_always_sums_to_zero(entries):
    led = Ledger(ACCOUNTS)
    for e in entries:
        led.post(e)
    assert _signed_total(led) == 0


@given(balanced_entries(), st.integers(1, 1000))
def test_any_tampered_amount_is_rejected(entry, delta):
    p0 = entry.postings[0]
    bad = JournalEntry(
        entry.id,
        entry.occurred_at,
        entry.description,
        (Posting(p0.account, p0.direction, p0.amount + GBP(delta)), *entry.postings[1:]),
    )
    with pytest.raises(UnbalancedEntryError):
        validate_entry(bad)


@given(balanced_entries())
def test_entry_plus_reversal_nets_every_account_to_zero(entry):
    led = Ledger(ACCOUNTS)
    led.post(entry)
    led.post(reversal_of(entry, new_id=entry.id + "-rev", at=T0, reason="prop"))
    assert all(b.is_zero for b in led.trial_balance().values())


# ------------------------------------------------------------------ added with the implementation
def test_net_by_direction_totals_each_side():
    e = je("e", ("owner:o:wallet", D, GBP(850)), ("agent:a:holds", C, GBP(800)))
    assert net_by_direction(e.postings, "GBP") == (GBP(850), GBP(800))
    assert net_by_direction([], "GBP") == (GBP(0), GBP(0))


@pytest.mark.parametrize(
    ("account_type", "debit_sign"),
    [
        (AccountType.ASSET, 1),
        (AccountType.EXPENSE, 1),
        (AccountType.LIABILITY, -1),
        (AccountType.EQUITY, -1),
        (AccountType.INCOME, -1),
    ],
)
def test_signed_amount_follows_the_normal_side(account_type, debit_sign):
    assert signed_amount(account_type, Posting("x", D, GBP(5))) == GBP(5 * debit_sign)
    assert signed_amount(account_type, Posting("x", C, GBP(5))) == GBP(-5 * debit_sign)


def test_payment_lifecycle_postings_match_the_worked_example():
    """Top-up 100.00, authorise 8.50, capture 8.00, release 0.50 (docs/STUDY_NOTES.md)."""
    led = Ledger(ACCOUNTS)
    clearing, wallet = "platform:stripe_clearing", "owner:o:wallet"
    hold, tesco = "agent:a:holds", "merchant:tesco:payable"
    led.post(je("1", (clearing, D, GBP(10_000)), (wallet, C, GBP(10_000))))
    led.post(je("2", (wallet, D, GBP(850)), (hold, C, GBP(850))))
    assert (led.balance(wallet), led.balance(hold)) == (GBP(9_150), GBP(850))
    led.post(je("3", (hold, D, GBP(800)), (tesco, C, GBP(800))))
    led.post(je("4", (hold, D, GBP(50)), (wallet, C, GBP(50))))
    tb = led.trial_balance()
    assert [tb[c].amount for c in (clearing, wallet, hold, tesco)] == [10_000, 9_200, 0, 800]


def test_unknown_account_and_reopened_account_raise():
    led = Ledger(ACCOUNTS)
    with pytest.raises(UnknownAccountError):
        led.balance("nope")
    with pytest.raises(LedgerError):
        led.open_account(ACCOUNTS[0])
    led.open_account(Account("agent:b:holds", AccountType.LIABILITY, "GBP"))
    assert led.balance("agent:b:holds") == GBP(0)


def test_reversal_links_back_to_the_original():
    e = je("orig", ("owner:o:wallet", D, GBP(5)), ("agent:a:holds", C, GBP(5)))
    r = reversal_of(e, new_id="rev", at=T0, reason="typo")
    assert r.reference == "orig" and "typo" in r.description
    assert [p.direction for p in r.postings] == [C, D]
