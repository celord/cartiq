import json
from datetime import UTC, datetime, time, timedelta

import anyio
import psycopg
from test_compare_prices import CABYS
from test_mcp import client
from test_price_drops import observe

from cartiq.timezone import COSTA_RICA


def suggestions(db):
    async def run():
        async with client(db) as session:
            result = await session.call_tool("shopping_suggestions", {})
            assert not result.isError
            return json.loads(result.content[0].text)

    return anyio.run(run)


def seed(db, purchases, size="1 L"):
    """Milk (Walmart, grouped with PriceSmart's) bought on the given
    (days_ago, quantity[, owner]) purchases. Returns the clave per purchase."""
    claves = []
    now = datetime.now(UTC)
    with psycopg.connect(db) as conn:
        conn.execute(
            "INSERT INTO store (id, name) VALUES"
            " ('walmart', 'Walmart'), ('pricesmart', 'PriceSmart')"
        )
        [canonical] = conn.execute(
            "INSERT INTO canonical_product (created_at) VALUES (%s) RETURNING id",
            (now,),
        ).fetchone()
        ids = {}
        for code, store, name, product_size in [
            ("w-milk", "walmart", "Leche Entera", size),
            ("p-milk", "pricesmart", "Leche Entera Pack", "1 L"),
        ]:
            [ids[code]] = conn.execute(
                """INSERT INTO catalog_product (store_id, code, name, size,
                       canonical_product_id, fetched_at)
                   VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
                (store, code, name, product_size, canonical, now),
            ).fetchone()
        for n, (days_ago, quantity, *rest) in enumerate(purchases, 1):
            owner = rest[0] if rest else "test-owner"
            clave = f"{n:050d}"
            claves.append(clave)
            [invoice] = conn.execute(
                """INSERT INTO invoice (clave, owner, store_id, document_type,
                       numero_consecutivo, issued_at, currency, total, raw_xml,
                       gmail_message_id, gmail_link)
                   VALUES (%s, %s, 'walmart', 'FE', %s, %s, 'CRC', 1000, '', %s, '')
                   RETURNING id""",
                (clave, owner, str(n), now - timedelta(days=days_ago), str(n)),
            ).fetchone()
            conn.execute(
                """INSERT INTO invoice_line (invoice_id, line_number, cabys_code,
                       commercial_code_type, commercial_code, description,
                       quantity, unit, unit_price, line_total)
                   VALUES (%s, 1, %s, '04', '1', 'LINEA', %s, 'Unid', 1000, 1000)""",
                (invoice, CABYS, quantity),
            )
            conn.execute(
                "INSERT INTO product_match VALUES (%s, 1, %s, 'test', 'k', %s)",
                (invoice, ids["w-milk"], now),
            )
    return claves


def test_group_is_due_at_ninety_percent_of_the_median_gap(db):
    # Gaps 10 and 10 days: median 10, due once 9 days have passed.
    seed(db, [(29, 1), (19, 3), (9, 2)])

    [item] = suggestions(db)["suggestions"]

    assert item["name"] == "Leche Entera"
    assert item["product_group"].startswith("c")
    assert item["days_since_last"] == 9
    assert item["median_gap_days"] == "10"
    assert item["typical_quantity"] == "2"
    assert item["cheapest_store"] is None


def test_not_due_before_ninety_percent(db):
    seed(db, [(28, 1), (18, 1), (8, 1)])  # due at 9 days, 8 have passed

    assert suggestions(db)["suggestions"] == []


def test_fewer_than_three_purchases_never_suggest(db):
    seed(db, [(100, 1), (50, 1)])

    assert suggestions(db)["suggestions"] == []


def test_same_day_purchases_count_once(db):
    # Three invoices but only two distinct days.
    seed(db, [(40, 1), (40, 1), (20, 1)])

    assert suggestions(db)["suggestions"] == []


def test_purchases_older_than_twelve_months_do_not_count(db):
    seed(db, [(500, 1), (480, 1), (460, 1), (10, 1)])

    assert suggestions(db)["suggestions"] == []


def test_ignored_and_other_owner_lines_do_not_count(db):
    claves = seed(db, [(29, 1), (19, 1), (9, 1), (5, 1, "other-owner")])
    with psycopg.connect(db) as conn:
        conn.execute(
            "INSERT INTO line_override (invoice_clave, line_number, ignored)"
            " VALUES (%s, 1, true)",
            (claves[0],),
        )

    assert suggestions(db)["suggestions"] == []


def test_fully_credited_lines_do_not_count(db):
    claves = seed(db, [(29, 1), (19, 1), (9, 1)])
    with psycopg.connect(db) as conn:
        conn.execute(
            "INSERT INTO line_credit (credit_clave, credit_line, invoice_clave,"
            " invoice_line, amount) VALUES (%s, 1, %s, 1, 1000)",
            (claves[1], claves[0]),
        )

    assert suggestions(db)["suggestions"] == []


def test_cheapest_store_comes_from_fresh_current_prices(db):
    seed(db, [(29, 1), (19, 1), (9, 1)])
    observe(db, "w-milk", "1000")
    observe(db, "p-milk", "800")  # 20% below Walmart, where it was last bought

    [item] = suggestions(db)["suggestions"]

    assert item["cheapest_store"]["store"] == "PriceSmart"
    assert item["cheapest_store"]["price_per"] == {"amount": "800.00000", "unit": "L"}
    assert item["cheapest_store"]["than_store"] == "Walmart"


def test_stale_current_prices_give_no_cheapest_store(db):
    seed(db, [(29, 1), (19, 1), (9, 1)])
    observe(db, "w-milk", "1000", days_ago=10)
    observe(db, "p-milk", "800", days_ago=10)

    [item] = suggestions(db)["suggestions"]

    assert item["cheapest_store"] is None


def test_days_are_counted_in_costa_rica_time(db):
    # 02:00 UTC is 20:00 the previous day in Costa Rica (UTC-6).
    today = datetime.now(COSTA_RICA).date()
    seed(db, [(30, 1), (20, 1), (1, 1)])
    with psycopg.connect(db) as conn:
        conn.execute(
            "UPDATE invoice SET issued_at = %s WHERE clave = %s",
            (
                datetime.combine(today - timedelta(days=9), time(2), UTC),
                f"{3:050d}",
            ),
        )

    [item] = suggestions(db)["suggestions"]

    # Local day is today-10, so 10 days since last; gaps 10 and 10... first
    # purchase at -30 and second at -20 local, third at -10 local.
    assert item["days_since_last"] == 10


def add_walmart_size(db, code, size):
    with psycopg.connect(db) as conn:
        [canonical] = conn.execute(
            "SELECT canonical_product_id FROM catalog_product WHERE code = 'w-milk'"
        ).fetchone()
        conn.execute(
            """INSERT INTO catalog_product (store_id, code, name, size,
                   canonical_product_id, fetched_at)
               VALUES ('walmart', %s, 'Leche Grande', %s, %s, now())""",
            (code, size, canonical),
        )


def test_hint_baseline_is_the_lowest_offer_at_the_last_store(db):
    seed(db, [(29, 1), (19, 1), (9, 1)])
    add_walmart_size(db, "w-big", "2 L")
    observe(db, "w-milk", "1000")  # 1000/L, first by row order
    observe(db, "w-big", "1800")  # 900/L: Walmart's lowest
    observe(db, "p-milk", "920")  # 8% below 1000/L but dearer than 900/L

    [item] = suggestions(db)["suggestions"]

    assert item["cheapest_store"]["store"] == "Walmart"
    assert item["cheapest_store"]["price_per"] == {"amount": "900.00000", "unit": "L"}


def test_cheapest_store_is_the_last_store_when_it_is_already_cheapest(db):
    seed(db, [(29, 1), (19, 1), (9, 1)])
    observe(db, "w-milk", "800")
    observe(db, "p-milk", "1000")

    [item] = suggestions(db)["suggestions"]

    assert item["cheapest_store"] == {
        "store": "Walmart",
        "price_per": {"amount": "800.00000", "unit": "L"},
        "currency": "CRC",
    }


def test_typical_quantity_sums_each_purchase_day(db):
    # Days: 3 + 3 (two lines on one day) = 6, then 2, then 4: median 4.
    seed(db, [(30, 3), (30, 3), (20, 2), (10, 4)])

    [item] = suggestions(db)["suggestions"]

    assert item["typical_quantity"] == "4"
