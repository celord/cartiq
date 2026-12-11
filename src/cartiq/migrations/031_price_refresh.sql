-- Daily catalog price refresh (ADR-0004, issue #49). Catalog data only: no
-- owner column (like catalog_product).

-- Append-only price history: a row only when the observed price differs from
-- the product's newest row. catalog_product.latest_price stays as its cache.
CREATE TABLE catalog_price (
    catalog_product_id bigint NOT NULL REFERENCES catalog_product(id) ON DELETE CASCADE,
    price numeric NOT NULL,
    currency text NOT NULL,
    observed_at timestamptz NOT NULL
);
CREATE INDEX catalog_price_product_idx ON catalog_price (catalog_product_id, observed_at);

-- Seed history with the price each product was last fetched at.
INSERT INTO catalog_price (catalog_product_id, price, currency, observed_at)
SELECT id, latest_price, 'CRC', fetched_at FROM catalog_product
WHERE latest_price IS NOT NULL;

-- price_checked_at: the last refresh that reached the Store for this product.
-- unavailable_since: the Store stopped listing it (re-checked weekly).
ALTER TABLE catalog_product
    ADD COLUMN price_checked_at timestamptz,
    ADD COLUMN unavailable_since timestamptz;

-- Store breakage: consecutive Costa Rica nights on which every refresh request
-- to the Store failed; any success resets it.
CREATE TABLE store_price_refresh (
    store_id text PRIMARY KEY REFERENCES store(id),
    failed_nights integer NOT NULL DEFAULT 0,
    last_failed_on date
);

GRANT SELECT ON catalog_price TO cartiq_sql_reader;
