"""Owner endpoints: agents, mandates, approvals, kill switches, audit, balances. PLUMBING."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from agentspend.auth import KeyKind, generate_api_key, hash_api_key, new_id
from agentspend.core.policy import find_overlap
from agentspend.db import Agent, MandateRow, PaymentAttempt, session_scope
from agentspend.schemas import (
    AgentCreate,
    AgentCreated,
    AgentOut,
    AuditVerifyOut,
    BalanceOut,
    KillSwitchIn,
    KillSwitchOut,
    MandateOut,
    MandateSpec,
    PaymentOut,
)
from agentspend.services import killswitch
from agentspend.services.mapping import attempt_to_out, row_to_mandate, spec_to_rules
from agentspend.services.stores import SqlLedger, audit_events_for, verify_audit

from .deps import OwnerDep, PaymentsDep, SessionDep, SessionsDep

router = APIRouter(prefix="/v1/owner", tags=["owner"])


def _audit(
    request: Request, session: Session, actor: str, action: str, payload: dict[str, Any]
) -> None:
    request.app.state.audit_factory(session).record(actor=actor, action=action, payload=payload)


@router.get("/me")
def me(owner: OwnerDep) -> dict[str, str]:
    return {"id": owner.id, "name": owner.name}


# ------------------------------------------------------------------ agents
@router.post("/agents", status_code=201)
def create_agent(
    body: AgentCreate, owner: OwnerDep, sessions: SessionsDep, request: Request
) -> AgentCreated:
    raw = generate_api_key(KeyKind.AGENT)
    agent = Agent(
        id=new_id("ag"), owner_id=owner.id, name=body.name, api_key_hash=hash_api_key(raw)
    )
    with session_scope(sessions) as session:
        session.add(agent)
        session.flush()
        _audit(request, session, f"owner:{owner.id}", "agent.created", {"agent_id": agent.id})
    return AgentCreated(id=agent.id, name=agent.name, api_key=raw)


@router.get("/agents")
def list_agents(owner: OwnerDep, session: SessionDep) -> list[AgentOut]:
    rows = session.scalars(select(Agent).where(Agent.owner_id == owner.id)).all()
    return [AgentOut(id=a.id, name=a.name, frozen=a.frozen) for a in rows]


def _own_agent(session: Session, owner_id: str, agent_id: str) -> Agent:
    agent = session.get(Agent, agent_id)
    if agent is None or agent.owner_id != owner_id:
        raise HTTPException(404, "agent not found")
    return agent


def _set_frozen(
    agent_id: str, frozen: bool, owner_id: str, sessions: SessionsDep, request: Request
) -> AgentOut:
    with session_scope(sessions) as session:
        agent = _own_agent(session, owner_id, agent_id)
        killswitch.set_agent_frozen(session, agent.id, frozen)
        action = "agent.frozen" if frozen else "agent.unfrozen"
        _audit(request, session, f"owner:{owner_id}", action, {"agent_id": agent.id})
        return AgentOut(id=agent.id, name=agent.name, frozen=frozen)


@router.post("/agents/{agent_id}/freeze")
def freeze_agent(
    agent_id: str, owner: OwnerDep, sessions: SessionsDep, request: Request
) -> AgentOut:
    return _set_frozen(agent_id, True, owner.id, sessions, request)


@router.post("/agents/{agent_id}/unfreeze")
def unfreeze_agent(
    agent_id: str, owner: OwnerDep, sessions: SessionsDep, request: Request
) -> AgentOut:
    return _set_frozen(agent_id, False, owner.id, sessions, request)


# ------------------------------------------------------------------ mandates
def _mandate_out(m: MandateRow) -> MandateOut:
    return MandateOut(
        id=m.id,
        owner_id=m.owner_id,
        agent_id=m.agent_id,
        currency=m.currency,
        valid_from=m.valid_from,
        valid_until=m.valid_until,
        revoked=m.revoked,
        rules=m.rules,
    )


@router.post("/mandates", status_code=201)
def create_mandate(
    spec: MandateSpec, owner: OwnerDep, sessions: SessionsDep, request: Request
) -> MandateOut:
    row = MandateRow(
        id=new_id("md"),
        owner_id=owner.id,
        agent_id=spec.agent_id,
        currency=spec.currency,
        rules=spec_to_rules(spec),
        valid_from=spec.valid_from or datetime.now(UTC),
        valid_until=spec.valid_until,
    )
    row.revoked = False
    with session_scope(sessions) as session:
        _own_agent(session, owner.id, spec.agent_id)
        others = session.scalars(select(MandateRow).where(MandateRow.agent_id == spec.agent_id))
        clash = find_overlap([row_to_mandate(m) for m in others], row_to_mandate(row))
        if clash is not None:
            raise HTTPException(
                409,
                f"agent already has mandate {clash.id} in {row.currency} for part of that "
                "period; revoke it first",
            )
        session.add(row)
        session.flush()
        _audit(
            request,
            session,
            f"owner:{owner.id}",
            "mandate.created",
            {"mandate_id": row.id, "agent_id": row.agent_id, "rules": row.rules},
        )
    return _mandate_out(row)


@router.get("/mandates")
def list_mandates(owner: OwnerDep, session: SessionDep) -> list[MandateOut]:
    rows = session.scalars(select(MandateRow).where(MandateRow.owner_id == owner.id)).all()
    return [_mandate_out(m) for m in rows]


@router.post("/mandates/{mandate_id}/revoke")
def revoke_mandate(
    mandate_id: str, owner: OwnerDep, sessions: SessionsDep, request: Request
) -> MandateOut:
    with session_scope(sessions) as session:
        m = session.get(MandateRow, mandate_id)
        if m is None or m.owner_id != owner.id:
            raise HTTPException(404, "mandate not found")
        m.revoked = True
        session.flush()
        _audit(request, session, f"owner:{owner.id}", "mandate.revoked", {"mandate_id": m.id})
    return _mandate_out(m)


# ------------------------------------------------------------------ payments
@router.get("/payments")
def list_payments(
    owner: OwnerDep,
    session: SessionDep,
    status: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[PaymentOut]:
    q = (
        select(PaymentAttempt)
        .join(Agent, Agent.id == PaymentAttempt.agent_id)
        .where(Agent.owner_id == owner.id)
        .order_by(PaymentAttempt.created_at.desc())
        .limit(limit)
    )
    if status:
        q = q.where(PaymentAttempt.status == status)
    return [attempt_to_out(a) for a in session.scalars(q).all()]


@router.post("/payments/{payment_id}/approve")
def approve(payment_id: str, owner: OwnerDep, payments: PaymentsDep) -> dict[str, Any]:
    return payments.approve(owner.id, payment_id)


@router.post("/payments/{payment_id}/reject")
def reject(payment_id: str, owner: OwnerDep, payments: PaymentsDep) -> dict[str, Any]:
    return payments.reject(owner.id, payment_id)


@router.post("/payments/{payment_id}/void")
def void(payment_id: str, owner: OwnerDep, payments: PaymentsDep) -> dict[str, Any]:
    return payments.void(owner.id, payment_id)


# ------------------------------------------------------------------ kill switch
@router.get("/kill-switch")
def get_kill_switch(owner: OwnerDep, session: SessionDep) -> KillSwitchOut:
    return KillSwitchOut(global_on=killswitch.is_global_on(session))


@router.post("/kill-switch")
def set_kill_switch(
    body: KillSwitchIn, owner: OwnerDep, sessions: SessionsDep, request: Request
) -> KillSwitchOut:
    # Demo simplification: any owner can flip the global switch. A real system would
    # restrict this to a platform admin role (see CLAUDE.md stretch goals).
    with session_scope(sessions) as session:
        killswitch.set_global(session, body.on)
        _audit(request, session, f"owner:{owner.id}", "kill_switch.global", {"on": body.on})
    return KillSwitchOut(global_on=body.on)


# ------------------------------------------------------------------ audit + ledger
@router.get("/audit")
def list_audit(
    owner: OwnerDep, session: SessionDep, limit: Annotated[int, Query(ge=1, le=500)] = 100
) -> list[dict[str, Any]]:
    """Your own events. ``seq`` has gaps where other owners' events sit in the shared chain."""
    return [
        {
            "seq": r.seq,
            "at": r.at.isoformat(),
            # Only a kill switch event can come from someone else. Do not say who.
            "actor": "another owner"
            if r.actor.startswith("owner:") and r.actor != f"owner:{owner.id}"
            else r.actor,
            "action": r.action,
            "payload": r.payload,
            "hash": r.hash[:12],
        }
        for r in audit_events_for(session, owner.id, limit)
    ]


@router.get("/audit/verify")
def audit_verify(owner: OwnerDep, session: SessionDep) -> AuditVerifyOut:
    r = verify_audit(session)
    return AuditVerifyOut(
        ok=r.ok, checked=r.checked, first_bad_seq=r.first_bad_seq, reason=r.reason
    )


@router.get("/balances")
def balances(owner: OwnerDep, session: SessionDep) -> list[BalanceOut]:
    ledger = SqlLedger(session).load()
    tb = ledger.trial_balance()
    agent_ids = session.scalars(select(Agent.id).where(Agent.owner_id == owner.id))
    mine = (f"owner:{owner.id}:", *(f"agent:{a}:holds" for a in agent_ids))
    out = []
    for code, money in sorted(tb.items()):
        if code.startswith(mine):
            out.append(BalanceOut(account=code, amount_minor=money.amount, currency=money.currency))
    return out
