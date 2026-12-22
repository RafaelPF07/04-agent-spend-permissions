"""Owner endpoints: agents, mandates, approvals, kill switches, audit, balances. PLUMBING."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy import select

from agentspend.auth import KeyKind, generate_api_key, hash_api_key, new_id
from agentspend.db import Agent, AuditEventRow, MandateRow, PaymentAttempt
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
from agentspend.services.mapping import attempt_to_out, spec_to_rules
from agentspend.services.stores import SqlLedger, verify_audit

from .deps import OwnerDep, PaymentsDep, SessionDep

router = APIRouter(prefix="/v1/owner", tags=["owner"])


def _audit(
    request: Request, session: SessionDep, actor: str, action: str, payload: dict[str, Any]
) -> None:
    request.app.state.audit_factory(session).record(actor=actor, action=action, payload=payload)


@router.get("/me")
def me(owner: OwnerDep) -> dict[str, str]:
    return {"id": owner.id, "name": owner.name}


# ------------------------------------------------------------------ agents
@router.post("/agents", status_code=201)
def create_agent(
    body: AgentCreate, owner: OwnerDep, session: SessionDep, request: Request
) -> AgentCreated:
    raw = generate_api_key(KeyKind.AGENT)
    agent = Agent(
        id=new_id("ag"), owner_id=owner.id, name=body.name, api_key_hash=hash_api_key(raw)
    )
    session.add(agent)
    session.flush()
    _audit(request, session, f"owner:{owner.id}", "agent.created", {"agent_id": agent.id})
    return AgentCreated(id=agent.id, name=agent.name, api_key=raw)


@router.get("/agents")
def list_agents(owner: OwnerDep, session: SessionDep) -> list[AgentOut]:
    rows = session.scalars(select(Agent).where(Agent.owner_id == owner.id)).all()
    return [AgentOut(id=a.id, name=a.name, frozen=a.frozen) for a in rows]


def _own_agent(session: SessionDep, owner_id: str, agent_id: str) -> Agent:
    agent = session.get(Agent, agent_id)
    if agent is None or agent.owner_id != owner_id:
        raise HTTPException(404, "agent not found")
    return agent


@router.post("/agents/{agent_id}/freeze")
def freeze_agent(agent_id: str, owner: OwnerDep, session: SessionDep, request: Request) -> AgentOut:
    agent = _own_agent(session, owner.id, agent_id)
    killswitch.set_agent_frozen(session, agent.id, True)
    _audit(request, session, f"owner:{owner.id}", "agent.frozen", {"agent_id": agent.id})
    return AgentOut(id=agent.id, name=agent.name, frozen=True)


@router.post("/agents/{agent_id}/unfreeze")
def unfreeze_agent(
    agent_id: str, owner: OwnerDep, session: SessionDep, request: Request
) -> AgentOut:
    agent = _own_agent(session, owner.id, agent_id)
    killswitch.set_agent_frozen(session, agent.id, False)
    _audit(request, session, f"owner:{owner.id}", "agent.unfrozen", {"agent_id": agent.id})
    return AgentOut(id=agent.id, name=agent.name, frozen=False)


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
    spec: MandateSpec, owner: OwnerDep, session: SessionDep, request: Request
) -> MandateOut:
    _own_agent(session, owner.id, spec.agent_id)
    row = MandateRow(
        id=new_id("md"),
        owner_id=owner.id,
        agent_id=spec.agent_id,
        currency=spec.currency,
        rules=spec_to_rules(spec),
        valid_from=spec.valid_from or datetime.now(UTC),
        valid_until=spec.valid_until,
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
    mandate_id: str, owner: OwnerDep, session: SessionDep, request: Request
) -> MandateOut:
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
    body: KillSwitchIn, owner: OwnerDep, session: SessionDep, request: Request
) -> KillSwitchOut:
    # Demo simplification: any owner can flip the global switch. A real system would
    # restrict this to a platform admin role (see CLAUDE.md stretch goals).
    killswitch.set_global(session, body.on)
    _audit(request, session, f"owner:{owner.id}", "kill_switch.global", {"on": body.on})
    return KillSwitchOut(global_on=body.on)


# ------------------------------------------------------------------ audit + ledger
@router.get("/audit")
def list_audit(
    owner: OwnerDep, session: SessionDep, limit: Annotated[int, Query(ge=1, le=500)] = 100
) -> list[dict[str, Any]]:
    rows = session.scalars(select(AuditEventRow).order_by(AuditEventRow.seq.desc()).limit(limit))
    return [
        {
            "seq": r.seq,
            "at": r.at.isoformat(),
            "actor": r.actor,
            "action": r.action,
            "payload": r.payload,
            "hash": r.hash[:12],
        }
        for r in rows.all()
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
    mine_prefixes = (f"owner:{owner.id}:",)
    agent_ids = {a.id for a in session.scalars(select(Agent).where(Agent.owner_id == owner.id))}
    out = []
    for code, money in sorted(tb.items()):
        if code.startswith(mine_prefixes) or any(code == f"agent:{a}:holds" for a in agent_ids):
            out.append(BalanceOut(account=code, amount_minor=money.amount, currency=money.currency))
    return out
