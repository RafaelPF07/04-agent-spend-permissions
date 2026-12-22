"""Hash-chained, append-only audit log. CORE.

Written by Claude at Rafael's request (docs/DECISIONS.md, D7).

Each event stores the hash of the previous event. Event n's hash covers its own fields
plus ``prev_hash``, so editing, deleting or reordering any earlier event changes every
hash after it. Verification walks the chain and recomputes.

    hash_n = SHA256( canonical_bytes(seq_n, at_n, actor_n, action_n, payload_n, hash_{n-1}) )
    hash_{-1} = GENESIS_HASH

What this gives you: tamper EVIDENCE, not tamper PROOF. Someone with write access can
rewrite the whole chain from the edit point onwards. Mitigations (stretch goals): publish
the latest head hash somewhere you do not control (an email to yourself, a git commit),
or key the hash with an HMAC secret held outside the database.

Dropping events from the END of the log is also invisible to the chain alone: a shorter
chain is still a valid chain. Pass ``verify_chain`` an ``Anchor``, an event number and hash
written down earlier somewhere else, and it catches both that and a full rewrite.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

GENESIS_HASH = "0" * 64


@dataclass(frozen=True, slots=True)
class AuditEvent:
    seq: int  # 0, 1, 2, ... with no gaps
    at: datetime  # aware UTC
    actor: str  # "owner:o_1", "agent:a_1", "system", "stripe"
    action: str  # "mandate.created", "payment.authorised", "kill_switch.on", ...
    payload: Mapping[str, Any]  # JSON-serialisable; no secrets, no card data
    prev_hash: str
    hash: str


@dataclass(frozen=True, slots=True)
class VerifyResult:
    ok: bool
    checked: int
    first_bad_seq: int | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class Anchor:
    """Event ``seq`` had this ``hash`` when somebody noted it down outside the database."""

    seq: int
    hash: str


def _reject_ambiguous(value: Any, where: str = "payload") -> None:
    """Refuse JSON values whose text form is not unique or not stable.

    Floats: 0.1 + 0.2 prints as 0.30000000000000004, 1.0 and 1 are equal but print
    differently, and NaN is not JSON. Non-string keys: json.dumps turns {1: x} and
    {"1": x} into the same text, so two different payloads would share a hash.
    """
    if isinstance(value, float):
        raise ValueError(f"float in {where}: use integer minor units or a string")
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f"non-string key {k!r} in {where}")
            _reject_ambiguous(v, f"{where}.{k}")
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            _reject_ambiguous(v, f"{where}[{i}]")


def canonical_bytes(
    *,
    seq: int,
    at: datetime,
    actor: str,
    action: str,
    payload: Mapping[str, Any],
    prev_hash: str,
) -> bytes:
    """Deterministic byte encoding of the fields that the hash covers.

    Must give identical bytes for logically identical input (dict order, whitespace).
    The fields go into a JSON array, so their boundaries are unambiguous: actor "ab" +
    action "c" cannot encode like actor "a" + action "bc", which plain concatenation
    would allow. ``at`` is ISO 8601 in UTC with all six microsecond digits. See D8.
    """
    if at.tzinfo is None:
        raise ValueError("naive datetime in audit event; use timezone-aware UTC")
    _reject_ambiguous(payload)
    when = at.astimezone(UTC).isoformat(timespec="microseconds")
    return json.dumps(
        [seq, when, actor, action, payload, prev_hash],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def compute_hash(
    *,
    seq: int,
    at: datetime,
    actor: str,
    action: str,
    payload: Mapping[str, Any],
    prev_hash: str,
) -> str:
    """SHA-256 hex of canonical_bytes(...)."""
    data = canonical_bytes(
        seq=seq, at=at, actor=actor, action=action, payload=payload, prev_hash=prev_hash
    )
    return hashlib.sha256(data).hexdigest()


def next_event(
    last: AuditEvent | None,
    *,
    at: datetime,
    actor: str,
    action: str,
    payload: Mapping[str, Any],
) -> AuditEvent:
    """Build the event that follows ``last`` (None means this is the first event).

    Only the newest event is needed, so a SQL store can append without loading the log.
    """
    seq = 0 if last is None else last.seq + 1
    prev_hash = GENESIS_HASH if last is None else last.hash
    digest = compute_hash(
        seq=seq, at=at, actor=actor, action=action, payload=payload, prev_hash=prev_hash
    )
    return AuditEvent(seq, at, actor, action, payload, prev_hash, digest)


def append(
    chain: Sequence[AuditEvent],
    *,
    at: datetime,
    actor: str,
    action: str,
    payload: Mapping[str, Any],
) -> AuditEvent:
    """Build the next event for ``chain`` (does not mutate it). seq = len(chain)."""
    last = chain[-1] if chain else None
    return next_event(last, at=at, actor=actor, action=action, payload=payload)


def _broken(index: int, event: AuditEvent, reason: str) -> VerifyResult:
    return VerifyResult(ok=False, checked=index, first_bad_seq=event.seq, reason=reason)


def verify_chain(events: Sequence[AuditEvent], *, anchor: Anchor | None = None) -> VerifyResult:
    """Recompute every hash and link. Report the first broken event.

    Failure kinds to detect: seq gap or reorder, prev_hash not equal to the previous
    event's hash, stored hash not equal to the recomputed hash, first event not linked
    to GENESIS_HASH. Compare hashes with hmac.compare_digest. One pass, O(n).
    ``checked`` counts the events that passed before the walk stopped.

    With an ``anchor``, the event it names must still be there with the same hash. That fixes
    everything up to it. Events after the anchor can still be cut off unnoticed, so the
    protection is only as fresh as the anchor.
    """
    expected_prev = GENESIS_HASH
    for i, ev in enumerate(events):
        if ev.seq != i:
            return _broken(i, ev, f"sequence gap or reorder: expected {i}, found {ev.seq}")
        if not hmac.compare_digest(ev.prev_hash.encode(), expected_prev.encode()):
            return _broken(i, ev, "prev_hash does not match the previous event")
        try:
            recomputed = compute_hash(
                seq=ev.seq,
                at=ev.at,
                actor=ev.actor,
                action=ev.action,
                payload=ev.payload,
                prev_hash=ev.prev_hash,
            )
        except ValueError as exc:  # e.g. a float written straight into the database
            return _broken(i, ev, f"event cannot be encoded: {exc}")
        if not hmac.compare_digest(ev.hash.encode(), recomputed.encode()):
            return _broken(i, ev, "stored hash does not match the event's contents")
        if anchor is not None and anchor.seq == i and ev.hash != anchor.hash:
            return _broken(i, ev, "history was rewritten: hash differs from the anchor")
        expected_prev = ev.hash
    if anchor is not None and not 0 <= anchor.seq < len(events):
        n = len(events)
        return VerifyResult(False, n, n, f"log was cut short: anchor names event {anchor.seq}")
    return VerifyResult(ok=True, checked=len(events))
