# Coding Standards for Code Review

These standards define key system invariants that reviewers must verify.

## 1. Every query is scoped by owner

All database queries must be scoped to the authenticated owner via row-level security. Never return data from other owners.

- MCP queries use owner-scoped SQL with `cartiq_users.owner = <auth_owner>`
- CLI commands require `--owner` flag or config `owner` value
- Bot commands scope queries to the bot's configured owner

## 2. Money is numeric, returned as decimal strings

All monetary values are stored as `DECIMAL` in the database, never as floats.

- Return money as strings to preserve precision
- Never format money in SQL queries (don't use `format()` or string interpolation in WHERE clauses)
- Preserve exact decimal values in API responses

## 3. One COSTA_RICA timezone constant

Use `src/cartiq/timezone.py`'s `COSTA_RICA` constant for all timezone conversions.

```python
from cartiq.timezone import COSTA_RICA

# Correct
datetime.fromisoformat(text).astimezone(COSTA_RICA)
```

Never hardcode `America/Costa_Rica` or other timezone strings.

## 4. MCP reads are read-only; MCP writes are narrow and audited

Decided in ADR-0001 (`docs/adr/0001-chat-write-tools.md`).

1. Read paths stay untouched: `run_sql`, `sql_security.py`, and the `cartiq_sql_reader` role keep enforcing read-only transactions. No generic SQL write path, ever.
2. Writes only through the named write tools (`pin_product_match`, `unpin_product_match`, `ignore_invoice_line`, `unignore_invoice_line`). Never free-form SQL UPDATE/INSERT/DELETE.
3. Every write tool is owner-scoped and idempotent.
4. Every write lands with a `change_log` entry in the same transaction.
5. Chat-initiated writes are confirm-first with single-use tokens.
6. New write tools require a recorded decision (ticket), not ad-hoc addition.

## 5. No caller data formatted into SQL

Never format user input into SQL queries.

- Use parameterized queries exclusively
- Never use f-strings, `.format()`, or string interpolation in SQL
- The `sql_security.py` module validates and sanitizes all SQL input

## 6. README updated with behavior changes

When adding new behavior documented in the README, update the README in the same commit.

- Behavior → README update must be atomic
- Document all CLI commands, config options, and workflows
- Keep the README as the single source of truth for operational docs
