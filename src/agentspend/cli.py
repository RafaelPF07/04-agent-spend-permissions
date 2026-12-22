"""Command line entry point: ``uv run agentspend <command>``. PLUMBING (implemented).

Commands:
    serve         run the API and dashboard on http://127.0.0.1:8000
    seed          create a demo owner, agent and mandate; prints API keys ONCE
    demo          run the scripted fake agent: on its own temporary server, or, with
                  --agent-key, against one that is already running
    recover       finish payments that a crash or timeout left half-done (serve also does this)
    verify-audit  recompute the audit hash chain and report; prints the head to note down
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
from datetime import timedelta
from typing import TYPE_CHECKING

from agentspend.config import get_settings
from agentspend.core.audit import Anchor

if TYPE_CHECKING:
    from agentspend.services.payments import PaymentService

log = logging.getLogger("agentspend")


def _keep_recovering(payments: PaymentService, stop: threading.Event, every: float = 60) -> None:
    """A capture, void or approval whose provider call timed out has no client retry to finish
    it. Without this it would stay in flight until the next restart."""
    while not stop.wait(every):
        try:
            for payment_id, status in payments.recover_in_flight():
                log.warning("recovered %s -> %s", payment_id, status)
        except Exception:
            log.exception("recovery failed; trying again in %s s", every)


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from agentspend.api.app import create_app

    app = create_app()
    # Payments left half-done by a crash. Age 0: nothing can be running before we start.
    # (Finishing a payment that another process is working on is harmless anyway.)
    for payment_id, status in app.state.payments.recover_in_flight(older_than=timedelta(0)):
        log.warning("recovered %s -> %s", payment_id, status)
    stop = threading.Event()
    threading.Thread(target=_keep_recovering, args=(app.state.payments, stop), daemon=True).start()
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    finally:
        stop.set()
    return 0


def _cmd_seed(_: argparse.Namespace) -> int:
    from agentspend.db import init_db, make_engine, make_session_factory
    from agentspend.demo.seed import seed

    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    res = seed(make_session_factory(engine))
    print("Seeded. Copy these keys now; they are not stored in plain text.")
    print(f"  owner id   {res.owner_id}\n  OWNER KEY  {res.owner_key}")
    print(f"  agent id   {res.agent_id}\n  AGENT KEY  {res.agent_key}")
    print(f"  mandate    {res.mandate_id}")
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    from agentspend.demo.agent import print_table, run
    from agentspend.demo.standalone import run_standalone

    if args.agent_key is None:
        return run_standalone()
    outcomes = run(args.base_url, args.agent_key)
    print_table(outcomes)
    matched = sum(o.status == o.step.expect for o in outcomes)
    print(f"{matched}/{len(outcomes)} outcomes as expected")
    return 0 if matched == len(outcomes) else 1


def _cmd_recover(_: argparse.Namespace) -> int:
    from agentspend.api.app import create_app

    done = create_app().state.payments.recover_in_flight()
    for payment_id, status in done:
        print(f"{payment_id} -> {status}")
    print(f"{len(done)} stuck payment(s) found")
    return 0


def _anchor(text: str) -> Anchor:
    seq, _, digest = text.partition(":")
    if not seq.isdecimal() or len(digest) != 64:
        raise argparse.ArgumentTypeError("expected NUMBER:HASH, as printed after head=")
    return Anchor(int(seq), digest)


def _cmd_verify(args: argparse.Namespace) -> int:
    from agentspend.db import init_db, make_engine, make_session_factory, session_scope
    from agentspend.services.stores import load_chain, verify_audit

    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    with session_scope(make_session_factory(engine), read_only=True) as s:
        r = verify_audit(s, args.anchor)
        chain = load_chain(s)
    print(f"ok={r.ok} checked={r.checked} first_bad_seq={r.first_bad_seq} reason={r.reason}")
    if r.ok and chain:
        print(f"head={chain[-1].seq}:{chain[-1].hash}")
    return 0 if r.ok else 1


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    p = argparse.ArgumentParser(prog="agentspend")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.set_defaults(fn=_cmd_serve)
    sub.add_parser("seed").set_defaults(fn=_cmd_seed)
    d = sub.add_parser("demo")
    d.add_argument("--base-url", default="http://127.0.0.1:8000")
    d.add_argument("--agent-key", help="leave out to run everything in one go")
    d.set_defaults(fn=_cmd_demo)
    sub.add_parser("recover").set_defaults(fn=_cmd_recover)
    v = sub.add_parser("verify-audit")
    v.add_argument("--anchor", type=_anchor, help="a head noted down earlier, NUMBER:HASH")
    v.set_defaults(fn=_cmd_verify)
    args = p.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
