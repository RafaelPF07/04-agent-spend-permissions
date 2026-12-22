"""Try to break the two promises that matter, with and without the design that keeps them.

    uv run python benchmarks/torture.py                 # full run, several minutes
    uv run python benchmarks/torture.py --quick         # about a minute

1. RACE: "parallel requests cannot pass a spending cap". Each trial gives a new agent a £50.00
   weekly cap, then 3 processes with 5 threads each ask for £13.00 at the same moment. Three
   fit. Control: the same code on SQLAlchemy's default SQLite engine, which does not take the
   write lock before reading (docs/DECISIONS.md, D11).
2. CRASH: "a crash never loses or repeats a payment". A worker process pays, captures and
   voids in a loop; it is killed (TerminateProcess / SIGKILL) at a random moment, a new one
   starts, recovers and carries on. Control: the same code, but the provider gets a new
   idempotency key on every call (D12).

The judge is the fake provider's own database, which our code never reads: how much each agent
really got authorised, how many holds exist per payment, and whether every payment and the
ledger agree with it.

Limits of this test. The provider is fake and is given 15 ms of delay before and after it acts,
so that kills land around the call. The clock of each new worker is moved on by 121 s, so that
abandoned claims expire without waiting for them. Killing a process is not a power cut. Random
kills can only show that a bug exists, never that none does.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import platform
import random
import tempfile
import threading
import time
from collections import Counter
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import sqlalchemy
from sqlalchemy import func, select

from agentspend.auth import new_id
from agentspend.core.idempotency import LEASE
from agentspend.db import (
    Agent,
    IdempotencyRow,
    MandateRow,
    Owner,
    PaymentAttempt,
    init_db,
    make_engine,
    make_session_factory,
    session_scope,
)
from agentspend.money import Money
from agentspend.payments.provider import FakeProvider, ProviderError
from agentspend.schemas import AuthoriseRequest, MandateSpec
from agentspend.services.mapping import spec_to_rules
from agentspend.services.payments import PaymentService, holds, payable, wallet
from agentspend.services.stores import SqlLedger, verify_audit

PROCESSES, THREADS = 3, 5
CAP, PRICE = 5_000, 1_300
FUNDS = 10_000_000
OWNER = "ow_bench"


class SlowProvider(FakeProvider):
    """15 ms before and after acting. ``stable_keys=False`` is the control for CRASH."""

    stable_keys = True

    def _once(self, key: str, *rest: Any) -> Any:
        time.sleep(0.015)
        result = super()._once(key if self.stable_keys else f"{key}:{new_id('x')}", *rest)
        time.sleep(0.015)
        return result


def service(folder: str, *, safe: bool = True, offset: timedelta = timedelta(0)) -> PaymentService:
    url = f"sqlite:///{Path(folder, 'app.db').as_posix()}"
    engine = (
        make_engine(url)
        if safe
        else sqlalchemy.create_engine(url, connect_args={"timeout": 30}, max_overflow=-1)
    )
    return PaymentService(
        sessions=make_session_factory(engine),
        provider=SlowProvider(str(Path(folder, "provider.db"))),
        now=lambda: datetime.now(UTC) + offset,
    )


def new_world(folder: str) -> PaymentService:
    svc = service(folder)
    init_db(svc.sessions.kw["bind"])
    with session_scope(svc.sessions) as s:
        s.add(Owner(id=OWNER, name="bench", api_key_hash="-"))
    svc.top_up(OWNER, Money(FUNDS, "GBP"))
    return svc


def add_agent(svc: PaymentService, agent_id: str, cap: int) -> None:
    now = datetime.now(UTC)
    spec = MandateSpec(
        agent_id=agent_id,
        valid_from=now - timedelta(hours=1),
        valid_until=now + timedelta(days=300),
        allowed_categories=["groceries"],
        rolling_limits=[{"cap_minor": cap, "window": timedelta(days=7)}],
    )
    with session_scope(svc.sessions) as s:
        s.add(Agent(id=agent_id, owner_id=OWNER, name="a", api_key_hash=agent_id))
        s.flush()
        s.add(
            MandateRow(
                id=f"md_{agent_id}",
                owner_id=OWNER,
                agent_id=agent_id,
                currency="GBP",
                rules=spec_to_rules(spec),
                valid_from=spec.valid_from,
                valid_until=spec.valid_until,
            )
        )


def provider_truth(folder: str) -> list[dict[str, Any]]:
    """Every hold that exists at the provider, with the metadata we sent when creating it."""
    with closing(FakeProvider(str(Path(folder, "provider.db")))) as p:
        rows = p._db.execute(
            "SELECT h.ref, h.status, h.amount, h.captured, i.args FROM holds h "
            "JOIN idem i ON json_extract(i.result, '$[0]') = h.ref "
            "WHERE json_extract(i.args, '$[0]') = 'create'"
        ).fetchall()
    return [
        {"ref": r, "status": st, "amount": a, "captured": c, **json.loads(args)[3]}
        for r, st, a, c, args in rows
    ]


# ------------------------------------------------------------------ race
def race_worker(folder: str, safe: bool, who: int, trials: int, barrier: Any, out: Any) -> None:
    svc = service(folder, safe=safe)
    got: Counter[str] = Counter()

    def shop(thread: int) -> None:
        for trial in range(trials):
            barrier.wait()
            req = AuthoriseRequest(merchant_id="tesco", amount_minor=PRICE)
            try:
                code, _ = svc.authorise(f"ag_{trial}", req, f"{who}-{thread}")
                got[str(code)] += 1
            except Exception as exc:
                got[type(exc).__name__] += 1

    threads = [threading.Thread(target=shop, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    out.put(dict(got))


def race(ctx: Any, trials: int, *, safe: bool) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        svc = new_world(folder)
        for trial in range(trials):
            add_agent(svc, f"ag_{trial}", CAP)
        barrier, out = ctx.Barrier(PROCESSES * THREADS), ctx.Queue()
        kids = [
            ctx.Process(target=race_worker, args=(folder, safe, i, trials, barrier, out))
            for i in range(PROCESSES)
        ]
        for k in kids:
            k.start()
        answers: Counter[str] = Counter()
        for _ in kids:
            answers.update(out.get())
        for k in kids:
            k.join()
        spent: Counter[str] = Counter()
        for h in provider_truth(folder):
            spent[h["agent_id"]] += h["amount"]
        svc.sessions.kw["bind"].dispose()
    return {
        "trials": trials,
        "trials_over_cap": sum(v > CAP for v in spent.values()),
        "worst_spend_minor": max(spent.values()),
        "answers": dict(sorted(answers.items())),
    }


# ------------------------------------------------------------------ crash
def crash_worker(folder: str, stable: bool, offset_s: int, ready: Any, forever: bool) -> None:
    """Payment i: pay £1.00-£5.99, then capture part of it, void it, or leave it held."""
    SlowProvider.stable_keys = stable
    svc = service(folder, offset=timedelta(seconds=offset_s))
    with session_scope(svc.sessions, read_only=True) as s:
        first = max(0, (s.scalar(select(func.count()).select_from(PaymentAttempt)) or 0) - 2)
    ready.set()
    svc.recover_in_flight(older_than=timedelta(0))  # what `agentspend serve` does at startup
    i = first
    while forever or i < first + 4:
        amount = 100 + (i * 37) % 499
        req = AuthoriseRequest(merchant_id="tesco", amount_minor=amount)
        _, body = svc.authorise("ag_crash", req, f"key-{i}")
        if svc._snapshot(body["id"]).status == "authorised":
            # A refusal is a 502 to a real client, which moves on. The audit below judges it.
            with suppress(ProviderError):
                if i % 3 == 0:
                    svc.capture("ag_crash", body["id"], amount - 1)
                elif i % 3 == 1:
                    svc.void(OWNER, body["id"])
        i += 1


def what_was_running(svc: PaymentService, folder: str) -> str:
    """The state a killed worker left behind."""
    with session_scope(svc.sessions, read_only=True) as s:
        stuck = s.scalar(
            select(PaymentAttempt).where(
                PaymentAttempt.status.in_(("authorising", "capturing", "voiding"))
            )
        )
        claim = s.scalar(select(IdempotencyRow).where(IdempotencyRow.state == "in_progress"))
    if stuck is None:
        return "claim saved, nothing decided" if claim else "between payments"
    op = {"authorising": "hold", "capturing": "capture", "voiding": "cancel"}[stuck.status]
    with closing(FakeProvider(str(Path(folder, "provider.db")))) as p:
        done = p._db.execute(
            "SELECT 1 FROM idem WHERE key LIKE ?", (f"{stuck.id}:{op}%",)
        ).fetchone()
    return f"{op}: provider {'had acted' if done else 'had not acted'}"


def audit_books(svc: PaymentService, folder: str) -> dict[str, Any]:
    """Compare our database with the provider's."""
    truth = provider_truth(folder)
    by_ref = {h["ref"]: h for h in truth}
    same = {
        "authorised": "requires_capture",
        "captured": "succeeded",
        "voided": "canceled",
        "failed": "declined",  # the fake declines amounts ending in 99
    }
    with session_scope(svc.sessions, read_only=True) as s:
        ours = list(s.scalars(select(PaymentAttempt)))
        ledger = SqlLedger(s)
        got = [
            ledger.balance(code, "GBP").amount
            for code in (holds("ag_crash", "GBP"), payable("tesco", "GBP"), wallet(OWNER, "GBP"))
        ]
        chain_ok = verify_audit(s).ok
    disagree: Counter[str] = Counter()
    for a in ours:
        h = by_ref.get(a.provider_ref or "")
        if (
            h is None
            or h["status"] != same.get(a.status)
            or h["captured"] != a.captured_minor
            or h["amount"] != a.amount_minor
        ):
            disagree[f"ours {a.status}, provider {h['status'] if h else 'has none'}"] += 1
    held = sum(h["amount"] for h in truth if h["status"] == "requires_capture")
    paid = sum(h["captured"] or 0 for h in truth)
    return {
        "payments": len(ours),
        "extra_holds_at_provider": len(truth) - len({h["payment_id"] for h in truth}),
        "payments_that_disagree": disagree.total(),
        "disagreements": dict(sorted(disagree.items())),
        "ledger_matches_provider": got == [held, paid, FUNDS - held - paid],
        "audit_chain_ok": chain_ok,
    }


