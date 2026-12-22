# agentspend

Spending permissions and a trust layer for AI agents. An owner gives an agent a scoped
mandate ("£50 a week, groceries only, these shops, max £20 a purchase, ask me above £15,
expires in 30 days") and every purchase the agent attempts goes through it.

Stripe runs in **test mode only**. No real money moves.

## What it does

- **Mandate engine**: deny-by-default rules with a fixed evaluation order, rolling
  spend windows, time-of-day windows, merchant and category allow/block lists, and a
  human-approval threshold.
- **Double-entry ledger**: every money movement is a balanced journal entry; history
  is append-only (enforced in code and by SQLite triggers); balances are derived.
- **Idempotency keys**: retries of `POST /v1/agent/payments` cannot double-spend.
- **Hash-chained audit log**: every decision and owner action is recorded; one call
  verifies the chain and reports the first tampered event.
- **Kill switches**: freeze one agent or every agent at once.
- **Stripe test mode**: authorise with a PaymentIntent (`capture_method=manual`),
  capture or cancel later; webhooks verified with Stripe's signature check.
- **Demo agent** that tries in-policy purchases, over-limit purchases and a
  prompt-injected gift card purchase; **owner dashboard** for approvals and switches.

## Results

| Measure | Value |
| --- | --- |
| Demo scenarios matching expected outcome | `[N] / 12` |
| Core test count (policy / ledger / idempotency / audit) | `[N]` |
| Hypothesis examples per ledger property | `[N]` |
| Line coverage of `agentspend/core` | `[N]%` |
| p50 latency of an authorise call (local, fake provider) | `[N] ms` |

## Run it (Windows PowerShell)

```powershell
./setup.ps1                      # installs deps, creates .env, runs tests
uv run agentspend seed           # prints an owner key and an agent key
uv run agentspend serve          # http://127.0.0.1:8000 for the dashboard
uv run agentspend demo --agent-key as_agt_...
```

## Design notes

See `docs/DECISIONS.md`. Short version: money is integer minor units, the category of
a purchase comes from the merchant registry and never from the agent, and human
approval can lift the approval threshold but never a hard rule.

## Prior art

Stripe (Issuing for agents, Agentic Commerce Protocol), Google (AP2), Visa
(Intelligent Commerce) and Mastercard (Agent Pay) are building production versions of
this. This repo is a learning project that implements the core ideas from scratch.
