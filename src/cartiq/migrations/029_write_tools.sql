-- Chat write tools (ADR-0001, issue #39).
-- User overrides are keyed by the invoice's clave and the line number, so
-- they survive re-ingestion (which deletes and reinserts invoice_line and
-- cascades product_match). ingest() re-applies pins from here.
CREATE TABLE line_override (
    invoice_clave text NOT NULL REFERENCES invoice(clave) ON DELETE CASCADE,
    line_number integer NOT NULL,
    pinned_catalog_product_id bigint REFERENCES catalog_product(id),
    ignored boolean NOT NULL DEFAULT false,
    PRIMARY KEY (invoice_clave, line_number)
);

-- Append-only audit of every write-tool operation, written in the same
-- transaction as the mutation. Not readable by cartiq_sql_reader.
CREATE TABLE change_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner text NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT now(),
    tool text NOT NULL,
    invoice_clave text NOT NULL,
    line_number integer NOT NULL,
    old jsonb NOT NULL,
    new jsonb NOT NULL
);
CREATE INDEX change_log_owner_idx ON change_log (owner, id);

CREATE FUNCTION change_log_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'change_log is append-only';
END $$;
CREATE TRIGGER change_log_append_only BEFORE UPDATE OR DELETE OR TRUNCATE
    ON change_log FOR EACH STATEMENT EXECUTE FUNCTION change_log_append_only();

-- Single-use Telegram confirmation tokens for Chat-initiated writes.
CREATE TABLE pending_write (
    token text PRIMARY KEY,
    chat_id bigint NOT NULL,
    tool text NOT NULL,
    arguments jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    consumed_at timestamptz
);

-- run_sql parity: the reader sees overrides for its own invoices, and never
-- sees ignored Invoice Lines (so its totals match spending_summary).
GRANT SELECT ON line_override TO cartiq_sql_reader;
ALTER TABLE line_override ENABLE ROW LEVEL SECURITY;
CREATE POLICY sql_reader_override ON line_override FOR SELECT TO cartiq_sql_reader
    USING (EXISTS (SELECT 1 FROM invoice i WHERE i.clave = line_override.invoice_clave));
ALTER POLICY sql_reader_line ON invoice_line
    USING (EXISTS (SELECT 1 FROM invoice i WHERE i.id = invoice_line.invoice_id
        AND NOT EXISTS (SELECT 1 FROM line_override o WHERE o.invoice_clave = i.clave
            AND o.line_number = invoice_line.line_number AND o.ignored)));