def crash(ctx: Any, kills: int, seed: int, *, stable: bool) -> dict[str, Any]:
    rng = random.Random(seed)  # noqa: S311 - picks moments to kill, not secrets
    step = int(LEASE.total_seconds()) + 1
    found: Counter[str] = Counter()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        svc = new_world(folder)
        add_agent(svc, "ag_crash", FUNDS)
        for n in range(kills + 1):
            last = n == kills
            ready = ctx.Event()
            kid = ctx.Process(target=crash_worker, args=(folder, stable, n * step, ready, not last))
            kid.start()
            if not ready.wait(120):
                raise SystemExit("worker did not start")
            if last:
                kid.join()
                if kid.exitcode != 0:
                    raise SystemExit(f"final worker failed with exit code {kid.exitcode}")
                break
            kid.join(rng.uniform(0.05, 0.6))
            if kid.exitcode is not None:
                raise SystemExit(f"worker stopped by itself with exit code {kid.exitcode}")
            kid.kill()
            kid.join()
            found[what_was_running(svc, folder)] += 1
        result = {"kills": kills, "state_when_killed": dict(sorted(found.items()))}
        result |= audit_books(svc, folder)
        svc.sessions.kw["bind"].dispose()
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=200, help="race trials per variant")
    ap.add_argument("--kills", type=int, default=100, help="process kills per variant")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--quick", action="store_true", help="20 trials and 10 kills")
    ap.add_argument("--out", type=Path, help="also write the results as JSON")
    a = ap.parse_args()
    trials, kills = (20, 10) if a.quick else (a.trials, a.kills)
    ctx = mp.get_context("spawn")

    r = {
        "date": datetime.now(UTC).date().isoformat(),
        "machine": f"{platform.platform()}, Python {platform.python_version()}",
        "seed": a.seed,
        "race": {
            "write lock first": race(ctx, trials, safe=True),
            "control: default engine": race(ctx, trials, safe=False),
        },
        "crash": {
            "stable provider key": crash(ctx, kills, a.seed, stable=True),
            "control: new key per call": crash(ctx, kills, a.seed, stable=False),
        },
    }
    print(f"\nRACE: {PROCESSES * THREADS} purchases of £13.00 at once against a £50.00 cap")
    for name, x in r["race"].items():
        print(
            f"  {name:26} over the cap in {x['trials_over_cap']} of {x['trials']} trials, "
            f"worst £{x['worst_spend_minor'] / 100:.2f}, answers {x['answers']}"
        )
    print("\nCRASH: worker killed at random moments, then recovered")
    for name, x in r["crash"].items():
        print(
            f"  {name:26} {x['kills']} kills, {x['payments']} payments: "
            f"{x['extra_holds_at_provider']} extra holds, "
            f"{x['payments_that_disagree']} payments disagree with the provider, "
            f"ledger matches: {x['ledger_matches_provider']}, audit ok: {x['audit_chain_ok']}"
        )
        for state, n in x["state_when_killed"].items():
            print(f"      {n:4} x {state}")
    if a.out:
        a.out.write_text(json.dumps(r, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
