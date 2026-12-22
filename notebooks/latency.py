"""Latency of POST /v1/agent/payments on this machine, with the FAKE provider.

    uv run python notebooks/latency.py            # 500 timed calls
    uv run python notebooks/latency.py -n 200

Method: start the real server (uvicorn, one process) on a free 127.0.0.1 port with a new
SQLite file in a temporary folder. One client on one keep-alive connection sends approved
4.00 GBP purchases one after another, each with a new idempotency key. The first 50 are
warm-up and are thrown away. time.perf_counter() around each HTTP call gives the full
round trip: HTTP, auth, claim, policy, ledger, audit and three durable commits.
Percentiles are nearest-rank.

What this does NOT measure: a real payment provider (the fake answers in memory, a call to
Stripe crosses the internet), parallel load, or a large database.
"""

from __future__ import annotations

import argparse
import math
import os
import platform
import socket
import tempfile
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import uvicorn

from agentspend.api.app import create_app
from agentspend.auth import KeyKind, generate_api_key, hash_api_key
from agentspend.config import Settings
from agentspend.db import Agent, Owner, session_scope
from agentspend.money import Money

WARM_UP = 50


def percentile(sorted_ms: list[float], p: int) -> float:
    return sorted_ms[math.ceil(p / 100 * len(sorted_ms)) - 1]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=500)
    n = ap.parse_args().n
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        db = Path(tmp, "latency.db").as_posix()
        app = create_app(Settings(database_url=f"sqlite:///{db}", payment_provider="fake"))
        owner_key, agent_key = generate_api_key(KeyKind.OWNER), generate_api_key(KeyKind.AGENT)
        with session_scope(app.state.sessions) as s:
            s.add(Owner(id="ow", name="o", api_key_hash=hash_api_key(owner_key)))
            s.flush()
            s.add(Agent(id="ag", owner_id="ow", name="a", api_key_hash=hash_api_key(agent_key)))
        app.state.payments.top_up("ow", Money(10_000_000, "GBP"))

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
        thread = threading.Thread(target=server.run)
        thread.start()
        while not server.started:
            time.sleep(0.05)
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
                mandate = {
                    "agent_id": "ag",
                    "valid_until": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
                    "allowed_categories": ["groceries"],
                    "allowed_merchants": ["tesco"],
                    "per_transaction_max_minor": 2000,
                    "approval_threshold_minor": 1500,
                    "rolling_limits": [{"cap_minor": 10_000_000, "window": "P7D"}],
                    "velocity_limits": [{"max_attempts": 100_000, "window": "PT1H"}],
                }
                r = client.post(
                    "/v1/owner/mandates",
                    json=mandate,
                    headers={"Authorization": f"Bearer {owner_key}"},
                )
                r.raise_for_status()
                times: list[float] = []
                for _ in range(WARM_UP + n):
                    headers = {
                        "Authorization": f"Bearer {agent_key}",
                        "Idempotency-Key": str(uuid.uuid4()),
                    }
                    t0 = time.perf_counter()
                    r = client.post(
                        "/v1/agent/payments",
                        json={"merchant_id": "tesco", "amount_minor": 400},
                        headers=headers,
                    )
                    times.append((time.perf_counter() - t0) * 1000)
                    if r.status_code != 201:
                        raise SystemExit(f"unexpected {r.status_code}: {r.text}")
        finally:
            server.should_exit = True
            thread.join()
            app.state.engine.dispose()

    timed = times[WARM_UP:]
    ms = sorted(timed)
    print(f"{n} sequential authorise calls, fake provider, 127.0.0.1, SQLite file")
    print(f"{platform.platform()}, Python {platform.python_version()}, {os.cpu_count()} CPUs")
    print(
        f"p50 {percentile(ms, 50):.1f} ms   p95 {percentile(ms, 95):.1f} ms   "
        f"p99 {percentile(ms, 99):.1f} ms   max {ms[-1]:.1f} ms"
    )
    fifth = max(1, n // 5)
    first, last = sorted(timed[:fifth]), sorted(timed[-fifth:])
    print(
        f"p50 of the first {fifth}: {percentile(first, 50):.1f} ms, "
        f"of the last {fifth}: {percentile(last, 50):.1f} ms (cost grows with history)"
    )


if __name__ == "__main__":
    main()
