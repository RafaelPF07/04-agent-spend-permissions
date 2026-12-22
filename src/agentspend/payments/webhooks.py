"""Stripe webhook verification. PLUMBING (implemented).

Uses the official library (``stripe.Webhook.construct_event``), which checks the
``Stripe-Signature`` header: an HMAC-SHA256 over ``f"{timestamp}.{raw_body}"`` with the
endpoint's ``whsec_...`` secret, and rejects timestamps older than the tolerance
(library default 300 seconds). Pass the RAW request bytes; parsing JSON first and
re-serialising changes the bytes and breaks the signature.

Signature checks stop forgery and old replays. They do not stop Stripe delivering the
same event twice, so we also record each ``event.id`` and ignore repeats.
"""

from __future__ import annotations

from typing import Any

DEFAULT_TOLERANCE_SECONDS = 300

HANDLED_EVENT_TYPES = frozenset(
    {
        "payment_intent.amount_capturable_updated",  # hold placed (manual capture)
        "payment_intent.succeeded",  # captured
        "payment_intent.canceled",  # hold released
        "payment_intent.payment_failed",
    }
)


class WebhookVerificationError(Exception):
    pass


def verify_and_parse(
    payload: bytes,
    sig_header: str | None,
    secret: str,
    *,
    tolerance: int = DEFAULT_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Return the event as a plain dict, or raise WebhookVerificationError."""
    import stripe

    if not secret:
        raise WebhookVerificationError("webhook secret not configured")
    if not sig_header:
        raise WebhookVerificationError("missing Stripe-Signature header")
    if tolerance <= 0:
        raise WebhookVerificationError("tolerance must be positive; 0 disables the check")
    try:
        event = stripe.Webhook.construct_event(payload, sig_header, secret, tolerance=tolerance)
    except ValueError as exc:  # invalid JSON
        raise WebhookVerificationError(f"invalid payload: {exc}") from exc
    except stripe.SignatureVerificationError as exc:
        raise WebhookVerificationError(f"bad signature: {exc}") from exc
    result: dict[str, Any] = event.to_dict()
    return result
