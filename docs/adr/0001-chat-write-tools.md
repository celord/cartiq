# 1. Chat write tools: pin a Product Match, ignore an Invoice Line

Date: 2026-12-06
Status: Accepted
Decided in: [#36](https://github.com/celord/cartiq/issues/36) (child of map [#35](https://github.com/celord/cartiq/issues/35))

## Context

Phase 3 brings write tools to the Chat: *fix a Product Match* and *ignore an Invoice Line*.
Today the MCP surface is read-only by construction (read-only transactions, `cartiq_sql_reader`
role, no INSERT/UPDATE/DELETE), `product_match` holds exactly one row per Invoice Line
(`PRIMARY KEY (invoice_id, line_number)`), no audit/history mechanism exists, and the Telegram
bot has no confirmation UX (no inline keyboards; `allowed_updates` excludes `callback_query`).

This decision deliberately breaks the "MCP is read-only" invariant (coding standard #4). Writes
must stay owner-scoped, reversible where possible, and audited.

## Decision

### Considered options for "fix a Product Match"

Issue #36 offered three: **pin** (chosen), **replace** (overwrite the match, but re-running
matching could overwrite it again), and **rerun** (a pin is only a hint; a full re-match can
replace it). Pin won: least surprising ("I said this is X, the system says X until I say
otherwise"), naturally idempotent, and it gives un-pin a clean inverse.

### Tool surface

An Invoice Line is identified by the invoice's `clave` + `line_number` — stable across
re-ingestion, unlike database ids.

| Tool | Effect |
|---|---|
| `pin_product_match(invoice_clave, line_number, catalog_product)` | Sets the Invoice Line's Product Match to an **existing** Catalog Product with `method = 'manual'`. The line keeps its match row, so the weekly code matcher (which fills only unmatched lines) never overwrites it; the LLM fallback must skip `method='manual'` rows. |
| `unpin_product_match(invoice_clave, line_number)` | Removes the pin; the line becomes matchable and is re-matched by the worker's next match run (code matcher, then LLM fallback if needed). *Amended in #39: the MCP server holds no catalog clients, so the 30-minute worker job re-matches the line, not the tool call itself.* |
| `ignore_invoice_line(invoice_clave, line_number)` | Excludes the Invoice Line from spending totals and CABYS grouping. The line stays in search results; the code matcher and LLM fallback skip it (including the weekly retry). |
| `unignore_invoice_line(invoice_clave, line_number)` | Restores the line to totals, grouping, and matching. |
| `list_changes(...)` | Queryable append-only audit history (old → new values). |
| `list_ignored` / `list_pinned` views | Discoverability without remembering line identities. |

Scope rules:

- All writes are **owner-scoped** (standard #1 applies to writes) and **idempotent**.
- **Per-line only** — no bulk operations by description in v1.
- Pinning requires an **existing Catalog Product**; `create_catalog_product` is a flagged
  fast-follow with its own decisions (dedupe against near-identical entries, owner scoping of
  catalog items).

### Confirmation and idempotency

- **Confirm-first** for every write, including inverses: the bot shows what will change and the
  write lands only on confirmation (Telegram inline keyboard; `callback_query` must be added to
  `allowed_updates`).
- **Single-use confirmation tokens**: a double-tap or a retried callback lands the write exactly
  once ("already done" on the second tap).
- **Retry after timeout is safe by construction**: every write is idempotent, so a retried
  request either finds the token already consumed ("already done") or re-applies identical state.
- **No expiry** in v1: single user, owner-scoped, idempotent writes make a stale confirm
  harmless. Add expiry if Telegram retries ever bite.

### Audit trail

- **Append-only change log** recording every write-tool operation with old → new values, written
  **in the same transaction** as the mutation.
- System-initiated changes (e.g. the automatic re-match after un-pin) are **not** logged: they
  are reproducible and visible via the match's `method` field.
- History is queryable from the Chat (`list_changes`).
- The log is written only by the write tools (server-side) and readable only by the owner;
  entries are append-only — nothing edits or deletes them, and no one but a future write tool
  can change what a later write records.

### Visibility

- Pinned and ignored lines carry **visible markers** (e.g. 📌 / 🚫) in everyday views — search
  results, invoice details — not only in `list_changes`.

### Re-ingestion

Invoice re-ingestion (`pipeline.ingest()` deletes and reinserts Invoice Lines, cascading away
`product_match`) must **not** destroy user overrides. Pins and ignores survive re-ingestion:
override state lives in storage keyed by `invoice.clave` + line number that `ingest()` does not
wipe, or is re-applied after re-ingest.

### Replacement for coding standard #4 ("MCP is read-only")

To be applied to `docs/agents/coding-standards.md` **in the same commit that ships the write
tools** (the standard must not describe capabilities the code lacks). New text:
**"MCP reads are read-only; MCP writes are narrow and audited"**:

1. Read paths stay untouched: `run_sql`, `sql_security.py`, and the `cartiq_sql_reader` role keep
   enforcing read-only transactions. No generic SQL write path, ever.
2. Writes only through the named write tools above — never free-form SQL UPDATE/INSERT/DELETE.
3. Every write tool is owner-scoped and idempotent.
4. Every write lands with a change-log entry in the same transaction.
5. Chat-initiated writes are confirm-first with single-use tokens.
6. New write tools require a recorded decision (ticket), not ad-hoc addition.

Standard #6 (README updated with behavior changes) applies to the launch commit.

## Consequences

- Ignored-line filtering must be applied at all six read-query sites (`find_purchases` has two),
  and `run_sql` cannot be filtered centrally — the reader role would still see ignored rows, so
  an RLS policy or view decision is needed for `run_sql` parity.
- `product_match.lookup_key` is `NOT NULL`; manual matches need a sentinel key value.
- A new `method = 'manual'` value joins `'code'` and `'llm'`; the code matcher's
  `ON CONFLICT DO NOTHING` already protects pinned rows from overwrite.
- The bot's system prompt names only `semantic_search` and `search_purchases`; it must mention
  the write tools (or the model won't reach for them), and `HELP_MESSAGE` needs updating.
- Nota de Crédito handling (sibling Phase 3 item) and Invoice Line ignore are two answers to
  "net spend per line" — the credit-notes ticket should align with this design.
- Coding standard #1's text references a `cartiq_users.owner` column that does not exist
  (owner is a text value on `invoice`, closed over in `create_app`); stale doc, separate cleanup.
- Discord/Slack front-ends (thin MCP clients) are unblocked by this decision.
- Decided in [#38](https://github.com/celord/cartiq/issues/38) (built in #43): the four write tools gain a `preview: true` mode that writes nothing (and logs nothing) and returns readable old → new text for the confirmation message. It is a read-only mode of existing tools, not a new write tool, so standard #4.6 does not apply.