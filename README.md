# cartiq

## Local development

Install [uv](https://docs.astral.sh/uv/) and Docker with the Compose plugin.
Start PostgreSQL with `docker compose up -d`. The development database is
available at `postgresql://cartiq:cartiq@localhost:5432/cartiq`; its credentials
are for local development only. Data persists in a Docker volume.

Run the integration tests with `uv run pytest`. They start an isolated real
PostgreSQL container using testcontainers, so Docker must be running. Test XML
under `tests/fixtures/` is synthetic; `samples/` is private and ignored.

For a local, one-message ingestion pass, run:

```sh
uv run cartiq ingest --database-url postgresql://cartiq:cartiq@localhost:5432/cartiq \
  --owner local --xml tests/fixtures/walmart-factura.xml --message-id synthetic-1
```

`DATABASE_URL` can be used instead of `--database-url`. The command applies
the SQL migrations before ingesting. This skeleton uses an in-memory mailbox:
labels are not persisted to Gmail, and the message ID must be supplied by the
caller. Gmail integration and error handling are deferred to later tickets.

Run the Walmart Product Matcher separately after ingestion:

```sh
uv run cartiq match --database-url postgresql://cartiq:cartiq@localhost:5432/cartiq
```

The matcher reuses cached products, leaves missing products and site errors
unmatched, and retries those lines after one week. Requests to Walmart are
spaced approximately one second apart.

## CABYS catalog

Every Invoice Line carries a 13-digit CABYS code, so purchases can be grouped
by category even without a Product Match. Load Hacienda's catalog from the
BCCR xlsx once after setting up:

```sh
uv run cartiq load-cabys --database-url postgresql://cartiq:cartiq@localhost:5432/cartiq
```

The command downloads `cabys.source_url` (default: the BCCR "Cabys 2025"
workbook; override with `--source-url` or `CABYS_SOURCE_URL`), parses the
`Catálogo` sheet (header on row 2), normalizes the messy tax column (`13%` →
0.13, `Exento` → 0, `na` → NULL), and upserts the codes and their prefix
hierarchy (level code lengths 1, 2, 3, 4, 5, 7, 9, 11, 13) in one transaction.
Each load records a version stamp (SHA-256, Last-Modified, size, loaded_at) in
`cabys_version`, marks codes missing from the new file as retired (never
deleted, so old Invoice Lines keep their category), logs the added, changed and
retired codes, and clears the `cabys_unknown` flag from Invoice Lines whose
codes arrived. Invoice Lines with codes missing from the catalog are stored
anyway, flagged with `cabys_unknown = true`.

BCCR silently revises the same file in place, so check for updates regularly
(a later ticket schedules this monthly):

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
de bienes y servicios (CABYS)" announcement in BCCR's news list, and point
`--source-url`/`CABYS_SOURCE_URL` at the new `.xlsx`. Note that the file URL
embeds its publication date (`2025-04-01-…`) while its content is revised in
place, and BCCR has moved URLs before — if `check-cabys` reports a broken
source, find the new announcement and update the URL. Hacienda's public API
(`https://api.hacienda.go.cr/fe/cabys?codigo=<13 digits>`) answers single-code
lookups only and is not used for bulk loading.
