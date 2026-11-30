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

Run the Product Matcher (Walmart and PriceSmart) separately after ingestion:

```sh
uv run cartiq match --database-url postgresql://cartiq:cartiq@localhost:5432/cartiq
```

The matcher reuses cached products, leaves missing products and site errors
unmatched, and retries those lines after one week. Requests to the store
sites are spaced approximately one second apart. Walmart lines are resolved
by EAN through the VTEX catalog; PriceSmart lines by item number (Bloomreach
`pid`) through `getProductsByKeyword`.
