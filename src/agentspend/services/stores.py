"""SQL-backed stores that delegate every rule to core. PLUMBING.

- SqlIdempotencyStore implements core.idempotency.IdempotencyStore (pure storage).
- AuditSink / ChainedAuditSink write audit events; hashes come from core.audit.
- SqlLedger persists journal entries after core.ledger validates them, and rebuilds a
  core Ledger from the database to derive balances.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, cast

from sqlalchemy import ColumnElement, CursorResult, delete, null, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agentspend.core import audit as core_audit
from agentspend.core import ledger as core_ledger
from agentspend.core.idempotency import IdempotencyRecord, RecordState, StoredResponse
from agentspend.db import (
    AccountRow,
    AuditEventRow,
    IdempotencyRow,
    JournalEntryRow,
    PostingRow,
    utcnow,
)
from agentspend.money import Money


# ------------------------------------------------------------------ idempotency
class SqlIdempotencyStore:
    def __init__(self, session: Session) -> None:
        self.s = session

    def _row(self, scope: str, key: str) -> IdempotencyRow | None:
        # populate_existing: read the database, not a copy this session cached earlier.
        return self.s.scalar(
            select(IdempotencyRow)
            .where(IdempotencyRow.scope == scope, IdempotencyRow.key == key)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def _to_record(row: IdempotencyRow) -> IdempotencyRecord:
        resp = None
        if row.status_code is not None:
            resp = StoredResponse(row.status_code, row.body or {})
        return IdempotencyRecord(
            scope=row.scope,
            key=row.key,
            fingerprint=row.fingerprint,
            state=RecordState(row.state),
            created_at=row.created_at,
            response=resp,
            claimed_at=row.claimed_at,
        )

    def get(self, scope: str, key: str) -> IdempotencyRecord | None:
        row = self._row(scope, key)
        return None if row is None else self._to_record(row)

    def insert_if_absent(self, record: IdempotencyRecord) -> bool:
        # The UNIQUE(scope, key) constraint makes this atomic across requests.
        try:
            with self.s.begin_nested():
                self.s.add(
                    IdempotencyRow(
                        scope=record.scope,
                        key=record.key,
                        fingerprint=record.fingerprint,
                        state=record.state.value,
                        created_at=record.created_at,
                        claimed_at=record.claimed_at,
                    )
                )
        except IntegrityError:
            return False
        return True

    @staticmethod
    def _still(old: IdempotencyRecord) -> tuple[ColumnElement[bool], ...]:
        """WHERE clause for "the row is still the record I read"."""
        return (
            IdempotencyRow.scope == old.scope,
            IdempotencyRow.key == old.key,
            IdempotencyRow.fingerprint == old.fingerprint,
            IdempotencyRow.state == old.state.value,
            IdempotencyRow.created_at == old.created_at,
            IdempotencyRow.claimed_at == old.claimed_at,
        )

    def replace_if_unchanged(self, old: IdempotencyRecord, new: IdempotencyRecord) -> bool:
        # One UPDATE statement: check and write cannot be separated by another writer.
        result = self.s.execute(
            update(IdempotencyRow)
            .where(*self._still(old))
            .values(
                fingerprint=new.fingerprint,
                state=new.state.value,
                created_at=new.created_at,
                claimed_at=new.claimed_at,
                status_code=new.response.status_code if new.response else None,
                body=dict(new.response.body) if new.response else null(),
            )
            .execution_options(synchronize_session=False)
        )
        return cast("CursorResult[Any]", result).rowcount == 1

    def delete_if_unchanged(self, old: IdempotencyRecord) -> bool:
        result = self.s.execute(
            delete(IdempotencyRow)
            .where(*self._still(old))
            .execution_options(synchronize_session=False)
        )
        return cast("CursorResult[Any]", result).rowcount == 1


# ------------------------------------------------------------------ audit
class AuditSink(Protocol):
    def record(self, *, actor: str, action: str, payload: Mapping[str, Any]) -> None: ...


@dataclass
class MemoryAuditSink:
    """Collects events without hashing. For plumbing tests only."""

    events: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    def record(self, *, actor: str, action: str, payload: Mapping[str, Any]) -> None:
        self.events.append((actor, action, dict(payload)))


def load_chain(session: Session) -> list[core_audit.AuditEvent]:
    rows = session.scalars(select(AuditEventRow).order_by(AuditEventRow.seq)).all()
    return [
        core_audit.AuditEvent(
            seq=r.seq,
            at=r.at,
            actor=r.actor,
            action=r.action,
            payload=r.payload,
            prev_hash=r.prev_hash,
            hash=r.hash,
        )
        for r in rows
    ]


class ChainedAuditSink:
    """Appends hash-chained events to audit_events using core.audit.append."""

    def __init__(self, session: Session) -> None:
        self.s = session

    def record(self, *, actor: str, action: str, payload: Mapping[str, Any]) -> None:
        # Loads the whole chain: fine at demo scale (thousands of rows). The seq primary
        # key means two concurrent appends cannot both take the same position; the loser
        # gets an IntegrityError and its transaction rolls back.
        chain = load_chain(self.s)
        ev = core_audit.append(chain, at=utcnow(), actor=actor, action=action, payload=payload)
        self.s.add(
            AuditEventRow(
                seq=ev.seq,
                at=ev.at,
                actor=ev.actor,
                action=ev.action,
                payload=dict(ev.payload),
                prev_hash=ev.prev_hash,
                hash=ev.hash,
            )
        )
        self.s.flush()


def verify_audit(session: Session) -> core_audit.VerifyResult:
    return core_audit.verify_chain(load_chain(session))


# ------------------------------------------------------------------ ledger
class SqlLedger:
    def __init__(self, session: Session) -> None:
        self.s = session

    def ensure_account(self, code: str, type_: core_ledger.AccountType, currency: str) -> None:
        if self.s.get(AccountRow, code) is None:
            self.s.add(AccountRow(code=code, type=type_.value, currency=currency))
            self.s.flush()

    def load(self) -> core_ledger.Ledger:
        accounts = [
            core_ledger.Account(a.code, core_ledger.AccountType(a.type), a.currency)
            for a in self.s.scalars(select(AccountRow)).all()
        ]
        ledger = core_ledger.Ledger(accounts)
        entries = self.s.scalars(select(JournalEntryRow).order_by(JournalEntryRow.occurred_at))
        for e in entries.all():
            postings = self.s.scalars(
                select(PostingRow).where(PostingRow.entry_id == e.id).order_by(PostingRow.id)
            ).all()
            ledger.post(
                core_ledger.JournalEntry(
                    id=e.id,
                    occurred_at=e.occurred_at,
                    description=e.description,
                    reference=e.reference,
                    postings=tuple(
                        core_ledger.Posting(
                            p.account,
                            core_ledger.Direction(p.direction),
                            Money(p.amount_minor, p.currency),
                        )
                        for p in postings
                    ),
                )
            )
        return ledger

    def post(self, entry: core_ledger.JournalEntry) -> None:
        core_ledger.validate_entry(entry)  # core decides; we only persist valid entries
        for p in entry.postings:
            acct = self.s.get(AccountRow, p.account)
            if acct is None:
                raise core_ledger.UnknownAccountError(p.account)
        self.s.add(
            JournalEntryRow(
                id=entry.id,
                occurred_at=entry.occurred_at,
                description=entry.description,
                reference=entry.reference,
            )
        )
        self.s.flush()
        for p in entry.postings:
            self.s.add(
                PostingRow(
                    entry_id=entry.id,
                    account=p.account,
                    direction=p.direction.value,
                    amount_minor=p.amount.amount,
                    currency=p.amount.currency,
                )
            )
        self.s.flush()


def entry(
    id_: str,
    at: datetime,
    description: str,
    reference: str | None,
    debit: str,
    credit: str,
    amount: Money,
) -> core_ledger.JournalEntry:
    """Two-leg entry helper: debit one account, credit another, same amount."""
    return core_ledger.JournalEntry(
        id=id_,
        occurred_at=at,
        description=description,
        reference=reference,
        postings=(
            core_ledger.Posting(debit, core_ledger.Direction.DEBIT, amount),
            core_ledger.Posting(credit, core_ledger.Direction.CREDIT, amount),
        ),
    )
