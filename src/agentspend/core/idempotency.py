"""Idempotency keys. CORE.

Written by Claude at Rafael's request (docs/DECISIONS.md, D7).

Contract (modelled on Stripe's documented behaviour, see CLAUDE.md for sources):
- The client sends ``Idempotency-Key: <uuid4>`` on every POST that moves money.
- Keys are scoped per caller (agent id). Two agents may use the same key string.
- First request with a key: record IN_PROGRESS + a fingerprint of the request, run it,
  then store the response (status code and body) and mark COMPLETED.
- Retry with the same key and same fingerprint: return the stored response, do not
  run the operation again. This includes stored error responses.
- Same key, different fingerprint: reject with IdempotencyConflictError (HTTP 422).
- Same key while the first request is still IN_PROGRESS: RequestInProgressError (HTTP 409).
- Keys older than the retention window (24 hours here) may be pruned; after pruning a
  reused key counts as a new request.
- Validation failures that happen before execution starts are NOT stored, so the
  client can fix the request and retry with the same key.
- A claim is a LEASE. If a process dies while IN_PROGRESS, nobody would ever complete
  the record, so after ``LEASE`` a retry with the same fingerprint takes the claim over.

The store interface is plumbing (``InMemoryIdempotencyStore`` below, SQL version in
``agentspend.services.stores``). The semantics in ``begin`` and ``complete`` are core.

Every write is a compare-and-swap: "change this record only if it still equals the one I
read". Get-then-delete-then-insert looks fine but is not: with an expired record, thread
B can delete the fresh claim thread A has just inserted, and both think they won.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

RETENTION = timedelta(hours=24)
LEASE = timedelta(seconds=120)  # longer than any provider timeout we expect
MAX_KEY_LENGTH = 255


class RecordState(StrEnum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


@dataclass(frozen=True, slots=True)
class StoredResponse:
    status_code: int
    body: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    scope: str
    key: str
    fingerprint: str
    state: RecordState
    created_at: datetime
    response: StoredResponse | None = None
    # When the current holder claimed it. Differs from created_at only after a takeover,
    # and tells an old holder that somebody else owns the claim now.
    claimed_at: datetime | None = None


class IdempotencyError(Exception):
    pass


class InvalidKeyError(IdempotencyError):
    pass


class IdempotencyConflictError(IdempotencyError):
    pass


class RequestInProgressError(IdempotencyError):
    pass


@dataclass(frozen=True, slots=True)
class BeginResult:
    """``replay`` is set when the caller must return the stored response unchanged.

    ``claim`` is the record the caller now holds (None on replay). ``taken_over`` means an
    earlier holder died part-way: look for work it already did before starting again.
    """

    is_new: bool
    replay: StoredResponse | None = None
    claim: IdempotencyRecord | None = None
    taken_over: bool = False


class IdempotencyStore(Protocol):
    def get(self, scope: str, key: str) -> IdempotencyRecord | None: ...

    def insert_if_absent(self, record: IdempotencyRecord) -> bool:
        """Atomically insert. Return False if (scope, key) already exists."""
        ...

    def replace_if_unchanged(self, old: IdempotencyRecord, new: IdempotencyRecord) -> bool:
        """Atomically swap ``old`` for ``new``. Return False if the stored record moved on."""
        ...

    def delete_if_unchanged(self, old: IdempotencyRecord) -> bool:
        """Atomically delete. Return False if the stored record is no longer ``old``."""
        ...


class InMemoryIdempotencyStore:
    """Thread-safe dict store for tests and the demo. PLUMBING (implemented)."""

    def __init__(self) -> None:
        self._data: dict[tuple[str, str], IdempotencyRecord] = {}
        self._lock = threading.Lock()

    def get(self, scope: str, key: str) -> IdempotencyRecord | None:
        with self._lock:
            return self._data.get((scope, key))

    def insert_if_absent(self, record: IdempotencyRecord) -> bool:
        with self._lock:
            k = (record.scope, record.key)
            if k in self._data:
                return False
            self._data[k] = record
            return True

    def replace_if_unchanged(self, old: IdempotencyRecord, new: IdempotencyRecord) -> bool:
        with self._lock:
            if self._data.get((old.scope, old.key)) != old:
                return False
            self._data[(old.scope, old.key)] = new
            return True

    def delete_if_unchanged(self, old: IdempotencyRecord) -> bool:
        with self._lock:
            if self._data.get((old.scope, old.key)) != old:
                return False
            del self._data[(old.scope, old.key)]
            return True


def validate_key(key: str | None) -> str:
    """Return the key if usable. Missing, empty, whitespace-padded or >255 chars is invalid."""
    if key is None or not key.strip():
        raise InvalidKeyError("Idempotency-Key header is required (use a UUID v4)")
    if key != key.strip():
        raise InvalidKeyError("Idempotency-Key must not start or end with whitespace")
    if len(key) > MAX_KEY_LENGTH:
        raise InvalidKeyError(f"Idempotency-Key is longer than {MAX_KEY_LENGTH} characters")
    return key


def fingerprint(method: str, path: str, body: Mapping[str, Any]) -> str:
    """Stable SHA-256 hex digest of the request.

    Must not depend on dict key order or whitespace, or an honest retry looks like a
    conflict. The JSON array keeps method, path and body apart.
    """
    canonical = json.dumps(
        [method.upper(), path, body], sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def begin(
    store: IdempotencyStore,
    *,
    scope: str,
    key: str,
    request_fingerprint: str,
    now: datetime,
    retention: timedelta = RETENTION,
    lease: timedelta = LEASE,
) -> BeginResult:
    """Claim ``key`` for a new request, or tell the caller to replay.

    1. No record: insert it. Won.
    2. Record older than ``retention``: replace it, treat as new.
    3. Different fingerprint: conflict (422), whether or not the first one has finished.
    4. Completed: replay the stored response.
    5. In progress: 409, unless its lease has run out, in which case take it over.

    Losing a compare-and-swap means another request moved first, so look again. Each lost
    race means someone else made progress; three is plenty before telling the client 409.
    """
    fresh = IdempotencyRecord(
        scope=scope,
        key=key,
        fingerprint=request_fingerprint,
        state=RecordState.IN_PROGRESS,
        created_at=now,
        claimed_at=now,
    )
    for _ in range(3):
        rec = store.get(scope, key)
        if rec is None:
            if store.insert_if_absent(fresh):
                return BeginResult(is_new=True, claim=fresh)
            continue
        if now - rec.created_at >= retention:
            if store.replace_if_unchanged(rec, fresh):
                return BeginResult(is_new=True, claim=fresh)
            continue
        if rec.fingerprint != request_fingerprint:
            raise IdempotencyConflictError(f"key {key!r} was already used for another request")
        if rec.state is RecordState.COMPLETED:
            return BeginResult(is_new=False, replay=rec.response)
        if now - (rec.claimed_at or rec.created_at) < lease:
            break
        # created_at stays: it identifies the original request and drives retention.
        renewed = replace(rec, claimed_at=now)
        if store.replace_if_unchanged(rec, renewed):
            return BeginResult(is_new=True, claim=renewed, taken_over=True)
    raise RequestInProgressError(f"a request with key {key!r} is still running; retry shortly")


def complete(store: IdempotencyStore, *, scope: str, key: str, response: StoredResponse) -> None:
    """Store the response and mark COMPLETED. Raise if there is no open claim to complete.

    A completed record is never overwritten: the first stored response is the answer.
    """
    rec = store.get(scope, key)
    if rec is None:
        raise IdempotencyError(f"no claim for key {key!r}")
    if rec.state is not RecordState.IN_PROGRESS:
        raise IdempotencyError(f"key {key!r} is already completed")
    if not store.replace_if_unchanged(rec, _with_response(rec, response)):
        raise IdempotencyError(f"claim for key {key!r} changed while completing it")


def abandon(
    store: IdempotencyStore, *, scope: str, key: str, claim: IdempotencyRecord | None = None
) -> None:
    """Remove an IN_PROGRESS record when execution never started (validation failed).

    Pass ``claim`` so a slow holder whose lease ran out cannot delete the claim of the
    request that took over from it.
    """
    rec = store.get(scope, key)
    if rec is None or rec.state is not RecordState.IN_PROGRESS:
        return
    if claim is not None and rec != claim:
        return
    store.delete_if_unchanged(rec)


def _with_response(record: IdempotencyRecord, response: StoredResponse) -> IdempotencyRecord:
    """Copy of ``record`` marked completed."""
    return replace(record, state=RecordState.COMPLETED, response=response)
