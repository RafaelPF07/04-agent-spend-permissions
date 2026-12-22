Review the core code Rafael changed (use `git diff` and the files under src/agentspend/core/). Do NOT rewrite it.

Check against the domain primer in CLAUDE.md: integer money only, currency checked, aware UTC datetimes, evaluation order matches the docstring, no mutation of history, constant-time hash comparison. Run `uv run pytest tests/core -q`. Report bugs with file and line, ranked by severity, then one question per bug that leads him to the fix.
