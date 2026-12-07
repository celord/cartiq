from datetime import UTC, datetime

import psycopg

DIM = 2048


def unit(index: int) -> str:
    """A pgvector literal for the unit vector along one axis."""
    values = ["0"] * DIM
    values[index] = "1"
    return "[" + ",".join(values) + "]"


def test_catalog_product_embedding_is_hnsw_cosine_indexed(db):
    with psycopg.connect(db) as conn:
        column_type = conn.execute(
            """SELECT format_type(atttypid, atttypmod) FROM pg_attribute
               WHERE attrelid = 'catalog_product'::regclass AND attname = 'embedding'"""
        ).fetchone()[0]
        index = conn.execute(
            """SELECT indexdef FROM pg_indexes
               WHERE tablename = 'catalog_product' AND indexdef LIKE '%%embedding%%'"""
        ).fetchone()[0]

    assert column_type == f"halfvec({DIM})"
    assert "USING hnsw" in index
    assert "halfvec_cosine_ops" in index


def test_semantic_search_stays_owner_scoped_through_invoices(db):
    now = datetime.now(UTC)
    with psycopg.connect(db) as conn:
        conn.execute("INSERT INTO store (id, name) VALUES ('walmart', 'Walmart')")
        products = [
            conn.execute(
                """INSERT INTO catalog_product
                       (store_id, code, name, fetched_at, embedding)
                   VALUES ('walmart', %s, %s, %s, %s) RETURNING id""",
                (code, name, now, unit(axis)),
            ).fetchone()[0]
            for code, name, axis in [("1", "Leche", 0), ("2", "Café", 1)]
        ]
        for n, (owner, product) in enumerate(zip(["ana", "beto"], products)):
            invoice = conn.execute(
                """INSERT INTO invoice (clave, owner, store_id, document_type,
                       numero_consecutivo, issued_at, currency, total, raw_xml,
                       gmail_message_id, gmail_link)
                   VALUES (%s, %s, 'walmart', 'FE', '1', %s, 'CRC', 1, '', 'm', 'l')
                   RETURNING id""",
                (f"clave-{n}", owner, now),
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO invoice_line (invoice_id, line_number, cabys_code,
                       commercial_code_type, commercial_code, description, quantity,
                       unit, unit_price, line_total)
                   VALUES (%s, 1, NULL, '01', '1', 'x', 1, 'Unid', 1, 1)""",
                (invoice,),
            )
            conn.execute(
                """INSERT INTO product_match (invoice_id, line_number,
                       catalog_product_id, method, lookup_key, matched_at)
                   VALUES (%s, 1, %s, 'code', '1', %s)""",
                (invoice, product, now),
            )

        # "Café" is nearest to the query, but it only belongs to beto.
        rows = conn.execute(
            """SELECT DISTINCT cp.name, cp.embedding <=> %s::halfvec AS distance
               FROM catalog_product cp
               JOIN product_match pm ON pm.catalog_product_id = cp.id
               JOIN invoice i ON i.id = pm.invoice_id
               WHERE i.owner = %s
               ORDER BY distance""",
            (unit(1), "ana"),
        ).fetchall()

    assert [name for name, _ in rows] == ["Leche"]
