"""Gmail Mailbox adapter, driven through the ingestion pipeline seam.

The Gmail API is an external service, so these tests fake the service
client (tests/fake_gmail.py) and assert observable outcomes: database
rows, labels applied through the API, message links, and run counts.
"""

import logging
from pathlib import Path

import psycopg
import pytest
from fake_gmail import FakeEmail, make_service

from cartiq.gmail import GmailMailbox, xml_attachment
from cartiq.pipeline import ingest

FIXTURE = Path(__file__).parent / "fixtures" / "walmart-factura.xml"
ORIGINAL_CLAVE = b"0" * 48 + b"01"
PROCESSED_QUERY = '-label:"cartiq/processed" -label:"cartiq/error"'


def fixture(name: str) -> bytes:
    return (Path(__file__).parent / "fixtures" / name).read_bytes()


def invoice_xml(last_two: str) -> bytes:
    """A distinct synthetic Invoice whose Clave ends in *last_two*."""
    return FIXTURE.read_bytes().replace(ORIGINAL_CLAVE, b"0" * 48 + last_two.encode())


def test_broken_xml_is_labelled_error_through_gmail(db):
    service = make_service(
        [
            FakeEmail(
                "msg-bad", ["Label_walmart"], [("broken.xml", fixture("broken.xml"))]
            ),
            FakeEmail("msg-ok", ["Label_walmart"], [("ok.xml", invoice_xml("02"))]),
        ]
    )
    mailbox = GmailMailbox(service, store_labels=["facturas/walmart"])

    ingest(db, mailbox, owner="dueno")

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT gmail_message_id FROM invoice").fetchall() == [
            ("msg-ok",)
        ]
        assert conn.execute(
            "SELECT processed_count, error_count FROM ingestion_run"
        ).fetchone() == (1, 1)
    assert service.emails["msg-bad"].label_ids == ["Label_walmart", "Label_error"]
    assert service.emails["msg-ok"].label_ids == ["Label_walmart", "Label_processed"]

    ingest(db, mailbox, owner="dueno")  # Both labels now exclude their messages.

    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT processed_count, error_count FROM ingestion_run ORDER BY id DESC LIMIT 1"
        ).fetchone() == (0, 0)


def test_mensaje_hacienda_is_processed_without_invoice(db):
    service = make_service(
        [
            FakeEmail(
                "msg-ack",
                ["Label_walmart"],
                [("mensaje.xml", fixture("mensaje-hacienda.xml"))],
            )
        ]
    )
    mailbox = GmailMailbox(service, store_labels=["facturas/walmart"])

    ingest(db, mailbox, owner="dueno")

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM invoice").fetchone() == (0,)
        assert conn.execute(
            "SELECT processed_count, error_count FROM ingestion_run"
        ).fetchone() == (0, 0)
    assert service.emails["msg-ack"].label_ids == ["Label_walmart", "Label_processed"]


def test_ingests_xml_attachments_and_labels_messages_processed(db):
    xml_a = invoice_xml("02")
    service = make_service(
        [
            FakeEmail(
                "msg-a",
                ["Label_walmart"],
                [("factura.pdf", b"%PDF-ficticio"), ("factura.xml", xml_a)],
            ),
            FakeEmail("msg-b", ["Label_walmart"], [("tiquete.xml", invoice_xml("01"))]),
        ]
    )
    mailbox = GmailMailbox(service, store_labels=["facturas/walmart"])

    ingest(db, mailbox, owner="dueno")

    with psycopg.connect(db) as conn:
        invoices = conn.execute(
            "SELECT clave, owner, gmail_message_id, gmail_link, raw_xml"
            " FROM invoice ORDER BY clave"
        ).fetchall()
        runs = conn.execute("SELECT processed_count FROM ingestion_run").fetchall()
    assert [(row[0][-2:], row[1], row[2], row[3]) for row in invoices] == [
        ("01", "dueno", "msg-b", "https://mail.google.com/mail/u/0/#all/msg-b"),
        ("02", "dueno", "msg-a", "https://mail.google.com/mail/u/0/#all/msg-a"),
    ]
    # The stored XML is the attachment, not the whole email; the PDF is ignored.
    assert [row[4] for row in invoices] == [invoice_xml("01"), xml_a]
    assert runs == [(2,)]
    assert service.emails["msg-a"].label_ids == ["Label_walmart", "Label_processed"]
    assert service.emails["msg-b"].label_ids == ["Label_walmart", "Label_processed"]
    assert [call["body"] for call in service.modify_calls] == [
        {"addLabelIds": ["Label_processed"]}
    ] * 2
    # Every list asks Gmail to exclude the processed and error labels.
    assert [call["q"] for call in service.list_calls] == [PROCESSED_QUERY]
    assert all(call["format"] == "raw" for call in service.get_calls)


def test_skips_processed_and_errored_messages_and_reruns_are_noops(db):
    service = make_service(
        [
            FakeEmail("msg-new", ["Label_walmart"], [("a.xml", invoice_xml("02"))]),
            FakeEmail(
                "msg-done",
                ["Label_walmart", "Label_processed"],
                [("b.xml", invoice_xml("03"))],
            ),
            FakeEmail(
                "msg-bad",
                ["Label_walmart", "Label_error"],
                [("c.xml", invoice_xml("04"))],
            ),
        ]
    )
    mailbox = GmailMailbox(service, store_labels=["facturas/walmart"])

    ingest(db, mailbox, owner="dueno")
    ingest(db, mailbox, owner="dueno")  # msg-new now carries the processed label.

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT clave FROM invoice").fetchall() == [
            ("0" * 48 + "02",)
        ]
        assert conn.execute(
            "SELECT processed_count FROM ingestion_run ORDER BY id"
        ).fetchall() == [(1,), (0,)]
    assert service.emails["msg-new"].label_ids == ["Label_walmart", "Label_processed"]
    assert service.emails["msg-done"].label_ids == ["Label_walmart", "Label_processed"]
    assert service.emails["msg-bad"].label_ids == ["Label_walmart", "Label_error"]


