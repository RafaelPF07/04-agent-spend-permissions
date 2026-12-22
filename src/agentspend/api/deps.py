"""Request dependencies: DB session, caller identity. PLUMBING (implemented)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from agentspend.auth import KeyKind, hash_api_key, kind_of, parse_bearer
from agentspend.db import Agent, Owner
from agentspend.services.payments import PaymentService


def get_sessions(request: Request) -> sessionmaker[Session]:
    factory: sessionmaker[Session] = request.app.state.sessions
    return factory


def get_session(request: Request) -> Iterator[Session]:
    factory: sessionmaker[Session] = request.app.state.sessions
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_payments(request: Request) -> PaymentService:
    svc: PaymentService = request.app.state.payments
    return svc


SessionDep = Annotated[Session, Depends(get_session)]
PaymentsDep = Annotated[PaymentService, Depends(get_payments)]

_UNAUTH = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="missing or invalid API key",
    headers={"WWW-Authenticate": "Bearer"},
)


def _token(authorization: str | None, expected: KeyKind) -> str:
    token = parse_bearer(authorization)
    if token is None or kind_of(token) is not expected:
        raise _UNAUTH
    return token


def current_owner(
    session: SessionDep, authorization: Annotated[str | None, Header()] = None
) -> Owner:
    token = _token(authorization, KeyKind.OWNER)
    owner = session.scalar(select(Owner).where(Owner.api_key_hash == hash_api_key(token)))
    if owner is None:
        raise _UNAUTH
    return owner


def current_agent(
    session: SessionDep, authorization: Annotated[str | None, Header()] = None
) -> Agent:
    token = _token(authorization, KeyKind.AGENT)
    agent = session.scalar(select(Agent).where(Agent.api_key_hash == hash_api_key(token)))
    if agent is None:
        raise _UNAUTH
    return agent


OwnerDep = Annotated[Owner, Depends(current_owner)]
AgentDep = Annotated[Agent, Depends(current_agent)]
