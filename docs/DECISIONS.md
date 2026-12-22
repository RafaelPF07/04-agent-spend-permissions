# Decision log

Format: number, date, status, context, decision, consequences. Add an entry for any non-obvious choice.

## D1. Money is integer minor units with an explicit currency
- Date: 2026-10-21. Status: accepted.
- Context: floats cannot hold most decimal fractions; books must balance exactly.
- Decision: `Money(amount:int, currency)`; no floats anywhere, including JSON (strict ints in schemas). Parsing from text uses `Decimal` and rejects extra precision.
- Consequences: a few extra conversions at the edges; no rounding bugs in the core. Supported currencies are a small whitelist with ISO 4217 exponents.

## D2. Category of a purchase comes from a server-side merchant registry
- Date: 2026-10-21. Status: accepted.
- Context: the threat model includes prompt injection; an agent can claim any category.
- Decision: `merchants.lookup(merchant_id)` supplies the category. Unknown merchants are category `unknown`, which no mandate allows. Mirrors how acquirers set MCCs on real card transactions.
- Consequences: new merchants must be added to the registry (or later, mapped from MCCs).

## D3. Idempotency claim is committed before the work starts
- Date: 2026-10-21. Status: accepted.
- Context: if the claim shares a transaction with the work, a concurrent retry cannot see IN_PROGRESS and both run.
- Decision: transaction 1 claims the key and commits; transaction 2 does the work and stores the response; on exception the claim is abandoned. The key sent to Stripe is derived from the client key, so a crash between Stripe and our commit replays at Stripe.
- Consequences: a crashed process can leave a stuck IN_PROGRESS record until retention expiry (24 h). A reaper is a stretch goal.

## D4. Live holds count toward rolling limits; approval re-checks hard rules
- Date: 2026-10-21. Status: accepted.
- Context: parallel authorisations could exceed a cap if only captures counted; the kill switch may change while a payment waits for approval.
- Decision: history passed to `evaluate` contains authorised and captured attempts. `approve` re-runs `evaluate` and proceeds only if the sole remaining reason is the approval threshold.
- Consequences: holds that never get captured reduce headroom until voided or expired (the webhook releases them).

## D5. SQLite triggers make journal, postings and audit tables append-only
- Date: 2026-10-21. Status: accepted.
- Context: immutability should not rely on application discipline alone.
- Decision: BEFORE UPDATE and BEFORE DELETE triggers abort on those tables.
- Consequences: tests and tamper demos must drop a trigger in a copy of the DB. Not a defence against someone with file access; the hash chain covers that case partly.

## D6. Overlapping mandates (open, Rafael to decide in M4)
- Date: open. Status: proposed.
- Options: (a) one active mandate per agent per currency, enforced at creation; (b) newest wins; (c) all must pass.
- Decision: Rafael to record here.

## D7. Claude wrote the core modules
- Date: 2026-12-22. Status: accepted (Rafael's choice).
- Context: CLAUDE.md says Rafael writes `core/` unless they say otherwise. They chose "Write it all, plus study notes" in the session that produced this work.
- Decision: Claude implemented `core/ledger.py`, `audit.py`, `idempotency.py` and `policy.py`, their extra tests, and the service changes below. `docs/STUDY_NOTES.md` exists so Rafael can learn, explain and re-implement each function.
- Consequences: the CLAUDE.md section 13 line "All four core modules are Rafael's code" is NOT met, and nothing in this repo should claim it is.
