"""Chat write tools (ADR-0001, issue #39)."""

import json
from pathlib import Path

import anyio
import psycopg
import pytest
from test_matching import FakeWalmartCatalog
from test_mcp import client

from cartiq.catalog import CatalogProduct, walmart_ean13
from cartiq.fallback import match_fallback
from cartiq.mailbox import FakeMailbox, Message
from cartiq.pipeline import ingest, match_products

CLAVE = "00000000000000000000000000000000000000000000000001"
XML = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
WRITE_TOOLS = {
    "pin_product_match",
    "unpin_product_match",
    "ignore_invoice_line",
    "unignore_invoice_line",
}


def seed(db, owner="test-owner"):
    ingest(db, FakeMailbox([Message("walmart", XML)]), owner=owner)
    with psycopg.connect(db) as conn:
        return conn.execute(
            """INSERT INTO catalog_product (store_id, code, name, fetched_at)
               VALUES ('3102007223', 'manual-1', 'Arroz Tío Pelón', now())
               RETURNING id"""
        ).fetchone()[0]


def data(result):
    assert not result.isError, result.content
    return json.loads(result.content[0].text)


def match_row(db, line=1):
    with psycopg.connect(db) as conn:
        return conn.execute(
            """SELECT m.catalog_product_id, m.method FROM product_match m
               JOIN invoice i ON i.id = m.invoice_id
               WHERE i.clave = %s AND m.line_number = %s""",
            (CLAVE, line),
        ).fetchone()


def changes(db):
    with psycopg.connect(db) as conn:
        return conn.execute(
            "SELECT tool, line_number, old, new FROM change_log ORDER BY id"
        ).fetchall()


def test_write_tools_are_not_read_only_and_reads_stay_read_only(db):
    async def run():
        async with client(db) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert WRITE_TOOLS <= set(tools)
            for name, tool in tools.items():
                read_only = tool.annotations and tool.annotations.readOnlyHint
                assert bool(read_only) is (name not in WRITE_TOOLS), name

    anyio.run(run)


def test_pin_survives_matcher_and_reingest_and_unpin_rematches(db):
    product = seed(db)
    line = {"invoice_clave": CLAVE, "line_number": 1}

    async def run():
        async with client(db) as session:
            result = data(
                await session.call_tool(
                    "pin_product_match", {**line, "catalog_product_id": product}
                )
            )
            assert result["changed"] is True
            assert (
                data(
                    await session.call_tool(
                        "pin_product_match", {**line, "catalog_product_id": product}
                    )
                )["changed"]
                is False
            )
            purchases = data(
                await session.call_tool("search_purchases", {"query": "tio pelon"})
            )["purchases"]
            assert purchases[0]["name"] == "📌 Arroz Tío Pelón"
            assert purchases[0]["line_number"] == 1
            assert purchases[0]["catalog_product_id"] == product
            pinned = data(await session.call_tool("list_pinned", {}))["lines"]
            assert [(p["invoice_clave"], p["line_number"]) for p in pinned] == [
                (CLAVE, 1)
            ]

    anyio.run(run)
    assert match_row(db) == (product, "manual")

    catalog = FakeWalmartCatalog()
    catalog.products[walmart_ean13("0123456789012")] = CatalogProduct(name="Otro")
    match_products(db, {"vtex": catalog})
    assert match_row(db) == (product, "manual")

    ingest(db, FakeMailbox([Message("walmart", XML)]), owner="test-owner")
    assert match_row(db) == (product, "manual")

    async def unpin():
        async with client(db) as session:
            assert data(await session.call_tool("unpin_product_match", line))["changed"]

    anyio.run(unpin)
    assert match_row(db) is None
    match_products(db, {"vtex": catalog})
    assert match_row(db)[1] == "code"
    assert [(tool, n) for tool, n, _, _ in changes(db)] == [
        ("pin_product_match", 1),
        ("unpin_product_match", 1),
    ]
    assert changes(db)[0][3] == {"catalog_product_id": product, "method": "manual"}


def test_ignore_excludes_totals_and_sql_keeps_search_and_survives_reingest(db):
    seed(db)
    line = {"invoice_clave": CLAVE, "line_number": 2}

    async def ignore():
        async with client(db) as session:
            assert data(await session.call_tool("ignore_invoice_line", line))["changed"]
            assert not data(await session.call_tool("ignore_invoice_line", line))[
                "changed"
            ]

    async def check(expected_total, ignored):
        async with client(db) as session:
            groups = data(
                await session.call_tool("spending_summary", {"group_by": "store"})
            )["groups"]
            assert groups[0]["total"] == expected_total
            rows = data(
                await session.call_tool(
                    "run_sql",
                    {"select": "SELECT sum(line_total) AS t FROM invoice_line"},
                )
            )["rows"]
            assert rows[0]["t"] == expected_total
            names = [
                p["name"]
                for p in data(await session.call_tool("search_purchases", {}))[
                    "purchases"
                ]
            ]
            assert any(n.startswith("🚫 ") for n in names) is ignored
            lines = data(await session.call_tool("get_invoice", {"clave": CLAVE}))[
                "invoice"
            ]["lines"]
            assert lines[1]["description"].startswith("🚫 ") is ignored

    anyio.run(ignore)
    anyio.run(check, "226.27900", True)
    ingest(db, FakeMailbox([Message("walmart", XML)]), owner="test-owner")
    anyio.run(check, "226.27900", True)

    async def unignore():
        async with client(db) as session:
            assert data(await session.call_tool("unignore_invoice_line", line))[
                "changed"
            ]
            history = data(await session.call_tool("list_changes", {}))["changes"]
            assert [c["tool"] for c in history] == [
                "unignore_invoice_line",
                "ignore_invoice_line",
            ]

    anyio.run(unignore)
    anyio.run(check, "529.58200", False)


