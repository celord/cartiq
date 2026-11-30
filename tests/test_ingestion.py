from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest
from testcontainers.community.postgres import PostgresContainer

from cartiq.mailbox import FakeMailbox, Message
from cartiq.migrations import migrate
from cartiq.pipeline import ingest


@pytest.fixture(scope="session")
def database_url():
    with PostgresContainer("postgres:16", driver=None) as postgres:
        yield postgres.get_connection_url()


@pytest.fixture
def db(database_url):
    with psycopg.connect(database_url) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    migrate(database_url)
    return database_url


def test_ingests_walmart_invoice_and_labels_message(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    mailbox = FakeMailbox([Message("message-1", xml)])

    ingest(db, mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        store = conn.execute("SELECT id, name FROM store").fetchall()
        invoice = conn.execute(
            "SELECT clave, owner, store_id, document_type, numero_consecutivo, issued_at, currency, total, raw_xml, gmail_message_id, gmail_link FROM invoice"
        ).fetchone()
        lines = conn.execute(
            "SELECT line_number, cabys_code, commercial_code_type, commercial_code, description, quantity, unit, unit_price, tax_rate, tax_amount, line_total FROM invoice_line ORDER BY line_number"
        ).fetchall()
        runs = conn.execute(
            "SELECT started_at, finished_at, processed_count FROM ingestion_run"
        ).fetchall()

    assert store == [("3102007223", "Walmart Costa Rica")]
    assert invoice == (
        "00000000000000000000000000000000000000000000000001",
        "test-owner",
        "3102007223",
        "Factura",
        "00100001010000000001",
        datetime(2025, 11, 16, 10, 15, 30, tzinfo=ZoneInfo("America/Costa_Rica")),
        "CRC",
        Decimal("529.582"),
        xml,
        "message-1",
        "https://mail.google.com/mail/u/0/#all/message-1",
    )
    assert lines == [
        (
            1,
            "1234567890123",
            "03",
            "0123456789012",
            "ARROZ FICTICIO",
            Decimal(2),
            "Unid",
            Decimal("100.12345"),
            Decimal(13),
            Decimal("26.03210"),
            Decimal("226.27900"),
        ),
        (
            2,
            "9876543210987",
            "03",
            "0987654321098",
            "FRUTA FICTICIA",
            Decimal("1.5"),
            "kg",
            Decimal("200.20"),
            Decimal(1),
            Decimal("3.003"),
            Decimal("303.303"),
        ),
    ]
    assert len(runs) == 1 and runs[0][0] and runs[0][1] and runs[0][2] == 1
    assert mailbox.labels["message-1"] == {"cartiq/processed"}


def test_reingesting_an_invoice_updates_it_without_duplicates(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    mailbox = FakeMailbox([Message("message-1", xml)])
    ingest(db, mailbox, owner="test-owner")
    ingest(db, mailbox, owner="test-owner")  # The processed message is skipped.

    changed = xml.replace(b"ARROZ FICTICIO", b"ARROZ ACTUALIZADO").replace(
        b"529.582", b"530.123"
    )
    second_mailbox = FakeMailbox([Message("message-2", changed)])
    ingest(db, second_mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM store").fetchone() == (1,)
        assert conn.execute(
            "SELECT total, raw_xml, gmail_message_id FROM invoice"
        ).fetchall() == [(Decimal("530.123"), changed, "message-2")]
        assert conn.execute(
            "SELECT description FROM invoice_line ORDER BY line_number"
        ).fetchall() == [("ARROZ ACTUALIZADO",), ("FRUTA FICTICIA",)]
        assert conn.execute(
            "SELECT processed_count FROM ingestion_run ORDER BY id"
        ).fetchall() == [(1,), (0,), (1,)]
    assert second_mailbox.labels["message-2"] == {"cartiq/processed"}


def test_ingests_line_without_optional_tax(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    xml = xml.replace(
        b"<Impuesto><Tarifa>13</Tarifa><Monto>26.03210</Monto></Impuesto>", b""
    )
    mailbox = FakeMailbox([Message("message-1", xml)])

    ingest(db, mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT tax_rate, tax_amount FROM invoice_line WHERE line_number = 1"
        ).fetchone() == (None, None)
    assert mailbox.labels["message-1"] == {"cartiq/processed"}


def test_invoice_replacement_is_atomic(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")
    invalid = xml.replace(
        b"<NumeroLinea>2</NumeroLinea>", b"<NumeroLinea>1</NumeroLinea>"
    ).replace(b"529.582", b"1")
    mailbox = FakeMailbox([Message("message-2", invalid)])

    with pytest.raises(psycopg.IntegrityError):
        ingest(db, mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT total, raw_xml, gmail_message_id FROM invoice"
        ).fetchall() == [(Decimal("529.582"), xml, "message-1")]
        assert conn.execute(
            "SELECT line_number FROM invoice_line ORDER BY line_number"
        ).fetchall() == [(1,), (2,)]
    assert mailbox.labels["message-2"] == set()
