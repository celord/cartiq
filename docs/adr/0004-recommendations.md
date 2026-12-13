# 4. Recommendations: a daily catalog price refresh with on-demand hints, deals and shopping suggestions

Date: 2026-12-11
Status: Accepted
Decided in: map [#48](https://github.com/celord/cartiq/issues/48) (Phase 4)

## Context

Phase 4 adds recommendations. The worker's catalog adapters fetch `catalog_product.latest_price`
only on first lookup, and it is never refreshed; there is no price history. `compare_prices`
(#42) compares paid prices only, because cached prices were stale (#38 decision 5). The
Telegram bot is purely reactive. Store endpoints are undocumented and rate-limited.

## Decision

Build order: (1) price refresh, (2) cheaper-at-the-other-Store hints, (3) deals view,
(4) shopping-list suggestions.

### Price refresh (worker job)

- **Scope:** Catalog Products matched (code, LLM or pin) to a line bought in the last 12
  months, plus the other members of each one's Canonical Product. Ignored lines and credit-note
  lines don't count.
- **Cadence:** daily at a jittered time around 03:00 Costa Rica time, through the existing
  `RateLimiter` (1 request per second).
- **Storage:** an append-only `catalog_price(catalog_product_id, price, currency, observed_at)`
  gets a row only when the price changes. `latest_price` stays as a cache of the newest price,
  and a last-checked timestamp records freshness.
- **Failures:** a product the Store no longer lists keeps its last price, is marked unavailable,
  and is re-checked weekly instead of daily; hints and deals skip it. A temporary outage
  (timeout, 429, 5xx) stops that Store's run and leaves prices unchanged, so the next night
  retries. Every request to one Store failing 3 nights in a row is flagged as Store breakage in
  `/estado`.

### Hints

`compare_prices` gains a per-Store `current_price` (with the date it was checked) and a
per-group `cheaper_at` when another Store's current price is at least 5% lower per kg, L or
unit. This amends #38 decision 5 ("paid-only"): refreshed prices are now trustworthy enough to
show, labelled with their date.

Implemented in #50: a price counts only if checked within 3 days and not Unavailable; the
baseline is the Store the owner last bought at, and the comparison logic is the pure
`cartiq.prices.cheaper_at`, reused by `price_drops` and `shopping_suggestions`.

### Deals (on demand only, no pushes)

- A product the user buys is a deal when its current catalog price is at least 10% below the
  previous recorded price (however old) when that change was observed in the last 60 days, **or** below the lowest unit price the user paid
  in 12 months.
- Prices are compared per kg, L or unit when sizes parse, in the same currency only, using only
  prices checked in the last 3 days.
- Read-only MCP tool `price_drops` plus a `/ofertas` command (a fixed prompt through the normal
  loop). The system prompt mentions the tool.
- **No proactive notifications**: no outbox, and no worker-to-Telegram path.

### Shopping-list suggestions

- For each product group bought at least 3 times in 12 months, take the median number of days
  between purchases. The product is due once the days since its last purchase reach 90% of that
  median.
- Read-only MCP tool `shopping_suggestions` plus a `/lista` command. Each due product shows its
  typical quantity, the days since last purchase and the cheapest Store from the hint logic.
  No persisted list.
- Ignored lines and fully credited lines don't count.

### Throughout

Owner-scoped queries, money as decimal strings, the `COSTA_RICA` constant, and thresholds (5%,
10%, 60 days, 3 days, 12 months, 3 purchases, 90%) as named constants in code rather than
configuration. README and glossary are updated with each build.

## Consequences

- The worker makes daily outbound requests to both Stores. Breakage becomes visible in
  `/estado` rather than silent.
- Without pushes, deals are only seen when asked for. Revisit with an outbox design if that
  proves too passive.
- `catalog_price` is catalog data with no owner, like `catalog_product`. Its reads are
  owner-scoped through the purchases they join.
