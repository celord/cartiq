"""Canonical Product grouping: the pairing rule, the pass, and MCP surfacing."""

import json
import math
import sys
from datetime import UTC, datetime

import anyio
import psycopg
import pytest
from fake_embeddings import FakeEmbeddings
from test_mcp import client

from cartiq.embeddings import embed_catalog_products
from cartiq.grouping import Candidate, group_catalog_products, pair_products
from cartiq.worker import Worker

CABYS = "2211100000000"


def unit(*values: float) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values))
    return [v / norm for v in values]


def product(id, store, *, cabys=CABYS, brand="Dos Pinos", size="1 L", vector=None):
    return Candidate(id, store, cabys, brand, size, vector or unit(1, 0, 0))


def test_same_item_across_stores_pairs():
    assert pair_products(
        [product(1, "walmart"), product(2, "pricesmart", brand=" DÓS PINOS ")]
    ) == [(1, 2)]


def test_sizes_in_different_units_match_within_two_percent():
    assert pair_products(
        [product(1, "walmart", size="1 L"), product(2, "pricesmart", size="1000ml")]
    ) == [(1, 2)]


@pytest.mark.parametrize(
    "other",
    [
        product(2, "pricesmart", size="2 L"),
        product(2, "pricesmart", brand="Sula"),
        product(2, "pricesmart", cabys="2211100000001"),
        product(2, "walmart"),
        product(2, "pricesmart", vector=unit(1, 0.5, 0)),
        product(2, "pricesmart", cabys=None),
    ],
    ids=["size", "brand", "cabys", "same-store", "below-threshold", "no-cabys"],
)
def test_different_products_stay_apart(other):
    assert pair_products([product(1, "walmart"), other]) == []


def test_missing_brand_needs_the_stricter_threshold():
    close = unit(1, 0.35, 0)  # cosine ~0.944: >= 0.92 but < 0.95
    assert pair_products(
        [product(1, "walmart"), product(2, "pricesmart", vector=close)]
    ) == [(1, 2)]
    assert (
        pair_products(
            [product(1, "walmart"), product(2, "pricesmart", brand=None, vector=close)]
        )
        == []
    )


def test_only_mutual_best_candidates_pair():
    products = [
        product(1, "walmart", vector=unit(1, 0, 0)),
        product(2, "pricesmart", vector=unit(1, 0.2, 0)),
        product(3, "walmart", vector=unit(1, 0.2, 0)),
    ]
    # 2's best Walmart candidate is 3, so 1 and 2 never pair.
    assert pair_products(products) == [(2, 3)]


NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
MILK = "Leche Entera Dos Pinos"


