# Work log

Template (copy per session; Claude Code appends via /log):

## YYYY-MM-DD, N minutes
- Built:
- Tests added or un-xfailed:
- Bugs found:
- Decisions (see DECISIONS.md):
- Next session:

---

## 2026-10-21, scaffold
- Built: full plumbing (money, db, schemas, auth, Stripe wrapper + fake, webhooks, services, API, dashboard, demo agent, CLI); core modules stubbed with tests.
- Verified against throwaway reference core implementations (not committed): all tests passed, live demo 12/12.
- Next session: M0, then M1 (ledger).

## 2026-12-22, written by Claude (Rafael chose "write it all, plus study notes")
- Built: all four core modules (M1 to M4), hardening (M6), README and study notes. Rafael wrote none of this code.
- Tests: every xfail removed. Added race, crash, tampered-copy, HTTP load, velocity and wallet tests. Results are in the README.
- Demo: 12/12 against the fake provider on 127.0.0.1; dashboard connect, void, approve, freeze, kill switch and verify all worked in a browser.
- Bugs found in the scaffold's services:
  - parallel purchases and approvals could pass the cap; parallel captures posted the ledger several times (D11)
  - a retry after a crash changed the provider request under the same key (D12)
  - old pending requests bypassed the weekly cap when approved late (D9)
  - webhook events were lost if the process died between the dedupe row and the work
  - active hours never worked on Windows: no time zone data (D10)
  - a second currency would have broken the ledger for good (D16)
- Decisions: D6 to D16. D6 and D14 need Rafael's view.
- Not done: M5 (no Stripe key), screen recording. CLAUDE.md was not edited and is out of date on the payment flow.
- Next session: Rafael reads STUDY_NOTES section 1 and does exercises 1 and 2.
