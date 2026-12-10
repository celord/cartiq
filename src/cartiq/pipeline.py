import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import psycopg
from psycopg.types.json import Json

from cartiq.catalog import StoreCatalog
from cartiq.credits import NOT_CREDIT_NOTE, recompute
from cartiq.mailbox import Mailbox
from cartiq.parser import NotAnInvoice, parse_invoice

CATALOG_ADAPTERS = {"3102007223": "vtex", "3101231707": "bloomreach"}

logger = logging.getLogger(__name__)

# True unless the user ignored this Invoice Line (ADR-0001). Needs aliases
# i (invoice) and l (invoice_line); totals and matchers apply it.
NOT_IGNORED = """NOT EXISTS (SELECT 1 FROM line_override o
    WHERE o.invoice_clave = i.clave AND o.line_number = l.line_number AND o.ignored)"""


def match_products(
    database_url: str,
    catalogs: Mapping[str, StoreCatalog],
    *,
    now: datetime | None = None,
) -> None:
    """Match eligible lines separately from ingestion; retry misses after a week."""
    now = now or datetime.now(UTC)
    with psycopg.connect(database_url) as conn:
        lines = conn.execute(
            f"""SELECT l.invoice_id, l.line_number, i.store_id, s.catalog_adapter,
                      l.commercial_code_type, l.commercial_code
               FROM invoice_line l JOIN invoice i ON i.id = l.invoice_id
               JOIN store s ON s.id = i.store_id
               LEFT JOIN product_match m USING (invoice_id, line_number)
               WHERE m.invoice_id IS NULL AND {NOT_IGNORED} AND {NOT_CREDIT_NOTE}
                 AND (l.match_attempted_at IS NULL OR l.match_attempted_at <= %s)
               ORDER BY l.invoice_id, l.line_number""",
            (now - timedelta(days=7),),
        ).fetchall()

    for invoice_id, line_number, store_id, adapter_name, code_type, code in lines:
        catalog = catalogs.get(adapter_name)
        key = None
        if catalog is not None:
            try:
                key = catalog.lookup_key(code_type, code)
            except ValueError:
                key = None
        if key is None:
            # No code to look up: the code path is done; the text/LLM
            # fallback (issue #34) may still match this line.
            with psycopg.connect(database_url) as conn:
                conn.execute(
                    "UPDATE invoice_line SET match_attempted_at = %s WHERE invoice_id = %s AND line_number = %s",
                    (now, invoice_id, line_number),
                )
            continue
        with psycopg.connect(database_url) as conn:
            product = conn.execute(
                "SELECT id FROM catalog_product WHERE store_id = %s AND code = %s",
                (store_id, key),
            ).fetchone()
            if product is None:
                try:
                    result = catalog.lookup(key)
                except Exception:
                    logger.warning("Catalog lookup failed for %s", key, exc_info=True)
                    # Preserve the previous attempt time so a transient outage
                    # is retried next run, not treated as a weekly not-found.
                    continue
                if result is not None:
                    product = conn.execute(
                        """INSERT INTO catalog_product
                           (store_id, code, name, brand, size, url, latest_price, fetched_at)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT (store_id, code) DO UPDATE SET
                             name = EXCLUDED.name, brand = EXCLUDED.brand,
                             size = EXCLUDED.size, url = EXCLUDED.url,
                             latest_price = EXCLUDED.latest_price, fetched_at = EXCLUDED.fetched_at
                           RETURNING id""",
                        (
                            store_id,
                            key,
                            result.name,
                            result.brand,
                            result.size,
                            result.url,
                            result.latest_price,
                            now,
                        ),
                    ).fetchone()
            conn.execute(
                "UPDATE invoice_line SET match_attempted_at = %s WHERE invoice_id = %s AND line_number = %s",
                (now, invoice_id, line_number),
            )
            if product is not None:
                conn.execute(
                    """INSERT INTO product_match
                       (invoice_id, line_number, catalog_product_id, method, lookup_key, matched_at)
                       VALUES (%s, %s, %s, 'code', %s, %s)
                       ON CONFLICT (invoice_id, line_number) DO NOTHING""",
                    (invoice_id, line_number, product[0], key, now),
                )


