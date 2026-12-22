"""Command line entry point: ``uv run agentspend <command>``. PLUMBING (implemented).

Commands:
    serve         run the API and dashboard on http://127.0.0.1:8000
    seed          create a demo owner, agent and mandate; prints API keys ONCE
    demo          run the scripted fake agent against a running server
    recover       finish payments that a crash left half-done (also runs on serve)
    verify-audit  recompute the audit hash chain and report
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import timedelta

from agentspend.config import get_settings


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from agentspend.api.app import create_app

    app = create_app()
    # Payments left half-done by a crash. Age 0: nothing can be running before we start.
    # (Finishing a payment that another process is working on is harmless anyway.)
    for payment_id, status in app.state.payments.recover_in_flight(older_than=timedelta(0)):
        logging.getLogger("agentspend").warning("recovered %s -> %s", payment_id, status)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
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


def _cmd_verify(_: argparse.Namespace) -> int:
    from agentspend.db import init_db, make_engine, make_session_factory, session_scope
    from agentspend.services.stores import verify_audit

    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    with session_scope(make_session_factory(engine)) as s:
        r = verify_audit(s)
    print(f"ok={r.ok} checked={r.checked} first_bad_seq={r.first_bad_seq} reason={r.reason}")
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
    d.add_argument("--agent-key", required=True)
    d.set_defaults(fn=_cmd_demo)
    sub.add_parser("recover").set_defaults(fn=_cmd_recover)
    sub.add_parser("verify-audit").set_defaults(fn=_cmd_verify)
    args = p.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
