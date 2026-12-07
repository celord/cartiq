"""find_cleanup_candidates: the clean-up workflow's read tool (issue #43)."""

import json
from datetime import UTC, datetime, timedelta

import anyio
import psycopg
from fake_embeddings import outage
from test_fallback_matching import TableEmbedder, axis
from test_mcp import client

NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)


def seed(db):
    """Two invoices (old: ARROZ matched by llm + LECHE unmatched; new: PAN
    unmatched, JABON pinned, TE ignored) plus another owner's unmatched line."""
    inv = {}
    with psycopg.connect(db) as conn:
        conn.execute("INSERT INTO store (id, name) VALUES ('walmart', 'Walmart')")
        conn.execute("INSERT INTO store (id, name) VALUES ('other', 'Other')")
        for clave, owner, store, day in (
            ("old", "test-owner", "walmart", NOW - timedelta(days=30)),
            ("new", "test-owner", "walmart", NOW),
            ("foreign", "someone-else", "walmart", NOW),
        ):
            invoice = conn.execute(
                """INSERT INTO invoice (clave, owner, store_id, document_type,
                       numero_consecutivo, issued_at, currency, total, raw_xml,
                       gmail_message_id, gmail_link)
                   VALUES (%s, %s, %s, 'FE', '1', %s, 'CRC', 1000, '', %s, 'l')
                   RETURNING id""",
                (clave, owner, store, day, clave),
            ).fetchone()[0]
            lines = {
                "old": ["ARROZ", "LECHE"],
                "new": ["PAN", "JABON", "TE"],
                "foreign": ["LECHE"],
            }[clave]
            for number, description in enumerate(lines, 1):
                conn.execute(
                    """INSERT INTO invoice_line (invoice_id, line_number, cabys_code,
                           commercial_code_type, commercial_code, description,
                           quantity, unit, unit_price, line_total)
                       VALUES (%s, %s, '2211', '04', 'X', %s, 1, 'Unid', 950, 950)""",
                    (invoice, number, description),
                )
            inv[clave] = invoice

        def product(code, name, vector, store="walmart"):
            return conn.execute(
                """INSERT INTO catalog_product (store_id, code, name, brand, size,
                       latest_price, fetched_at, embedding)
                   VALUES (%s, %s, %s, 'Marca', '1 kg', 1250.50, %s, %s::halfvec)
                   RETURNING id""",
                (store, code, name, NOW, str(vector)),
            ).fetchone()[0]

        rice = product("p1", "Arroz Tío Pelón 1kg", axis(0))
        product("p2", "Arroz Otro", axis(0, 1, 0.5))
        product("p3", "Arroz Lejano", axis(2))
        product("p4", "Arroz otra tienda", axis(0), store="other")
        conn.execute(
            """INSERT INTO product_match (invoice_id, line_number,
                   catalog_product_id, method, lookup_key, matched_at)
               VALUES (%s, 1, %s, 'llm', 'p1', %s), (%s, 2, %s, 'manual',
                   'manual', %s)""",
            (inv["old"], rice, NOW, inv["new"], rice, NOW),
        )
        conn.execute(
            """INSERT INTO line_override (invoice_clave, line_number, ignored)
               VALUES ('new', 3, true)"""
        )


def call(db, arguments=None, embedder=None):
    result = {}

    async def run():
        async with client(db, embedder=embedder) as session:
            response = await session.call_tool(
                "find_cleanup_candidates", arguments or {}
            )
            assert not response.isError, response.content
            result.update(json.loads(response.content[0].text))
            tools = {t.name: t for t in (await session.list_tools()).tools}
            result["read_only"] = tools["find_cleanup_candidates"].annotations
            result["read_only"] = result["read_only"].readOnlyHint

    anyio.run(run)
    return result


EMBEDDER = {"PAN": axis(0), "LECHE": axis(5), "ARROZ": axis(0)}


def test_unmatched_first_then_llm_newest_first_without_pinned_ignored_or_foreign(db):
    seed(db)
    result = call(db, embedder=TableEmbedder(EMBEDDER))
    assert result["read_only"] is True
    assert [
        (l["invoice_clave"], l["line_number"], l["description"])
        for l in result["lines"]
    ] == [
        ("new", 1, "PAN"),
        ("old", 2, "LECHE"),
        ("old", 1, "ARROZ"),
    ]
    arroz = result["lines"][2]
    assert arroz["current_match"]["name"] == "Arroz Tío Pelón 1kg"
    assert result["lines"][0]["current_match"] is None
    assert result["lines"][0]["store"] == "Walmart"
    assert result["lines"][0]["date"] == "2026-03-04"


def test_candidates_are_same_store_similar_and_money_is_a_decimal_string(db):
    seed(db)
    result = call(db, embedder=TableEmbedder(EMBEDDER))
    pan, leche, _ = result["lines"]
    assert [c["name"] for c in pan["candidates"]] == [
        "Arroz Tío Pelón 1kg",
        "Arroz Otro",
    ]
    first = pan["candidates"][0]
    assert first["latest_price"] == "1250.50"
    assert {"id", "name", "brand", "size"} <= set(first)
    assert leche["candidates"] == []  # nothing similar enough
    assert "note" not in result


def test_limit_caps_the_lines(db):
    seed(db)
    result = call(db, {"limit": 1}, embedder=TableEmbedder(EMBEDDER))
    assert [l["description"] for l in result["lines"]] == ["PAN"]


def test_without_an_embedder_lines_come_back_with_a_note(db):
    seed(db)
    result = call(db)
    assert len(result["lines"]) == 3
    assert all(line["candidates"] == [] for line in result["lines"])
    assert "search_purchases" in result["note"]


def test_embedding_failure_degrades_like_no_embedder(db):
    seed(db)
    result = call(db, embedder=TableEmbedder({}, error=outage()))
    assert len(result["lines"]) == 3
    assert all(line["candidates"] == [] for line in result["lines"])
    assert "semantic_search" in result["note"]
