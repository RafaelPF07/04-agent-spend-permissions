"""Payment orchestration: idempotency -> policy -> provider -> ledger -> audit. PLUMBING.

This file only sequences calls. Every decision is made in ``agentspend.core``.

Ledger postings (see core/ledger.py for the chart of accounts):
    top-up        Dr platform:stripe_clearing   Cr owner:{o}:wallet
    authorise     Dr owner:{o}:wallet           Cr agent:{a}:holds
    capture X     Dr agent:{a}:holds            Cr merchant:{m}:payable      (X)
      remainder   Dr agent:{a}:holds            Cr owner:{o}:wallet          (hold - X)
    void/expire   Dr agent:{a}:holds            Cr owner:{o}:wallet          (hold)

Transactions: the idempotency claim is committed in its own transaction BEFORE the
work starts, so a concurrent retry sees IN_PROGRESS and gets 409. If the work raises,
the claim is abandoned so the client can retry. The provider call uses a key derived
from the client's key, so a retry after a crash replays at Stripe instead of creating
a second hold.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from agentspend import merchants
from agentspend.auth import new_id
from agentspend.core import idempotency as idem
from agentspend.core import policy
from agentspend.core.ledger import AccountType
from agentspend.db import Agent, MandateRow, PaymentAttempt, session_scope, utcnow
from agentspend.money import Money
from agentspend.payments.provider import PaymentProvider, ProviderError
from agentspend.schemas import AuthoriseRequest
from agentspend.services import killswitch
from agentspend.services.mapping import (
    COUNTED_STATUSES,
    attempt_to_out,
    attempt_to_prior_spend,
    row_to_mandate,
)
from agentspend.services.stores import AuditSink, ChainedAuditSink, SqlIdempotencyStore, SqlLedger
from agentspend.services.stores import entry as two_leg

CLEARING = "platform:stripe_clearing"


def wallet(owner_id: str) -> str:
    return f"owner:{owner_id}:wallet"


def holds(agent_id: str) -> str:
    return f"agent:{agent_id}:holds"


def payable(merchant_id: str) -> str:
    return f"merchant:{merchant_id}:payable"


STATUS_HTTP = {
    "authorised": 201,
    "pending_approval": 202,
    "denied": 403,
    "failed": 402,
    "captured": 200,
    "voided": 200,
}


class NotFoundError(Exception):
    pass


class InvalidStateError(Exception):
    pass


@dataclass
class PaymentService:
    sessions: sessionmaker[Session]
    provider: PaymentProvider
    audit_factory: Callable[[Session], AuditSink] = ChainedAuditSink
    now: Callable[[], datetime] = utcnow

    # ------------------------------------------------------------ agent: authorise
    def authorise(
        self, agent_id: str, req: AuthoriseRequest, idempotency_key: str | None
    ) -> tuple[int, dict[str, Any]]:
        key = idem.validate_key(idempotency_key)
        scope = f"agent:{agent_id}"
        fp = idem.fingerprint("POST", "/v1/agent/payments", req.model_dump(mode="json"))

        with session_scope(self.sessions) as s:  # transaction 1: claim the key
            started = idem.begin(
                SqlIdempotencyStore(s), scope=scope, key=key, request_fingerprint=fp, now=self.now()
            )
        if not started.is_new:
            assert started.replay is not None
            return started.replay.status_code, dict(started.replay.body)

        try:
            with session_scope(self.sessions) as s:  # transaction 2: do the work
                status, body = self._authorise(s, agent_id, req, key)
                idem.complete(
                    SqlIdempotencyStore(s),
                    scope=scope,
                    key=key,
                    response=idem.StoredResponse(status, body),
                )
        except Exception:
            with session_scope(self.sessions) as s:
                idem.abandon(SqlIdempotencyStore(s), scope=scope, key=key)
            raise
        return status, body

    def _authorise(
        self, s: Session, agent_id: str, req: AuthoriseRequest, key: str
    ) -> tuple[int, dict[str, Any]]:
        agent = s.get(Agent, agent_id)
        if agent is None:
            raise NotFoundError(agent_id)
        merchant = merchants.lookup(req.merchant_id)  # category from registry, not the agent
        amount = Money(req.amount_minor, req.currency)
        now = self.now()
        result = self._evaluate(s, agent, merchant, amount, now, req.description)

        attempt = PaymentAttempt(
            id=new_id("pay"),
            agent_id=agent.id,
            mandate_id=result.mandate_id,
            merchant_id=merchant.id,
            merchant_category=merchant.category,
            amount_minor=amount.amount,
            currency=amount.currency,
            description=req.description,
            status="denied",
            decision=result.decision.value,
            reasons=[r.value for r in result.reasons],
            trace=list(result.trace),
            created_at=now,
        )
        s.add(attempt)
        s.flush()
        audit = self.audit_factory(s)

        if result.decision is policy.Decision.APPROVE:
            self._place_hold(s, agent, attempt, provider_key=f"{agent.id}:{key}:hold")
        elif result.decision is policy.Decision.REQUIRE_APPROVAL:
            attempt.status = "pending_approval"
        audit.record(
            actor=f"agent:{agent.id}",
            action=f"payment.{attempt.status}",
            payload={
                "payment_id": attempt.id,
                "amount_minor": attempt.amount_minor,
                "currency": attempt.currency,
                "merchant_id": attempt.merchant_id,
                "reasons": attempt.reasons,
            },
        )
        s.flush()
        return STATUS_HTTP[attempt.status], attempt_to_out(attempt).model_dump(mode="json")

    def _evaluate(
        self,
        s: Session,
        agent: Agent,
        merchant: merchants.Merchant,
        amount: Money,
        now: datetime,
        description: str,
        exclude_payment: str | None = None,
    ) -> policy.PolicyResult:
        mandates = [
            row_to_mandate(r)
            for r in s.scalars(select(MandateRow).where(MandateRow.agent_id == agent.id)).all()
        ]
        history_rows = s.scalars(
            select(PaymentAttempt).where(
                PaymentAttempt.agent_id == agent.id,
                PaymentAttempt.status.in_(COUNTED_STATUSES),
            )
        ).all()
        history = [attempt_to_prior_spend(a) for a in history_rows if a.id != exclude_payment]
        spend = policy.SpendRequest(
            agent_id=agent.id,
            merchant_id=merchant.id,
            merchant_category=merchant.category,
            amount=amount,
            requested_at=now,
            description=description,
        )
        return policy.evaluate(
            mandates, spend, history, kill_switch_on=killswitch.is_blocked(s, agent)
        )

    def _place_hold(
        self, s: Session, agent: Agent, attempt: PaymentAttempt, *, provider_key: str
    ) -> None:
        amount = Money(attempt.amount_minor, attempt.currency)
        try:
            hold = self.provider.create_hold(
                amount,
                idempotency_key=provider_key,
                metadata={"payment_id": attempt.id, "agent_id": agent.id},
            )
        except ProviderError as exc:
            attempt.status = "failed"
            attempt.trace = [*attempt.trace, f"provider error: {exc}"]
            return
        attempt.provider_ref = hold.ref
        if hold.status != "requires_capture":
            attempt.status = "failed"
            attempt.trace = [*attempt.trace, f"provider declined: {hold.decline_code}"]
            return
        attempt.status = "authorised"
        ledger = SqlLedger(s)
        ledger.ensure_account(wallet(agent.owner_id), AccountType.LIABILITY, amount.currency)
        ledger.ensure_account(holds(agent.id), AccountType.LIABILITY, amount.currency)
        ledger.post(
            two_leg(
                new_id("je"),
                self.now(),
                "authorise hold",
                attempt.id,
                debit=wallet(agent.owner_id),
                credit=holds(agent.id),
                amount=amount,
            )
        )

    # ------------------------------------------------------------ owner actions
    def _owned_attempt(
        self, s: Session, owner_id: str, payment_id: str
    ) -> tuple[PaymentAttempt, Agent]:
        attempt = s.get(PaymentAttempt, payment_id)
        agent = s.get(Agent, attempt.agent_id) if attempt else None
        if attempt is None or agent is None or agent.owner_id != owner_id:
            raise NotFoundError(payment_id)
        return attempt, agent

    def approve(self, owner_id: str, payment_id: str) -> dict[str, Any]:
        """Human approval. Hard rules are re-checked: approval only lifts the threshold."""
        with session_scope(self.sessions) as s:
            attempt, agent = self._owned_attempt(s, owner_id, payment_id)
            if attempt.status != "pending_approval":
                raise InvalidStateError(attempt.status)
            result = self._evaluate(
                s,
                agent,
                merchants.lookup(attempt.merchant_id),
                Money(attempt.amount_minor, attempt.currency),
                self.now(),
                attempt.description,
                exclude_payment=attempt.id,
            )
            only_threshold = result.decision is policy.Decision.REQUIRE_APPROVAL and set(
                result.reasons
            ) <= {policy.Reason.ABOVE_APPROVAL_THRESHOLD}
            if result.decision is policy.Decision.APPROVE or only_threshold:
                self._place_hold(s, agent, attempt, provider_key=f"{attempt.id}:approved-hold")
            else:
                attempt.status = "denied"
                attempt.reasons = [r.value for r in result.reasons]
            attempt.trace = [
                *attempt.trace,
                f"owner {owner_id} approved; recheck: {result.decision}",
            ]
            self.audit_factory(s).record(
                actor=f"owner:{owner_id}",
                action="payment.approved",
                payload={"payment_id": attempt.id, "result_status": attempt.status},
            )
            return attempt_to_out(attempt).model_dump(mode="json")

    def reject(self, owner_id: str, payment_id: str) -> dict[str, Any]:
        with session_scope(self.sessions) as s:
            attempt, _ = self._owned_attempt(s, owner_id, payment_id)
            if attempt.status != "pending_approval":
                raise InvalidStateError(attempt.status)
            attempt.status = "denied"
            attempt.reasons = [*attempt.reasons, "rejected_by_owner"]
            self.audit_factory(s).record(
                actor=f"owner:{owner_id}",
                action="payment.rejected",
                payload={"payment_id": attempt.id},
            )
            return attempt_to_out(attempt).model_dump(mode="json")

    def capture(self, agent_id: str, payment_id: str, amount_minor: int | None) -> dict[str, Any]:
        with session_scope(self.sessions) as s:
            attempt = s.get(PaymentAttempt, payment_id)
            if attempt is None or attempt.agent_id != agent_id:
                raise NotFoundError(payment_id)
            agent = s.get(Agent, agent_id)
            assert agent is not None
            if attempt.status != "authorised" or attempt.provider_ref is None:
                raise InvalidStateError(attempt.status)
            held = Money(attempt.amount_minor, attempt.currency)
            to_capture = held if amount_minor is None else Money(amount_minor, attempt.currency)
            if to_capture > held:
                raise InvalidStateError("capture exceeds hold")
            hold = self.provider.capture(
                attempt.provider_ref, amount=to_capture, idempotency_key=f"{attempt.id}:capture"
            )
            captured = hold.captured or to_capture
            ledger = SqlLedger(s)
            ledger.ensure_account(
                payable(attempt.merchant_id), AccountType.LIABILITY, held.currency
            )
            now = self.now()
            ledger.post(
                two_leg(
                    new_id("je"),
                    now,
                    "capture",
                    attempt.id,
                    debit=holds(agent.id),
                    credit=payable(attempt.merchant_id),
                    amount=captured,
                )
            )
            remainder = held - captured
            if remainder.is_positive:
                ledger.post(
                    two_leg(
                        new_id("je"),
                        now,
                        "release uncaptured remainder",
                        attempt.id,
                        debit=holds(agent.id),
                        credit=wallet(agent.owner_id),
                        amount=remainder,
                    )
                )
            attempt.status = "captured"
            attempt.captured_minor = captured.amount
            self.audit_factory(s).record(
                actor=f"agent:{agent.id}",
                action="payment.captured",
                payload={"payment_id": attempt.id, "captured_minor": captured.amount},
            )
            return attempt_to_out(attempt).model_dump(mode="json")

    def void(self, owner_id: str, payment_id: str, *, actor: str | None = None) -> dict[str, Any]:
        with session_scope(self.sessions) as s:
            attempt, agent = self._owned_attempt(s, owner_id, payment_id)
            self._void_in_session(
                s, attempt, agent, actor or f"owner:{owner_id}", call_provider=True
            )
            return attempt_to_out(attempt).model_dump(mode="json")

    def _void_in_session(
        self, s: Session, attempt: PaymentAttempt, agent: Agent, actor: str, *, call_provider: bool
    ) -> None:
        if attempt.status != "authorised" or attempt.provider_ref is None:
            raise InvalidStateError(attempt.status)
        if call_provider:
            self.provider.cancel(attempt.provider_ref, idempotency_key=f"{attempt.id}:cancel")
        SqlLedger(s).post(
            two_leg(
                new_id("je"),
                self.now(),
                "void hold",
                attempt.id,
                debit=holds(agent.id),
                credit=wallet(agent.owner_id),
                amount=Money(attempt.amount_minor, attempt.currency),
            )
        )
        attempt.status = "voided"
        self.audit_factory(s).record(
            actor=actor, action="payment.voided", payload={"payment_id": attempt.id}
        )

    # ------------------------------------------------------------ webhooks
    def on_provider_canceled(self, provider_ref: str) -> bool:
        """Stripe cancelled a hold (e.g. authorisation expired after ~7 days)."""
        with session_scope(self.sessions) as s:
            attempt = s.scalar(
                select(PaymentAttempt).where(PaymentAttempt.provider_ref == provider_ref)
            )
            if attempt is None or attempt.status != "authorised":
                return False
            agent = s.get(Agent, attempt.agent_id)
            assert agent is not None
            self._void_in_session(s, attempt, agent, "stripe", call_provider=False)
            return True

    # ------------------------------------------------------------ funding
    def top_up(self, owner_id: str, amount: Money) -> None:
        with session_scope(self.sessions) as s:
            ledger = SqlLedger(s)
            ledger.ensure_account(CLEARING, AccountType.ASSET, amount.currency)
            ledger.ensure_account(wallet(owner_id), AccountType.LIABILITY, amount.currency)
            ledger.post(
                two_leg(
                    new_id("je"),
                    self.now(),
                    "owner top-up",
                    None,
                    debit=CLEARING,
                    credit=wallet(owner_id),
                    amount=amount,
                )
            )
            self.audit_factory(s).record(
                actor=f"owner:{owner_id}",
                action="wallet.top_up",
                payload={"amount_minor": amount.amount, "currency": amount.currency},
            )
