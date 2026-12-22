"""Shared fixtures. Every test gets a fresh in-memory SQLite database and the fake provider."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from agentspend.api.app import create_app
from agentspend.auth import KeyKind, generate_api_key, hash_api_key, new_id
from agentspend.config import Settings
from agentspend.db import Agent, Owner, session_scope
from agentspend.payments.provider import FakeProvider
from agentspend.services.stores import AuditSink, ChainedAuditSink, MemoryAuditSink

WEBHOOK_SECRET = "whsec_test_dummy_secret_for_unit_tests"


@dataclass
class Ctx:
    client: TestClient
    provider: FakeProvider
    owner_id: str
    owner_key: str
    agent_id: str
    agent_key: str
    audit: MemoryAuditSink | None

    @property
    def owner_h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.owner_key}"}

    @property
    def agent_h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.agent_key}"}


def _settings() -> Settings:
    return Settings(
        database_url="sqlite:///:memory:",
        payment_provider="fake",
        # The scaffold's tests pay from an unfunded wallet (one asserts it goes to -8.00).
        # The wallet check has its own tests in tests/integration/test_hardening.py.
        require_funded_wallet=False,
        STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET,  # type: ignore[call-arg]
    )


def _build(audit_factory: Callable[[Session], AuditSink]) -> tuple[TestClient, FakeProvider]:
    provider = FakeProvider()
    app = create_app(_settings(), provider=provider, audit_factory=audit_factory)
    return TestClient(app), provider


def _seed_people(client: TestClient) -> tuple[str, str, str, str]:
    owner_key = generate_api_key(KeyKind.OWNER)
    agent_key = generate_api_key(KeyKind.AGENT)
    owner_id, agent_id = new_id("ow"), new_id("ag")
    with session_scope(client.app.state.sessions) as s:  # type: ignore[attr-defined]
        s.add(Owner(id=owner_id, name="Test owner", api_key_hash=hash_api_key(owner_key)))
        s.flush()
        s.add(
            Agent(
                id=agent_id,
                owner_id=owner_id,
                name="Test agent",
                api_key_hash=hash_api_key(agent_key),
            )
        )
    return owner_id, owner_key, agent_id, agent_key


@pytest.fixture
def ctx() -> Iterator[Ctx]:
    """Plumbing context: audit events go to memory, no hashing (core not needed)."""
    sink = MemoryAuditSink()
    client, provider = _build(lambda _s: sink)
    o, ok, a, ak = _seed_people(client)
    with client:
        yield Ctx(client, provider, o, ok, a, ak, sink)


@pytest.fixture
def full_ctx() -> Iterator[Ctx]:
    """Full context: real hash-chained audit. Needs Rafael's core modules."""
    client, provider = _build(ChainedAuditSink)
    o, ok, a, ak = _seed_people(client)
    with client:
        yield Ctx(client, provider, o, ok, a, ak, None)


def demo_mandate_json(agent_id: str, **overrides: object) -> dict[str, object]:
    now = datetime.now(UTC)
    body: dict[str, object] = {
        "agent_id": agent_id,
        "currency": "GBP",
        "valid_from": (now - timedelta(hours=1)).isoformat(),
        "valid_until": (now + timedelta(days=30)).isoformat(),
        "allowed_categories": ["groceries"],
        "allowed_merchants": ["tesco", "sainsburys", "oddbox"],
        "per_transaction_max_minor": 2000,
        "rolling_limits": [{"cap_minor": 5000, "window": "P7D"}],
        "approval_threshold_minor": 1500,
    }
    body.update(overrides)
    return body
