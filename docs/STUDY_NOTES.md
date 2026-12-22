# Study notes: the four core modules

For Rafael. Claude wrote this code (D7), so these notes exist to let you explain it, criticise
it and write it again yourself. All amounts are in pence unless a £ sign says otherwise.

How to use them: read one module's section with the source open, close both, do that
module's exercises at the end, then answer the questions out loud. If an interviewer asks
who wrote the code, say so. "Claude wrote the first version; I re-implemented the ledger
and the policy engine against its tests" is a good answer once it is true.

**Order:** ledger, audit, idempotency, policy, then how they fit together.

---

## 1. Ledger (`core/ledger.py`)

### The idea

Every event is recorded twice: where the money came from and where it went. An **entry** has
two or more **postings**; each posting **debits** or **credits** one account. In every entry,
total debits equal total credits.

Debit and credit mean left and right, not bad and good. What they do depends on the account:

| Account type | Grows with | Our examples |
| --- | --- | --- |
| asset, expense | debit | `platform:stripe_clearing` (money we have) |
| liability, equity, income | credit | wallet, holds, merchant payable (money we owe) |

The wallet is a **liability** because the money belongs to the owner; we owe it to them. So
debiting the wallet makes it smaller: we owe the owner less.

### The lifecycle by hand

Top up £100.00, authorise £8.50, capture £8.00. Do this on paper before reading on.

| # | Event | Debit | Credit | Amount |
| --- | --- | --- | --- | --- |
| 1 | top-up | clearing | wallet | 10000 |
| 2 | authorise | wallet | holds | 850 |
| 3 | capture | holds | merchant payable | 800 |
| 4 | release the rest | holds | wallet | 50 |

Balances after each entry:

| After | clearing (asset) | wallet | holds | payable |
| --- | --- | --- | --- | --- |
| 1 | 10000 | 10000 | 0 | 0 |
| 2 | 10000 | 9150 | 850 | 0 |
| 3 | 10000 | 9150 | 50 | 800 |
| 4 | 10000 | 9200 | 0 | 800 |

Check at every row: assets = liabilities. After entry 4, 10000 = 9200 + 0 + 800. Notice that
clearing never moves after the top-up: a purchase only changes **who we owe**.
`test_payment_lifecycle_postings_match_the_worked_example` checks this table.

### `net_by_direction(postings, currency)`

- **Does:** adds up the debits and the credits separately and returns both.
- **Why this way:** it adds `Money` values, not ints, so a EUR posting in a GBP entry raises
  an error instead of being added as if it were pence.
- **Example:** debit 850, credit 800, credit 50 gives `(850, 850)`.
- **Follow-up:** *Why not one signed total?* Two totals give a useful error message, and match
  how the rule is stated.

### `validate_entry(entry)`

- **Does:** raises an error unless the entry has 2+ postings, all amounts are above zero, there
  is one currency, and debits equal credits. Checked in that order.
- **Why this way:** the order makes the error predictable. Amounts must be positive because
  the direction already carries the sign; debit -5 and credit 5 would be two ways to write
  one thing.
- **Example:** debit wallet 100, credit holds 99 raises `UnbalancedEntryError`.
- **Follow-up:** *Can a balanced entry still be wrong?* Yes. Crediting the wrong merchant
  balances perfectly. Double entry catches lost money, not wrong decisions.

### `check_accounts(entry, accounts)`

- **Does:** every posting must name a known account and use that account's currency.
- **Why this way:** the in-memory and SQL ledgers share it. The SQL one used to skip the
  currency check, and one bad row in an append-only table can never be removed.
- **Follow-up:** *How would you support foreign exchange?* Allow several currencies in one
  entry, each balancing by itself, linked through an exchange account per currency.

### `signed_amount(account_type, posting)`

- **Does:** returns + or - the amount: what this posting does to the account's balance.
- **Example:** debit 850 on the wallet (liability) is -850. Debit 10000 on clearing (asset)
  is +10000.
- **Follow-up:** *Why is a debit to your bank account "money out" on the statement?* The
  statement is the bank's view. Your deposit is the bank's liability.

### `Ledger.post(entry)`

- **Does:** runs every check, including for a repeated id, then appends.
- **Why this way:** all checks come before the first change, so a rejected entry leaves
  nothing behind.
