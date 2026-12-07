# Glossary

**Invoice** — A Costa Rican electronic receipt (*Factura Electrónica* or *Tiquete Electrónico*) received by email from a Store, recording one purchase.

**Invoice Line** — One purchased item on an Invoice, with its often cryptic description, the Store's commercial code, quantity and price.

**Pinned** — An Invoice Line whose Product Match the user fixed in the Chat (`method = 'manual'`); the matchers never replace it, and it survives re-ingestion until unpinned.

**Ignored** — An Invoice Line the user excluded in the Chat from spending totals and matching; it stays searchable and survives re-ingestion until unignored.

**Store** — A retailer that issues Invoices (v1: Walmart Costa Rica, PriceSmart Costa Rica).

**Catalog Product** — A product as the Store's own website describes it, with a readable name.

**Canonical Product** — One real-world product as sold by several Stores; groups at most one Catalog Product per Store, so purchases of the same item at Walmart and PriceSmart count together.

**Product Match** — The link between an Invoice Line and the Catalog Product it refers to, found either by the line's commercial code (`method = 'code'`) or, as a fallback, by an LLM choosing among the nearest cached Catalog Products of the same Store (`method = 'llm'`), or set by the user in the Chat (`method = 'manual'`, see Pinned).

**Product Matcher** — The component that finds Product Matches by querying a Store's website through its undocumented internal endpoints (e.g. Walmart CR's GraphQL).

**Chat** — The conversational interface where the user asks questions about their purchases (v1: Telegram).

**CABYS Category** — Hacienda's official classification of goods and services; every Invoice Line carries one, so purchases can be grouped by category even without a Product Match.
