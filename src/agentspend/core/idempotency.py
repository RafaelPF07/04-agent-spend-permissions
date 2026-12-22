"""Idempotency keys. CORE: Rafael implements the functions marked NotImplementedError.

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

The store interface is plumbing (``InMemoryIdempotencyStore`` below, SQL version in
``agentspend.store``). The semantics in ``begin`` and ``complete`` are core.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

RETENTION = timedelta(hours=24)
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
    """``replay`` is set when the caller must return the stored response unchanged."""

    is_new: bool
    replay: StoredResponse | None = None


class IdempotencyStore(Protocol):
    def get(self, scope: str, key: str) -> IdempotencyRecord | None: ...

    def insert_if_absent(self, record: IdempotencyRecord) -> bool:
        """Atomically insert. Return False if (scope, key) already exists."""
        ...

    def save(self, record: IdempotencyRecord) -> None: ...

    def delete(self, scope: str, key: str) -> None: ...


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

    def save(self, record: IdempotencyRecord) -> None:
        with self._lock:
            self._data[(record.scope, record.key)] = record

    def delete(self, scope: str, key: str) -> None:
        with self._lock:
            self._data.pop((scope, key), None)


def validate_key(key: str | None) -> str:
    """Return the key if usable. Missing, empty, whitespace-padded or >255 chars is invalid."""
    raise NotImplementedError("Rafael: raise InvalidKeyError with a clear message.")


def fingerprint(method: str, path: str, body: Mapping[str, Any]) -> str:
    """Stable SHA-256 hex digest of the request.

    Must not depend on dict key order or whitespace. Hint: json.dumps with
    sort_keys=True and compact separators, then hashlib.sha256.
    """
    raise NotImplementedError("Rafael: canonicalise then hash.")


def begin(
    store: IdempotencyStore,
    *,
    scope: str,
    key: str,
    request_fingerprint: str,
    now: datetime,
    retention: timedelta = RETENTION,
) -> BeginResult:
    """Claim ``key`` for a new request, or tell the caller to replay.

    Cases to handle: new key; completed + same fingerprint (replay); completed +
    different fingerprint (conflict); in progress (409); expired record (treat as new,
    replace it). Use ``insert_if_absent`` so two concurrent requests cannot both win.
    """
    raise NotImplementedError("Rafael: implement the five cases in the docstring.")


def complete(store: IdempotencyStore, *, scope: str, key: str, response: StoredResponse) -> None:
    """Store the response and mark COMPLETED. Raise if the record is missing."""
    raise NotImplementedError("Rafael: load, check state, save with response.")


def abandon(store: IdempotencyStore, *, scope: str, key: str) -> None:
    """Remove an IN_PROGRESS record when execution never started (validation failed)."""
    raise NotImplementedError("Rafael: only delete if still IN_PROGRESS.")


def _with_response(record: IdempotencyRecord, response: StoredResponse) -> IdempotencyRecord:
    """Small helper you may use: copy of ``record`` marked completed."""
    return replace(record, state=RecordState.COMPLETED, response=response)
