CREATE TABLE store (
    id text PRIMARY KEY,
    name text NOT NULL,
    catalog_adapter text
);

CREATE TABLE invoice (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    clave text NOT NULL UNIQUE,
    owner text NOT NULL,
    store_id text NOT NULL REFERENCES store(id),
    document_type text NOT NULL,
    numero_consecutivo text NOT NULL,
    issued_at timestamptz NOT NULL,
    currency text NOT NULL,
    total numeric NOT NULL,
    raw_xml bytea NOT NULL,
    gmail_message_id text NOT NULL,
    gmail_link text NOT NULL
);

CREATE TABLE invoice_line (
    invoice_id bigint NOT NULL REFERENCES invoice(id) ON DELETE CASCADE,
    line_number integer NOT NULL,
    cabys_code text NOT NULL,
    commercial_code_type text NOT NULL,
    commercial_code text NOT NULL,
    description text NOT NULL,
    quantity numeric NOT NULL,
    unit text NOT NULL,
    unit_price numeric NOT NULL,
    tax_rate numeric NOT NULL,
    tax_amount numeric NOT NULL,
    line_total numeric NOT NULL,
    PRIMARY KEY (invoice_id, line_number)
);

CREATE TABLE ingestion_run (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at timestamptz NOT NULL,
    finished_at timestamptz NOT NULL,
    processed_count integer NOT NULL
);
