"""Notas de Crédito end to end: ingestion, allocation and reads (ADR-0003, #47)."""

import json
from decimal import Decimal
from pathlib import Path

import anyio
import psycopg
from test_bot import echo_llm, make_bot, recording_telegram, sent_texts, update
from test_matching import FakeWalmartCatalog
from test_mcp import client

from cartiq.catalog import CatalogProduct, walmart_ean13
from cartiq.credits import CURRENCY_MISMATCH, UNLINKED
from cartiq.mailbox import FakeMailbox, Message
from cartiq.pipeline import ingest, match_products

FIXTURES = Path(__file__).parent / "fixtures"
PS_INVOICE = "00000000000000000000000000000000000000000000000003"
PS_NOTE = "00000000000000000000000000000000000000000000000011"
WM_INVOICE = "00000000000000000000000000000000000000000000000001"
WM_NOTE = "00000000000000000000000000000000000000000000000012"


def xml(name):
    return (FIXTURES / name).read_bytes()


PS_INVOICE_XML = xml("pricesmart-factura.xml")
PS_NOTE_XML = xml("pricesmart-nota-credito-v43.xml")
WM_INVOICE_XML = xml("walmart-factura.xml")
WM_NOTE_XML = xml("walmart-nota-credito-v44.xml")


def run(db, *documents, owner="test-owner"):
    messages = [Message(f"m{index}", body) for index, body in enumerate(documents)]
    ingest(db, FakeMailbox(messages), owner=owner)


def credits(db):
    with psycopg.connect(db) as conn:
        return conn.execute(
            """SELECT credit_clave, credit_line, invoice_clave, invoice_line, amount
               FROM line_credit ORDER BY id"""
        ).fetchall()


def held(db):
    with psycopg.connect(db) as conn:
        return dict(conn.execute("SELECT clave, held_reason FROM credit_note"))


def call(db, tool, arguments, owner="test-owner"):
    async def go():
        async with client(db, owner=owner) as session:
            result = await session.call_tool(tool, arguments)
            assert not result.isError, result.content
            return json.loads(result.content[0].text)

    return anyio.run(go)


def summary(db, group_by, **arguments):
    groups = call(db, "spending_summary", {"group_by": group_by, **arguments})
    return {g["group"]: Decimal(g["total"]) for g in groups["groups"]}


def test_credit_note_is_stored_unlinked_then_linked_when_its_invoice_arrives(db):
    run(db, PS_NOTE_XML)

    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT document_type, total FROM invoice WHERE clave = %s", (PS_NOTE,)
        ).fetchone() == ("NotaCreditoElectronica", Decimal("4545.00000"))
        assert conn.execute(
            "SELECT numero, code, reason, invoice_clave FROM credit_reference"
        ).fetchall() == [(PS_INVOICE, "01", "Devolución ficticia de un arroz", None)]
    assert held(db) == {PS_NOTE: UNLINKED}
    assert credits(db) == []
    # An unlinked credit note never counts as spending.
    assert summary(db, "store") == {}

    run(db, PS_INVOICE_XML)

    assert held(db) == {PS_NOTE: None}
    assert credits(db) == [(PS_NOTE, 1, PS_INVOICE, 1, Decimal("4545.00000"))]


def test_reingesting_either_document_keeps_the_allocations(db):
    run(db, PS_INVOICE_XML, PS_NOTE_XML, WM_NOTE_XML, WM_INVOICE_XML)
    expected = [
        (PS_NOTE, 1, PS_INVOICE, 1, Decimal("4545.00000")),
        (WM_NOTE, 1, WM_INVOICE, 2, Decimal("303.303")),
    ]
    assert sorted(credits(db)) == expected

    run(db, PS_INVOICE_XML)
    run(db, WM_NOTE_XML)
    assert sorted(credits(db)) == expected
    assert held(db) == {PS_NOTE: None, WM_NOTE: None}


def test_reads_net_credits_and_mark_credited_lines(db):
    run(db, PS_INVOICE_XML, PS_NOTE_XML, WM_INVOICE_XML, WM_NOTE_XML)

    assert summary(db, "store") == {
        "PriceSmart Costa Rica": Decimal("8161.00"),
        "Walmart Costa Rica": Decimal("226.279"),
    }
    assert summary(db, "month") == {"2025-11": Decimal("8387.279")}

    purchases = call(db, "search_purchases", {})["purchases"]
    assert len(purchases) == 4  # credit-note lines are not purchases
    by_line = {(p["clave"], p["line_number"]): p for p in purchases}
    arroz = by_line[(PS_INVOICE, 1)]
    assert arroz["name"].startswith("↩️ ")
    assert arroz["amount_credited"] == "4545.00000"
    assert by_line[(PS_INVOICE, 2)]["amount_credited"] == "0"
    assert not by_line[(PS_INVOICE, 2)]["name"].startswith("↩️")

    # Fully credited lines leave price history but stay visible in search.
    assert [
        p["clave"] for p in call(db, "price_history", {"query": "fruta"})["purchases"]
    ] == []
    assert [
        p["clave"]
        for p in call(db, "search_purchases", {"query": "fruta"})["purchases"]
    ] == [WM_INVOICE]

    invoice = call(db, "get_invoice", {"clave": PS_INVOICE})["invoice"]
    assert invoice["total"] == "12706.00"
    assert invoice["net_total"] == "8161.00000"
    assert invoice["credits"] == [
        {
            "clave": PS_NOTE,
            "amount": "4545.00000",
            "reason": "Devolución ficticia de un arroz",
        }
    ]
    assert [line["amount_credited"] for line in invoice["lines"]] == [
        "4545.00000",
        "0",
    ]
    note = call(db, "get_invoice", {"clave": WM_NOTE})["invoice"]
    assert note["document_type"] == "NotaCreditoElectronica"
    assert note["references"][0]["invoice_clave"] == WM_INVOICE


