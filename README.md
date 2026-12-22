# agentspend

Spending permissions and a trust layer for AI agents. An owner gives an agent a scoped
mandate ("£50 a week, groceries only, these shops, max £20 a purchase, ask me above £15,
expires in 30 days") and every purchase the agent attempts is checked against it on the
server, before any money is held.

**This is a learning project, not a payment service.** It runs against a built-in fake
provider. A Stripe wrapper exists that accepts test keys only, but **it has never been run
against Stripe** (`docs/STRIPE_SETUP.md` has the steps). No real money is involved anywhere.

**Who wrote it:** Claude (Anthropic's coding agent) wrote the code, tests and docs,
including the core modules, to Rafael's brief. See `docs/DECISIONS.md` D7.

## Results

Measured on 2026-12-22 on a laptop (Intel i5-10210U, 8 GB RAM, Windows 11, Python 3.15).

| Measure | Value | Command |
| --- | --- | --- |
| Demo scenarios matching the expected outcome | 12 / 12 | `uv run agentspend demo --agent-key ...` |
| Out-of-policy purchases blocked in the demo | 5 / 5, including an obeyed prompt injection | same |
| Test functions | 188 (234 cases passed, 1 skipped: the live Stripe test) | `uv run pytest` |
| Core test cases: policy / ledger / idempotency / audit | 42 / 27 / 22 / 22 | `uv run pytest tests/core` |
| Hypothesis examples per ledger property | 200 for the trial balance, 100 for the other two | same |
| Coverage of `agentspend/core`, lines and branches | 99% | `uv run pytest --cov=agentspend.core --cov-branch` |
| Authorise latency, **local, fake provider** | p50 30.8 ms, p95 46.8 ms | `uv run python notebooks/latency.py` |

Latency is the full HTTP round trip on one machine: one client, 500 sequential calls after
50 warm-up calls, SQLite on disk. The fake provider answers from memory, so this says
nothing about how long a payment through Stripe would take. Other programs were running,
and results vary: an earlier run gave p50 45.1 ms, p95 67.9 ms. Within the run shown, p50 rose
from 23.6 ms (first 100 calls) to 42.8 ms (last 100) as the history grew.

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

## Quick start (Windows PowerShell)

```powershell
./setup.ps1                      # installs dependencies, creates .env, runs the tests
uv run agentspend seed           # prints an owner key and an agent key, once
uv run agentspend serve          # dashboard on http://127.0.0.1:8000
uv run agentspend demo --agent-key as_agt_...      # in a second terminal
```

Run the demo on a freshly seeded database: a second run starts with the week's budget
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
- **Crashes are recoverable.** Intent is saved before the provider is called, so a retry or
  `agentspend recover` finishes the job with the same provider key. Tests kill the flow
  at each step, once by really ending the process.
- **A timeout is not a failure.** If the provider's answer is lost, the money stays reserved
  until the outcome is known.
- **History is append-only.** The double-entry ledger and the audit log are protected by
  database triggers; the audit log is also hash-chained.
- **Hardening:** velocity limits (attempts per window), a wallet balance check that includes
  holds in flight, and a per-agent lock.

| Threat | Control | What is left |
| --- | --- | --- |
| Prompt injection | mandate enforced on the server | an unwanted purchase inside the mandate still goes through |
| Retries and replays | idempotency keys; signed, deduplicated webhooks | keys are forgotten after 24 hours |
| Splitting a purchase to avoid approval | rolling and velocity limits | small purchases within both limits |
| Parallel requests racing a limit | database write lock, in-flight money counts | none known on one SQLite file |
| Stolen agent key | hashed at rest, freeze switch | no key rotation |
| Edited audit log | hash chain, `verify-audit` | cutting events off the end, or rewriting the whole tail, is not detected |

## Limitations

- One SQLite file. Every write queues for one lock.
- Each authorisation reads the wallet's full history, so it gets slower as history grows.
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
