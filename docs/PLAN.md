# Plan

Mirrors the milestones in CLAUDE.md. Tick boxes as you finish them. Hours are estimates.

M1 to M4, M6 and most of M7 were done by Claude on 2026-12-22 (DECISIONS D7). Items marked
(Rafael) are theirs: they are about learning the code, needing an account, or recording.

## M0. Environment setup (1 h) (Rafael)
- [ ] Install uv (see setup.ps1 for the command)
- [ ] Run `./setup.ps1`
- [ ] Read CLAUDE.md sections 1-6
- [ ] `uv run agentspend seed`, then `uv run agentspend serve`; open http://127.0.0.1:8000
- [ ] Paste the owner key into the dashboard and see the empty tables
- Done when: pytest shows no failures; /healthz returns ok.

## M1. Ledger invariants (2-3 h)
- [ ] (Rafael) On paper: postings and balances for top-up 10000, authorise 850, capture 800
- [x] `net_by_direction`
- [x] `validate_entry` (error order: too few postings, non-positive, mixed currency, unbalanced)
- [x] `signed_amount`
- [x] `Ledger.post` (unknown account, currency, duplicate id, no partial append)
- [x] `Ledger.balance` with `as_of`, `trial_balance`
- [x] `reversal_of`
- [x] Remove xfail mark from tests/core/test_ledger.py
- Done when: all ledger tests incl. Hypothesis properties pass.

## M2. Audit hash chain (2 h)
- [x] Decide canonical encoding; write it in DECISIONS.md
- [x] `canonical_bytes`, `compute_hash`, `append`
- [x] `verify_chain` (seq gap, link, hash, genesis)
- [x] Remove xfail mark from tests/core/test_audit.py
- [x] Tamper with a copy of the DB; watch `verify-audit` fail
- Done when: audit tests pass and `verify-audit` is ok after seeding.

## M3. Idempotency (2-3 h)
- [x] `validate_key`, `fingerprint`
- [x] `begin` (new, replay, conflict, in progress, expired)
- [x] `complete`, `abandon`
- [x] Remove xfail mark from tests/core/test_idempotency.py
- [ ] (Rafael) Explain the claim, reserve, settle design out loud
- Done when: all idempotency tests pass including the 16-thread race.

## M4. Mandate engine (4-6 h)
- [x] `spent_in_window` (half-open boundary, naive datetime error)
- [x] `within_active_hours` (zoneinfo, wrap past midnight, weekdays, DST test of your own)
- [x] `select_mandate`; record the overlap rule in DECISIONS.md
- [x] `evaluate` in the documented order, with a trace line per rule
- [x] Remove xfail marks from tests/core/test_policy.py and tests/integration/test_flow.py
- [x] Run the live demo: 12/12 outcomes match
- Done when: policy and integration tests pass; demo table shows no "(expected ...)" suffixes.

## M5. Stripe test mode (3 h) - PENDING, needs Rafael's account and test key
Steps: `docs/STRIPE_SETUP.md`. Nothing below has been run against Stripe.
- [ ] Create a Stripe account, open a sandbox, copy the `sk_test_` key into .env
- [ ] Set `AGENTSPEND_PAYMENT_PROVIDER=stripe`
- [ ] `uv run pytest -m stripe_live_test`
- [ ] Run the demo; check PaymentIntents in the Dashboard (Uncaptured, then Succeeded)
- [ ] Install Stripe CLI, `stripe listen --forward-to localhost:8000/v1/webhooks/stripe`, put the `whsec_` value in .env
- [ ] `stripe trigger payment_intent.canceled`; confirm a 200
- Done when: all of the above pass.

## M6. Hardening and the story (4-6 h)
- [x] Three picked and tested: velocity rule, per-agent lock, wallet balance check
- [x] Latency measurement (p50/p95): `uv run python notebooks/latency.py` (numbers only, no plot)
- [x] Fill README results table
- [ ] (Rafael) Use the CV line in STUDY_NOTES section 8 once they can defend it
- Done when: README has real numbers; CV bullet filled in.

## M7. Polish (2 h)
- [x] Core coverage 95%+, mypy clean, ruff clean
- [ ] (Rafael) Screen recording of the dashboard during the demo
- [x] README diagram
- Done when: Definition of done (CLAUDE.md section 13) is met. It is not met yet: M5, the
  recording, and "all four core modules are Rafael's code".

## Study (Rafael)
- [ ] Read `docs/STUDY_NOTES.md`; answer the interview questions out loud
- [ ] Re-implement exercises 1 to 7 on a practice branch
- [ ] Confirm or change D6 (one mandate per agent and currency) and D14 (velocity, wallet)
- [x] CLAUDE.md sections 4.5, 5 and 7 describe the current payment flow (updated by Claude)
