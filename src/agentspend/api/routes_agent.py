"""Agent endpoints: see own mandate, request payments, capture. PLUMBING."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import select

from agentspend.db import MandateRow, PaymentAttempt
from agentspend.schemas import AuthoriseRequest, CaptureRequest, PaymentOut
from agentspend.services.mapping import attempt_to_out

from .deps import AgentDep, PaymentsDep, SessionDep

router = APIRouter(prefix="/v1/agent", tags=["agent"])


@router.get("/me")
def me(agent: AgentDep, session: SessionDep) -> dict[str, Any]:
    """What the agent may do. Agents should read this before shopping, not guess."""
    rows = session.scalars(
        select(MandateRow).where(MandateRow.agent_id == agent.id, MandateRow.revoked.is_(False))
    ).all()
    return {
        "agent_id": agent.id,
        "frozen": agent.frozen,
        "mandates": [
            {
                "id": m.id,
                "currency": m.currency,
                "valid_until": m.valid_until.isoformat(),
                "rules": m.rules,
            }
            for m in rows
        ],
    }


@router.post("/payments", responses={201: {}, 202: {}, 402: {}, 403: {}})
def authorise(
    body: AuthoriseRequest,
    agent: AgentDep,
    payments: PaymentsDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    status, payload = payments.authorise(agent.id, body, idempotency_key)
    return JSONResponse(status_code=status, content=payload)


@router.get("/payments/{payment_id}")
def get_payment(payment_id: str, agent: AgentDep, session: SessionDep) -> PaymentOut:
    a = session.get(PaymentAttempt, payment_id)
    if a is None or a.agent_id != agent.id:
        raise HTTPException(404, "payment not found")
    return attempt_to_out(a)


@router.post("/payments/{payment_id}/capture")
def capture(
    payment_id: str, body: CaptureRequest, agent: AgentDep, payments: PaymentsDep
) -> dict[str, Any]:
    return payments.capture(agent.id, payment_id, body.amount_minor)
