"""Payment orchestration: idempotency -> policy -> provider -> ledger -> audit. PLUMBING.

This file only sequences calls. Every decision is made in ``agentspend.core``.

Ledger postings (see core/ledger.py for the chart of accounts):
    top-up        Dr platform:stripe_clearing   Cr owner:{o}:wallet
    authorise     Dr owner:{o}:wallet           Cr agent:{a}:holds
    capture X     Dr agent:{a}:holds            Cr merchant:{m}:payable      (X)
      remainder   Dr agent:{a}:holds            Cr owner:{o}:wallet          (hold - X)
    void/expire   Dr agent:{a}:holds            Cr owner:{o}:wallet          (hold)

Every action that touches the provider runs in three short transactions:

    1. claim    (authorise only) core.idempotency.begin; a concurrent retry now gets 409
    2. reserve  decide under the write lock and commit an IN-FLIGHT status: authorising,
                capturing or voiding. From here the money counts as spent.
       ... provider call, holding no database lock ...
    3. settle   write the ledger entry, final status, audit event and stored response

A crash between any two steps leaves a row saying what was being attempted. Repeating the
provider call with the same key (derived from the payment id) returns the original result,
so whoever finds the row, a client retry or ``recover_in_flight``, can finish the job.
Settling is a no-op if somebody else already did it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from agentspend import merchants
from agentspend.auth import new_id
from agentspend.core import idempotency as idem
from agentspend.core import policy
from agentspend.core.ledger import AccountType
from agentspend.db import (
    Agent,
    MandateRow,
    PaymentAttempt,
    WebhookEventRow,
    session_scope,
    utcnow,
)
from agentspend.money import Money
from agentspend.payments.provider import (
    PaymentProvider,
    ProviderError,
    ProviderOutcomeUnknownError,
)
from agentspend.schemas import AuthoriseRequest
from agentspend.services import killswitch
from agentspend.services.locks import AgentLocks
from agentspend.services.mapping import (
    COUNTED_STATUSES,
    IN_FLIGHT_STATUSES,
    attempt_to_out,
    attempt_to_prior_spend,
    row_to_mandate,
)
from agentspend.services.stores import AuditSink, ChainedAuditSink, SqlIdempotencyStore, SqlLedger
from agentspend.services.stores import entry as two_leg

log = logging.getLogger("agentspend.payments")


def _code(base: str, currency: str) -> str:
    """One account holds one currency. GBP uses the bare name from the chart of accounts;
    others get a suffix, so an owner can hold a GBP wallet and a EUR wallet."""
    return base if currency == "GBP" else f"{base}:{currency}"


def clearing(currency: str) -> str:
    return _code("platform:stripe_clearing", currency)


def wallet(owner_id: str, currency: str) -> str:
    return _code(f"owner:{owner_id}:wallet", currency)


def holds(agent_id: str, currency: str) -> str:
    return _code(f"agent:{agent_id}:holds", currency)


def payable(merchant_id: str, currency: str) -> str:
    return _code(f"merchant:{merchant_id}:payable", currency)


def _scope(agent_id: str) -> str:
    """Idempotency scope and audit actor for an agent."""
    return f"agent:{agent_id}"


HOLD_CANCELED = "payment_intent.canceled"

STATUS_HTTP = {
    "authorised": 201,
    "pending_approval": 202,
    "denied": 403,
    "failed": 402,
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
    require_funded_wallet: bool = True
    locks: AgentLocks = field(default_factory=AgentLocks)

    # ------------------------------------------------------------ agent: authorise
    def authorise(
        self, agent_id: str, req: AuthoriseRequest, idempotency_key: str | None
    ) -> tuple[int, dict[str, Any]]:
        key = idem.validate_key(idempotency_key)
        scope = _scope(agent_id)
        fp = idem.fingerprint("POST", "/v1/agent/payments", req.model_dump(mode="json"))

        with session_scope(self.sessions) as s:  # 1. claim
            started = idem.begin(
                SqlIdempotencyStore(s), scope=scope, key=key, request_fingerprint=fp, now=self.now()
            )
        if started.replay is not None:
            return started.replay.status_code, dict(started.replay.body)
        claim = started.claim
        assert claim is not None

        try:
            with self.locks.hold(agent_id), session_scope(self.sessions) as s:  # 2. reserve
                payment_id = self._reserve(s, agent_id, req, claim)
        except Exception:
            # Nothing was reserved, so free the key. After a takeover we cannot be sure the
            # first holder reserved nothing; keep the claim and let its lease run out.
            if not started.taken_over:
                with session_scope(self.sessions) as s:
                    idem.abandon(SqlIdempotencyStore(s), scope=scope, key=key, claim=claim)
            raise

        self._finish_hold(payment_id, actor=scope)  # provider call, then 3. settle
        with session_scope(self.sessions, read_only=True) as s:
            stored = SqlIdempotencyStore(s).get(scope, key)
        assert stored is not None and stored.response is not None
        return stored.response.status_code, dict(stored.response.body)

    def _reserve(
        self, s: Session, agent_id: str, req: AuthoriseRequest, claim: idem.IdempotencyRecord
    ) -> str:
        """Decide and record. Returns the payment id, whatever the decision was."""
        earlier = s.scalar(
            select(PaymentAttempt).where(
                PaymentAttempt.agent_id == agent_id,
                PaymentAttempt.idempotency_key == claim.key,
                PaymentAttempt.claim_created_at == claim.created_at,
            )
        )
        if earlier is not None:  # a previous holder of this claim got this far, then died
            return earlier.id
        agent = s.get(Agent, agent_id)
        if agent is None:
            raise NotFoundError(agent_id)
        merchant = merchants.lookup(req.merchant_id)  # category from registry, not the agent
        amount = Money(req.amount_minor, req.currency)
        now = self.now()  # read under the write lock, so it is later than every counted spend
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
            idempotency_key=claim.key,
            claim_created_at=claim.created_at,
        )
        if result.decision is policy.Decision.APPROVE:
            self._start(attempt, "authorising")
            attempt.counted_at = now
        elif result.decision is policy.Decision.REQUIRE_APPROVAL:
            attempt.status = "pending_approval"
        s.add(attempt)
        s.flush()
        self.audit_factory(s).record(
            actor=_scope(agent.id),
            action=f"payment.{attempt.status}",
            payload={
                "payment_id": attempt.id,
                "amount_minor": attempt.amount_minor,
                "currency": attempt.currency,
                "merchant_id": attempt.merchant_id,
                "reasons": attempt.reasons,
            },
        )
        if attempt.status != "authorising":
            self._store_response(s, attempt)
        return attempt.id

    def _start(self, attempt: PaymentAttempt, in_flight_status: str) -> None:
        attempt.status = in_flight_status
        attempt.in_flight_since = self.now()

    @staticmethod
    def _store_response(s: Session, attempt: PaymentAttempt) -> None:
        """Complete the idempotency claim this payment came from, if it is still open."""
        store = SqlIdempotencyStore(s)
        scope, key = _scope(attempt.agent_id), attempt.idempotency_key
        rec = store.get(scope, key) if key else None
        if (
            rec is not None
            and rec.state is idem.RecordState.IN_PROGRESS
            and rec.created_at == attempt.claim_created_at
        ):
            body = attempt_to_out(attempt).model_dump(mode="json")
            response = idem.StoredResponse(STATUS_HTTP[attempt.status], body)
            idem.complete(store, scope=scope, key=rec.key, response=response)

    def _evaluate(
        self,
        s: Session,
        agent: Agent,
        merchant: merchants.Merchant,
        amount: Money,
        now: datetime,
        description: str,
        *,
        agent_is_asking: bool = True,
    ) -> policy.PolicyResult:
        """Gather the facts and hand them to core. ``s`` must hold the write lock."""
        mandates = [
            row_to_mandate(r)
            for r in s.scalars(select(MandateRow).where(MandateRow.agent_id == agent.id))
        ]
        spend = policy.SpendRequest(
            agent_id=agent.id,
            merchant_id=merchant.id,
            merchant_category=merchant.category,
            amount=amount,
            requested_at=now,
            description=description,
        )
        return policy.evaluate(
            mandates,
            spend,
            self._history(s, agent, now, mandates),
            kill_switch_on=killswitch.is_blocked(s, agent),
            attempts=self._attempts(s, agent, now, mandates) if agent_is_asking else None,
            available=self._available(s, agent, amount.currency)
            if self.require_funded_wallet
            else None,
        )

    @staticmethod
    def _history(
        s: Session, agent: Agent, now: datetime, mandates: list[policy.Mandate]
    ) -> list[policy.PriorSpend]:
        """Counted spend inside the longest window any mandate uses. Core applies the rule."""
        longest = max((r.window for m in mandates for r in m.rolling_limits), default=None)
        if longest is None:
            return []
        rows = s.scalars(
            select(PaymentAttempt).where(
                PaymentAttempt.agent_id == agent.id,
                PaymentAttempt.status.in_(COUNTED_STATUSES),
                PaymentAttempt.counted_at >= now - longest,
            )
        )
        return [attempt_to_prior_spend(a, now) for a in rows]

    @staticmethod
    def _attempts(
        s: Session, agent: Agent, now: datetime, mandates: list[policy.Mandate]
    ) -> list[policy.PriorAttempt]:
        """Earlier requests. Ones refused for velocity do not count, or a client that keeps
        retrying would lock itself out for good."""
        longest = max((v.window for m in mandates for v in m.velocity_limits), default=None)
        if longest is None:
            return []
        rows = s.execute(
            select(PaymentAttempt.created_at, PaymentAttempt.mandate_id, PaymentAttempt.reasons)
            .where(PaymentAttempt.agent_id == agent.id)
            .where(PaymentAttempt.created_at >= now - longest)
        )
        return [
            policy.PriorAttempt(min(at, now), mandate_id or "")  # min: see D17
            for at, mandate_id, reasons in rows
            if policy.Reason.OVER_VELOCITY_LIMIT.value not in reasons
        ]

    @staticmethod
    def _available(s: Session, agent: Agent, currency: str) -> Money:
        """Wallet balance minus reservations the ledger cannot see yet.

        A hold reaches the ledger only once the provider confirms it, so in between it must
        be subtracted here. All of the owner's agents share the wallet.
        """
        reserved = s.scalar(
            select(func.coalesce(func.sum(PaymentAttempt.amount_minor), 0))
            .join(Agent, Agent.id == PaymentAttempt.agent_id)
            .where(
                Agent.owner_id == agent.owner_id,
                PaymentAttempt.currency == currency,
                PaymentAttempt.status == "authorising",
            )
        )
        balance = SqlLedger(s).balance(wallet(agent.owner_id, currency), currency)
        return balance - Money(int(reserved or 0), currency)

    def _snapshot(self, payment_id: str) -> PaymentAttempt:
        with session_scope(self.sessions, read_only=True) as s:
            attempt = s.get(PaymentAttempt, payment_id)
        if attempt is None:
            raise NotFoundError(payment_id)
        return attempt

    def _finish_hold(self, payment_id: str, *, actor: str) -> None:
        """authorising -> authorised | failed. Safe to call twice, or from two places."""
        a = self._snapshot(payment_id)
        if a.status != "authorising":
            return
        amount = Money(a.amount_minor, a.currency)
        ref, problem = None, None
        try:
            hold = self.provider.create_hold(
                amount,
                idempotency_key=f"{a.id}:hold",
                metadata={"payment_id": a.id, "agent_id": a.agent_id},
            )
        except ProviderOutcomeUnknownError:
            raise  # stay in flight: the hold may exist, so the money must stay reserved
        except ProviderError as exc:
            problem = f"provider error: {exc}"
        else:
            ref = hold.ref
            if hold.status != "requires_capture":
                problem = f"provider declined: {hold.decline_code}"

        with session_scope(self.sessions) as s:
            attempt, agent = self._attempt(s, payment_id)
            if attempt.status != "authorising":
                return
            attempt.provider_ref = ref
            if problem is None:
                attempt.status = "authorised"
                self._transfer(
                    s,
                    "authorise hold",
                    attempt,
                    wallet(agent.owner_id, attempt.currency),
                    holds(agent.id, attempt.currency),
                    amount,
                )
            else:
                attempt.status = "failed"
                attempt.trace = [*attempt.trace, problem]
            self._audit(s, actor, attempt)
            self._store_response(s, attempt)
            if ref is not None and problem is None and self._cancel_already_seen(s, ref):
                self._release(s, attempt, agent, "stripe")

    def _transfer(
        self, s: Session, what: str, attempt: PaymentAttempt, debit: str, credit: str, amount: Money
    ) -> None:
        """Post one two-leg entry between liability accounts for this payment."""
        ledger = SqlLedger(s)
        for code in (debit, credit):
            ledger.ensure_account(code, AccountType.LIABILITY, amount.currency)
        ledger.post(
            two_leg(
                new_id("je"),
                self.now(),
                what,
                attempt.id,
                debit=debit,
                credit=credit,
                amount=amount,
            )
        )

    def _audit(self, s: Session, actor: str, attempt: PaymentAttempt, **extra: Any) -> None:
        self.audit_factory(s).record(
            actor=actor,
            action=f"payment.{attempt.status}",
            payload={"payment_id": attempt.id, **extra},
        )

    @staticmethod
    def _attempt(s: Session, payment_id: str) -> tuple[PaymentAttempt, Agent]:
        attempt = s.get(PaymentAttempt, payment_id)
        agent = s.get(Agent, attempt.agent_id) if attempt else None
        if attempt is None or agent is None:
            raise NotFoundError(payment_id)
        return attempt, agent

    def _out(self, payment_id: str) -> dict[str, Any]:
        return attempt_to_out(self._snapshot(payment_id)).model_dump(mode="json")

    # ------------------------------------------------------------ owner actions
    def _owned_attempt(
        self, s: Session, owner_id: str, payment_id: str
    ) -> tuple[PaymentAttempt, Agent]:
        attempt, agent = self._attempt(s, payment_id)
        if agent.owner_id != owner_id:
            raise NotFoundError(payment_id)
        return attempt, agent

    def approve(self, owner_id: str, payment_id: str) -> dict[str, Any]:
        """Human approval. Hard rules are re-checked: approval only lifts the threshold."""
        agent_id = self._snapshot(payment_id).agent_id
        with self.locks.hold(agent_id), session_scope(self.sessions) as s:
            attempt, agent = self._owned_attempt(s, owner_id, payment_id)
            if attempt.status != "pending_approval":
                raise InvalidStateError(attempt.status)
            now = self.now()
            result = self._evaluate(
                s,
                agent,
                merchants.lookup(attempt.merchant_id),
                Money(attempt.amount_minor, attempt.currency),
                now,
                attempt.description,
                agent_is_asking=False,
            )
            only_threshold = result.decision is policy.Decision.REQUIRE_APPROVAL and set(
                result.reasons
            ) <= {policy.Reason.ABOVE_APPROVAL_THRESHOLD}
            if result.decision is policy.Decision.APPROVE or only_threshold:
                self._start(attempt, "authorising")
                # The re-check may have used a newer mandate; the spend counts against that.
                attempt.mandate_id = result.mandate_id
                attempt.counted_at = now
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
        self._finish_hold(payment_id, actor=f"owner:{owner_id}")
        return self._out(payment_id)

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
            attempt, _ = self._attempt(s, payment_id)
            if attempt.agent_id != agent_id:
                raise NotFoundError(payment_id)
            if attempt.status != "authorised":
                raise InvalidStateError(attempt.status)
            held = Money(attempt.amount_minor, attempt.currency)
            to_capture = held if amount_minor is None else Money(amount_minor, attempt.currency)
            if to_capture > held:
                raise InvalidStateError("capture exceeds hold")
            self._start(attempt, "capturing")
            attempt.captured_minor = to_capture.amount  # recovery must ask for the same amount
        self._finish_capture(payment_id, actor=_scope(agent_id))
        return self._out(payment_id)

    def _finish_capture(self, payment_id: str, *, actor: str) -> None:
        """capturing -> captured, or back to authorised if the provider refuses."""
        a = self._snapshot(payment_id)
        if a.status != "capturing" or a.provider_ref is None or a.captured_minor is None:
            return
        held, wanted = Money(a.amount_minor, a.currency), Money(a.captured_minor, a.currency)
        try:
            hold = self.provider.capture(
                a.provider_ref,
                amount=wanted,
                idempotency_key=f"{a.id}:capture:{wanted.amount}",
            )
            if hold.status != "succeeded":
                raise ProviderError(f"capture ended in status {hold.status}")
        except ProviderOutcomeUnknownError:
            raise
        except ProviderError:
            self._back_to_authorised(payment_id, "capturing")
            raise
        captured = hold.captured or wanted
        with session_scope(self.sessions) as s:
            attempt, agent = self._attempt(s, payment_id)
            if attempt.status != "capturing":
                return
            shop = payable(attempt.merchant_id, attempt.currency)
            self._transfer(s, "capture", attempt, holds(agent.id, attempt.currency), shop, captured)
            remainder = held - captured
            if remainder.is_positive:
                self._transfer(
                    s,
                    "release uncaptured remainder",
                    attempt,
                    holds(agent.id, attempt.currency),
                    wallet(agent.owner_id, attempt.currency),
                    remainder,
                )
            attempt.status = "captured"
            attempt.captured_minor = captured.amount
            self._audit(s, actor, attempt, captured_minor=captured.amount)

    def void(self, owner_id: str, payment_id: str, *, actor: str | None = None) -> dict[str, Any]:
        with session_scope(self.sessions) as s:
            attempt, _ = self._owned_attempt(s, owner_id, payment_id)
            if attempt.status != "authorised":
                raise InvalidStateError(attempt.status)
            self._start(attempt, "voiding")
        self._finish_void(payment_id, actor=actor or f"owner:{owner_id}")
        return self._out(payment_id)

    def _finish_void(self, payment_id: str, *, actor: str) -> None:
        """voiding -> voided, or back to authorised if the provider refuses."""
        a = self._snapshot(payment_id)
        if a.status != "voiding" or a.provider_ref is None:
            return
        try:
            self.provider.cancel(a.provider_ref, idempotency_key=f"{a.id}:cancel")
        except ProviderOutcomeUnknownError:
            raise
        except ProviderError:
            self._back_to_authorised(payment_id, "voiding")
            raise
        with session_scope(self.sessions) as s:
            attempt, agent = self._attempt(s, payment_id)
            if attempt.status == "voiding":
                self._release(s, attempt, agent, actor)

    def _back_to_authorised(self, payment_id: str, expected: str) -> None:
        with session_scope(self.sessions) as s:
            attempt, _ = self._attempt(s, payment_id)
            if attempt.status == expected:
                attempt.status = "authorised"
                attempt.captured_minor = None

    def _release(self, s: Session, attempt: PaymentAttempt, agent: Agent, actor: str) -> None:
        amount = Money(attempt.amount_minor, attempt.currency)
        self._transfer(
            s,
            "void hold",
            attempt,
            holds(agent.id, attempt.currency),
            wallet(agent.owner_id, attempt.currency),
            amount,
        )
        attempt.status = "voided"
        attempt.captured_minor = None
        self._audit(s, actor, attempt)

    # ------------------------------------------------------------ recovery
    def recover_in_flight(self, *, older_than: timedelta = idem.LEASE) -> list[tuple[str, str]]:
        """Finish payments whose process died mid-way. Returns (payment id, new status).

        Runs when the server starts and from ``agentspend recover``. Safe next to live
        traffic: finishing twice is a no-op, and repeating a provider call with the same
        key returns the first result. That guarantee lasts as long as the provider
        remembers keys (24 hours at Stripe), so anything older is reported, not touched.
        """
        now = self.now()
        with session_scope(self.sessions, read_only=True) as s:
            stuck = [
                (a.id, a.status, a.in_flight_since)
                for a in s.scalars(
                    select(PaymentAttempt).where(PaymentAttempt.status.in_(IN_FLIGHT_STATUSES))
                )
            ]
        finish = {
            "authorising": self._finish_hold,
            "capturing": self._finish_capture,
            "voiding": self._finish_void,
        }
        out: list[tuple[str, str]] = []
        for payment_id, status, since in stuck:
            age = now - (since or now)
            if age < older_than:
                continue
            if age >= idem.RETENTION:
                out.append((payment_id, f"{status}: too old, check the provider by hand"))
                continue
            try:
                finish[status](payment_id, actor="system:recovery")
            except ProviderError as exc:
                log.warning("could not recover %s: %s", payment_id, exc)
            out.append((payment_id, self._snapshot(payment_id).status))
        return out

    # ------------------------------------------------------------ webhooks
    def on_provider_event(self, event: dict[str, Any]) -> tuple[bool, bool]:
        """Record a verified webhook event and act on it. Returns (duplicate, acted).

        The dedupe row and its effect share one transaction. Committing the row first would
        lose the event if we crashed before acting: the retry would look like a duplicate.
        """
        event_id, event_type = str(event.get("id")), str(event.get("type"))
        obj = event.get("data", {}).get("object", {})
        with session_scope(self.sessions) as s:
            if s.get(WebhookEventRow, event_id) is not None:
                return True, False
            s.add(WebhookEventRow(event_id=event_id, type=event_type, payload=event))
            if event_type != HOLD_CANCELED or not isinstance(obj, dict):
                return False, False
            return False, self._provider_canceled(s, str(obj.get("id")))

    @staticmethod
    def _cancel_already_seen(s: Session, provider_ref: str) -> bool:
        """Webhooks can overtake us: the cancel may arrive before we have saved the hold's ref."""
        canceled_ref = WebhookEventRow.payload["data"]["object"]["id"].as_string()
        q = select(WebhookEventRow.event_id).where(
            WebhookEventRow.type == HOLD_CANCELED, canceled_ref == provider_ref
        )
        return s.scalar(q.limit(1)) is not None

    def _provider_canceled(self, s: Session, provider_ref: str) -> bool:
        """The provider released a hold, e.g. the authorisation expired after about 7 days."""
        attempt = s.scalar(
            select(PaymentAttempt).where(PaymentAttempt.provider_ref == provider_ref)
        )
        # Also while we are mid-capture or mid-void: a cancelled hold is a fact, not a request.
        if attempt is None or attempt.status not in ("authorised", "capturing", "voiding"):
            return False
        _, agent = self._attempt(s, attempt.id)
        self._release(s, attempt, agent, "stripe")
        return True

    # ------------------------------------------------------------ funding
    def top_up(self, owner_id: str, amount: Money) -> None:
        with session_scope(self.sessions) as s:
            ledger = SqlLedger(s)
            ledger.ensure_account(clearing(amount.currency), AccountType.ASSET, amount.currency)
            ledger.ensure_account(
                wallet(owner_id, amount.currency), AccountType.LIABILITY, amount.currency
            )
            ledger.post(
                two_leg(
                    new_id("je"),
                    self.now(),
                    "owner top-up",
                    None,
                    debit=clearing(amount.currency),
                    credit=wallet(owner_id, amount.currency),
                    amount=amount,
                )
            )
            self.audit_factory(s).record(
                actor=f"owner:{owner_id}",
                action="wallet.top_up",
                payload={"amount_minor": amount.amount, "currency": amount.currency},
            )
