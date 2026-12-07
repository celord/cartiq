-- Canonical Product: one real-world product sold by several Stores (issue #33).
-- Holds only catalog data, so it has no owner column (like catalog_product).
-- A Catalog Product with no canonical_product_id is not grouped; grouped_at
-- marks that the grouping pass has considered it.
CREATE TABLE canonical_product (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at timestamptz NOT NULL
);

ALTER TABLE catalog_product
    ADD COLUMN canonical_product_id bigint REFERENCES canonical_product(id),
    ADD COLUMN grouped_at timestamptz;

CREATE INDEX catalog_product_canonical_product_idx
    ON catalog_product (canonical_product_id);

GRANT SELECT ON canonical_product TO cartiq_sql_reader;
