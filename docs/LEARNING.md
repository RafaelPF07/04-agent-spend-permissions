# Learning

All URLs returned HTTP 200 when checked on 2026-10-21 (two github.com URLs returned 403 to curl and are marked).

## Reading list

Accounting and ledgers
- Martin Fowler, Accounting Narrative (accounting patterns overview): https://martinfowler.com/eaaDev/AccountingNarrative.html
- Modern Treasury, Accounting for Developers Part I (double entry, accounts, entries): https://www.moderntreasury.com/journal/accounting-for-developers-part-i
- TigerBeetle docs, data modeling (debits, credits, accounts as a database design): https://docs.tigerbeetle.com/coding/data-modeling/

Idempotency and payments reliability
- Stripe, Idempotent requests (API reference): https://docs.stripe.com/api/idempotent_requests
- Stripe blog, Designing robust and predictable APIs with idempotency: https://stripe.com/blog/idempotency
- Brandur Leach, Implementing Stripe-like idempotency keys in Postgres: https://brandur.org/idempotency-keys
- IETF draft, The Idempotency-Key HTTP header field: https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/

Stripe test mode, holds and webhooks
- Place a hold on a payment method (manual capture): https://docs.stripe.com/payments/capture-later
- PaymentIntent lifecycle: https://docs.stripe.com/payments/paymentintents/lifecycle
- Webhooks and signature verification: https://docs.stripe.com/webhooks
- Testing (test cards and PaymentMethods): https://docs.stripe.com/testing
- API keys: https://docs.stripe.com/keys
- Issuing for agents: https://docs.stripe.com/issuing/agents
- Issuing real-time authorisations: https://docs.stripe.com/issuing/controls/real-time-authorizations

Tamper-evident logs
- Russ Cox, Transparent Logs for Skeptical Clients: https://research.swtch.com/tlog
- RFC 6962, Certificate Transparency: https://www.rfc-editor.org/rfc/rfc6962
- Crosby and Wallach, Efficient Data Structures for Tamper-Evident Logging (USENIX Security 2009): https://www.usenix.org/legacy/event/sec09/tech/full_papers/crosby.pdf

Agent payments and security
- Google AP2: https://ap2-protocol.org/ and https://github.com/google-agentic-commerce/AP2 (github returned 403 to curl; open in a browser)
- Agentic Commerce Protocol: https://www.agenticcommerce.dev/ and https://docs.stripe.com/agentic-commerce
- Stripe and OpenAI announcement: https://stripe.com/newsroom/news/stripe-openai-instant-checkout
- Visa Intelligent Commerce announcement: https://www.businesswire.com/news/home/20250430580204/en
- Mastercard Agent Pay announcement: https://www.mastercard.com/global/en/news-and-trends/press/2025/april/mastercard-unveils-agent-pay-pioneering-agentic-payments-technology-to-power-commerce-in-the-age-of-ai.html
- Simon Willison, Prompt injection attacks against GPT-3: https://simonwillison.net/2022/Sep/12/prompt-injection/
- OWASP Top 10 for LLM applications: https://genai.owasp.org/llm-top-10/
- FCA, Strong customer authentication: https://www.fca.org.uk/firms/strong-customer-authentication
- KPMG Pulse of Fintech H1 2026 (press summary): https://fintechnews.ch/fintech/top-fintech-predictions-for-h2-2026-kpmg/85245/

Tooling docs
- FastAPI: https://fastapi.tiangolo.com/
- SQLAlchemy 2.0: https://docs.sqlalchemy.org/en/20/
- Hypothesis: https://hypothesis.readthedocs.io/en/latest/

BCG Global Fintech Report 2026 and Bain Technology Report 2026 were not located in this scaffold session. Find them and quote one line each.

## Concepts to be able to explain

- [ ] Why money is integer minor units; what goes wrong with floats
- [ ] Debit and credit; normal balances; why debiting a liability reduces it
- [ ] The accounting equation and why a trial balance sums to zero
- [ ] Reversing entries instead of edits
- [ ] Authorisation, capture, partial capture, void, expiry
- [ ] Issuing vs acquiring; what an MCC is and who sets it
- [ ] Idempotency keys: replay, conflict, in-progress, retention
- [ ] Why the claim is committed before the work
- [ ] Webhook signature: HMAC over `t.body`, tolerance, raw body, dedupe by event id
- [ ] Hash chain: what it detects, what it cannot, how to anchor it
- [ ] SCA/PSD2 basics and why agents lean on merchant-initiated or tokenised flows
- [ ] Deny by default and fixed evaluation order
- [ ] Rolling window semantics and why holds count
- [ ] The threat model table and which control answers which threat
- [ ] How this maps to AP2 mandates, Stripe Issuing spend controls, Visa and Mastercard tokens
