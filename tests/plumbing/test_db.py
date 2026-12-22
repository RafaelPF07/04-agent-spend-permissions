from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, StatementError

from agentspend.db import (
    AuditEventRow,
    JournalEntryRow,
    PostingRow,
    init_db,
    make_engine,
    make_session_factory,
    session_scope,
)


@pytest.fixture
def sessions():
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    return make_session_factory(engine)


def test_append_only_tables_reject_update_and_delete(sessions):
    at = datetime(2026, 10, 1, tzinfo=UTC)
    with session_scope(sessions) as s:
        s.add(JournalEntryRow(id="je_1", occurred_at=at, description="x"))
        s.flush()
        s.add(
            PostingRow(
                entry_id="je_1", account="a", direction="debit", amount_minor=1, currency="GBP"
            )
        )
        s.add(
            AuditEventRow(
                seq=0, at=at, actor="t", action="t", payload={}, prev_hash="0" * 64, hash="f" * 64
            )
        )
    for sql in (
        "UPDATE postings SET amount_minor = 999",
        "DELETE FROM postings",
        "UPDATE journal_entries SET description = 'edited'",
        "DELETE FROM audit_events",
        "UPDATE audit_events SET payload = '{}'",
    ):
        with pytest.raises(DBAPIError, match="append-only"), session_scope(sessions) as s:
            s.execute(text(sql))


def test_naive_datetimes_rejected(sessions):
    with pytest.raises(StatementError), session_scope(sessions) as s:
        s.add(JournalEntryRow(id="je_2", occurred_at=datetime(2026, 1, 1), description="x"))
        s.flush()


def test_datetimes_come_back_aware_utc(sessions):
    at = datetime(2026, 10, 1, 9, 30, tzinfo=UTC)
    with session_scope(sessions) as s:
        s.add(JournalEntryRow(id="je_3", occurred_at=at, description="x"))
    with session_scope(sessions) as s:
        row = s.get(JournalEntryRow, "je_3")
        assert row is not None and row.occurred_at == at and row.occurred_at.tzinfo is UTC
