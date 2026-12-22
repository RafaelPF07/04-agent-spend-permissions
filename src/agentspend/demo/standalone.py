"""The whole story in one command: ``uv run agentspend demo``. PLUMBING.

Starts the real server on a free 127.0.0.1 port with a throwaway database, runs the scripted
agent against it over HTTP, then plays the owner: approve, freeze, check the audit log.
Always uses the fake provider, whatever .env says, and leaves nothing behind.
"""

from __future__ import annotations

import socket
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn

from agentspend.api.app import create_app
from agentspend.config import Settings
from agentspend.demo.agent import Step, print_table, run
from agentspend.demo.seed import seed
from agentspend.money import Money
from agentspend.payments.provider import FakeProvider


def run_standalone() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        url = f"sqlite:///{Path(tmp, 'demo.db').as_posix()}"
        provider = FakeProvider()
        app = create_app(
            Settings(database_url=url, payment_provider="fake", require_funded_wallet=True),
            provider=provider,
        )
        people = seed(app.state.sessions)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
        thread = threading.Thread(target=server.run)
        thread.start()
        try:
            while not server.started:
                if not thread.is_alive():
                    raise RuntimeError("the demo server did not start")
                time.sleep(0.02)
            return _story(f"http://127.0.0.1:{port}", people.owner_key, people.agent_key)
        finally:
            server.should_exit = True
            thread.join()
            app.state.engine.dispose()
            provider.close()


def _story(base_url: str, owner_key: str, agent_key: str) -> int:
    print("Mandate: £50 per 7 days, groceries, 3 shops, max £20 each, ask me above £15.\n")
    print("THE AGENT SHOPS")
    outcomes = run(base_url, agent_key)
    print_table(outcomes)

    headers = {"Authorization": f"Bearer {owner_key}"}
    with httpx.Client(base_url=base_url, headers=headers, timeout=10) as owner:

        def post(path: str) -> dict[str, object]:
            r = owner.post(path)
            r.raise_for_status()
            body: dict[str, object] = r.json()
            return body

        print("\nTHE OWNER STEPS IN")
        waiting = next(o for o in outcomes if o.status == "pending_approval")
        late = post(f"/v1/owner/payments/{waiting.payment_id}/approve")
        print(
            f"approve the £18.00 shop, now the week is nearly spent: {late['status']}, "
            f"{late['reasons']}"
        )
        agent_id = str(late["agent_id"])
        post(f"/v1/owner/agents/{agent_id}/freeze")
        [frozen] = run(base_url, agent_key, [Step("frozen", "tesco", 100, "denied")])
        print(f"freeze the agent, which then tries £1.00: {frozen.status}, {frozen.reasons}")
        audit = owner.get("/v1/owner/audit/verify").json()
        print(f"verify the audit log: {audit['checked']} events, intact: {audit['ok']}")
        print("\nTHE BOOKS")
        for b in owner.get("/v1/owner/balances").json():
            money = Money(b["amount_minor"], b["currency"])
            print(f"{b['account'].split(':')[-1]:8} {money}")

    matched = sum(o.status == o.step.expect for o in outcomes)
    print(f"\n{matched}/{len(outcomes)} agent outcomes as expected")
    good = (
        matched == len(outcomes)
        and late["status"] == "denied"
        and frozen.reasons == ["kill_switch"]
        and audit["ok"]
    )
    return 0 if good else 1
