"""Stripe webhook endpoint. PLUMBING (implemented).

Order of operations: verify signature on the raw body -> dedupe by event id and act in ONE
transaction -> return 2xx quickly. If anything fails, the dedupe row rolls back with the
work, so Stripe's retry is processed. Unknown event types are recorded and acknowledged.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from agentspend.payments.webhooks import WebhookVerificationError, verify_and_parse
from agentspend.services.payments import PaymentService

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])


@router.post("/stripe")
async def stripe_webhook(request: Request) -> dict[str, Any]:
    raw = await request.body()  # raw bytes: do not parse before verifying
    secret: str = request.app.state.settings.stripe_webhook_secret
    try:
        event = verify_and_parse(raw, request.headers.get("stripe-signature"), secret)
    except WebhookVerificationError as exc:
        raise HTTPException(400, str(exc)) from exc

    # This route is async (it needs the raw body), so blocking database work goes to a thread;
    # waiting for the write lock on the event loop would freeze every other request.
    payments: PaymentService = request.app.state.payments
    duplicate, acted = await run_in_threadpool(payments.on_provider_event, event)
    if duplicate:
        return {"received": True, "duplicate": True}
    return {"received": True, "duplicate": False, "acted": acted}