- **Follow-up:** *What enforces this in SQL?* The transaction rolls back, and triggers abort
  UPDATE and DELETE on the journal.

### `Ledger.balance(account, as_of=None)` and `trial_balance()`

- **Does:** adds up `signed_amount` over every posting for the account. `trial_balance` does
  it for all accounts.
- **Why this way:** a stored balance can disagree with its history; a derived one cannot. It
  also gives you any past date for free.
- **Example:** wallet after the lifecycle: +10000 - 850 + 50 = 9200.
- **Follow-up:** *Is that slow?* Yes, it reads the full history each time. Real systems store
  a snapshot and add the entries since; the snapshot can always be rebuilt and checked.

### `reversal_of(entry, ...)`

- **Does:** builds an entry with the same accounts and amounts and the directions swapped.
- **Why this way:** you never edit history. A mistake plus its reversal nets to zero and
  both stay visible.
- **Example:** debit wallet 500, credit holds 500 reverses to credit wallet 500, debit
  holds 500.
- **Be honest:** the payment flow does not call this. A void posts its own entry.

---

## 2. Audit log (`core/audit.py`)

### The idea

Each event stores a hash of its own content plus the previous event's hash:
`h_n = SHA256(content_n, h_(n-1))`. Change an old event and its hash no longer fits. Fix its
hash and the next event no longer fits.

### `canonical_bytes(...)`

- **Does:** turns an event into bytes, always the same bytes for the same event.
- **Why this way:** hashes compare bytes, not meaning. Sorted keys make dict order
  irrelevant. A JSON array keeps the fields apart: plain joining would make actor "ab" +
  action "c" equal "a" + "bc". Time is converted to UTC. Floats are refused because their
  text is not a safe identity; `{1: x}` is refused because JSON writes it like `{"1": x}`.
- **Example:** payload `{"b": 2, "a": 1}` is written `{"a":1,"b":2}`.
- **Follow-up:** *Can you improve the encoding later?* Not without breaking every old hash. You
  would add a version number and keep the old encoder.

### `compute_hash(...)`, `next_event(last, ...)`, `append(chain, ...)`

- **Do:** hash the bytes; build the event after `last`; the same, given a whole chain.
- **Why this way:** only the newest event is needed, so an append costs the same however long
  the log is. The first event links to `GENESIS_HASH`, 64 zeros.
- **Follow-up:** *What if two requests append at once?* They run under the database write lock.
  If that failed, `seq` is the primary key, so the second insert would be rejected.

### `verify_chain(events)`

- **Does:** walks the chain once and reports the first event with a wrong number, a wrong
  link or a wrong hash.
- **Example:** edit event 2 and the report says 2. Edit event 2 **and** recompute its hash,
  and it says 3, because event 3 still holds the old hash of 2.
- **Why `hmac.compare_digest`:** it takes the same time wherever the strings differ. These
  hashes are not secret, so here it is a good habit, not a needed defence. Say that if asked.
- **Follow-up:** *How would you beat it?* With write access to the file: rewrite everything
  after your edit, or cut off the end. Both pass, because the chain only checks itself.
- **The `anchor` argument** closes that. An anchor is an event number and its hash, noted down
  somewhere the attacker cannot reach. Event 41 must still exist with that hash. Since each
  hash covers everything before it, one anchor fixes all of events 0 to 41, and none after.

---

## 3. Idempotency (`core/idempotency.py`)

### The idea

The agent sends "pay £8.50" and the connection drops. Did it work? If it sends again, it might
pay twice. So it picks a random key per purchase and sends the same key on every retry. The
server does the work once and gives every retry the first answer.

### `validate_key(key)`

- **Does:** refuses a missing, blank, space-padded or over-255-character key.
- **Why this way:** a key is required because a silent default would remove the protection
  exactly when it is needed. Padding is refused, not trimmed, so " k" and "k" can never be
  confused.

### `fingerprint(method, path, body)`

- **Does:** SHA-256 of the request in canonical JSON.
- **Why this way:** the same key with a different body is a client bug. Replaying the £8.50
  answer to a £9.00 request would be wrong, so it gets 422.
- **Follow-up:** *Why not store the body?* A hash has a fixed size, is quick to compare and
  keeps descriptions out of one more table.

