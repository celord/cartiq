# Glossary

**Invoice** — A Costa Rican electronic receipt (*Factura Electrónica* or *Tiquete Electrónico*) received by email from a Store, recording one purchase.

**Invoice Line** — One purchased item on an Invoice, with its often cryptic description, the Store's commercial code, quantity and price.

**Pinned** — An Invoice Line whose Product Match the user fixed in the Chat (`method = 'manual'`); the matchers never replace it, and it survives re-ingestion until unpinned.

**Ignored** — An Invoice Line the user excluded in the Chat from spending totals and matching; it stays searchable and survives re-ingestion until unignored.

**Nota de Crédito** — A Hacienda electronic credit note (*Nota de Crédito Electrónica*) a Store issues for a refund or return; it references the Invoice(s) it adjusts and reduces spending through Credit allocation. It is never a purchase.

**Credit allocation** — Assigning a Nota de Crédito's lines to the Invoice Lines they credit (same CABYS plus commercial code or item number, ties filled in line order), capped at each line's total and the Invoice's total; recomputed on every ingest.

**Unallocated credit** — The part of a Nota de Crédito that matches no Invoice Line; it reduces the Invoice's total, Store and month, and shows as "Crédito sin asignar" by category or product.

**Store** — A retailer that issues Invoices (v1: Walmart Costa Rica, PriceSmart Costa Rica).

**Catalog Product** — A product as the Store's own website describes it, with a readable name.

**Canonical Product** — One real-world product as sold by several Stores; groups at most one Catalog Product per Store, so purchases of the same item at Walmart and PriceSmart count together.

**Product Match** — The link between an Invoice Line and the Catalog Product it refers to, found either by the line's commercial code (`method = 'code'`) or, as a fallback, by an LLM choosing among the nearest cached Catalog Products of the same Store (`method = 'llm'`), or set by the user in the Chat (`method = 'manual'`, see Pinned).

**Product Matcher** — The component that finds Product Matches by querying a Store's website through its undocumented internal endpoints (e.g. Walmart CR's GraphQL).

**Chat** — The conversational interface where the user asks questions about their purchases (v1: Telegram).

**CABYS Category** — Hacienda's official classification of goods and services; every Invoice Line carries one, so purchases can be grouped by category even without a Product Match.

**Store breakage** — A Store whose every price-refresh request failed on 3 consecutive nights; flagged in `/estado` until a request to it succeeds.

**Unavailable** — A Catalog Product its Store no longer lists; it keeps its last price and is re-checked weekly instead of daily.

**Price history** — The `catalog_price` rows of a Catalog Product, one per observed price change; append-only by convention. The product's `latest_price` caches the newest price and `fetched_at` records the last successful price observation.

**Current price** — A Catalog Product's refreshed `latest_price`, shown by `compare_prices` with the date it was checked; omitted when the product is Unavailable or the price is more than 3 days old.

**Guess** — A `similar_elsewhere` entry of a `compare_prices` group with `cross_store` false: a Catalog Product at another Store whose embedding is at least 0.70 similar, marked `guess: true`. Possibly equivalent, never the same product; never feeds Cheaper-at hints, `price_drops` or `shopping_suggestions` (ADR-0005).

**Cheaper-at hint** — The `cheaper_at` field of a `compare_prices` group: another Store whose Current price per kg, L or unit (same currency) is at least 5% below that of the Store the owner last bought at.

**Price drop** — A product the owner buys (`price_drops`) whose Current price, in the same currency and per kg, L or unit, is at least 10% below its previous recorded price, when that change was observed in the last 60 days (`price_drop`) or below the lowest unit price paid in the last 12 months (`below_lowest_paid`). Shown on demand by `/ofertas`; never pushed.

**Shopping suggestion** — A product group (`shopping_suggestions`) bought on at least 3 distinct days in the last 12 months whose days since the last purchase have reached 90% of the median gap between purchase days. Shows the typical (median per purchase day) quantity and the cheapest Store (the Cheaper-at hint, or the last-bought Store when it is already cheapest); shown on demand by `/lista`, never stored.