def test_first_run_backfills_every_message_across_pages(db):
    emails = [
        FakeEmail(f"msg-{i}", ["Label_walmart"], [(f"f{i}.xml", invoice_xml(f"0{i}"))])
        for i in range(1, 6)
    ]
    service = make_service(emails, page_size=2)
    mailbox = GmailMailbox(service, store_labels=["facturas/walmart"])

    ingest(db, mailbox, owner="dueno")

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM invoice").fetchone() == (5,)
        assert conn.execute("SELECT processed_count FROM ingestion_run").fetchone() == (
            5,
        )
    assert [call.get("pageToken") for call in service.list_calls] == [None, "2", "4"]


def test_backfills_every_store_label_and_deduplicates_shared_messages(db):
    service = make_service(
        [
            FakeEmail("msg-walmart", ["Label_walmart"], [("w.xml", invoice_xml("02"))]),
            FakeEmail(
                "msg-pricesmart", ["Label_pricesmart"], [("p.xml", invoice_xml("03"))]
            ),
            FakeEmail(
                "msg-dual",
                ["Label_walmart", "Label_pricesmart"],
                [("d.xml", invoice_xml("04"))],
            ),
        ]
    )
    mailbox = GmailMailbox(
        service, store_labels=["facturas/walmart", "facturas/pricesmart"]
    )

    ingest(db, mailbox, owner="dueno")

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM invoice").fetchone() == (3,)
    assert [call["labelIds"] for call in service.list_calls] == [
        ["Label_walmart"],
        ["Label_pricesmart"],
    ]
    # The message under both Store labels is fetched and labelled exactly once.
    assert [call["id"] for call in service.get_calls].count("msg-dual") == 1
    assert [call["id"] for call in service.modify_calls].count("msg-dual") == 1


def test_creates_missing_cartiq_labels(db):
    service = make_service(
        [FakeEmail("msg-a", ["Label_walmart"], [("a.xml", invoice_xml("01"))])],
        labels={"facturas/walmart": "Label_walmart"},
    )
    mailbox = GmailMailbox(service, store_labels=["facturas/walmart"])

    ingest(db, mailbox, owner="dueno")

    assert sorted(call["body"]["name"] for call in service.create_calls) == [
        "cartiq/error",
        "cartiq/processed",
    ]
    assert all(
        call["body"]["labelListVisibility"] == "labelShow"
        and call["body"]["messageListVisibility"] == "show"
        for call in service.create_calls
    )
    processed_id = service.labels["cartiq/processed"]
    assert service.emails["msg-a"].label_ids == ["Label_walmart", processed_id]
    assert service.modify_calls[0]["body"] == {"addLabelIds": [processed_id]}


def test_missing_store_label_is_reported(db):
    service = make_service(
        [],
        labels={
            "cartiq/processed": "Label_processed",
            "cartiq/error": "Label_error",
        },
    )
    mailbox = GmailMailbox(service, store_labels=["facturas/walmart"])

    with pytest.raises(ValueError, match="facturas/walmart"):
        ingest(db, mailbox, owner="dueno")


def test_skips_messages_without_xml_attachment(db, caplog):
    service = make_service(
        [
            FakeEmail(
                "msg-pdf", ["Label_walmart"], [("factura.pdf", b"%PDF-ficticio")]
            ),
            FakeEmail("msg-plain", ["Label_walmart"]),
            FakeEmail("msg-ok", ["Label_walmart"], [("a.xml", invoice_xml("01"))]),
        ]
    )
    mailbox = GmailMailbox(service, store_labels=["facturas/walmart"])

    with caplog.at_level(logging.WARNING, logger="cartiq.gmail"):
        ingest(db, mailbox, owner="dueno")

    assert "msg-pdf" in caplog.text and "msg-plain" in caplog.text
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT gmail_message_id FROM invoice").fetchall() == [
            ("msg-ok",)
        ]
        assert conn.execute("SELECT processed_count FROM ingestion_run").fetchone() == (
            1,
        )
    assert service.emails["msg-pdf"].label_ids == ["Label_walmart"]
    assert service.emails["msg-plain"].label_ids == ["Label_walmart"]
    assert service.emails["msg-ok"].label_ids == ["Label_walmart", "Label_processed"]


# Pure helper: XML attachment extraction from a raw RFC 822 message.


def test_xml_attachment_returns_the_first_xml_part():
    email = FakeEmail(
        "m1",
        [],
        [
            ("first.xml", b"<primero/>"),
            ("factura.pdf", b"%PDF"),
            ("second.xml", b"<segundo/>"),
        ],
    )

    assert xml_attachment(email.raw()) == b"<primero/>"


def test_xml_attachment_accepts_uppercase_extension_and_unpadded_base64():
    email = FakeEmail("m1", [], [("FACTURA.XML", b"<xml/>")])
    raw = email.raw()

    assert xml_attachment(raw.rstrip("=")) == b"<xml/>"


def test_xml_attachment_returns_none_without_xml():
    assert xml_attachment(FakeEmail("m1", [], [("f.pdf", b"%PDF")]).raw()) is None
    assert xml_attachment(FakeEmail("m1", []).raw()) is None