### `begin(store, scope, key, request_fingerprint, now)`

The core of the module. Look the record up, then:

| Record | Result |
| --- | --- |
| none | insert it: you won, do the work |
| 24 hours old or more | replace it: treat as new |
| different fingerprint | 422 conflict |
| completed | return the stored response |
| in progress, under 120 seconds | 409, try again shortly |
| in progress, 120 seconds or more | the first holder probably died: take over |

- **Why compare-and-swap:** each write says "only if the record is still what I read". Suppose
  A and B both see an expired record. With delete-then-insert: A deletes, A inserts, B deletes
  *A's new record*, B inserts. Both think they won and both pay. With compare-and-swap B's
  change fails, B looks again and gets 409.
- **Why a lease:** without it a crash would block the key for 24 hours.
- **Example:** claim at 12:00:00, crash. A retry at 12:01:59 gets 409. A retry at 12:02:00
  takes over.
- **Follow-up:** *What if the first holder was slow, not dead?* Both continue with the same saved
  payment and the same provider key, so there is one hold, and settling twice does nothing.

### `complete(...)` and `abandon(...)`

- **Do:** `complete` stores the response, once; a stored answer is never overwritten. `abandon`
  frees the key if nothing was started.
- **Why `abandon` takes the claim:** a slow holder must not delete the claim of whoever took
  over from it.
- **Follow-up:** *Are errors stored?* Decisions are, including 403 denied and 402 declined. Crashes
  and timeouts are not, because their outcome is unknown.

---

## 4. Policy engine (`core/policy.py`)

### The idea

`evaluate` takes facts (mandate, request, history, switches) and returns APPROVE, DENY or
REQUIRE_APPROVAL. It never reads the clock or the database. The same input always gives the
same answer, which makes it easy to test and lets `approve` run it again.

### `spent_in_window(history, mandate_id, window_end, window, currency)`

- **Does:** adds up spending where `end - window < at <= end`.
- **Example:** window 7 days, now Wednesday 12:00. A spend last Wednesday at 12:00:00 is out;
  one a microsecond later is in; one right now is in.
- **Why this way:** with one end open and one closed, back-to-back windows never count a spend
  twice.
- **What if the clock is set back?** Then recent spends are later than `end` and would not
  count: the full cap again. The service passes `min(recorded time, now)`, so they do (D17).
- **Follow-up:** *Rolling or calendar week?* A calendar limit resets on Monday, so £50 on Sunday
  and £50 on Monday is £100 in two days. A rolling window does not allow that.

### `attempts_in_window(...)`

- **Does:** counts requests instead of money, with the same window.
- **Example:** limit 3 per hour, 3 earlier requests in the hour: 3 + 1 > 3, denied.
- **Why:** ten £14.00 purchases avoid a £15.00 approval threshold. The count catches that.

### `within_active_hours(hours, at)`

- **Does:** converts the UTC time to local time, then checks the weekday and
  `start <= local < end`.
- **Example (London, 08:00-22:00):** 07:30 UTC on 24 October 2026 is 08:30 in London: open. 07:30
  UTC on 26 October is 07:30 in London, because the clocks went back on the 25th: closed.
- **Windows past midnight:** for 22:00-02:00 on Fridays, Saturday 01:00 is open because the
  window opened on Friday. So before 02:00 the code checks *yesterday's* weekday.
- **Follow-up:** *Isn't 01:30 ambiguous when the clocks go back?* Local to UTC is. UTC to local
  never is, and that is the only direction used.

### `find_overlap(existing, new)` and `select_mandate(mandates, request)`

- **Do:** `find_overlap` refuses a second unrevoked mandate for the same agent, currency and
  time. `select_mandate` picks the one that applies.
- **Why this way:** with at most one, there is no argument about which applies. `[a, b)` and
  `[c, d)` overlap when `a < d and c < b`.
- **Follow-up:** *Why does select return an expired mandate?* To say "expired" instead of "no
  mandate". `evaluate` still denies it.

### `evaluate(...)`

The order: kill switch, amount above zero, mandate exists, not revoked or expired, merchant
blocklist, category, merchant allowlist, active hours, per-transaction cap, velocity, rolling
limits, wallet, approval threshold.

