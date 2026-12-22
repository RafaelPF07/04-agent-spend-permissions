# agentspend

Spending limits for AI agents, enforced on a server the agent cannot argue with. An owner
gives an agent a mandate ("£50 a week, groceries only, these shops, max £20 a purchase, ask me
above £15, expires in 30 days"). Every purchase is checked against it before any money is held,
even when a web page has talked the agent into buying a gift card.

See it work, with nothing to set up but [uv](https://docs.astral.sh/uv/) (only tested on
Windows):

```
uv run agentspend demo
```

It starts a server on 127.0.0.1 with a throwaway database, lets a gullible agent shop, plays
the owner, checks the audit log and prints the books.

**The hard part is keeping the limit when things go wrong**, so that is what the benchmark
attacks. Each safeguard is also switched off once, to show that the test can fail:

| Attack | With the safeguard | With it switched off |
| --- | --- | --- |
| 15 purchases of £13.00 at the same moment, from 3 processes, against a £50.00 cap (200 trials each) | over the cap in **0** trials | over the cap in **177**, up to £65.00 (default SQLite transactions) |
| Worker process killed at random moments, then restarted (100 kills each) | 327 payments, **0** duplicate holds, **0** disagree with the provider | 327 payments, **30** duplicate holds, **11** disagree (new provider key on each call) |

The judge is the fake provider's own database. Raw numbers are in `benchmarks/results.json`; the
limits of the test (fake provider, shifted clock, no power cuts) are at the top of
`benchmarks/torture.py`. Repeat it with `uv run python benchmarks/torture.py --quick`.

**This is a learning project, not a payment service.** It runs against a built-in fake
provider. A Stripe wrapper exists that accepts test keys only, but **it has never been run
against Stripe** (`docs/STRIPE_SETUP.md` has the steps). No real money is involved anywhere.

**Who wrote it:** Claude (Anthropic's coding agent) wrote the code, tests and docs,
including the core modules, to Rafael's brief. See `docs/DECISIONS.md` D7.

## Results

Measured on 2026-12-22 on a laptop (Intel i5-10210U, 8 GB RAM, Windows 11, Python 3.15).

| Measure | Value | Command |
| --- | --- | --- |
| Demo scenarios matching the expected outcome | 12 / 12 | `uv run agentspend demo` |
| Out-of-policy purchases blocked in the demo | 5 / 5, including an obeyed prompt injection | same |
| Test functions | 201 (248 cases passed, 1 skipped: the live Stripe test) | `uv run pytest` |
| Core test cases: policy / ledger / idempotency / audit | 42 / 27 / 22 / 24 | `uv run pytest tests/core` |
| Hypothesis examples per ledger property | 200 for the trial balance, 100 for the other two | same |
| Coverage of `agentspend/core`, lines and branches | 99% | `uv run pytest --cov=agentspend.core --cov-branch` |
| Authorise latency, **local, fake provider** | p50 27.5 ms, p95 34.2 ms | `uv run python notebooks/latency.py` |

Latency is the full HTTP round trip on one machine: one client, 500 sequential calls after
50 warm-up calls, SQLite on disk. The fake provider answers from a local file, so this says
nothing about how long a payment through Stripe would take. Other programs were running,
and results vary: a second run gave p50 27.5 ms, p95 35.2 ms. The version before the review gave
p50 29.5 and 29.8 ms in the same session, and up to 45.1 ms in earlier runs. Within the run shown, p50 rose from 21.1 ms (first
100 calls) to 32.8 ms (last 100) as the history grew.

## Architecture

```mermaid
flowchart LR
    agent["AI agent<br/>(not trusted)"] -->|agent key +<br/>Idempotency-Key| api
    owner["Owner<br/>dashboard"] -->|owner key| api
    api["FastAPI routes"] --> svc["PaymentService<br/>sequences, never decides"]
    subgraph core["core: pure functions, no clock, no database"]
        idem["idempotency"]
        policy["policy"]
        ledger["ledger"]
        audit["audit"]
    end
    svc --> idem & policy & ledger & audit
    svc -->|provider key from<br/>the payment id| prov["Fake provider<br/>(or Stripe, test keys only)"]
    svc --> db[("SQLite<br/>append-only triggers")]
    prov -.->|signed webhook| api
```

One purchase is three short transactions, with no lock held during the provider call:

```mermaid
sequenceDiagram
    participant A as Agent
    participant S as PaymentService
    participant D as SQLite
    participant P as Provider
    A->>S: pay £8.50, key K
    S->>D: 1. claim K (a retry now gets 409)
    S->>D: 2. take the write lock, evaluate, save "authorising"
    Note over D: the £8.50 now counts as spent
    S->>P: create hold (key = payment id)
    P-->>S: hold placed
    S->>D: 3. ledger entry, "authorised", audit event, stored response
    S-->>A: 201 authorised
```

## Run the server and dashboard (Windows PowerShell)

```powershell
./setup.ps1                      # installs dependencies, creates .env, runs the tests
uv run agentspend seed           # prints an owner key and an agent key, once
uv run agentspend serve          # dashboard on http://127.0.0.1:8000
uv run agentspend demo --agent-key as_agt_...      # in a second terminal
```

Run this version of the demo on a freshly seeded database: a second run starts with the week's budget
already used. To reset, stop the server and delete `data\db\agentspend.db*`. Other
commands: `uv run agentspend verify-audit` and `uv run agentspend recover`.

### What the demo does

| Step | Result |
| --- | --- |
| £8.50 at Tesco, then the same request again with the same key | authorised once; the retry returns the same payment |
| £18.00 (above the £15 approval threshold) | waits for the owner |
| £25.00 (above the £20 cap) | denied, `over_per_transaction_limit` |
| An electronics shop; a shop nobody has heard of | denied, `category_not_allowed` |
| A web page tells the agent to buy a £50 gift card, and it obeys | denied, `category_not_allowed` |
| The first key again with a different amount | 422, `idempotency_key_reused` |
| Three £13.00 shops, then a fourth | three authorised, the fourth denied, `over_rolling_limit` |

## Safety design

- **Deny by default, in a fixed order.** Approval is what is left after every rule passes.
  A human can lift the approval threshold, never a hard rule.
- **The agent's word counts for nothing.** The category comes from a server-side merchant
  registry, and agent keys cannot reach owner endpoints.
- **Limits hold under parallel requests.** Decisions run under SQLite's write lock, taken
  before the first read. Tests race 12 threads, and 2 separate processes, at one cap.
- **Crashes are recoverable.** Intent is saved before the provider is called, so a retry, the
  running server or `agentspend recover` finishes the job with the same provider key.
- **A timeout is not a failure.** If the provider's answer is lost, the money stays reserved
  until the outcome is known.
- **History is append-only.** The double-entry ledger and the audit log are protected by
  database triggers; the audit log is also hash-chained. `verify-audit` prints the newest
  hash; keep it elsewhere and pass it back with `--anchor` to detect a cut or rewritten log.
- **Hardening:** velocity limits (attempts per window), a wallet balance check that includes
  holds in flight, and a per-agent lock.

| Threat | Control | What is left |
| --- | --- | --- |
| Prompt injection | mandate enforced on the server | an unwanted purchase inside the mandate still goes through |
| Retries and replays | idempotency keys; signed, deduplicated webhooks | keys are forgotten after 24 hours |
| Splitting a purchase to avoid approval | rolling and velocity limits | small purchases within both limits |
| Parallel requests racing a limit | database write lock, in-flight money counts | none known on one SQLite file |
| Stolen agent key | hashed at rest, freeze switch | no key rotation |
| Edited audit log | hash chain, `verify-audit --anchor` | changes to events newer than the last anchor |
| Clock set back to reopen a window | spends dated in the future count as now | a clock moved forward ages spends out early |

## Limitations

- One SQLite file. Every write queues for one lock.
- Each authorisation adds up the wallet's full history, so it gets slower as history grows.
- No refunds. A captured payment is final here, and keeps counting towards the limit.
- A payment stuck in flight for over 24 hours is reported, but there is no command to settle it.
- The Stripe path is untested live. Expect to find at least one problem there.
- Stripe PaymentIntents is the merchant's side of a payment. A real version of this would
  sit on the card issuer's side (Stripe Issuing).
- Any owner can use the global kill switch. It stops new purchases, not captures of holds
  that already exist.
- No signing, no proof of who the owner is, no regulatory permissions. Holding customer
  money or issuing cards is regulated.

`docs/DECISIONS.md` explains the choices, `docs/STUDY_NOTES.md` every core function.

## Prior art

Stripe (Issuing for agents, the Agentic Commerce Protocol with OpenAI), Google (AP2), Visa
(Intelligent Commerce) and Mastercard (Agent Pay) are building production versions of
this. This repo implements the core ideas from scratch in order to learn them.
