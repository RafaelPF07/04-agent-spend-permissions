"""CORE modules. Rafael writes the logic in here; Claude explains, reviews and tests.

- policy.py      mandate rule language, evaluation order, deny-by-default, rolling limits
- ledger.py      double-entry invariants, append-only journal, balance derivation
- idempotency.py idempotency-key semantics (fingerprint, replay, conflict, in-progress)
- audit.py       hash-chained audit log: append and verify

The dataclasses and signatures are a starting point. Rafael may change them; if he
does, update the tests and the services that call them in the same commit.
"""
