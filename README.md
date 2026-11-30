# cartiq

## Local development

Install [uv](https://docs.astral.sh/uv/) and Docker with the Compose plugin.
Start PostgreSQL with `docker compose up -d`. The development database is
available at `postgresql://cartiq:cartiq@localhost:5432/cartiq`; its credentials
are for local development only. Data persists in a Docker volume.

Run the integration tests with `uv run pytest`. They start an isolated real
PostgreSQL container using testcontainers, so Docker must be running. The
Gmail API is faked in tests; no credentials are needed. Test XML under
`tests/fixtures/` is synthetic; `samples/` is private and ignored.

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

The matcher reuses cached products, leaves missing products and site errors
unmatched, and retries those lines after one week. Requests to the store
sites are spaced approximately one second apart. Walmart lines are resolved
by EAN through the VTEX catalog; PriceSmart lines by item number (Bloomreach
`pid`) through `getProductsByKeyword`.
