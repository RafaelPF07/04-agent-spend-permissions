"""SQLite persistence with SQLAlchemy 2.x. PLUMBING (implemented).

Money columns are always two columns: ``amount_minor`` (INTEGER) and ``currency``
(TEXT, 3 chars). There is no REAL/FLOAT column anywhere in this schema.

Append-only tables (journal_entries, postings, audit_events) get SQLite triggers that
abort UPDATE and DELETE. That is a database-level backstop for the ledger and audit
invariants; the core code must still never try to mutate history.

Transactions: ``session_scope`` starts with BEGIN IMMEDIATE, which takes SQLite's single
write lock BEFORE the first read. Without it, Python's sqlite3 driver runs SELECTs outside
any transaction and only locks at the first INSERT, so two requests can both read "£40
spent" and both approve £10 against a £50 cap. See docs/DECISIONS.md, D11.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    create_engine,
    event,
    make_url,
    text,
)
from sqlalchemy.engine import Connection, Dialect, Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """Store aware datetimes as UTC; SQLite drops tzinfo, so re-attach it on load."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime; use timezone-aware UTC")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    pass


class Owner(Base):
    __tablename__ = "owners"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    api_key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Agent(Base):
    __tablename__ = "agents"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("owners.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    api_key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    frozen: Mapped[bool] = mapped_column(Boolean, default=False)  # per-agent kill switch
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MandateRow(Base):
    __tablename__ = "mandates"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("owners.id"), index=True)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    currency: Mapped[str] = mapped_column(String(3))
    rules: Mapped[dict[str, Any]] = mapped_column(JSON)  # validated MandateSpec as JSON
    valid_from: Mapped[datetime] = mapped_column(UTCDateTime)
    valid_until: Mapped[datetime] = mapped_column(UTCDateTime)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class PaymentAttempt(Base):
    __tablename__ = "payment_attempts"
    __table_args__ = (
        UniqueConstraint(
            "agent_id", "idempotency_key", "claim_created_at", name="uq_attempt_claim"
        ),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    mandate_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    merchant_id: Mapped[str] = mapped_column(String(100))
    merchant_category: Mapped[str] = mapped_column(String(100))
    amount_minor: Mapped[int] = mapped_column(Integer)
    captured_minor: Mapped[int | None] = mapped_column(Integer, nullable=True)
    currency: Mapped[str] = mapped_column(String(3))
    description: Mapped[str] = mapped_column(Text, default="")
    # Settled: pending_approval | authorised | denied | captured | voided | failed
    # In flight (committed BEFORE the provider call): authorising | capturing | voiding
    status: Mapped[str] = mapped_column(String(30), index=True)
    decision: Mapped[str] = mapped_column(String(30))
    reasons: Mapped[list[str]] = mapped_column(JSON, default=list)
    trace: Mapped[list[str]] = mapped_column(JSON, default=list)
    provider_ref: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
    # When the amount started to count towards rolling limits. Later than created_at if a
    # human approved it later.
    counted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    # When it last entered an in-flight status; recovery uses the age of this.
    in_flight_since: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    # Which idempotency claim produced this row. Unique, so one claim cannot buy twice.
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    claim_created_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class JournalEntryRow(Base):
    __tablename__ = "journal_entries"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime)
    description: Mapped[str] = mapped_column(Text)
    reference: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)


class PostingRow(Base):
    __tablename__ = "postings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entry_id: Mapped[str] = mapped_column(ForeignKey("journal_entries.id"), index=True)
    account: Mapped[str] = mapped_column(String(120), index=True)
    direction: Mapped[str] = mapped_column(String(6))  # debit | credit
    amount_minor: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3))


class AccountRow(Base):
    __tablename__ = "accounts"
    code: Mapped[str] = mapped_column(String(120), primary_key=True)
    type: Mapped[str] = mapped_column(String(12))
    currency: Mapped[str] = mapped_column(String(3))


class AuditEventRow(Base):
    __tablename__ = "audit_events"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    at: Mapped[datetime] = mapped_column(UTCDateTime)
    actor: Mapped[str] = mapped_column(String(120))
    action: Mapped[str] = mapped_column(String(80))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64), unique=True)


class IdempotencyRow(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (UniqueConstraint("scope", "key", name="uq_idem_scope_key"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(80))
    key: Mapped[str] = mapped_column(String(255))
    fingerprint: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(20))
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    body: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    claimed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class WebhookEventRow(Base):
    """Stripe event ids we have processed. Unique id makes duplicate deliveries a no-op."""

    __tablename__ = "webhook_events"
    event_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    type: Mapped[str] = mapped_column(String(100))
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)


class SettingRow(Base):
    """Key/value settings. Holds the global kill switch."""

    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(String(200))


APPEND_ONLY_TABLES = ("journal_entries", "postings", "audit_events")


# Execution option read by the "begin" hook in make_engine.
BEGIN_OPTION = "sqlite_begin"
WRITE_LOCK_WAIT_SECONDS = 30


def _install_append_only_triggers(conn: Connection) -> None:
    for table in APPEND_ONLY_TABLES:
        for op in ("UPDATE", "DELETE"):
            conn.execute(
                text(
                    f"CREATE TRIGGER IF NOT EXISTS trg_{table}_no_{op.lower()} "
                    f"BEFORE {op} ON {table} "
                    f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END;"
                )
            )


def sqlite_file(database_url: str) -> str | None:
    """The file SQLAlchemy will open, or None if there is none. Let SQLAlchemy parse the URL:
    it decodes "%20" and drops "?options", and cutting the text ourselves would not."""
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite" or url.database in (None, "", ":memory:"):
        return None
    return url.database


def make_engine(database_url: str) -> Engine:
    if (file := sqlite_file(database_url)) is not None:
        Path(file).parent.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {
            "check_same_thread": False,
            "timeout": WRITE_LOCK_WAIT_SECONDS,
        }
        if ":memory:" in database_url:
            from sqlalchemy.pool import StaticPool

            kwargs["poolclass"] = StaticPool
        else:
            # A request must never wait for a pooled connection while another waits for a
            # worker thread. The web server's thread pool already bounds the number in use.
            kwargs["max_overflow"] = -1
    engine = create_engine(database_url, **kwargs)

    if database_url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
            dbapi_conn.isolation_level = None  # we send BEGIN ourselves, below
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()

        @event.listens_for(engine, "begin")
        def _sqlite_begin(conn: Connection) -> None:
            mode = conn.get_execution_options().get(BEGIN_OPTION, "DEFERRED")
            conn.exec_driver_sql(f"BEGIN {mode}")

    return engine


def init_db(engine: Engine) -> None:
    # One write transaction, so two processes starting together do not both create tables.
    with (
        engine.connect().execution_options(**{BEGIN_OPTION: "IMMEDIATE"}) as conn,
        conn.begin(),
    ):
        Base.metadata.create_all(conn)
        if engine.dialect.name == "sqlite":
            _install_append_only_triggers(conn)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


@contextmanager
def session_scope(factory: sessionmaker[Session], *, read_only: bool = False) -> Iterator[Session]:
    """One transaction: commit on success, roll back on error.

    The default takes the write lock up front, so everything read inside stays true until
    commit. Read the clock inside the block too, not before it. ``read_only`` never blocks
    and never waits: it sees a consistent snapshot, and must not write.
    """
    session = factory()
    try:
        if not read_only:
            session.connection(execution_options={BEGIN_OPTION: "IMMEDIATE"})
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
