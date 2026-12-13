import json
from datetime import UTC, datetime, timedelta

import anyio
import psycopg
from test_mcp import client

from cartiq.embeddings import DIMENSIONS
from cartiq.timezone import COSTA_RICA

NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
CABYS = "2202000000000"


def seed(db):
    """Milk: Walmart 1 L (two purchases) and PriceSmart 2 L, grouped. Rice is
    ungrouped. Returns catalog ids and invoice claves by label."""
    ids, claves = {}, {}
    with psycopg.connect(db) as conn:
        conn.execute(
            "INSERT INTO store (id, name) VALUES"
            " ('walmart', 'Walmart'), ('pricesmart', 'PriceSmart')"
        )
        [canonical] = conn.execute(
            "INSERT INTO canonical_product (created_at) VALUES (%s) RETURNING id",
            (NOW,),
        ).fetchone()
        for key, store, name, size, canon in [
            ("w-milk", "walmart", "Leche Entera", "1 L", canonical),
            ("p-milk", "pricesmart", "Leche Entera Pack", "2 L", canonical),
            ("w-rice", "walmart", "Arroz Tío Pelón", None, None),
        ]:
            [ids[key]] = conn.execute(
                """INSERT INTO catalog_product (store_id, code, name, size,
                       canonical_product_id, fetched_at)
                   VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
                (store, key, name, size, canon, NOW),
            ).fetchone()
        purchases = [
            ("w1", "test-owner", "walmart", "w-milk", "2026-01-10T12:00:00Z", "1200"),
            ("w2", "test-owner", "walmart", "w-milk", "2026-02-10T12:00:00Z", "1000"),
            ("w3", "test-owner", "walmart", "w-milk", "2026-03-01T12:00:00Z", "5"),
            (
                "p1",
                "test-owner",
                "pricesmart",
                "p-milk",
                "2026-02-20T12:00:00Z",
                "1800",
            ),
            ("o1", "other-owner", "pricesmart", "p-milk", "2026-02-21T12:00:00Z", "1"),
            ("r1", "test-owner", "walmart", "w-rice", "2026-02-22T12:00:00Z", "900"),
        ]
        for n, (label, owner, store, product, issued, price) in enumerate(purchases, 1):
            claves[label] = f"{n:050d}"
            [invoice] = conn.execute(
                """INSERT INTO invoice (clave, owner, store_id, document_type,
                       numero_consecutivo, issued_at, currency, total, raw_xml,
                       gmail_message_id, gmail_link)
                   VALUES (%s, %s, %s, 'FE', %s, %s, 'CRC', %s, '', %s, '')
                   RETURNING id""",
                (claves[label], owner, store, str(n), issued, price, str(n)),
            ).fetchone()
            conn.execute(
                """INSERT INTO invoice_line (invoice_id, line_number, cabys_code,
                       commercial_code_type, commercial_code, description,
                       quantity, unit, unit_price, line_total)
                   VALUES (%s, 1, %s, '04', '1', 'LINEA', 1, 'Unid', %s, %s)""",
                (invoice, CABYS, price, price),
            )
            conn.execute(
                "INSERT INTO product_match VALUES (%s, 1, %s, 'test', 'k', %s)",
                (invoice, ids[product], NOW),
            )
    return ids, claves


def compare(db, query, **kwargs):
    async def run():
        async with client(db) as session:
            result = await session.call_tool(
                "compare_prices", {"query": query, **kwargs}
            )
            assert not result.isError
            return json.loads(result.content[0].text)

    return anyio.run(run)


def ignore(db, clave):
    with psycopg.connect(db) as conn:
        conn.execute(
            "INSERT INTO line_override (invoice_clave, line_number, ignored)"
            " VALUES (%s, 1, true)",
            (clave,),
        )


def test_cross_store_latest_lowest_and_normalized_prices(db):
    seed(db)
    # w3 (5 colones) is a pricing error the owner ignored.
    ignore(db, f"{3:050d}")

    result = compare(db, "leche")

    assert result["has_more"] is False
    [group] = result["groups"]
    assert group["product_group"].startswith("c")
    assert group["name"] == "Leche Entera"
    assert group["cross_store"] is True
    stores = {s["store"]: s for s in group["stores"]}
    walmart, pricesmart = stores["Walmart"], stores["PriceSmart"]
    assert walmart["latest"] == {
        "date": "2026-02-10",
        "unit_price": "1000",
        "currency": "CRC",
        "price_per": {"amount": "1000.00000", "unit": "L"},
    }
    assert walmart["lowest"] == walmart["latest"]
    assert pricesmart["latest"] == {
        "date": "2026-02-20",
        "unit_price": "1800",
        "currency": "CRC",
        "price_per": {"amount": "900.00000", "unit": "L"},
    }


def test_lowest_is_earlier_than_latest(db):
    seed(db)
    with psycopg.connect(db) as conn:
        conn.execute(
            "UPDATE invoice_line SET unit_price = 1500 WHERE invoice_id ="
            " (SELECT id FROM invoice WHERE clave = %s)",
            (f"{3:050d}",),
        )

    walmart = {s["store"]: s for s in compare(db, "leche")["groups"][0]["stores"]}[
        "Walmart"
    ]

    assert walmart["latest"]["date"] == "2026-03-01"
    assert walmart["latest"]["unit_price"] == "1500"
    assert walmart["lowest"]["date"] == "2026-02-10"
    assert walmart["lowest"]["unit_price"] == "1000"


def test_ungrouped_product_is_not_cross_store_and_omits_normalized_price(db):
    seed(db)

    result = compare(db, "arroz")

    [group] = result["groups"]
    assert group["product_group"].startswith("p")
    assert group["cross_store"] is False
    [store] = group["stores"]
    assert store["store"] == "Walmart"
    assert store["latest"] == {
        "date": "2026-02-22",
        "unit_price": "900",
        "currency": "CRC",
    }


def test_ignored_line_is_excluded(db):
    _, claves = seed(db)
    ignore(db, claves["w3"])

    walmart = {s["store"]: s for s in compare(db, "leche")["groups"][0]["stores"]}[
        "Walmart"
    ]

    assert walmart["latest"]["date"] == "2026-02-10"
    assert walmart["lowest"]["unit_price"] == "1000"


def test_other_owner_purchases_are_never_counted(db):
    seed(db)

    result = compare(db, "leche", store="pricesmart")
    [pricesmart] = [
        s for s in result["groups"][0]["stores"] if s["store"] == "PriceSmart"
    ]
    assert pricesmart["latest"]["unit_price"] == "1800"

    other = compare(db, "leche")["groups"][0]["stores"]
    assert all(s["latest"]["unit_price"] != "1" for s in other)


def test_tool_is_read_only(db):
    async def run():
        async with client(db) as session:
            tools = await session.list_tools()
            tool = next(t for t in tools.tools if t.name == "compare_prices")
            assert tool.annotations.readOnlyHint is True
            assert tool.annotations.openWorldHint is False

    anyio.run(run)


def test_empty_query_is_rejected(db):
    async def run():
        async with client(db) as session:
            result = await session.call_tool("compare_prices", {"query": " "})
            assert result.isError

    anyio.run(run)


def test_currencies_at_one_store_are_summarized_separately(db):
    seed(db)
    with psycopg.connect(db) as conn:
        [product] = conn.execute(
            "SELECT id FROM catalog_product WHERE code = 'w-milk'"
        ).fetchone()
        [invoice] = conn.execute(
            """INSERT INTO invoice (clave, owner, store_id, document_type,
                   numero_consecutivo, issued_at, currency, total, raw_xml,
                   gmail_message_id, gmail_link)
               VALUES (%s, 'test-owner', 'walmart', 'FE', 'u', %s, 'USD', 5, '',
                   'u', '') RETURNING id""",
            (f"{99:050d}", "2026-02-15T12:00:00Z"),
        ).fetchone()
        conn.execute(
            """INSERT INTO invoice_line (invoice_id, line_number, cabys_code,
                   commercial_code_type, commercial_code, description,
                   quantity, unit, unit_price, line_total)
               VALUES (%s, 1, %s, '04', '1', 'LINEA', 1, 'Unid', 5, 5)""",
            (invoice, CABYS),
        )
        conn.execute(
            "INSERT INTO product_match VALUES (%s, 1, %s, 'test', 'k', %s)",
            (invoice, product, NOW),
        )

    [group] = compare(db, "leche")["groups"]

    walmart = [s for s in group["stores"] if s["store"] == "Walmart"]
    assert {s["latest"]["currency"]: s for s in walmart}.keys() == {"CRC", "USD"}
    by_currency = {s["latest"]["currency"]: s for s in walmart}
    assert by_currency["USD"]["lowest"]["unit_price"] == "5"
    assert by_currency["CRC"]["lowest"]["unit_price"] == "5"
    assert all(s["lowest"]["currency"] == s["latest"]["currency"] for s in walmart)
    assert group["cross_store"] is True


def test_pinned_line_counts_under_its_pinned_product(db):
    ids, claves = seed(db)
    ignore(db, claves["w3"])

    async def run():
        async with client(db) as session:
            result = await session.call_tool(
                "pin_product_match",
                {
                    "invoice_clave": claves["r1"],
                    "line_number": 1,
                    "catalog_product_id": ids["w-milk"],
                },
            )
            assert not result.isError
            result = await session.call_tool("compare_prices", {"query": "leche"})
            return json.loads(result.content[0].text)

    [group] = anyio.run(run)["groups"]
    walmart = next(s for s in group["stores"] if s["store"] == "Walmart")
    assert walmart["lowest"]["unit_price"] == "900"
    assert walmart["lowest"]["date"] == "2026-02-22"


def set_current(db, code, price, *, age_days=0, currency="CRC", unavailable=False):
    """Give a seeded Catalog Product a refreshed price (as the daily job does)."""
    checked = datetime.now(UTC) - timedelta(days=age_days)
    with psycopg.connect(db) as conn:
        [pid] = conn.execute(
            "SELECT id FROM catalog_product WHERE code = %s", (code,)
        ).fetchone()
        conn.execute(
            """UPDATE catalog_product SET latest_price = %s, price_checked_at = %s,
                   unavailable_since = %s WHERE id = %s""",
            (price, checked, checked if unavailable else None, pid),
        )
        conn.execute(
            "INSERT INTO catalog_price VALUES (%s, %s, %s, %s)",
            (pid, price, currency, checked),
        )


def stores_of(result):
    [group] = result["groups"]
    return group, {s["store"]: s for s in group["stores"]}


def test_current_price_with_checked_date_and_no_hint_when_close(db):
    seed(db)
    set_current(db, "w-milk", "1000")  # 1000/L
    set_current(db, "p-milk", "1980")  # 990/L: only 1% cheaper

    group, stores = stores_of(compare(db, "leche"))

    today = datetime.now(COSTA_RICA).date().isoformat()
    assert stores["Walmart"]["current_price"] == {
        "price": "1000",
        "currency": "CRC",
        "checked": today,
        "price_per": {"amount": "1000.00000", "unit": "L"},
    }
    assert stores["PriceSmart"]["current_price"]["price"] == "1980"
    assert "cheaper_at" not in group


def test_cheaper_at_when_another_store_is_five_percent_cheaper(db):
    seed(db)
    ignore(db, f"{3:050d}")  # the 5 colones pricing error
    set_current(db, "w-milk", "1000")
    set_current(db, "p-milk", "1800")  # 900/L: 10% cheaper

    group, _ = stores_of(compare(db, "leche"))

    # The latest purchase was at PriceSmart (Feb 20 > Feb 10); Walmart is dearer.
    assert "cheaper_at" not in group
    set_current(db, "p-milk", "2200")  # 1100/L: Walmart now 9.1% cheaper
    group, _ = stores_of(compare(db, "leche"))
    assert group["cheaper_at"] == {
        "store": "Walmart",
        "price_per": {"amount": "1000.00000", "unit": "L"},
        "currency": "CRC",
        "than_store": "PriceSmart",
        "saving_percent": "9.1",
    }


def test_stale_or_unavailable_prices_are_left_out(db):
    seed(db)
    set_current(db, "w-milk", "1000", age_days=4)
    set_current(db, "p-milk", "1000", unavailable=True)

    group, stores = stores_of(compare(db, "leche"))

    assert "current_price" not in stores["Walmart"]
    assert "current_price" not in stores["PriceSmart"]
    assert "cheaper_at" not in group


def test_no_hint_across_currencies(db):
    seed(db)
    set_current(db, "w-milk", "1", currency="USD")
    set_current(db, "p-milk", "2200")

    group, stores = stores_of(compare(db, "leche"))

    assert stores["Walmart"]["current_price"]["currency"] == "USD"
    assert "cheaper_at" not in group


def test_store_with_only_a_current_price_is_listed(db):
    seed(db)
    ignore(db, f"{3:050d}")
    with psycopg.connect(db) as conn:
        conn.execute("INSERT INTO store (id, name) VALUES ('mas', 'MasxMenos')")
        [canon] = conn.execute(
            "SELECT canonical_product_id FROM catalog_product WHERE code='w-milk'"
        ).fetchone()
        conn.execute(
            """INSERT INTO catalog_product (store_id, code, name, size,
                   canonical_product_id, fetched_at)
               VALUES ('mas', 'm-milk', 'Leche', '1 L', %s, %s)""",
            (canon, NOW),
        )
    set_current(db, "p-milk", "2200")
    set_current(db, "m-milk", "900")

    group, stores = stores_of(compare(db, "leche"))

    assert stores["MasxMenos"]["current_price"]["price"] == "900"
    assert "latest" not in stores["MasxMenos"]
    assert group["cross_store"] is True  # purchases only: still two Stores
    assert group["cheaper_at"]["store"] == "MasxMenos"


def test_product_without_price_history_is_priced_in_catalog_currency(db):
    seed(db)
    with psycopg.connect(db) as conn:
        conn.execute(
            """UPDATE catalog_product SET latest_price = 1000, price_checked_at = now()
               WHERE code = 'w-milk'"""
        )

    _, stores = stores_of(compare(db, "leche"))

    assert stores["Walmart"]["current_price"]["currency"] == "CRC"


def embed(db, code, *parts):
    """Store a unit-ish vector: parts are weights on axes 0, 1, ..."""
    vector = [0.0] * DIMENSIONS
    for axis, weight in enumerate(parts):
        vector[axis] = weight
    with psycopg.connect(db) as conn:
        conn.execute(
            "UPDATE catalog_product SET embedding = %s::halfvec WHERE code = %s",
            (str(vector), code),
        )


def add_product(db, store, code, name, size="1 kg", price=None):
    with psycopg.connect(db) as conn:
        conn.execute(
            "INSERT INTO store (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (store, store.title()),
        )
        conn.execute(
            """INSERT INTO catalog_product (store_id, code, name, size, fetched_at,
                   latest_price, price_checked_at)
               VALUES (%s, %s, %s, %s, %s, %s, CASE WHEN %s::numeric IS NULL
                   THEN NULL ELSE now() END)""",
            (store, code, name, size, NOW, price, price),
        )


def test_similar_elsewhere_guesses_for_single_store_groups(db):
    seed(db)
    embed(db, "w-rice", 1.0)
    add_product(db, "mas", "m-rice", "Arroz Pozuelo", price="1500")
    embed(db, "m-rice", 0.8, 0.6)  # similarity 0.80
    add_product(db, "mas", "m-far", "Frijoles")
    embed(db, "m-far", 0.5, 0.866)  # 0.50: below threshold
    add_product(db, "mas", "m-stale", "Arroz Viejo")
    embed(db, "m-stale", 0.9, 0.436)  # ~0.90, no price

    [group] = compare(db, "arroz")["groups"]

    assert group["cross_store"] is False
    assert group["similar_elsewhere"] == [
        {
            "name": "Arroz Viejo",
            "store": "Mas",
            "similarity": "0.90",
            "guess": True,
        },
        {
            "name": "Arroz Pozuelo",
            "store": "Mas",
            "similarity": "0.80",
            "guess": True,
            "current_price": {
                "price": "1500",
                "currency": "CRC",
                "checked": group["similar_elsewhere"][1]["current_price"]["checked"],
                "price_per": {"amount": "1500.00000", "unit": "kg"},
            },
        },
    ]
    assert "cheaper_at" not in group


def test_guesses_are_limited_per_store_and_skip_bought_stores(db):
    seed(db)
    embed(db, "w-rice", 1.0)
    for n in range(5):
        add_product(db, "mas", f"m{n}", f"Arroz {n}")
        embed(db, f"m{n}", 0.9 - n * 0.01, 0.4)
    add_product(db, "walmart", "w-other", "Arroz Otro")  # bought-at Store
    embed(db, "w-other", 0.95, 0.3)

    [group] = compare(db, "arroz")["groups"]

    assert [g["name"] for g in group["similar_elsewhere"]] == [
        "Arroz 0",
        "Arroz 1",
        "Arroz 2",
    ]


def test_no_guesses_without_embedding_or_for_cross_store_groups(db):
    seed(db)
    add_product(db, "mas", "m-rice", "Arroz Pozuelo")
    embed(db, "m-rice", 1.0)
    embed(db, "w-milk", 1.0)
    embed(db, "p-milk", 1.0)

    rice = compare(db, "arroz")["groups"][0]
    milk = compare(db, "leche")["groups"][0]

    assert "similar_elsewhere" not in rice  # rice has no embedding
    assert milk["cross_store"] is True and "similar_elsewhere" not in milk


def test_cheaper_at_function():
    from decimal import Decimal

    from cartiq.prices import Offer, cheaper_at

    base = Offer("A", Decimal(100), "kg", "CRC")
    assert cheaper_at(base, [Offer("B", Decimal(95), "kg", "CRC")]).store == "B"
    assert cheaper_at(base, [Offer("B", Decimal("95.01"), "kg", "CRC")]) is None
    assert cheaper_at(base, [Offer("B", Decimal(1), "L", "CRC")]) is None
    assert cheaper_at(base, [Offer("B", Decimal(1), "kg", "USD")]) is None
    best = cheaper_at(
        base,
        [
            Offer("B", Decimal(90), "kg", "CRC"),
            Offer("C", Decimal(80), "kg", "CRC"),
        ],
    )
    assert best.store == "C"
