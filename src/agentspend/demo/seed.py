"""Create a demo owner, agent and mandate. PLUMBING (implemented).

Default mandate (the project's running example):
    £50 per rolling 7 days, groceries only, Tesco / Sainsbury's / Oddbox,
    max £20 per transaction, owner approval above £15, expires in 30 days.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session, sessionmaker

from agentspend.auth import KeyKind, generate_api_key, hash_api_key, new_id
from agentspend.db import Agent, MandateRow, Owner, session_scope
from agentspend.money import Money
from agentspend.payments.provider import FakeProvider
from agentspend.schemas import MandateSpec, RollingLimitSpec
from agentspend.services.mapping import spec_to_rules
from agentspend.services.payments import PaymentService
from agentspend.services.stores import AuditSink, ChainedAuditSink, MemoryAuditSink

log = logging.getLogger("agentspend.seed")


@dataclass
class SeedResult:
    owner_id: str
    owner_key: str
    agent_id: str
    agent_key: str
    mandate_id: str
    warnings: list[str]


def demo_spec(agent_id: str, now: datetime) -> MandateSpec:
    return MandateSpec(
        agent_id=agent_id,
        currency="GBP",
        valid_from=now,
        valid_until=now + timedelta(days=30),
        allowed_categories=["groceries"],
        allowed_merchants=["tesco", "sainsburys", "oddbox"],
        per_transaction_max_minor=2000,
        rolling_limits=[RollingLimitSpec(cap_minor=5000, window=timedelta(days=7))],
        approval_threshold_minor=1500,
    )


def _memory_sink(_: Session) -> AuditSink:
    return MemoryAuditSink()


def seed(sessions: sessionmaker[Session]) -> SeedResult:
    warnings: list[str] = []
    now = datetime.now(UTC)
    owner_key = generate_api_key(KeyKind.OWNER)
    agent_key = generate_api_key(KeyKind.AGENT)
    owner = Owner(id=new_id("ow"), name="Demo owner", api_key_hash=hash_api_key(owner_key))
    agent = Agent(
        id=new_id("ag"),
        owner_id=owner.id,
        name="Grocery agent",
        api_key_hash=hash_api_key(agent_key),
    )
    spec = demo_spec(agent.id, now)
    mandate = MandateRow(
        id=new_id("md"),
        owner_id=owner.id,
        agent_id=agent.id,
        currency="GBP",
        rules=spec_to_rules(spec),
        valid_from=now,
        valid_until=spec.valid_until,
    )
    with session_scope(sessions) as s:
        s.add(owner)
        s.flush()
        s.add(agent)
        s.flush()
        s.add(mandate)

    audit_factory: Callable[[Session], AuditSink] = ChainedAuditSink
    try:
        with session_scope(sessions) as s:
            ChainedAuditSink(s).record(
                actor="system",
                action="seed",
                payload={"owner_id": owner.id, "agent_id": agent.id, "mandate_id": mandate.id},
            )
    except NotImplementedError:
        warnings.append("core.audit not implemented yet: seeded WITHOUT audit events")
        audit_factory = _memory_sink

    try:
        svc = PaymentService(
            sessions=sessions, provider=FakeProvider(), audit_factory=audit_factory
        )
        svc.top_up(owner.id, Money(10_000, "GBP"))
    except NotImplementedError:
        warnings.append("core.ledger not implemented yet: wallet NOT funded in the ledger")

    return SeedResult(owner.id, owner_key, agent.id, agent_key, mandate.id, warnings)
