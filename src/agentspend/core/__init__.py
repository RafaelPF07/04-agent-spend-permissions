"""CORE modules: every decision about money is made in here, by pure functions.

- policy.py      mandate rule language, evaluation order, deny-by-default, rolling limits
- ledger.py      double-entry invariants, append-only journal, balance derivation
- idempotency.py idempotency-key semantics (fingerprint, replay, conflict, in-progress)
- audit.py       hash-chained audit log: append and verify

Written by Claude at Rafael's request (docs/DECISIONS.md, D7). docs/STUDY_NOTES.md
explains each function and lists the ones worth re-implementing from memory.
"""