def test_matchers_skip_ignored_lines(db):
    seed(db)

    async def ignore():
        async with client(db) as session:
            for n in (1, 2):
                data(
                    await session.call_tool(
                        "ignore_invoice_line",
                        {"invoice_clave": CLAVE, "line_number": n},
                    )
                )

    anyio.run(ignore)
    catalog = FakeWalmartCatalog()
    catalog.products[walmart_ean13("0123456789012")] = CatalogProduct(name="Arroz")
    match_products(db, {"vtex": catalog})
    assert match_row(db) is None

    class Untouchable:
        def embed(self, texts):
            raise AssertionError("ignored lines reached the fallback")

    with psycopg.connect(db) as conn:
        conn.execute("UPDATE invoice_line SET match_attempted_at = now()")
    assert match_fallback(db, Untouchable(), None, owner="test-owner") == 0


def test_writes_are_owner_scoped(db):
    product = seed(db, owner="other-owner")

    async def run():
        async with client(db) as session:
            for tool, extra in [
                ("pin_product_match", {"catalog_product_id": product}),
                ("ignore_invoice_line", {}),
            ]:
                result = await session.call_tool(
                    tool, {"invoice_clave": CLAVE, "line_number": 1, **extra}
                )
                assert result.isError

    anyio.run(run)
    assert changes(db) == []
    assert match_row(db) is None


def test_pin_requires_existing_catalog_product(db):
    seed(db)

    async def run():
        async with client(db) as session:
            result = await session.call_tool(
                "pin_product_match",
                {
                    "invoice_clave": CLAVE,
                    "line_number": 1,
                    "catalog_product_id": 999999,
                },
            )
            assert result.isError

    anyio.run(run)
    assert changes(db) == []


def test_change_log_is_append_only(db):
    seed(db)

    async def run():
        async with client(db) as session:
            data(
                await session.call_tool(
                    "ignore_invoice_line", {"invoice_clave": CLAVE, "line_number": 1}
                )
            )

    anyio.run(run)
    with psycopg.connect(db) as conn, pytest.raises(psycopg.errors.RaiseException):
        conn.execute("DELETE FROM change_log")


def test_preview_describes_every_write_tool_and_writes_nothing(db):
    product = seed(db)
    line = {"invoice_clave": CLAVE, "line_number": 2}

    async def run():
        async with client(db) as session:
            pin = data(
                await session.call_tool(
                    "pin_product_match",
                    {**line, "catalog_product_id": product, "preview": True},
                )
            )
            assert pin["preview"] == (
                "Línea 2 «FRUTA FICTICIA»: (sin producto) → 📌 Arroz Tío Pelón"
            )
            ignore = data(
                await session.call_tool(
                    "ignore_invoice_line", {**line, "preview": True}
                )
            )
            assert ignore["preview"] == (
                "Línea 2 «FRUTA FICTICIA»: contada en los totales → 🚫 ignorada"
            )
            for tool in ("unpin_product_match", "unignore_invoice_line"):
                # Nothing to undo: the preview says the line stays as it is.
                result = data(await session.call_tool(tool, {**line, "preview": True}))
                assert result["changed"] is False
            unpin_text = data(
                await session.call_tool(
                    "unpin_product_match", {**line, "preview": True}
                )
            )["preview"]
            assert unpin_text.endswith("(sin producto) → (sin producto)")

    anyio.run(run)
    assert match_row(db, 2) is None
    assert changes(db) == []
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM line_override").fetchone()[0] == 0


def test_preview_of_a_pin_and_unpin_shows_the_old_and_new_match(db):
    product = seed(db)
    line = {"invoice_clave": CLAVE, "line_number": 2}

    async def run():
        async with client(db) as session:
            data(
                await session.call_tool(
                    "pin_product_match", {**line, "catalog_product_id": product}
                )
            )
            unpin = data(
                await session.call_tool(
                    "unpin_product_match", {**line, "preview": True}
                )
            )
            assert unpin["preview"] == (
                "Línea 2 «FRUTA FICTICIA»: 📌 Arroz Tío Pelón → (sin producto)"
            )
            assert unpin["changed"] is True

    anyio.run(run)
    assert match_row(db, 2) == (product, "manual")
    assert len(changes(db)) == 1


def test_preview_errors_for_a_missing_line_or_product(db):
    product = seed(db)

    async def run():
        async with client(db) as session:
            for tool, arguments in (
                ("ignore_invoice_line", {"invoice_clave": CLAVE, "line_number": 99}),
                ("ignore_invoice_line", {"invoice_clave": "x" * 50, "line_number": 1}),
                (
                    "pin_product_match",
                    {
                        "invoice_clave": CLAVE,
                        "line_number": 1,
                        "catalog_product_id": product + 1000,
                    },
                ),
            ):
                result = await session.call_tool(tool, {**arguments, "preview": True})
                assert result.isError, (tool, arguments)

    anyio.run(run)
    assert changes(db) == []


def test_preview_is_owner_scoped(db):
    product = seed(db, owner="someone-else")

    async def run():
        async with client(db) as session:
            result = await session.call_tool(
                "pin_product_match",
                {
                    "invoice_clave": CLAVE,
                    "line_number": 1,
                    "catalog_product_id": product,
                    "preview": True,
                },
            )
            assert result.isError

    anyio.run(run)
