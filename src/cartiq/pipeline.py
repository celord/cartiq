from datetime import UTC, datetime

import psycopg

from cartiq.mailbox import Mailbox
from cartiq.parser import parse_invoice


def ingest(database_url: str, mailbox: Mailbox, *, owner: str) -> None:
    started = datetime.now(UTC)
    count = 0
    for message in mailbox.messages():
        invoice = parse_invoice(message.xml)
        with psycopg.connect(database_url) as conn:
            conn.execute(
                """INSERT INTO store (id, name, catalog_adapter) VALUES (%s, %s, %s)
                   ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name,
                   catalog_adapter = EXCLUDED.catalog_adapter""",
                (
                    invoice.store_id,
                    invoice.store_name,
                    "vtex" if invoice.store_id == "3102007223" else None,
                ),
            )
            invoice_id = conn.execute(
                """
                INSERT INTO invoice (clave, owner, store_id, document_type,
                    numero_consecutivo, issued_at, currency, total, raw_xml,
                    gmail_message_id, gmail_link)
                VALUES (%s, %s, %s, 'Factura', %s, %s, %s, %s, %s, %s, %s)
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
                       unit, unit_price, tax_rate, tax_amount, line_total)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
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
                    ),
                )
        mailbox.add_label(message.id, "cartiq/processed")
        count += 1
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "INSERT INTO ingestion_run (started_at, finished_at, processed_count) VALUES (%s, %s, %s)",
            (started, datetime.now(UTC), count),
        )
