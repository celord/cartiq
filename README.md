# cartiq

## Local development

Install [uv](https://docs.astral.sh/uv/) and Docker with the Compose plugin.
Start PostgreSQL with `docker compose up -d`. It runs the `pgvector/pgvector:pg16-trixie`
image (PostgreSQL 16 with the `vector` extension; an existing `postgres:16`
volume works unchanged). The development database is
available at `postgresql://cartiq:cartiq@localhost:5432/cartiq`; its credentials
are for local development only. Data persists in a Docker volume.

Run the integration tests with `uv run pytest`. They start an isolated real
PostgreSQL container using testcontainers, so Docker must be running. The
Gmail API is faked in tests; no credentials are needed. Test XML under
`tests/fixtures/` is synthetic; `samples/` is private and ignored. An opt-in
test (`tests/test_real_samples.py`) parses all XMLs under `samples/` and fails
on any exception to catch regressions in the parser.

For a local, one-message ingestion pass without Gmail, run:

```sh
uv run cartiq ingest --database-url postgresql://cartiq:cartiq@localhost:5432/cartiq \
  --owner local --xml tests/fixtures/walmart-factura.xml --message-id synthetic-1
```

`DATABASE_URL` can be used instead of `--database-url`. The command applies
the SQL migrations before ingesting. This development mode uses an in-memory
mailbox: labels are not persisted to Gmail, and the message ID must be
supplied by the caller.

## Gmail setup

cartiq reads Invoice emails from one Gmail label per Store, as ynab_updater
does, and labels each message `cartiq/processed` after ingesting it. Messages
labelled `cartiq/processed` or `cartiq/error` are skipped. Setup is a one-time,
manual process.

1. **Google Cloud project**: in the [Google Cloud console](https://console.cloud.google.com/),
   create a project and enable the **Gmail API** for it.
2. **OAuth consent screen**: configure it as *External*, add your own Gmail
   account as a test user, and allow the scope
   `https://www.googleapis.com/auth/gmail.modify` (read messages and change
   labels; cartiq never sends or deletes mail).
3. **Credentials**: create an OAuth client ID of type *Desktop app*, download
   the JSON file, and save it as `~/.config/cartiq/credentials.json`.
4. **Config file**: create `~/.config/cartiq/config.toml`:

   ```toml
   owner = "your-name"
   store_labels = ["facturas/walmart", "facturas/pricesmart"]

   [gmail]
   credentials_file = "credentials.json"   # relative to this directory
   token_file = "token.json"               # written on first run
   # scopes = [...]                        # optional; defaults to gmail.modify
   ```

5. **Permissions**: keep the secrets out of the repo and unreadable by others:

   ```sh
   chmod 700 ~/.config/cartiq
   chmod 600 ~/.config/cartiq/credentials.json
   ```

6. **Gmail labels**: create one label per Store (e.g. `facturas/walmart`,
   `facturas/pricesmart`) and, as in ynab_updater, a Gmail filter that applies
   the label to incoming invoice emails. The names must match `store_labels`.
   The `cartiq/processed` and `cartiq/error` labels are created automatically
   on the first run.

7. **First run**:

   ```sh
   uv run cartiq ingest --database-url postgresql://cartiq:cartiq@localhost:5432/cartiq
   ```

   The first run opens a browser window for the OAuth consent and saves
   `~/.config/cartiq/token.json` (chmod 600); later runs reuse and refresh it
   without a browser. It applies the SQL migrations, then **backfills every
   message already under the Store labels** — the full purchase history is
   ingested on day one. Subsequent runs only pick up messages that carry
   neither `cartiq/processed` nor `cartiq/error`; removing a label makes a
   message eligible again.

Notes:

- `--owner` overrides the config `owner` for one run; the config value is the
  default.
- The config directory can be moved with `--config-dir` or the
  `CARTIQ_CONFIG_DIR` environment variable (useful for containers, which
  mount `~/.config/cartiq/` in).
- Never commit anything from `~/.config/cartiq/`; it lives outside the
  repository on purpose.

## Product Matcher

Run the Product Matcher (Walmart and PriceSmart) separately after ingestion:

```sh
uv run cartiq match --database-url postgresql://cartiq:cartiq@localhost:5432/cartiq
```

The matcher reuses cached products and leaves missing products and site errors
unmatched. Missing products are retried after one week; site errors are retried
on the next pass. Requests to the store
sites are spaced approximately one second apart. Walmart lines are resolved
by EAN through the VTEX catalog; PriceSmart lines by item number (Bloomreach
`pid`) through `getProductsByKeyword`.

### Text/LLM fallback

Lines the code matcher could not match (or that carry no usable code) get a
second chance in the worker's match job. The line description is embedded and
compared against the cached, embedded Catalog Products of the same Store; when
the nearest has cosine similarity of at least 0.55, the LLM is shown the line,
its CABYS Category, quantity and unit price, up to 10 other descriptions from
the same Invoice and the 5 nearest candidates, and must answer with one of
their ids and a confidence. Only an answer with confidence of at least 0.85 is
stored, as a Product Match with `method = 'llm'`; anything else leaves the line
unmatched. The Store sites are never searched: coverage grows as code matches
cache more products. Only the worker owner's lines are considered. Each
decided line, and each line the LLM endpoint rejects (a 4xx other than 429), is
retried after one week (`invoice_line.fallback_attempted_at`). An embedding or
LLM outage (a transport error, 429 or 5xx, or a wrong number of embeddings)
stops the pass at the first failure and leaves the remaining lines to be
retried on the next pass. Configure it in `config.toml`:

```toml
[llm]
matcher_model = "qwen/qwen3.8-27b"  # default; uses the same base_url and key_file

[matcher]
fallback_limit = 50  # Invoice Lines per pass, default 50
```

At most one LLM call is made per line, about one second apart.

## Worker

After completing Gmail setup and the first OAuth run on the host, start the
worker with `docker compose --profile worker up --build -d`. It applies
migrations at startup, ingests and matches every 30 minutes, retries unmatched
products weekly, and checks CABYS monthly or after ingestion finds an unknown
code. Failures are logged and retried on a subsequent run; inspect them with
`docker compose logs worker`. The worker mounts the config directory writable
because Gmail tokens are refreshed there. Secret paths must be accessible
inside that mount. Without a `[gmail]` section, matching and CABYS checks still
run, but ingestion is disabled. After each match pass the worker embeds new
Catalog Products (see [Semantic search storage](#semantic-search-storage)); an
embedding outage is logged and retried on the next pass. Without the `[llm]`
key file the worker logs warnings that embedding and the LLM fallback matcher
are disabled. Embedding runs before the fallback so newly cached products are
already candidates. After embedding, the worker runs the
[text/LLM fallback](#textllm-fallback) for unmatched lines; it needs the same
`[llm]` key file and never fails the match job.
Finally it groups Catalog Products across Stores into Canonical Products (see
[Cross-store grouping](#cross-store-grouping)); a grouping failure is logged
and retried on the next pass.

### Daily price refresh

Every day at a random time between 03:00 and 03:30 Costa Rica time the worker
re-checks the prices of the Catalog Products matched to the configured owner's
Invoice Lines bought in the last 12 months (any match method; Ignored lines
and Notas de Crédito don't count), plus the other Stores' members of each
one's Canonical Product. Each product costs one outbound request to its Store
(Walmart's VTEX search or PriceSmart's Bloomreach endpoint) through the shared
1-request-per-second throttle. A changed price appends a row to
`catalog_price` (price history, CRC; seeded at migration from the cached
prices; append-only by convention, nothing in the database enforces it) and
updates the `latest_price` cache; every reached product gets a new
`price_checked_at`. `catalog_product.fetched_at` now means the last successful
price observation: the refresh overwrites it whenever the Store returns the
product. A product the Store no longer lists keeps its last price,
gets `unavailable_since`, and is re-checked weekly instead of daily until it
reappears. A transport or HTTP error (timeout, 429, 5xx, connection failure)
is an outage: that Store's run stops for the night with its remaining prices
unchanged, and the next night retries. Any other lookup error (a malformed
product record) is logged with the Catalog Product id and that product is
skipped, unchanged, while the run continues; it never counts toward breakage.
A Store with no catalog adapter configured is logged and skipped. When every
request to a Store fails on 3 consecutive Costa Rica nights, `/estado` shows a
`Tiendas:` Store breakage line until a request to that Store succeeds again.

`/estado` also shows `Cobertura entre tiendas baja: N% (x de y) → revisar #53`
when less than `COVERAGE_TARGET` (60%) of the Catalog Products bought in the
last 12 months (Ignored and credit-note lines excluded) have a Canonical Product
with a member at another Store. At or above the target, or with no purchases,
nothing is shown.

## MCP search service

Add the following to the existing `~/.config/cartiq/config.toml` (the top-level
`owner` is the only owner the service can query):

```toml
[mcp]
bearer_token_file = "mcp-token"
```

Generate a long random token into `~/.config/cartiq/mcp-token` and protect it
with `chmod 600`. The path is relative to the config directory, or may be
absolute. The MCP service reads the token from that file, not the environment
or command line. Restart it after changing the file. The config directory is
mounted read-only by Compose; paths inside the config must exist inside that
mount.

Apply migrations first with any ingestion, matching, or CABYS command (for
example, `uv run cartiq match --database-url postgresql://cartiq:cartiq@localhost:5432/cartiq`).
Then start the optional service with `docker compose --profile mcp up --build -d`.
Connect an MCP Streamable HTTP client to `http://localhost:8000/mcp` with
`Authorization: Bearer <token>`; other Compose services can use
`http://mcp:8000/mcp`. The port is bound to localhost. HTTP does not encrypt
the token, so do not expose it to untrusted networks without TLS. The service
does not run migrations. Its read tools use read-only transactions; the four
write tools below are the only way it changes data.

`search_purchases` accepts optional Spanish keyword `query`, inclusive `from`
and `to` dates (`YYYY-MM-DD`, Costa Rica local time), and a case-insensitive
Store name substring. An omitted or empty query lists purchases. Results have
at most 50 lines, with `has_more`, and preserve exact monetary values as
strings alongside each Invoice's currency. Each line carries `product_group`:
the same key for the same item bought at different Stores (a Canonical
Product, `c<id>`), the matched Catalog Product (`p<id>`) when ungrouped, or
`null` for an unmatched line.

`compare_prices` compares what the owner paid for a product across Stores. It
takes a required Spanish keyword `query` (same matching as `search_purchases`)
and an optional Store name substring that only selects which product groups are
found. Each group (`product_group`, `name`) lists, per Store, the `latest` and
`lowest` unit price paid with its `date`, `currency` and, when the Catalog
Product's size parses (`kg`, `g`, `L`, `ml`, units), a `price_per` price per
1 kg, 1 L or unit, computed per line from that line's own Catalog Product size (so one Store may show it while another does not); it is omitted otherwise. A Store with purchases in several currencies gets one entry per currency, never mixed. `cross_store` is true when the
group was bought at more than one Store; an ungrouped product reports
`false` with its single-Store prices, plus `similar_elsewhere` when embeddings find look-alikes (below). `latest` and `lowest` come only from the owner's
Invoice Lines (ignored lines are excluded, pinned lines count with their pinned
product). Each Store entry may also carry `current_price` (`price`, `currency`,
`checked` date, and `price_per` when the size parses): the catalog price kept
fresh by the daily price refresh, so it is a list price, not what was paid. It is
left out when the product is Unavailable or was last checked more than 3 days
ago (`FRESH_PRICE_DAYS`). A Store with only a current price (the owner never
bought the group there) still appears, without `latest`/`lowest`. A group gets
`cheaper_at` (`store`, `price_per`, `currency`, `than_store`, `saving_percent`)
when another Store's current price is at least 5% lower per kg, L or unit
(`CHEAPER_AT_MIN_SAVING`) than that of the Store last bought at; only prices in
the same currency and unit are compared. The logic is the pure
`cartiq.prices.cheaper_at`, reused by later recommendation tools. This amends
#38 decision 5 (paid-only) as decided in ADR-0004. At most 50 groups, with `has_more`.

For a group with `cross_store` false, `compare_prices` also returns
`similar_elsewhere`: semantic guesses (ADR-0005) at Stores the owner has not
bought the group at. Per Store, up to 3 (`GUESS_LIMIT`) nearest Catalog
Products by embedding with similarity of at least 0.70 (`GUESS_MIN_SIMILARITY`);
no CABYS filter, group members skipped. Each guess has `name`, `store`,
`similarity` (decimal string), `guess: true` and, only when fresh and
available, `current_price`. Guesses are computed at query time and never feed
`cheaper_at`, `price_drops` or `shopping_suggestions`; a product without an
embedding has none. The bot calls them "posiblemente equivalente".

`price_drops` (read-only, no arguments) lists products the owner buys whose
current catalog price is a deal. Only a Current price counts (checked within
3 days, `FRESH_PRICE_DAYS`, and not Unavailable), compared in the same currency
and per kg, L or unit when sizes parse. Each drop carries the rules that fired:
`price_drop` (the newest observation, equal to the current price and observed
within the last 60 days, is at least 10% below the one before it, however old:
`PRICE_DROP_MIN_DROP`, `PRICE_DROP_WINDOW_DAYS`) with `previous_price` and
`drop_percent`, and `below_lowest_paid` (below the lowest unit price paid
for the product group in the last 12 months, `RECENT_PURCHASE_DAYS`) with the
`lowest_paid` purchase. It also carries `cheaper_at` when another Store is at
least 5% cheaper (the baseline is the Store last bought at, at its lowest current
per-unit offer). Ignored lines and credit notes never count as purchases.
Results are capped at 50 with `has_more`. Nothing is pushed: the Telegram
`/ofertas` command asks for this view on demand.

`shopping_suggestions` (read-only) lists product groups the owner is due to buy
again. It looks at groups bought on at least 3 distinct Costa Rica days
(`SUGGESTION_MIN_PURCHASES`) in the last 12 months (`RECENT_PURCHASE_DAYS`;
several purchases on one day count once, and Ignored, credit-note and fully
credited lines never count). A group is due once the days since its last
purchase reach 90% (`SUGGESTION_DUE_FRACTION`) of the median gap between its
purchase days. Each suggestion has `typical_quantity` (median of the quantity bought per purchase day),
`days_since_last`, `median_gap_days` and `cheapest_store`: the `cheaper_at`
hint from fresh Current prices, else the last-bought Store with its price per
unit and no saving when it is already cheapest, or `null` without fresh offers. Results are capped at 50 with
`has_more`. No list is stored: the Telegram `/lista` command asks for it on
demand.

`semantic_search` finds purchases by meaning when keywords miss (for example,
`lácteos` finds a matched "Leche entera"). It takes a required `query` and the
same optional `from`, `to` and `store` filters, embeds the query in Python and
ranks owner-scoped purchases by cosine distance to their Catalog Product
embedding (`distance`, a decimal string; smaller is closer). Only lines
matched to an embedded Catalog Product are ranked, so keep using
`search_purchases` for keyword search over every line. Results have at most 50
lines with `has_more`. The service reads the `[llm]` `key_file` (and optional
`base_url`, `embedding_model`) from the read-only config mount; without that
file it logs a warning and `semantic_search` returns an error pointing to
`search_purchases`. The MCP service reads only the embedding fields of
`[llm]`; worker-only fields such as `matcher_model` are ignored. Each call sends the query text to the embedding endpoint.

`spending_summary` groups by `category`, `store`, `month`, or `product` and
accepts the same optional date and Spanish keyword filters. `product` counts
the same item across Stores once, named after its Canonical Product's earliest
Catalog Product (unmatched lines group by their description). Groups are
keyed on identity, not name, so each `product` group also carries a
`product_group` key (`c<id>`, `p<id>` or `l<description>`): two different
products with the same name appear as two groups. `price_history`
searches by a required Spanish keyword and optional Store; when a hit is
matched, it also returns the owner's purchases of the same Canonical Product
at other Stores, so Walmart and PriceSmart prices for one item appear together. `get_invoice` returns the Invoice,
its Gmail link and all of its lines. Each includes a `has_more` flag where
applicable. `run_sql` accepts one SELECT and returns at most 50 rows; decimals
are strings and bytea values are base64. It runs in a read-only transaction
under the `cartiq_sql_reader` role, with owner-scoped row-level security and a
one-second statement timeout. SQL functions and casts are restricted to a
safe built-in allowlist; system schemas, locks, writes and multiple statements
are not supported.

Migration 022 creates the non-login reader role, so its migration user must
have PostgreSQL `CREATEROLE` (or be a superuser) and own the application tables.
It grants the role to the migration user; if MCP connects as a different user,
an administrator must grant that user `cartiq_sql_reader` as well. Never grant
the reader role access to additional sensitive tables, membership in other roles,
or login/superuser/BYPASSRLS privileges.

### Notas de Crédito

Decided in `docs/adr/0003-nota-de-credito.md`. Ingestion stores a
`NotaCreditoElectronica` (v4.3 or v4.4) as an `invoice` row with that
`document_type` and its own lines, plus its `InformacionReferencia` entries in
`credit_reference`. Every ingest run then recomputes **Credit allocation** for
the owner: a reference links on `Numero` alone (the invoice's Clave, then its
consecutivo among the credit note's own Store's invoices, held as ambiguous if
several match; `TipoDoc`/`Codigo`/`Razon` are display-only), and each credit-note
line credits the lines of the linked invoice with the same CABYS plus the same
commercial code or description item number, filling ties in line order up to
each `line_total`. A remainder is an **Unallocated credit** on the invoice;
credits never exceed the invoice total across all credit notes, and the excess
is held. Allocations live in `line_credit` (keyed by Clave and line number, so
re-ingesting either document keeps them). A credit note whose invoice is not
ingested yet, or whose currency differs, is held unlinked (`credit_note`) and
retried on every ingest; `/estado` lists held credit notes (Clave, reason,
amount) and those with excess credit (Clave, excess), up to 10 each.

Effect on the tools: credit-note lines are never purchases and never matched.
`spending_summary` nets credits; Unallocated credits come off the invoice's
Store and month and appear as `Crédito sin asignar` when grouping by category
or product (not when a keyword filter is given). `search_purchases` and
`semantic_search` mark credited lines with ↩️ and add `amount_credited`;
fully credited lines drop out of `price_history` and `compare_prices`.
`get_invoice` adds `amount_credited` per line, `credits` (credit-note Clave,
amount, reason) and `net_total`; a credit note shows its `references`. A credit
on an Ignored line subtracts nothing while the line is ignored and counts again
when it is unignored; an Unallocated credit is likewise inert while every line
of its invoice is Ignored. Credit-note lines cannot be pinned or ignored.

`run_sql` sums are **gross**: the reader role does not see credit-note rows in
`invoice`/`invoice_line`, but it can read `line_credit` (credits on its own
invoices; `invoice_line IS NULL` marks an Unallocated credit), so subtract
those amounts to get net spending.

### Write tools: pin a Product Match, ignore an Invoice Line

Decided in `docs/adr/0001-chat-write-tools.md`. Each write tool identifies an
Invoice Line by `invoice_clave` and `line_number` (both returned by
`search_purchases`, `semantic_search` and `get_invoice`, alongside
`catalog_product_id`), is owner-scoped and idempotent (repeating a call
returns `"changed": false`), and appends an entry to the `change_log` table in
the same transaction. There is no generic SQL write path.

- `pin_product_match(invoice_clave, line_number, catalog_product_id)` sets the
  line's Product Match to an existing Catalog Product with `method = 'manual'`.
  The matchers never replace a pin.
- `unpin_product_match(invoice_clave, line_number)` removes the pin and makes
  the line eligible for matching again; the worker's next `match` run (every 30
  minutes) re-matches it.
- `ignore_invoice_line` / `unignore_invoice_line` exclude a line from (or
  restore it to) `spending_summary` and the matchers. Ignored lines stay in
  search results and `get_invoice`, and `run_sql` does not see them.
- `list_changes(limit)` returns the latest change-log entries; `list_pinned`
  and `list_ignored` list the lines currently overridden.

Every write tool also takes `preview: true`: it validates and locks like the
write but writes nothing and logs nothing, and returns
`{"preview": "Línea 2 «FRUTA FICTICIA»: (sin producto) → 📌 Arroz Tío Pelón", "changed": ...}`.
The bot calls it first and shows that text on the ✅/❌ message; if the preview
fails (for example the line is not found) it sends no buttons and says so.

### Clean-up workflow: `find_cleanup_candidates` and `/revisar`

`find_cleanup_candidates(limit=10, max 50)` is a read-only tool listing the
owner's Invoice Lines worth fixing: unmatched lines first, then `method = 'llm'`
lines, newest first. Pinned and ignored lines are excluded. Each line carries
`invoice_clave`, `line_number`, `description`, `store`, `date`, `current_match`
and up to 3 same-Store Catalog Product `candidates` (`id`, `name`, `brand`,
`size`, `latest_price` as a decimal string) ranked by embedding similarity of
the line description (same candidate query and `MIN_SIMILARITY` as the LLM
fallback matcher). Without an embedding endpoint, or if embedding fails,
`candidates` is empty and a `note` points to `search_purchases` /
`semantic_search`.

The `/revisar` Telegram command runs a fixed clean-up prompt through the normal
tool loop: the model reads `find_cleanup_candidates` and proposes pins or
ignores, each with its own ✅/❌ confirmation (no batch confirm).

Pinned lines show 📌 and ignored lines 🚫 in front of their name in search
results and `get_invoice`. Overrides live in `line_override`, keyed by clave and
line number, so they survive re-ingesting an Invoice. `change_log` rejects
UPDATE and DELETE.

## Telegram bot

Add these sections to `~/.config/cartiq/config.toml` alongside the `[mcp]`
section above. Only the listed Telegram user IDs in private chats can use the
bot; all other updates are ignored.

```toml
[telegram]
allowed_user_ids = [123456789] # replace with your Telegram user ID
token_file = "telegram-token"

[llm]
key_file = "openrouter.key"
base_url = "https://openrouter.ai/api/v1"
model = "qwen/qwen3.8-27b"
fallback_model = "qwen/qwen3.8-max"
max_tokens = 1024
```

Place the Telegram bot token, OpenRouter API key, and MCP bearer token in the
corresponding files in `~/.config/cartiq/`, and protect them with `chmod 600`.
Paths may be absolute or relative to the config directory; in Compose they
must be accessible inside its read-only mount. Create a Telegram bot with
BotFather and supply your own numeric user ID. Never put secrets in config,
environment variables, or command-line arguments.

### Prompts and turn record

The bot's prompts live as text files in `src/cartiq/prompts/` (package data,
loaded with `importlib.resources`; `system.txt` holds a `{today}` placeholder).
`src/cartiq/prompts/VERSION` is the single `PROMPT_VERSION` of the whole set.
Bumping it is manual: increment that number in the same commit as any prompt
wording change.

Each answered chat turn emits one INFO log line, `chat turn: prompt_version=…
model=… owner=…`. `model` is the model that actually answered (it differs from
the configured `model` when the fallback was used). No message text or other
personal data is logged.

Apply database migrations as described above, then run
`docker compose --profile bot up --build -d`. This starts the bot and its MCP
and Postgres dependencies. The bot uses Telegram long polling, so no inbound
Telegram port is needed. To run locally instead, start MCP and run
`uv run cartiq bot --database-url "$DATABASE_URL"`; `[mcp] url` defaults to `http://127.0.0.1:8000/mcp`
and can be configured for a different endpoint. Compose overrides it with
`CARTIQ_MCP_URL=http://mcp:8000/mcp`.

The bot remembers the last 10 messages per chat for up to 24 hours. Use
`/start` for examples, `/ofertas` for products whose price dropped, `/lista` for what is due to buy again, `/nuevo` to clear the conversation and `/estado` to
check ingestion, unmatched lines, CABYS health, low cross-Store coverage, held Notas de Crédito and
credit notes with excess credit. If the model fails or
returns an empty response, the bot retries once and then uses `fallback_model`.

Corrections such as "ignore that line" or "that line is Arroz Tío Pelón" are
confirm-first. The bot never runs a write tool directly. It replies with a
✅ Confirmar / ❌ Cancelar keyboard, and the write lands only when you tap
Confirmar. Each button holds a single-use token (`pending_write`), so a double
tap or a retried callback applies the change once and the second tap answers
"Ya procesado.".

## CABYS catalog

Every Invoice Line carries a 13-digit CABYS code, so purchases can be grouped
by category even without a Product Match. Load Hacienda's catalog from the
BCCR xlsx once after setting up:

```sh
uv run cartiq load-cabys --database-url postgresql://cartiq:cartiq@localhost:5432/cartiq
```

The command downloads `cabys.source_url` from `config.toml` (default: the BCCR
"Cabys 2025" workbook; override with `--source-url` or `CABYS_SOURCE_URL`), parses the
`Catálogo` sheet (header on row 2), normalizes the messy tax column (`13%` →
0.13, `Exento` → 0, `na` → NULL), and upserts the codes and their prefix
hierarchy (level code lengths 1, 2, 3, 4, 5, 7, 9, 11, 13) in one transaction.
Each load records a version stamp (SHA-256, Last-Modified, size, loaded_at) in
`cabys_version`, marks codes missing from the new file as retired (never
deleted, so old Invoice Lines keep their category), logs the added, changed and
retired codes, and clears the `cabys_unknown` flag from Invoice Lines whose
codes arrived. Invoice Lines with codes missing from the catalog are stored
anyway, flagged with `cabys_unknown = true`.

BCCR silently revises the same file in place. The worker checks monthly and
when unknown codes arrive; to check manually:

```sh
uv run cartiq check-cabys --database-url postgresql://cartiq:cartiq@localhost:5432/cartiq
```

`check-cabys` compares the HEAD `Last-Modified` and size against the stamp,
then the SHA-256 of the content, and reloads only when the file actually
changed. A broken URL or non-xlsx content is recorded as a CABYS health problem
in `cabys_health` (surfaced later in `/estado`) instead of corrupting the
catalog.

### Finding a new catalog file

BCCR announces new CABYS versions as news communiqués; the current file is
linked from CP-BCCR-015-2025:
<https://www.bccr.fi.cr/cr/es/noticias/listado-de-noticias/2025/actualizacion-del-catalogo-de-bienes-y-servicios-cabys-2025.html>.
When Hacienda publishes a new version, look for an "Actualización del catálogo
de bienes y servicios (CABYS)" announcement in BCCR's news list, and set
`[cabys] source_url` in `config.toml` to the new `.xlsx`. Restart the worker
after changing its config. Note that the file URL
embeds its publication date (`2025-04-01-…`) while its content is revised in
place, and BCCR has moved URLs before — if `check-cabys` reports a broken
source, find the new announcement and update the URL. Hacienda's public API
(`https://api.hacienda.go.cr/fe/cabys?codigo=<13 digits>`) answers single-code
lookups only and is not used for bulk loading.

## Semantic search storage

Migration `026_embeddings.sql` enables the pgvector `vector` extension, so the
database must run an image that ships it (Compose and the tests use
`pgvector/pgvector:pg16-trixie`). Each Catalog Product gets a nullable
`embedding halfvec(2048)` column: the embedding of its name, brand and size,
indexed with HNSW and `halfvec_cosine_ops` (cosine distance, `<=>`).

Embeddings come from `qwen/qwen3-embedding-8b` through OpenRouter, which
returns 4096 dimensions. pgvector's HNSW index accepts at most 4000 dimensions
for `halfvec`, so the stored vector is the model's first 2048 dimensions,
re-normalized; the model is Matryoshka-trained, so the prefix is itself a
usable embedding. Invoice Line descriptions are not stored as vectors: a search
embeds the query text at search time and finds Catalog Products, and reaches an
owner's Invoice Lines through `product_match` and `invoice.owner`, because
`catalog_product` itself is shared across owners.

Backfill embeddings for Catalog Products that have none:

```sh
uv run cartiq embed --database-url postgresql://cartiq:cartiq@localhost:5432/cartiq
```

The command reuses the bot's `[llm]` settings from `config.toml`: `base_url`
(default `https://openrouter.ai/api/v1`) and `key_file` (default
`openrouter.key` in the config directory; the key is read only from that file).
Set `embedding_model` under `[llm]` to change the model (default
`qwen/qwen3-embedding-8b`; any replacement must return at least 2048
dimensions). It embeds "name brand size" in batches of 64, committing each
batch, and only fills empty embeddings, so it is safe to re-run: a failed
call stops the command with an error and leaves stored embeddings unchanged.

## Cross-store grouping

Migration `028_canonical_product.sql` adds `canonical_product` and, on
`catalog_product`, a nullable `canonical_product_id` and a `grouped_at`
attempt marker. Canonical Products hold only catalog data, so they have no
owner; MCP tools still start every query from the owner's Invoices. The
grouping pass is exempt from owner scoping: to find a product's CABYS code it
reads matched Invoice Lines of every owner, because Catalog Products and
Canonical Products are shared catalog data, and a CABYS label is all it takes
from those lines. Scoping it to one owner would make shared groups depend on
which owner's worker ran first.

Two embedded Catalog Products join one Canonical Product only when all hold:
they come from different Stores; they share the same full 13-digit CABYS code
(a product's CABYS is the most frequent code among its matched Invoice Lines,
so products with none are never grouped); embedding cosine similarity is at
least 0.92 (0.95 when brand or size is missing on either side); brands are
equal ignoring case, accents and spaces when both are known; sizes are equal
within 2% after converting to g, ml or a unit count when both parse (1 L and
2 L milk stay apart); and each is the other's most similar qualifying product
in its Store. A Canonical Product never holds two products from one Store,
groups never merge, and assignments are sticky. Run the pass by hand with:

```sh
uv run cartiq group --database-url postgresql://cartiq:cartiq@localhost:5432/cartiq
```

It is idempotent: products are considered once they have a CABYS code, so a
re-run only groups new products, and a pass with nothing pending returns at
once. Each pending product is compared only with its 10 nearest same-CABYS
products in other Stores (pgvector ordering), and those with their own
nearest, for the mutual-best rule. A Postgres advisory lock serializes
concurrent passes (`cartiq group` and the worker).
