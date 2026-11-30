from datetime import UTC, datetime

import psycopg
from psycopg.types.json import Json

from cartiq.mailbox import Mailbox
from cartiq.parser import NotAnInvoice, parse_invoice

CATALOG_ADAPTERS = {"3102007223": "vtex", "3101231707": "bloomreach"}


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
            """INSERT INTO ingestion_run (started_at, finished_at, processed_count,
               error_count, errors) VALUES (%s, %s, %s, %s, %s)""",
            (started, datetime.now(UTC), count, len(errors), Json(errors)),
        )
