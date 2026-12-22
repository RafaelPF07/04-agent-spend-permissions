"""Hash-chained, append-only audit log. CORE: Rafael implements the NotImplementedError parts.

Each event stores the hash of the previous event. Event n's hash covers its own fields
plus ``prev_hash``, so editing, deleting or reordering any earlier event changes every
hash after it. Verification walks the chain and recomputes.

    hash_n = SHA256( canonical_bytes(seq_n, at_n, actor_n, action_n, payload_n, hash_{n-1}) )
    hash_{-1} = GENESIS_HASH

What this gives you: tamper EVIDENCE, not tamper PROOF. Someone with write access can
rewrite the whole chain from the edit point onwards. Mitigations (stretch goals): publish
the latest head hash somewhere you do not control (an email to yourself, a git commit),
or key the hash with an HMAC secret held outside the database.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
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
    Decide how to encode ``at`` (ISO 8601 with explicit UTC offset is a good choice)
    and reject naive datetimes.
    """
    raise NotImplementedError(
        "Rafael: json.dumps([...], sort_keys=True, separators=(',', ':'), "
        "ensure_ascii=False).encode('utf-8') is a reasonable start. Think about floats "
        "in payloads (ban them) and why."
    )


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
    raise NotImplementedError("Rafael: hashlib.sha256(canonical_bytes(...)).hexdigest()")


def append(
    chain: Sequence[AuditEvent],
    *,
    at: datetime,
    actor: str,
    action: str,
    payload: Mapping[str, Any],
) -> AuditEvent:
    """Build the next event for ``chain`` (does not mutate it). seq = len(chain)."""
    raise NotImplementedError("Rafael: prev_hash is the last event's hash or GENESIS_HASH.")


def verify_chain(events: Sequence[AuditEvent]) -> VerifyResult:
    """Recompute every hash and link. Report the first broken event.

    Failure kinds to detect: seq gap or reorder, prev_hash not equal to the previous
    event's hash, stored hash not equal to the recomputed hash, first event not linked
    to GENESIS_HASH. Compare hashes with hmac.compare_digest.
    """
    raise NotImplementedError("Rafael: one pass, O(n).")
