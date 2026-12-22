"""Money as integer minor units. PLUMBING (implemented and tested).

Rules this type enforces:
- The amount is an ``int`` in the currency's minor unit (pence for GBP). Never a float.
- Arithmetic and comparison only between the same currency.
- Conversion from a human string goes through ``Decimal`` and rejects extra precision
  ("12.345" GBP is an error, not a silent rounding).

The core modules (policy, ledger) build on this type, so it has to be boringly correct.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Final

# ISO 4217 minor-unit exponents for the currencies this project supports.
# Add more only after checking the exponent (JPY is 0, some currencies are 3).
CURRENCY_EXPONENTS: Final[dict[str, int]] = {
    "GBP": 2,
    "EUR": 2,
    "USD": 2,
    "JPY": 0,
}

CURRENCY_SYMBOLS: Final[dict[str, str]] = {"GBP": "£", "EUR": "€", "USD": "$", "JPY": "¥"}


class MoneyError(ValueError):
    """Base class for money errors."""


class CurrencyMismatchError(MoneyError):
    """Raised when combining or comparing two different currencies."""


def normalise_currency(code: str) -> str:
    """Upper-case and validate an ISO 4217 code against the supported set."""
    upper = code.strip().upper()
    if upper not in CURRENCY_EXPONENTS:
        raise MoneyError(f"unsupported currency {code!r}; supported: {sorted(CURRENCY_EXPONENTS)}")
    return upper


@dataclass(frozen=True, slots=True, order=False)
class Money:
    """An amount in integer minor units plus an ISO 4217 currency code."""

    amount: int
    currency: str

    def __post_init__(self) -> None:
        # bool is a subclass of int; reject it explicitly.
        if isinstance(self.amount, bool) or not isinstance(self.amount, int):
            raise MoneyError(
                f"amount must be an int in minor units, got {type(self.amount).__name__}"
            )
        object.__setattr__(self, "currency", normalise_currency(self.currency))

    # ---- constructors -------------------------------------------------
    @classmethod
    def zero(cls, currency: str) -> Money:
        return cls(0, currency)

    @classmethod
    def from_major(cls, value: str | Decimal | int, currency: str) -> Money:
        """Build from a major-unit value such as "12.34". Floats are refused."""
        if isinstance(value, float):
            raise MoneyError("never build Money from a float; pass a str or Decimal")
        if isinstance(value, bool):
            raise MoneyError("bool is not a money amount")
        currency = normalise_currency(currency)
        exponent = CURRENCY_EXPONENTS[currency]
        try:
            dec = Decimal(value) if not isinstance(value, Decimal) else value
        except InvalidOperation as exc:
            raise MoneyError(f"not a number: {value!r}") from exc
        if not dec.is_finite():
            raise MoneyError("amount must be finite")
        scaled = dec.scaleb(exponent)
        if scaled != scaled.to_integral_value():
            raise MoneyError(
                f"{value!r} has more decimal places than {currency} allows ({exponent})"
            )
        return cls(int(scaled), currency)

    # ---- arithmetic -----------------------------------------------------
    def _check(self, other: object) -> Money:
        if not isinstance(other, Money):
            raise TypeError(f"expected Money, got {type(other).__name__}")
        if other.currency != self.currency:
            raise CurrencyMismatchError(f"{self.currency} vs {other.currency}")
        return other

    def __add__(self, other: Money) -> Money:
        o = self._check(other)
        return Money(self.amount + o.amount, self.currency)

    def __sub__(self, other: Money) -> Money:
        o = self._check(other)
        return Money(self.amount - o.amount, self.currency)

    def __neg__(self) -> Money:
        return Money(-self.amount, self.currency)

    def __mul__(self, factor: int) -> Money:
        if isinstance(factor, bool) or not isinstance(factor, int):
            raise TypeError("Money can only be multiplied by an int")
        return Money(self.amount * factor, self.currency)

    __rmul__ = __mul__

    def __lt__(self, other: Money) -> bool:
        return self.amount < self._check(other).amount

    def __le__(self, other: Money) -> bool:
        return self.amount <= self._check(other).amount

    def __gt__(self, other: Money) -> bool:
        return self.amount > self._check(other).amount

    def __ge__(self, other: Money) -> bool:
        return self.amount >= self._check(other).amount

    # ---- predicates and formatting -------------------------------------
    @property
    def is_zero(self) -> bool:
        return self.amount == 0

    @property
    def is_positive(self) -> bool:
        return self.amount > 0

    def to_major_str(self) -> str:
        """'1234' GBP -> '12.34'. Exact, no float."""
        exponent = CURRENCY_EXPONENTS[self.currency]
        return str(Decimal(self.amount).scaleb(-exponent).quantize(Decimal(1).scaleb(-exponent)))

    def format(self) -> str:
        symbol = CURRENCY_SYMBOLS.get(self.currency, self.currency + " ")
        sign = "-" if self.amount < 0 else ""
        return f"{sign}{symbol}{Money(abs(self.amount), self.currency).to_major_str()}"

    def __str__(self) -> str:
        return self.format()


def sum_money(items: list[Money] | tuple[Money, ...], currency: str) -> Money:
    """Sum a sequence of Money in one currency. Empty input gives zero."""
    total = Money.zero(currency)
    for item in items:
        total = total + item
    return total
