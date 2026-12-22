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

## D6. Overlapping mandates: one unrevoked mandate per agent, currency and period
- Date: 2026-12-22. Status: accepted by Claude, **for Rafael to confirm**.
- Options: (a) at most one, enforced at creation; (b) newest wins; (c) all must pass.
- Decision: (a). `find_overlap` in `core/policy.py` decides; `POST /v1/owner/mandates` returns 409. Periods are half-open, so back-to-back mandates are fine. To change a mandate, revoke it and create a new one.
- Why: with (b) an old grant silently stops applying; with (c) it is hard to say which mandate a spend used up. With (a) "which mandate governs this?" has one answer.
- If none is in force, `select_mandate` still returns the latest one, only so the denial can say revoked, expired or not yet valid.
- Consequence to know about: rolling limits count per mandate, so revoking and re-creating a mandate starts a fresh budget. Only an owner can do that.

## D7. Claude wrote the core modules
- Date: 2026-12-22. Status: accepted (Rafael's choice).
- Context: CLAUDE.md says Rafael writes `core/` unless they say otherwise. They chose "Write it all, plus study notes" in the session that produced this work.
- Decision: Claude implemented `core/ledger.py`, `audit.py`, `idempotency.py` and `policy.py`, their extra tests, and the service changes below. `docs/STUDY_NOTES.md` exists so Rafael can learn, explain and re-implement each function.
- Consequences: the CLAUDE.md section 13 line "All four core modules are Rafael's code" is NOT met, and nothing in this repo should claim it is.

## D8. Canonical encoding of an audit event
- Date: 2026-12-22. Status: accepted.
- Decision: SHA-256 over the UTF-8 bytes of a JSON **array** `[seq, at, actor, action, payload, prev_hash]`, with sorted keys, separators `,` and `:`, non-ASCII text left as it is, and `at` as ISO 8601 in UTC with six microsecond digits. Naive datetimes, floats and non-string keys raise `ValueError`.
- Why an array: joining the fields as text would make actor "ab" + action "c" hash like "a" + "bc". Why no floats: their text form is not a safe identity for a value. Why no integer keys: JSON writes `{1: x}` and `{"1": x}` the same way.
- Consequences: the encoding can never change without breaking old hashes; a test pins the exact bytes. Unicode is not normalised.
- Known gap: cutting events off the end leaves a valid shorter chain. `test_cutting_the_tail_is_not_detected` records this. The fix is to store the newest hash somewhere else.

## D9. Rolling windows are half-open: `t - W < at <= t`
- Date: 2026-12-22. Status: accepted.
- Decision: a spend exactly W ago has dropped out; one at this instant counts. Velocity limits use the same rule. Mandate validity is `valid_from <= t < valid_until`. Idempotency retention and leases end at exactly their length.
- **What counts, and when:** authorised, captured (the captured amount) and in-flight payments. They count from `counted_at`, the moment they were approved, not from when they were requested. The scaffold used the request time, so four £18.00 requests left pending for 8 days could all be approved against a £50.00 weekly cap.

## D10. Active hours
- Date: 2026-12-22. Status: accepted.
- Decision: convert the UTC instant to local time with `zoneinfo`, then test `start <= local < end`. In a window that wraps midnight, the early morning belongs to the day the window opened: Friday 22:00-02:00 covers Saturday 01:00. `start == end` is refused, because it could mean "never" or "all day".
- Consequences: when the clocks go back, a 01:00-02:00 window is open for two real hours; when they go forward it does not open. On Windows this needs the `tzdata` package; without it every mandate with active hours was rejected.

## D11. Take the SQLite write lock before reading anything
- Date: 2026-12-22. Status: accepted.
- Context: Python's `sqlite3` driver runs SELECTs outside any transaction and locks at the first INSERT. Two requests could both read "£40.00 spent" and both approve £10.00 or more against £50.00. Tests written against the scaffold's services showed it: two purchases forced to decide together reached £60.00; five approvals at once reached £90.00; six captures of one hold all posted to the ledger.
- Decision: `session_scope` starts with `BEGIN IMMEDIATE`; the clock is read inside it. Read-only work uses a plain snapshot. The unique constraint on (agent, key, claim time) and the audit primary key are backstops.
- The lock is never held while a request waits for something else: not during a provider call, not in a FastAPI dependency, not on the event loop. Any of those can deadlock the server under load.
- Consequences: all writes queue, across all agents. Fine for one file, wrong for a large service, where this becomes row locks in Postgres.

## D12. Save the intent, call the provider, then settle (extends D3)
- Date: 2026-12-22. Status: accepted.
- Context: D3's crash safety did not work. The provider key was stable, but each retry created a new payment id and sent it as metadata, and providers reject a reused key with different parameters. The provider was also called while a database transaction was open.
- Decision: commit `authorising`, `capturing` or `voiding` first; call the provider with no lock; then settle. The provider key comes from the stored payment id: `{payment_id}:hold`, `:capture:{amount}`, `:cancel`. Settling twice does nothing.
- Recovery: a client retry after the lease (D13), `recover_in_flight` when the server starts, or `uv run agentspend recover`. Payments in flight for over 24 hours are reported, not touched, because the provider may have forgotten the key.
- A timeout, dropped connection or 5xx is `ProviderOutcomeUnknownError`: the payment stays in flight and the caller gets 503. Marking it failed could leave a real hold that nobody knows about.
- The decision is final once `authorising` is saved. A kill switch turned on a moment later does not stop that hold; the owner can void it.
- Consequences: two audit events per authorised payment.
- Databases made by the old scaffold lack the new columns. Delete `data\db\agentspend.db*` and seed again.

## D13. An idempotency claim is a lease, and store writes are compare-and-swap
- Date: 2026-12-22. Status: accepted.
- Decision: after 120 seconds in progress, a retry with the same body takes the claim over. A different body is always 422, even while the first is running. The store has `replace_if_unchanged` and `delete_if_unchanged` instead of `save` and `delete`, because get, delete, insert lets two threads both claim an expired key.
- Consequences: after a crash the client sees 409 for up to 2 minutes. Taking over from a process that is slow, not dead, is safe: both use the same payment and provider key.

## D14. Hardening rules (M6)
- Date: 2026-12-22. Status: accepted by Claude, **for Rafael to confirm**.
- **Order:** per-transaction cap, velocity, rolling limits, wallet balance, approval threshold.
- **Velocity** counts every new request under the mandate, including denied ones, but not retries of one key and not requests refused by the velocity rule itself (or a client that keeps trying would never get back in). It is skipped when an owner approves a payment. Requests stopped before a mandate is chosen (kill switch) do not count.
- **Wallet:** deny if the amount exceeds the ledger balance minus holds still in flight. The check sits in the same transaction as the decision because an owner's agents share one wallet. The balance is not shown to the agent. On by default; `AGENTSPEND_REQUIRE_FUNDED_WALLET=false` turns it off.
- **Per-agent lock:** in-process, for fairness only. D11 is what makes limits safe.

## D15. Changes to the scaffold's tests
- Date: 2026-12-22. Status: accepted.
- All xfail marks are gone; no original assertion in `tests/core` or `test_flow.py` was changed.
- `tests/conftest.py` sets `require_funded_wallet=False`: `test_authorise_capture_and_ledger` asserts that an unfunded wallet goes to -800, which the new default would deny. `tests/integration/test_hardening.py` covers the check when it is on.
- `test_core_not_implemented_maps_to_501_not_500` was deleted, as its own docstring asked, together with the 501 handler.

## D16. One currency per account
- Date: 2026-12-22. Status: accepted.
- Context: the SQL ledger did not check an account's currency. A EUR purchase would have posted euros to the GBP wallet, and since the journal is append-only, balances would have failed from then on.
- Decision: `check_accounts` in core is used by both ledgers. GBP accounts keep the plain names; others get a suffix, for example `owner:o:wallet:EUR`.

## D17. A spend dated in the future counts as happening now
- Date: 2026-12-22. Status: accepted (review).
- Context: windows end at `now`. If the machine's clock was set back, even by a second, recent spends lay after `now`, outside every window, and the whole cap was free again. The same held for velocity limits.
- Decision: the service hands core `min(recorded time, now)`. The window rule itself (D9) is unchanged.
- Consequences: a spend recorded while the clock ran fast uses up the cap for longer than it should. That is the safe direction. A clock moved FORWARD still ages spends out early; nothing here can detect that.

## D18. The fake provider keeps its own database file
- Date: 2026-12-22. Status: accepted (review).
- Context: it kept holds in memory. After a server restart, capture and void of every open hold answered 502, so the money stayed held for good. `recover` in a second process could not see the first one's holds either.
- Decision: `FakeProvider(path)` stores holds and idempotency results in SQLite, next to the main file (`agentspend.db.fake-provider`), in memory for tests. It is a separate database because a real provider is a separate system. That also makes it a judge we can compare our books with, which `benchmarks/torture.py` does.
- Holds made by the old in-memory version are lost. Delete `data\db\agentspend.db*` and seed again.

## D19. Timeouts and late webhooks finish by themselves
- Date: 2026-12-22. Status: accepted (review).
- A purchase that times out is finished by the client's retry. Approve, capture and void have no such retry, and answered 409 until the next restart. `agentspend serve` now runs `recover_in_flight` every 60 seconds.
- A cancel webhook can arrive before we have saved the hold it names (crash after the hold). It was recorded and ignored, and recovery then booked a hold that no longer existed. Settling now looks for an earlier cancel of the same hold and releases it.

## D20. Other fixes from the review
- Date: 2026-12-22. Status: accepted (review).
- `GET /v1/owner/audit` returned every owner's events. It now returns the caller's own, plus global kill switch events without saying who pressed it. `verify` still walks the shared chain.
- Merchant ids in a mandate must exist in the registry. Blocking "Tesco" used to block nothing, because the id is `tesco`.
- A percent-encoded database URL (`my%20data`) made a second folder with the literal name. `sqlite_file` now asks SQLAlchemy for the path.
- Text that is not valid Unicode gets 422, not 500. Validation errors no longer echo the input.
- `verify-audit` prints `head=NUMBER:HASH`. Note it down somewhere else and pass it back as `--anchor` to detect a cut tail or a full rewrite up to that event (extends D8).
- `SqlLedger.balance` lets SQLite add up each side instead of loading every posting. Still derived, never stored; core still decides the sign.
