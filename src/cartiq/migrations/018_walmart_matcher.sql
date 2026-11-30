CREATE TABLE catalog_product (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    store_id text NOT NULL REFERENCES store(id),
    code text NOT NULL,
    name text NOT NULL,
    brand text,
    size text,
    url text,
    latest_price numeric,
    fetched_at timestamptz NOT NULL,
    UNIQUE (store_id, code)
);

CREATE TABLE product_match (
    invoice_id bigint NOT NULL,
    line_number integer NOT NULL,
    catalog_product_id bigint NOT NULL REFERENCES catalog_product(id),
    method text NOT NULL,
    lookup_key text NOT NULL,
    matched_at timestamptz NOT NULL,
    PRIMARY KEY (invoice_id, line_number),
    FOREIGN KEY (invoice_id, line_number) REFERENCES invoice_line(invoice_id, line_number)
        ON DELETE CASCADE
);

ALTER TABLE invoice_line ADD COLUMN match_attempted_at timestamptz;
