"""API key helpers. PLUMBING (implemented).

Two kinds of caller:
- owner keys  ``as_own_<random>``: manage agents, mandates, approvals, kill switches.
- agent keys  ``as_agt_<random>``: request payments under their own mandate only.

Only the SHA-256 of a key is stored. A raw key is shown once, at creation. Keys are high
entropy (32 random bytes), so a fast hash is fine here; passwords would need a slow KDF.
"""

from __future__ import annotations

import hashlib
import secrets
from enum import StrEnum

OWNER_PREFIX = "as_own_"
AGENT_PREFIX = "as_agt_"


class KeyKind(StrEnum):
    OWNER = "owner"
    AGENT = "agent"


def generate_api_key(kind: KeyKind) -> str:
    prefix = OWNER_PREFIX if kind is KeyKind.OWNER else AGENT_PREFIX
    return prefix + secrets.token_urlsafe(32)


def hash_api_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def kind_of(raw: str) -> KeyKind | None:
    if raw.startswith(OWNER_PREFIX):
        return KeyKind.OWNER
    if raw.startswith(AGENT_PREFIX):
        return KeyKind.AGENT
    return None


def parse_bearer(header_value: str | None) -> str | None:
    """Extract the token from 'Bearer <token>'. Returns None if absent or malformed."""
    if not header_value:
        return None
    scheme, _, token = header_value.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def new_id(prefix: str) -> str:
    """Short random ids like 'ag_3f9c...'. Not secret, just unique."""
    return f"{prefix}_{secrets.token_hex(8)}"
