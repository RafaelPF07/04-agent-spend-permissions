"""Services wire the core modules to the database and the payment provider. PLUMBING.

Nothing in here decides policy, balances, idempotency outcomes or hash validity; those
calls go to ``agentspend.core``. If you find business rules creeping in here, move them
into core and tell Rafael.
"""
