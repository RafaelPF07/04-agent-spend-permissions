"""One lock per agent, inside this process.

Correctness does not rest on this: the database write lock in ``db.session_scope`` already
serialises every decision, across processes too. This lock sits in front of it so that a
burst from one agent queues here, in memory, instead of all its threads polling SQLite for
the lock and slowing other agents down. On a server database with row locks the equivalent
is ``SELECT ... FOR UPDATE`` on the agent's row, and there it WOULD carry correctness for
the agent's own limits. The wallet is shared by the owner's agents, so it would also need
a lock on the owner's row.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager


class AgentLocks:
    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    @contextmanager
    def hold(self, agent_id: str) -> Iterator[None]:
        with self._guard:  # two threads must not create two locks for one agent
            lock = self._locks.setdefault(agent_id, threading.Lock())
        with lock:
            yield
