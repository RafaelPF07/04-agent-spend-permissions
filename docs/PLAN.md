# Plan

Mirrors the milestones in CLAUDE.md. Tick boxes as you finish them. Hours are estimates.

## M0. Environment setup (1 h)
- [ ] Install uv (see setup.ps1 for the command)
- [ ] Run `./setup.ps1`
- [ ] Read CLAUDE.md sections 1-6
- [ ] `uv run agentspend seed`, then `uv run agentspend serve`; open http://127.0.0.1:8000
- [ ] Paste the owner key into the dashboard and see the empty tables
- Done when: pytest shows passes plus xfails, no failures; /healthz returns ok.

## M1. Ledger invariants (2-3 h)
- [ ] On paper: postings and balances for top-up 10000, authorise 850, capture 800
- [ ] `net_by_direction`
- [ ] `validate_entry` (error order: too few postings, non-positive, mixed currency, unbalanced)
- [ ] `signed_amount`
- [ ] `Ledger.post` (unknown account, currency, duplicate id, no partial append)
- [ ] `Ledger.balance` with `as_of`, `trial_balance`
- [ ] `reversal_of`
- [ ] Remove xfail mark from tests/core/test_ledger.py
- Done when: all ledger tests incl. Hypothesis properties pass.

## M2. Audit hash chain (2 h)
- [ ] Decide canonical encoding; write it in DECISIONS.md
- [ ] `canonical_bytes`, `compute_hash`, `append`
- [ ] `verify_chain` (seq gap, link, hash, genesis)
- [ ] Remove xfail mark from tests/core/test_audit.py
- [ ] Tamper with a copy of the DB; watch `verify-audit` fail
- Done when: audit tests pass and `verify-audit` is ok after seeding.

## M3. Idempotency (2-3 h)
- [ ] `validate_key`, `fingerprint`
- [ ] `begin` (new, replay, conflict, in progress, expired)
- [ ] `complete`, `abandon`
- [ ] Remove xfail mark from tests/core/test_idempotency.py
- [ ] Explain the two-transaction design out loud
- Done when: all idempotency tests pass including the 16-thread race.

## M4. Mandate engine (4-6 h)
- [ ] `spent_in_window` (half-open boundary, naive datetime error)
- [ ] `within_active_hours` (zoneinfo, wrap past midnight, weekdays, DST test of your own)
- [ ] `select_mandate`; record the overlap rule in DECISIONS.md
- [ ] `evaluate` in the documented order, with a trace line per rule
- [ ] Remove xfail marks from tests/core/test_policy.py and tests/integration/test_flow.py
- [ ] Run the live demo: 12/12 outcomes match
- Done when: policy and integration tests pass; demo table shows no "(expected ...)" suffixes.

## M5. Stripe test mode (3 h)
- [ ] Create a Stripe account, open a sandbox, copy the `sk_test_` key into .env
- [ ] Set `AGENTSPEND_PAYMENT_PROVIDER=stripe`
- [ ] `uv run pytest -m stripe_live_test`
- [ ] Run the demo; check PaymentIntents in the Dashboard (Uncaptured, then Succeeded)
- [ ] Install Stripe CLI, `stripe listen --forward-to localhost:8000/v1/webhooks/stripe`, put the `whsec_` value in .env
- [ ] `stripe trigger payment_intent.canceled`; confirm a 200
- Done when: all of the above pass.

## M6. Hardening and the story (4-6 h)
- [ ] Pick three: velocity rule, per-agent lock, wallet balance check, key rotation, LLM agent, Issuing sandbox
- [ ] Latency measurement (p50/p95) in notebooks/
- [ ] Fill README results table
- Done when: README has real numbers; CV bullet filled in.

## M7. Polish (2 h)
- [ ] Core coverage 95%+, mypy clean, ruff clean
- [ ] Screen recording of the dashboard during the demo
- [ ] README diagram
- Done when: Definition of done (CLAUDE.md section 13) is met.