def test_fully_credited_lines_drop_out_of_compare_prices(db):
    run(db, WM_INVOICE_XML, WM_NOTE_XML)
    with psycopg.connect(db) as conn:
        for code, name, line in (("arroz", "Arroz", 1), ("fruta", "Fruta", 2)):
            product = conn.execute(
                """INSERT INTO catalog_product (store_id, code, name, fetched_at)
                   VALUES ('3102007223', %s, %s, now()) RETURNING id""",
                (code, name),
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO product_match (invoice_id, line_number,
                       catalog_product_id, method, lookup_key, matched_at)
                   SELECT id, %s, %s, 'code', 'k', now() FROM invoice
                   WHERE clave = %s""",
                (line, product, WM_INVOICE),
            )
    assert call(db, "compare_prices", {"query": "fruta"})["groups"] == []
    assert len(call(db, "compare_prices", {"query": "arroz"})["groups"]) == 1


def test_unmatched_credit_is_unallocated_and_shown_as_its_own_group(db):
    unmatched = PS_NOTE_XML.replace(
        b"<Codigo>1234567890123</Codigo>", b"<Codigo>5555555555555</Codigo>"
    )
    run(db, PS_INVOICE_XML, unmatched)

    assert credits(db) == [(PS_NOTE, 1, PS_INVOICE, None, Decimal("4545.00000"))]
    assert summary(db, "store") == {"PriceSmart Costa Rica": Decimal("8161.00")}
    categories = summary(db, "category")
    assert categories["Crédito sin asignar"] == Decimal("-4545.00000")
    assert sum(categories.values()) == Decimal("8161.00")
    products = call(db, "spending_summary", {"group_by": "product"})["groups"]
    assert {"Crédito sin asignar"} <= {g["group"] for g in products}
    # A keyword filter cannot attribute an unallocated credit.
    assert "Crédito sin asignar" not in summary(db, "category", query="arroz")
    assert (
        call(db, "get_invoice", {"clave": PS_INVOICE})["invoice"]["net_total"]
        == "8161.00000"
    )


def test_credit_on_an_ignored_line_is_inert_until_unignored(db):
    run(db, PS_INVOICE_XML, PS_NOTE_XML)
    line = {"invoice_clave": PS_INVOICE, "line_number": 1}

    call(db, "ignore_invoice_line", line)
    assert summary(db, "store") == {"PriceSmart Costa Rica": Decimal("3616.00")}
    invoice = call(db, "get_invoice", {"clave": PS_INVOICE})["invoice"]
    assert invoice["net_total"] == "12706.00"
    assert invoice["credits"][0]["amount"] == "4545.00000"

    call(db, "unignore_invoice_line", line)
    assert summary(db, "store") == {"PriceSmart Costa Rica": Decimal("8161.00")}


def test_currency_mismatch_is_held_without_allocation(db):
    usd = PS_NOTE_XML.replace(
        b"<CodigoMoneda>CRC</CodigoMoneda>", b"<CodigoMoneda>USD</CodigoMoneda>"
    )
    run(db, PS_INVOICE_XML, usd)

    assert held(db) == {PS_NOTE: CURRENCY_MISMATCH}
    assert credits(db) == []
    assert summary(db, "store") == {"PriceSmart Costa Rica": Decimal("12706.00")}


def test_credit_notes_never_link_across_owners(db):
    run(db, PS_INVOICE_XML)
    run(db, PS_NOTE_XML, owner="other-owner")

    assert held(db) == {PS_NOTE: UNLINKED}
    assert credits(db) == []
    assert call(db, "get_invoice", {"clave": PS_NOTE}) == {"invoice": None}
    assert (
        call(db, "spending_summary", {"group_by": "store"}, owner="other-owner")[
            "groups"
        ]
        == []
    )


def test_matchers_skip_credit_note_lines(db):
    run(db, WM_NOTE_XML)
    catalog = FakeWalmartCatalog()
    catalog.products[walmart_ean13("0987654321098")] = CatalogProduct(name="Fruta")

    match_products(db, {"vtex": catalog})

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM product_match").fetchone() == (0,)
        assert conn.execute(
            "SELECT count(*) FROM invoice_line WHERE match_attempted_at IS NOT NULL"
        ).fetchone() == (0,)
    assert call(db, "find_cleanup_candidates", {})["lines"] == []


def test_run_sql_hides_credit_notes_but_reads_line_credit(db):
    run(db, PS_INVOICE_XML, PS_NOTE_XML)
    run(db, WM_INVOICE_XML, WM_NOTE_XML, owner="other-owner")

    rows = call(
        db,
        "run_sql",
        {
            "select": "SELECT (SELECT count(*) FROM invoice) AS invoices,"
            " (SELECT count(*) FROM invoice_line) AS lines,"
            " (SELECT sum(amount) FROM line_credit) AS credited"
        },
    )["rows"]
    assert rows == [{"invoices": 1, "lines": 2, "credited": "4545.00000"}]


def status(db):
    calls = []

    async def go():
        async with client(db) as session:
            await make_bot(
                session, echo_llm([]), recording_telegram(calls), db
            ).handle_update(update(text="/estado"))

    anyio.run(go)
    return sent_texts(calls)[0]


def test_status_lists_held_and_excess_credit_notes(db):
    over = WM_NOTE_XML.replace(b"303.303", b"999.000").replace(
        WM_NOTE.encode(), b"00000000000000000000000000000000000000000000000013"
    )
    run(db, PS_NOTE_XML, WM_INVOICE_XML, WM_NOTE_XML, over)
    reply = status(db)
    assert "Facturas: 1" in reply
    assert "Notas de crédito retenidas: 1" in reply
    assert "…00000011 — sin vincular — 4545.00000" in reply
    assert "Créditos en exceso: 1" in reply
    assert "…00000013 — 772.721" in reply


def test_status_caps_each_list_with_a_tail(db):
    notes = [
        PS_NOTE_XML.replace(PS_NOTE.encode(), f"{index:050d}".encode())
        for index in range(100, 112)
    ]
    run(db, *notes)
    reply = status(db)
    assert "Notas de crédito retenidas: 12" in reply
    assert reply.count("— sin vincular —") == 10
    assert "y 2 más" in reply


def test_invoice_cap_is_first_come_across_credit_notes(db):
    first = WM_NOTE_XML.replace(b"303.303", b"400.000")
    second = (
        WM_NOTE_XML.replace(WM_NOTE.encode(), b"0" * 48 + b"13")
        .replace(b"2025-11-18T09:00:00", b"2025-11-19T09:00:00")
        .replace(b"303.303", b"200.000")
    )
    run(db, second, WM_INVOICE_XML, first)
    # The earlier note fills the fruta line (303.303) and 96.697 unallocated;
    # the later one gets the remaining 129.582 and its overflow is excess.
    assert credits(db) == [
        (WM_NOTE, 1, WM_INVOICE, 2, Decimal("303.303")),
        (WM_NOTE, 1, WM_INVOICE, None, Decimal("96.697")),
        ("0" * 48 + "13", 1, WM_INVOICE, None, Decimal("129.582")),
    ]
    with psycopg.connect(db) as conn:
        assert dict(conn.execute("SELECT clave, excess FROM credit_note")) == {
            WM_NOTE: Decimal(0),
            "0" * 48 + "13": Decimal("70.418"),
        }


def test_reingesting_a_changed_credit_note_recomputes_allocations(db):
    run(db, PS_INVOICE_XML, PS_NOTE_XML)
    changed = PS_NOTE_XML.replace(b"4545.00000", b"1000.00000")
    run(db, changed)
    assert credits(db) == [(PS_NOTE, 1, PS_INVOICE, 1, Decimal("1000.00000"))]


def test_unallocated_credit_is_inert_when_every_invoice_line_is_ignored(db):
    unmatched = PS_NOTE_XML.replace(
        b"<Codigo>1234567890123</Codigo>", b"<Codigo>5555555555555</Codigo>"
    )
    run(db, PS_INVOICE_XML, unmatched)
    for number in (1, 2):
        call(
            db,
            "ignore_invoice_line",
            {"invoice_clave": PS_INVOICE, "line_number": number},
        )
    assert summary(db, "store") == {}
    assert summary(db, "category") == {}
    invoice = call(db, "get_invoice", {"clave": PS_INVOICE})["invoice"]
    assert invoice["net_total"] == "12706.00"


def test_credit_note_lines_cannot_be_pinned_or_ignored(db):
    run(db, PS_INVOICE_XML, PS_NOTE_XML)

    async def go():
        async with client(db) as session:
            for tool in ("ignore_invoice_line", "unpin_product_match"):
                result = await session.call_tool(
                    tool, {"invoice_clave": PS_NOTE, "line_number": 1}
                )
                assert result.isError
                assert "Invoice Line not found" in result.content[0].text

    anyio.run(go)
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM line_override").fetchone() == (0,)