def seed_purchases(db):
    """Owner test-owner buys the same milk at Walmart and PriceSmart; another
    owner buys it at PriceSmart. Rice is unrelated and stays alone."""
    with psycopg.connect(db) as conn:
        conn.execute(
            "INSERT INTO store (id, name) VALUES"
            " ('walmart', 'Walmart'), ('pricesmart', 'PriceSmart')"
        )
        products = {}
        for key, store, name, brand, size in [
            ("w-milk", "walmart", MILK, "Dos Pinos", "1.00 L"),
            ("p-milk", "pricesmart", MILK, "DOS PINOS", "1000ml"),
            ("w-rice", "walmart", "Arroz Tío Pelón", "Tío Pelón", "1 kg"),
        ]:
            [products[key]] = conn.execute(
                """INSERT INTO catalog_product (store_id, code, name, brand, size,
                       fetched_at) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
                (store, key, name, brand, size, NOW),
            ).fetchone()
        for n, (owner, store, product, cabys, description, total) in enumerate(
            [
                ("test-owner", "walmart", "w-milk", CABYS, "LECHE DP 1L", "900.50"),
                (
                    "test-owner",
                    "pricesmart",
                    "p-milk",
                    CABYS,
                    "ENTERA 1000ML",
                    "850.25",
                ),
                ("other-owner", "pricesmart", "p-milk", CABYS, "ENTERA 1000ML", "1.00"),
                ("test-owner", "walmart", "w-rice", "2311000000000", "ARROZ", "1200"),
            ]
        ):
            [invoice] = conn.execute(
                """INSERT INTO invoice (clave, owner, store_id, document_type,
                       numero_consecutivo, issued_at, currency, total, raw_xml,
                       gmail_message_id, gmail_link)
                   VALUES (%s, %s, %s, 'FE', %s, %s, 'CRC', %s, '', %s, '')
                   RETURNING id""",
                (f"{n:050d}", owner, store, str(n), NOW, total, str(n)),
            ).fetchone()
            conn.execute(
                """INSERT INTO invoice_line (invoice_id, line_number, cabys_code,
                       commercial_code_type, commercial_code, description,
                       quantity, unit, unit_price, line_total)
                   VALUES (%s, 1, %s, '04', '1', %s, 1, 'Unid', %s, %s)""",
                (invoice, cabys, description, total, total),
            )
            conn.execute(
                """INSERT INTO product_match VALUES (%s, 1, %s, 'test', 'k', %s)""",
                (invoice, products[product], NOW),
            )
    embed_catalog_products(db, FakeEmbeddings())
    return products


def canonical_ids(db) -> dict[str, int | None]:
    with psycopg.connect(db) as conn:
        return dict(
            conn.execute("SELECT code, canonical_product_id FROM catalog_product")
        )


def test_grouping_pass_is_idempotent_and_never_merges_unrelated(db):
    seed_purchases(db)

    assert group_catalog_products(db, now=NOW) == 2
    assert group_catalog_products(db, now=NOW) == 0

    ids = canonical_ids(db)
    assert ids["w-milk"] is not None and ids["w-milk"] == ids["p-milk"]
    assert ids["w-rice"] is None


def test_worker_groups_after_embedding(db):
    seed_purchases(db)
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE catalog_product SET embedding = NULL")

    Worker(db, owner="test-owner", catalogs={}, embedder=FakeEmbeddings()).run_match()

    ids = canonical_ids(db)
    assert ids["w-milk"] is not None and ids["w-milk"] == ids["p-milk"]


def call(db, tool, arguments, owner="test-owner"):
    async def run():
        async with client(db, owner=owner) as session:
            result = await session.call_tool(tool, arguments)
            assert not result.isError, result.content[0].text
            return json.loads(result.content[0].text)

    return anyio.run(run)


def test_price_history_counts_the_same_item_across_stores_for_the_owner(db):
    seed_purchases(db)
    group_catalog_products(db, now=NOW)

    # The query only hits the PriceSmart line; its Canonical Product widens it.
    purchases = call(db, "price_history", {"query": "1000ml"})["purchases"]

    assert sorted((p["store"], p["amount_paid"]) for p in purchases) == [
        ("PriceSmart", "850.25"),
        ("Walmart", "900.50"),
    ]
    assert len({p["product_group"] for p in purchases}) == 1


def test_spending_summary_by_product_merges_stores_and_stays_owner_scoped(db):
    seed_purchases(db)
    group_catalog_products(db, now=NOW)

    def summary(owner):
        result = call(db, "spending_summary", {"group_by": "product"}, owner=owner)
        return [
            {k: v for k, v in g.items() if k != "product_group"}
            for g in result["groups"]
        ]

    groups = summary("test-owner")
    other = {"groups": summary("other-owner")}

    assert groups == [
        {"group": "Arroz Tío Pelón", "total": "1200", "currency": "CRC"},
        {"group": MILK, "total": "1750.75", "currency": "CRC"},
    ]
    assert other["groups"] == [{"group": MILK, "total": "1.00", "currency": "CRC"}]
    history = call(db, "price_history", {"query": "leche dp"}, owner="other-owner")
    assert [(p["store"], p["amount_paid"]) for p in history["purchases"]] == [
        ("PriceSmart", "1.00")
    ]


def test_cli_group_is_idempotent(db, monkeypatch, capsys):
    seed_purchases(db)
    monkeypatch.setattr(sys, "argv", ["cartiq", "group", "--database-url", db])
    from cartiq.cli import main

    main()
    main()

    out = capsys.readouterr().out.splitlines()
    assert out == [
        "Grouped 2 Catalog Products into Canonical Products.",
        "Grouped 0 Catalog Products into Canonical Products.",
    ]


def add_purchase(db, n, store, description, total, product_code=None, cabys=None):
    """One test-owner line, matched to *product_code* when given."""
    with psycopg.connect(db) as conn:
        [invoice] = conn.execute(
            """INSERT INTO invoice (clave, owner, store_id, document_type,
                   numero_consecutivo, issued_at, currency, total, raw_xml,
                   gmail_message_id, gmail_link)
               VALUES (%s, 'test-owner', %s, 'FE', %s, %s, 'CRC', %s, '', %s, '')
               RETURNING id""",
            (f"{n:050d}", store, str(n), NOW, total, str(n)),
        ).fetchone()
        conn.execute(
            """INSERT INTO invoice_line (invoice_id, line_number, cabys_code,
                   commercial_code_type, commercial_code, description,
                   quantity, unit, unit_price, line_total)
               VALUES (%s, 1, %s, '04', '1', %s, 1, 'Unid', %s, %s)""",
            (invoice, cabys, description, total, total),
        )
        if product_code is not None:
            conn.execute(
                """INSERT INTO product_match SELECT %s, 1, id, 'test', 'k', %s
                   FROM catalog_product WHERE code = %s""",
                (invoice, NOW, product_code),
            )


def test_spending_summary_by_product_keeps_same_named_items_apart(db):
    seed_purchases(db)
    group_catalog_products(db, now=NOW)
    rice = "Arroz Tío Pelón"
    with psycopg.connect(db) as conn:
        conn.execute(
            """INSERT INTO catalog_product (store_id, code, name, fetched_at)
               VALUES ('pricesmart', 'p-rice', %s, %s)""",
            (rice, NOW),
        )
    add_purchase(db, 100, "pricesmart", "ARROZ PS", "500", "p-rice")
    add_purchase(db, 101, "walmart", rice, "7")

    groups = call(db, "spending_summary", {"group_by": "product"})["groups"]

    rice_rows = sorted(
        (g["total"], g["product_group"]) for g in groups if g["group"] == rice
    )
    assert [total for total, _ in rice_rows] == ["1200", "500", "7"]
    assert len({key for _, key in rice_rows}) == 3
    assert [g["total"] for g in groups if g["group"] == MILK] == ["1750.75"]


def test_a_pass_with_nothing_pending_compares_nothing(db, monkeypatch):
    seed_purchases(db)
    group_catalog_products(db, now=NOW)

    def fail(*_):
        raise AssertionError("compared products with nothing pending")

    monkeypatch.setattr("cartiq.grouping.pair_products", fail)
    assert group_catalog_products(db, now=NOW) == 0


def test_a_new_store_product_joins_the_existing_group(db):
    seed_purchases(db)
    group_catalog_products(db, now=NOW)
    with psycopg.connect(db) as conn:
        conn.execute("INSERT INTO store (id, name) VALUES ('mas', 'MasxMenos')")
        conn.execute(
            """INSERT INTO catalog_product (store_id, code, name, brand, size,
                   fetched_at) VALUES ('mas', 'm-milk', %s, 'Dos Pinos', '1.00 L', %s)""",
            (MILK, NOW),
        )
    add_purchase(db, 200, "mas", "LECHE", "880", "m-milk", cabys=CABYS)
    embed_catalog_products(db, FakeEmbeddings())

    assert group_catalog_products(db, now=NOW) == 1
    ids = canonical_ids(db)
    assert ids["m-milk"] == ids["w-milk"] == ids["p-milk"]


def test_concurrent_passes_are_serialized_by_an_advisory_lock(db):
    import threading

    from cartiq import grouping

    seed_purchases(db)
    done = threading.Event()
    with psycopg.connect(db) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (grouping.GROUPING_LOCK,))
        thread = threading.Thread(
            target=lambda: (group_catalog_products(db, now=NOW), done.set())
        )
        thread.start()
        assert not done.wait(0.5)
    thread.join(5)
    assert done.is_set()