- **Worked example.** Caps: 2000 per purchase, 5000 per 7 days, approval above 1500. Already
  spent: 850 + 1300 + 1300 + 1300 = 4750. A request for 1300 at Tesco: 1300 <= 2000 passes;
  4750 + 1300 = 6050 > 5000 fails, DENY `over_rolling_limit`. A request for 250 gives exactly
  5000 and is approved. This is the last step of the demo.
- **Why stop at the first failure:** one clear, repeatable reason.
- **Why the approval threshold is last:** a human should only be asked about purchases they are
  allowed to approve. £25.00 breaks the £20.00 cap, so it is denied, not escalated.
- **Deny by default:** the only `APPROVE` is the last line. A rule that raises an error cannot
  approve anything either.
- **Follow-up:** *What does it not stop?* Anything inside the mandate: £14.00 of bananas nobody
  wanted.

---

## 5. How they fit together (`services/payments.py`)

Not a core module, but the best interview material here. Three transactions per purchase:

1. **Claim** the key and commit, so a parallel retry can see it.
2. **Reserve:** take the write lock, evaluate, save the payment as `authorising`, commit.
3. Call the provider with no lock held. Then **settle:** ledger entry, final status, audit
   event, stored response.

**The race.** £40.00 spent, cap £50.00, two £10.00 requests arrive together. Without a lock both
read 4000, both compute 5000 <= 5000 and both approve: £60.00. `BEGIN IMMEDIATE` makes the
second wait until the first has saved, so it reads 5000 and is denied. The original code had
this bug; `test_two_requests_that_decide_at_the_same_moment` forces it.

**The crashes.**

| Process dies | What is saved | How it recovers |
| --- | --- | --- |
| after 1 | a claim | a retry takes over after 120 seconds and starts |
| after 2, before the provider call | `authorising` | the call is made now |
| after the provider call, before 3 | `authorising` | the call is repeated with the same key; the provider returns the same hold |

In all three the money is counted as spent from step 2. The mistake would be to assume it was not.

The first is finished by the client's retry. For approve, capture and void there is no retry, so
the running server also sweeps up payments in flight for over 120 seconds, once a minute.

**Does it really work?** `benchmarks/torture.py` kills a worker at random moments and compares
our books with the provider's. Then it does the same with one safeguard removed, to show that
the test can fail. Be ready to say what it does not show: the provider is fake, and killing a
process is not a power cut.

**Why not one big transaction?** You cannot roll back Stripe. You can only write down what you
are about to do, do it in a repeatable way, then write down what happened.

---

## 6. The interview questions from CLAUDE.md

Short versions. Say them in your own words.

1. **Why integer minor units?** Binary floats cannot hold 0.10 exactly, so errors build up and
   `==` fails. Integers are exact. JPY has no minor unit, so the exponent is stored per
   currency. Text input goes through `Decimal`, and "12.345" GBP is an error.
2. **Postings for authorise, then partial capture?** The section 1 table. Debiting the wallet
   shrinks it because it is a liability.
3. **How do you know it stays balanced?** Unbalanced entries are rejected before they are saved,
   saved ones cannot change (triggers), balances are derived, and a Hypothesis test posts up
   to 25 random entries, 200 times, and checks the total is zero. That is strong evidence,
   not a proof. The argument is: a sum of zeros is zero.
4. **How do you fix a wrong entry?** Post its reversal, then the right entry.
5. **The agent times out and retries?** Same key, so it gets the stored answer. Still running: 409.
   Changed body: 422. Crashed: a later retry finishes the original payment.
6. **Why commit the claim separately?** Uncommitted rows are invisible to other requests. The
   same goes for the `authorising` row: it must be saved before the outside world changes.
7. **What does the hash chain protect against?** It detects edits, deletions in the middle and
   reordering. It does not detect cutting off the end or a full rewrite of the tail. Keep the
   newest hash elsewhere (`verify-audit --anchor`), or use an HMAC key the database never sees. Certificate Transparency
   publishes signed tree heads for this reason; AP2 signs each mandate, we only hash.
8. **Why deny by default and a fixed order?** A forgotten rule should block money, not release it.
   The fixed order gives the same reason every time and puts hard rules before the human.
9. **Rolling or calendar limits, and what counts?** Section 4. Holds and payments in flight count,
   from the moment they were approved.
