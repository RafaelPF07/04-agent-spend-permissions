"""Double-entry ledger. CORE: Rafael implements the functions marked NotImplementedError.

Invariants (the whole point of the module):
1. Every journal entry has at least two postings.
2. Every entry balances: sum of debits == sum of credits, per currency.
   This project allows one currency per entry (simpler; cross-currency needs FX accounts).
3. Every posting amount is strictly positive. Direction says debit or credit.
4. Every posting references an account that exists and has the entry's currency.
5. Entries are never updated or deleted. Corrections are new reversing entries.
6. Balances are derived from postings, never stored as a mutable number.
7. The sum of all accounts' signed balances is zero (follows from 2; a good property test).

Chart of accounts used by the payment flow (see CLAUDE.md, "Ledger postings"):
    platform:stripe_clearing         ASSET      money held with / in flight at Stripe
    owner:{owner_id}:wallet          LIABILITY  owner's prefunded budget we hold for them
    agent:{agent_id}:holds           LIABILITY  authorised, not yet captured
    merchant:{merchant_id}:payable   LIABILITY  captured, owed to the merchant
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from agentspend.money import Money


class AccountType(StrEnum):
    ASSET = "asset"
    LIABILITY = "liability"
    EQUITY = "equity"
    INCOME = "income"
    EXPENSE = "expense"


class Direction(StrEnum):
    DEBIT = "debit"
    CREDIT = "credit"


# Debit-normal accounts grow with debits; credit-normal accounts grow with credits.
DEBIT_NORMAL: frozenset[AccountType] = frozenset({AccountType.ASSET, AccountType.EXPENSE})


@dataclass(frozen=True, slots=True)
class Account:
    code: str
    type: AccountType
    currency: str


@dataclass(frozen=True, slots=True)
class Posting:
    account: str
    direction: Direction
    amount: Money  # strictly positive


@dataclass(frozen=True, slots=True)
class JournalEntry:
    id: str
    occurred_at: datetime
    description: str
    postings: tuple[Posting, ...]
    # Optional link to the payment attempt or idempotency key that caused it.
    reference: str | None = None


class LedgerError(Exception):
    """Base class for ledger invariant violations."""


class UnbalancedEntryError(LedgerError):
    pass


class EmptyEntryError(LedgerError):
    pass


class NonPositivePostingError(LedgerError):
    pass


class MixedCurrencyError(LedgerError):
    pass


class UnknownAccountError(LedgerError):
    pass


class DuplicateEntryError(LedgerError):
    pass


def validate_entry(entry: JournalEntry) -> None:
    """Raise the matching LedgerError if ``entry`` breaks invariants 1-3. Return None if valid.

    Check order (so tests get a predictable error): empty/too few postings,
    non-positive amounts, mixed currency, then balance.
    """
    raise NotImplementedError(
        "Rafael: >=2 postings, each amount > 0, one currency, debits == credits. "
        "Use Money arithmetic, not raw ints, so currency bugs surface."
    )


def signed_amount(account_type: AccountType, posting: Posting) -> Money:
    """Contribution of ``posting`` to the balance of an account of ``account_type``.

    Debit-normal accounts: debit is +, credit is -. Credit-normal: the reverse.
    """
    raise NotImplementedError("Rafael: use DEBIT_NORMAL and posting.direction.")


class Ledger:
    """In-memory append-only ledger. The SQL store (plumbing) mirrors these rules.

    ``entries`` returns a tuple so callers cannot mutate history in place.
    """

    def __init__(self, accounts: Iterable[Account]) -> None:
        self._accounts: dict[str, Account] = {a.code: a for a in accounts}
        self._entries: list[JournalEntry] = []

    @property
    def accounts(self) -> dict[str, Account]:
        return dict(self._accounts)

    @property
    def entries(self) -> tuple[JournalEntry, ...]:
        return tuple(self._entries)

    def open_account(self, account: Account) -> None:
        if account.code in self._accounts:
            raise LedgerError(f"account {account.code} already exists")
        self._accounts[account.code] = account

    def post(self, entry: JournalEntry) -> None:
        """Validate and append. Reject unknown accounts, wrong currency, duplicate ids."""
        raise NotImplementedError(
            "Rafael: validate_entry, check every account exists with the same currency, "
            "reject a repeated entry.id (DuplicateEntryError), then append."
        )

    def balance(self, account_code: str, *, as_of: datetime | None = None) -> Money:
        """Derive the balance by folding postings (optionally only entries <= as_of)."""
        raise NotImplementedError(
            "Rafael: sum signed_amount over postings for this account. No stored totals."
        )

    def trial_balance(self) -> dict[str, Money]:
        """Balance of every account. Signed debit-minus-credit totals must sum to zero."""
        raise NotImplementedError("Rafael: one balance per account.")


def reversal_of(entry: JournalEntry, *, new_id: str, at: datetime, reason: str) -> JournalEntry:
    """Build the entry that cancels ``entry``: same accounts and amounts, directions swapped."""
    raise NotImplementedError(
        "Rafael: flip each posting's direction. This is how corrections work in an "
        "immutable ledger."
    )


def net_by_direction(postings: Sequence[Posting], currency: str) -> tuple[Money, Money]:
    """Return (total debits, total credits). Helper for validate_entry and tests."""
    raise NotImplementedError("Rafael: two sums with Money.")
