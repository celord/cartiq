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

## 4. MCP is read-only

The MCP service runs read-only transactions. It cannot modify data.

- All MCP endpoints use read-only transactions
- `run_sql` enforces the `cartiq_sql_reader` role
- No INSERT/UPDATE/DELETE allowed via MCP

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