10. **A page tells the agent to buy a gift card?** The agent obeys and sends the request. The
    registry says `gift_cards`, the mandate allows `groceries`: denied and logged. It cannot
    raise its own limits because its key does not work on owner endpoints. A bad purchase inside
    the mandate would go through.
11. **Authorisation or capture; issuing or acquiring?** Authorisation reserves, capture takes.
    Online card holds usually last 7 days. Acquiring is the merchant's side, issuing the
    cardholder's. A real mandate engine belongs on the issuing side, answering
    `issuing_authorization.request` in about 2 seconds.
12. **How does SCA affect agents?** An agent cannot pass a 3D Secure check for a person. The human
    authenticates once to set up the mandate, then merchant-initiated or tokenised payments
    follow. Exemptions are the issuer's decision.
13. **How would you scale it?** Postgres. Lock the agent row for limits and the owner row for the
    shared wallet, or use SERIALIZABLE and retry. Keep balance snapshots. Give each owner their
    own audit chain, because one global chain makes every write queue.
14. **Why build it when Stripe and Visa are?** To learn the parts that must not fail. `Mandate`
    maps to an AP2 open Payment Mandate, and category rules to Issuing spend controls.

Likely extras:

- **What was the hardest bug?** The race and the crash window in section 5. Say that Claude found
  and fixed them, then explain them well.
- **What would you fix first?** One write lock for everybody. Then a stored balance snapshot:
  SQLite now adds up the wallet's postings, but still all of them, on each payment.
- **Has it run against Stripe?** Not until M5 is done. Say so.

---

## 7. Exercises

Work on a throwaway branch: `git switch -c practice`. Replace the body with
`raise NotImplementedError`, close the original and write it from memory until the tests pass.

| # | Function | Tests | Level |
| --- | --- | --- | --- |
| 1 | `net_by_direction`, `validate_entry`, `signed_amount` | `uv run pytest tests/core/test_ledger.py -q` | easy |
| 2 | `Ledger.post`, `Ledger.balance`, `reversal_of` | same | easy |
| 3 | `canonical_bytes`, `verify_chain` | `uv run pytest tests/core/test_audit.py -q` | medium |
| 4 | `spent_in_window` | `uv run pytest tests/core/test_policy.py -q -k window` | easy |
| 5 | `within_active_hours` | `uv run pytest tests/core/test_policy.py -q -k active_hours` | medium |
| 6 | `evaluate` | `uv run pytest tests/core/test_policy.py -q` | medium |
| 7 | `begin` | `uv run pytest tests/core/test_idempotency.py -q` | hard |

Break it on purpose. Predict which tests fail, then run them:

1. In `spent_in_window`, change `<` to `<=` on the left.
2. In `begin`, replace `replace_if_unchanged` with a plain delete and insert.
3. In `db.session_scope`, change `if not read_only:` to `if False:` and run
   `uv run pytest tests/integration/test_concurrency.py`.
4. In `_finish_hold`, use `new_id("x")` as the provider key and run
   `uv run pytest tests/integration/test_crash_recovery.py`.

On paper:

1. Top up 5000, authorise 2000, void it, authorise 1200, capture 1000. Give every posting and the
   final balances. (Wallet 4000, holds 0, payable 1000, clearing 5000.)
2. Cap 5000 per 7 days. Spends: Monday 2000, Wednesday 2000, both at 12:00. What is the most you
   can spend on Friday? When does it next go up? (1000; the next Monday at 12:00 exactly.)
3. Edit event 4 of 10 and recompute its hash. What does `verify_chain` report? And if you
   recompute 4 to 9 (counting from 0)? (5; nothing, it passes.)

---

## 8. CV line

The numbers come from the README's results table. Use it once you can defend every word, and
do not say you wrote the core unaided unless you have re-implemented it.

> Spending-permissions API for AI agents (Python, FastAPI, SQLite): deny-by-default mandate
> engine with rolling limits and human approval, append-only double-entry ledger, idempotency
> keys and a SHA-256 hash-chained audit log; 201 test functions including Hypothesis
> properties, parallel-overspend and crash-recovery tests; demo blocks 5/5 out-of-policy
> purchases including a prompt-injection attack; 28 ms p50 per authorisation (local, fake
> provider). Built with Claude Code.

Add "Stripe test mode" only after M5 is done.
