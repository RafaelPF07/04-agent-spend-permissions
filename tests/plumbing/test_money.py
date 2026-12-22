from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agentspend.money import CurrencyMismatchError, Money, MoneyError, sum_money

amounts = st.integers(min_value=-(10**12), max_value=10**12)


def test_int_minor_units_only():
    assert Money(1099, "gbp").currency == "GBP"
    with pytest.raises(MoneyError):
        Money(10.99, "GBP")  # type: ignore[arg-type]
    with pytest.raises(MoneyError):
        Money(True, "GBP")


def test_unknown_currency_rejected():
    with pytest.raises(MoneyError):
        Money(1, "XYZ")


@pytest.mark.parametrize(
    ("text", "cur", "minor"),
    [
        ("12.34", "GBP", 1234),
        ("0.01", "GBP", 1),
        ("5", "GBP", 500),
        ("100", "JPY", 100),
        ("-3.50", "EUR", -350),
    ],
)
def test_from_major(text, cur, minor):
    assert Money.from_major(text, cur) == Money(minor, cur)


def test_from_major_refuses_float_and_extra_precision():
    with pytest.raises(MoneyError):
        Money.from_major(0.1, "GBP")  # type: ignore[arg-type]
    with pytest.raises(MoneyError):
        Money.from_major("12.345", "GBP")
    with pytest.raises(MoneyError):
        Money.from_major("1.5", "JPY")
    with pytest.raises(MoneyError):
        Money.from_major("abc", "GBP")
    with pytest.raises(MoneyError):
        Money.from_major(Decimal("NaN"), "GBP")


def test_mixed_currency_arithmetic_and_comparison_fail():
    with pytest.raises(CurrencyMismatchError):
        Money(1, "GBP") + Money(1, "EUR")
    with pytest.raises(CurrencyMismatchError):
        _ = Money(1, "GBP") < Money(2, "USD")


def test_format():
    assert Money(1234, "GBP").format() == "£12.34"
    assert Money(-5, "GBP").format() == "-£0.05"
    assert Money(100, "JPY").to_major_str() == "100"


def test_sum_money_empty_is_zero():
    assert sum_money([], "GBP") == Money.zero("GBP")


@given(amounts, amounts)
def test_addition_commutes(a, b):
    assert Money(a, "GBP") + Money(b, "GBP") == Money(b, "GBP") + Money(a, "GBP")


@given(amounts)
def test_major_roundtrip(a):
    m = Money(a, "GBP")
    assert Money.from_major(m.to_major_str(), "GBP") == m


@given(amounts, amounts)
def test_sub_is_add_neg(a, b):
    x, y = Money(a, "EUR"), Money(b, "EUR")
    assert x - y == x + (-y)