def ingest(database_url: str, mailbox: Mailbox, *, owner: str) -> None:
    started = datetime.now(UTC)
    count = 0
    errors: list[dict[str, str]] = []
    for message in mailbox.messages():
        try:
            parsed = parse_invoice(message.xml)
        except ValueError as error:
            mailbox.add_label(message.id, "cartiq/error")
            errors.append({"message_id": message.id, "error": str(error)})
            continue
        if isinstance(parsed, NotAnInvoice):
            mailbox.add_label(message.id, "cartiq/processed")
            continue
        invoice = parsed
        with psycopg.connect(database_url) as conn:
            conn.execute(
                """INSERT INTO store (id, name, catalog_adapter) VALUES (%s, %s, %s)
                   ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name,
                   catalog_adapter = EXCLUDED.catalog_adapter""",
                (
                    invoice.store_id,
                    invoice.store_name,
                    CATALOG_ADAPTERS.get(invoice.store_id),
                ),
            )
            invoice_id = conn.execute(
                """
                INSERT INTO invoice (clave, owner, store_id, document_type,
                    numero_consecutivo, issued_at, currency, total, raw_xml,
                    gmail_message_id, gmail_link)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (clave) DO UPDATE SET owner = EXCLUDED.owner,
                    store_id = EXCLUDED.store_id, document_type = EXCLUDED.document_type,
                    numero_consecutivo = EXCLUDED.numero_consecutivo,
                    issued_at = EXCLUDED.issued_at, currency = EXCLUDED.currency,
                    total = EXCLUDED.total, raw_xml = EXCLUDED.raw_xml,
                    gmail_message_id = EXCLUDED.gmail_message_id,
                    gmail_link = EXCLUDED.gmail_link
                RETURNING id
            """,
                (
                    invoice.clave,
                    owner,
                    invoice.store_id,
                    invoice.document_type,
                    invoice.number,
                    invoice.issued_at,
                    invoice.currency,
                    invoice.total,
                    message.xml,
                    message.id,
                    mailbox.link(message.id),
                ),
            ).fetchone()[0]
            conn.execute(
                "DELETE FROM invoice_line WHERE invoice_id = %s", (invoice_id,)
            )
            for line in invoice.lines:
                conn.execute(
                    """INSERT INTO invoice_line (invoice_id, line_number, cabys_code,
                       commercial_code_type, commercial_code, description, quantity,
                       unit, unit_price, tax_rate, tax_amount, line_total, cabys_unknown)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                       %s::text IS NOT NULL AND NOT EXISTS
                       (SELECT 1 FROM cabys_category WHERE code = %s))""",
                    (
                        invoice_id,
                        line.number,
                        line.cabys,
                        line.code_type,
                        line.code,
                        line.description,
                        line.quantity,
                        line.unit,
                        line.unit_price,
                        line.tax_rate,
                        line.tax_amount,
                        line.total,
                        line.cabys,
                        line.cabys,
                    ),
                )
            # Re-apply the user's pins, which the DELETE above cascaded away.
            conn.execute(
                """INSERT INTO product_match (invoice_id, line_number,
                       catalog_product_id, method, lookup_key, matched_at)
                   SELECT l.invoice_id, l.line_number, o.pinned_catalog_product_id,
                          'manual', 'manual', now()
                   FROM line_override o JOIN invoice_line l
                     ON l.invoice_id = %s AND l.line_number = o.line_number
                   WHERE o.invoice_clave = %s
                     AND o.pinned_catalog_product_id IS NOT NULL""",
                (invoice_id, invoice.clave),
            )
            conn.execute(
                "DELETE FROM credit_reference WHERE credit_clave = %s",
                (invoice.clave,),
            )
            for position, reference in enumerate(invoice.references, 1):
                conn.execute(
                    """INSERT INTO credit_reference (credit_clave, position, numero,
                       document_type, issued_at, code, reason)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    (
                        invoice.clave,
                        position,
                        reference.number,
                        reference.document_type,
                        reference.issued_at,
                        reference.code,
                        reference.reason,
                    ),
                )
        mailbox.add_label(message.id, "cartiq/processed")
        count += 1
    with psycopg.connect(database_url) as conn:
        # Every run: links credit notes whose invoice arrived, and keeps
        # allocations right after either document is re-ingested (ADR-0003).
        recompute(conn, owner)
        conn.execute(
            """INSERT INTO ingestion_run (started_at, finished_at, processed_count,
               error_count, errors) VALUES (%s, %s, %s, %s, %s)""",
            (started, datetime.now(UTC), count, len(errors), Json(errors)),
        )
