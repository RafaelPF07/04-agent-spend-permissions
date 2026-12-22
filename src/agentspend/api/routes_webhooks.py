"""Stripe webhook endpoint. PLUMBING (implemented).

Order of operations: verify signature on the raw body -> dedupe by event id -> act ->
return 2xx quickly. Unknown event types are recorded and acknowledged.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.exc import IntegrityError

from agentspend.db import WebhookEventRow, session_scope
from agentspend.payments.webhooks import WebhookVerificationError, verify_and_parse

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])


@router.post("/stripe")
async def stripe_webhook(request: Request) -> dict[str, Any]:
    raw = await request.body()  # raw bytes: do not parse before verifying
    secret: str = request.app.state.settings.stripe_webhook_secret
    try:
        event = verify_and_parse(raw, request.headers.get("stripe-signature"), secret)
    except WebhookVerificationError as exc:
        raise HTTPException(400, str(exc)) from exc

    event_id = str(event.get("id"))
    event_type = str(event.get("type"))
    try:
        with session_scope(request.app.state.sessions) as s:
            s.add(WebhookEventRow(event_id=event_id, type=event_type, payload=event))
    except IntegrityError:
        return {"received": True, "duplicate": True}

    obj = event.get("data", {}).get("object", {})
    acted = False
    try:
        if event_type == "payment_intent.canceled" and isinstance(obj, dict) and obj.get("id"):
            acted = request.app.state.payments.on_provider_canceled(str(obj["id"]))
    except Exception:
        # Forget the event so Stripe's retry is processed, then return 500.
        with session_scope(request.app.state.sessions) as s:
            row = s.get(WebhookEventRow, event_id)
            if row is not None:
                s.delete(row)
        raise
    return {"received": True, "duplicate": False, "acted": acted}
