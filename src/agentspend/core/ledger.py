"""Double-entry ledger. CORE.

Written by Claude at Rafael's request (docs/DECISIONS.md, D7).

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

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from agentspend.money import Money, sum_money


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
    if len(entry.postings) < 2:
        raise EmptyEntryError(f"entry {entry.id} has {len(entry.postings)} posting(s); needs 2+")
    for p in entry.postings:
        if not p.amount.is_positive:
            raise NonPositivePostingError(f"entry {entry.id}: {p.account} has {p.amount.amount}")
    currencies = {p.amount.currency for p in entry.postings}
    if len(currencies) > 1:
        raise MixedCurrencyError(f"entry {entry.id} mixes {sorted(currencies)}")
    debits, credits = net_by_direction(entry.postings, currencies.pop())
    if debits != credits:
        raise UnbalancedEntryError(f"entry {entry.id}: debits {debits} != credits {credits}")


def check_accounts(entry: JournalEntry, accounts: Mapping[str, Account]) -> None:
    """Invariant 4: every posting names a known account and uses that account's currency.

    Shared by the in-memory ledger and the SQL ledger, so there is one version of the rule.
    """
    for p in entry.postings:
        account = accounts.get(p.account)
        if account is None:
            raise UnknownAccountError(p.account)
        if account.currency != p.amount.currency:
            raise MixedCurrencyError(
                f"{p.account} holds {account.currency}, posting is in {p.amount.currency}"
            )


def signed_amount(account_type: AccountType, posting: Posting) -> Money:
    """Contribution of ``posting`` to the balance of an account of ``account_type``.

    Debit-normal accounts: debit is +, credit is -. Credit-normal: the reverse.
    """
    grows_with = Direction.DEBIT if account_type in DEBIT_NORMAL else Direction.CREDIT
    return posting.amount if posting.direction is grows_with else -posting.amount


class Ledger:
    """In-memory append-only ledger. The SQL store (plumbing) mirrors these rules.

    ``entries`` returns a tuple so callers cannot mutate history in place.
    """

    def __init__(self, accounts: Iterable[Account]) -> None:
        self._accounts: dict[str, Account] = {a.code: a for a in accounts}
        self._entries: list[JournalEntry] = []
        self._entry_ids: set[str] = set()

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
        """Validate and append. Reject unknown accounts, wrong currency, duplicate ids.

        Every check runs before the append, so a rejected entry leaves nothing behind.
        """
        validate_entry(entry)
        check_accounts(entry, self._accounts)
        if entry.id in self._entry_ids:
            raise DuplicateEntryError(entry.id)
        self._entries.append(entry)
        self._entry_ids.add(entry.id)

    def balance(self, account_code: str, *, as_of: datetime | None = None) -> Money:
        """Derive the balance by folding postings (optionally only entries <= as_of)."""
        account = self._accounts.get(account_code)
        if account is None:
            raise UnknownAccountError(account_code)
        total = Money.zero(account.currency)
        for entry in self._entries:
            if as_of is not None and entry.occurred_at > as_of:
                continue
            for p in entry.postings:
                if p.account == account_code:
                    total = total + signed_amount(account.type, p)
        return total

    def trial_balance(self) -> dict[str, Money]:
        """Balance of every account. Signed debit-minus-credit totals must sum to zero."""
        return {code: self.balance(code) for code in self._accounts}


def reversal_of(entry: JournalEntry, *, new_id: str, at: datetime, reason: str) -> JournalEntry:
    """Build the entry that cancels ``entry``: same accounts and amounts, directions swapped."""
    flipped = {Direction.DEBIT: Direction.CREDIT, Direction.CREDIT: Direction.DEBIT}
    return JournalEntry(
        id=new_id,
        occurred_at=at,
        description=f"reversal of {entry.id}: {reason}",
        postings=tuple(Posting(p.account, flipped[p.direction], p.amount) for p in entry.postings),
        reference=entry.id,
    )


def net_by_direction(postings: Sequence[Posting], currency: str) -> tuple[Money, Money]:
    """Return (total debits, total credits). Helper for validate_entry and tests."""
    debits = [p.amount for p in postings if p.direction is Direction.DEBIT]
    credits = [p.amount for p in postings if p.direction is Direction.CREDIT]
    return sum_money(debits, currency), sum_money(credits, currency)
