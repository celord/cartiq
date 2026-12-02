from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest

from cartiq.mailbox import FakeMailbox, Message
from cartiq.pipeline import ingest


def fixture(name: str) -> bytes:
    return (Path(__file__).parent / "fixtures" / name).read_bytes()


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


def test_ingests_tiquete_root_like_a_factura(db):
    mailbox = FakeMailbox([Message("message-1", fixture("walmart-tiquete.xml"))])

    ingest(db, mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        invoice = conn.execute(
            "SELECT clave, document_type, issued_at, total FROM invoice"
        ).fetchall()
        lines = conn.execute(
            "SELECT line_number, description, tax_rate, tax_amount, line_total"
            " FROM invoice_line ORDER BY line_number"
        ).fetchall()
    assert invoice == [
        (
            "00000000000000000000000000000000000000000000000002",
            "Tiquete",
            datetime(2025, 11, 17, 8, 5, tzinfo=ZoneInfo("America/Costa_Rica")),
            Decimal("2595.00"),
        )
    ]
    assert lines == [
        (1, "PAN FICTICIO", Decimal(13), Decimal("195.00"), Decimal("1695.00")),
        (2, "LECHE FICTICIA", None, None, Decimal("900.00")),
    ]
    assert mailbox.labels["message-1"] == {"cartiq/processed"}


def test_pricesmart_item_prefix_and_offset_are_handled(db):
    mailbox = FakeMailbox([Message("message-1", fixture("pricesmart-factura.xml"))])

    ingest(db, mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        store = conn.execute("SELECT id, name, catalog_adapter FROM store").fetchall()
        issued_at = conn.execute("SELECT issued_at FROM invoice").fetchall()
        lines = conn.execute(
            "SELECT line_number, commercial_code_type, commercial_code, description"
            " FROM invoice_line ORDER BY line_number"
        ).fetchall()
    assert store == [("3101231707", "PriceSmart Costa Rica", "bloomreach")]
    # The -06:00 offset is normalized to America/Costa_Rica (the same instant).
    assert issued_at == [
        (datetime(2025, 11, 20, 18, 30, tzinfo=ZoneInfo("America/Costa_Rica")),)
    ]
    assert lines == [
        (1, "01", "123456", "ARROZ JAZMIN FICTICIO"),
        (2, "01", "654321", "ATUN EN AGUA FICTICIO"),
    ]
    assert mailbox.labels["message-1"] == {"cartiq/processed"}


def test_mensaje_hacienda_is_ignored(db):
    mailbox = FakeMailbox([Message("message-1", fixture("mensaje-hacienda.xml"))])

    ingest(db, mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM invoice").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM store").fetchone() == (0,)
        runs = conn.execute(
            "SELECT processed_count, error_count FROM ingestion_run"
        ).fetchall()
    assert runs == [(0, 0)]
    assert mailbox.labels["message-1"] == {"cartiq/processed"}


def test_v43_invoice_reads_cabys_from_codigo_and_item_number_as_code(db):
    mailbox = FakeMailbox([Message("message-1", fixture("pricesmart-factura-v43.xml"))])

    ingest(db, mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        lines = conn.execute(
            "SELECT line_number, cabys_code, commercial_code_type, commercial_code,"
            " description, cabys_unknown FROM invoice_line ORDER BY line_number"
        ).fetchall()
        # v4.3 makes the currency block optional; absent means colones.
        assert conn.execute("SELECT currency FROM invoice").fetchone() == ("CRC",)
    # Line 1 carries its CABYS in v4.3's <Codigo>; line 2 predates CABYS
    # entirely. Without CodigoComercial, PriceSmart's item number
    # (UnidadMedidaComercial) is the commercial code (Tipo 01 = pid).
    assert lines == [
        (1, "0231200000000", "01", "111222", "Huevos Ficticios", True),
        (2, None, "01", "333444", "Atun Ficticio", False),
    ]
    assert mailbox.labels["message-1"] == {"cartiq/processed"}


def test_line_without_codigo_comercial_uses_the_item_number(db):
    mailbox = FakeMailbox(
        [Message("message-1", fixture("pricesmart-factura-no-codigo-comercial.xml"))]
    )

    ingest(db, mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT cabys_code, commercial_code_type, commercial_code FROM invoice_line"
        ).fetchall() == [("2139400000200", "01", "555666")]
    assert mailbox.labels["message-1"] == {"cartiq/processed"}


def test_nota_de_credito_is_skipped_not_an_error(db):
    mailbox = FakeMailbox(
        [Message("message-1", fixture("pricesmart-nota-credito.xml"))]
    )

    ingest(db, mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM invoice").fetchone() == (0,)
        assert conn.execute(
            "SELECT processed_count, error_count FROM ingestion_run"
        ).fetchall() == [(0, 0)]
    assert mailbox.labels["message-1"] == {"cartiq/processed"}


def test_unknown_issuer_is_stored_without_catalog_adapter(db):
    mailbox = FakeMailbox([Message("message-1", fixture("unknown-issuer-factura.xml"))])

    ingest(db, mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT id, name, catalog_adapter FROM store"
        ).fetchall() == [("3999888777", "Supermercado Desconocido S.A.", None)]
        assert conn.execute("SELECT count(*) FROM invoice").fetchone() == (1,)
    assert mailbox.labels["message-1"] == {"cartiq/processed"}


def test_broken_xml_is_labelled_error_and_others_still_ingest(db):
    mailbox = FakeMailbox(
        [
            Message("bad-1", fixture("broken.xml")),
            Message("good-1", fixture("walmart-factura.xml")),
        ]
    )

    ingest(db, mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM invoice").fetchone() == (1,)
        processed, error_count, errors = conn.execute(
            "SELECT processed_count, error_count, errors FROM ingestion_run"
        ).fetchone()
    assert (processed, error_count) == (1, 1)
    assert [error["message_id"] for error in errors] == ["bad-1"]
    assert errors[0]["error"]
    assert mailbox.labels["bad-1"] == {"cartiq/error"}
    assert mailbox.labels["good-1"] == {"cartiq/processed"}


def test_removing_the_error_label_retries_the_email(db):
    mailbox = FakeMailbox([Message("bad-1", fixture("broken.xml"))])
    ingest(db, mailbox, owner="test-owner")

    mailbox.labels["bad-1"] = set()  # The owner removes cartiq/error in Gmail.
    ingest(db, mailbox, owner="test-owner")

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM invoice").fetchone() == (0,)
        runs = conn.execute(
            "SELECT error_count FROM ingestion_run ORDER BY id"
        ).fetchall()
    assert runs == [(1,), (1,)]  # The message was fetched and attempted again.
    assert mailbox.labels["bad-1"] == {"cartiq/error"}
