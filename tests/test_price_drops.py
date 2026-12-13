import json
from datetime import UTC, datetime, timedelta

import anyio
import psycopg
from test_compare_prices import NOW, ignore, seed
from test_mcp import client

from cartiq.timezone import COSTA_RICA


def drops(db):
    async def run():
        async with client(db) as session:
            result = await session.call_tool("price_drops", {})
            assert not result.isError
            return json.loads(result.content[0].text)

    return anyio.run(run)


def observe(db, code, price, *, days_ago=0, currency="CRC", unavailable=False):
    """Record a catalog price observation, as the daily refresh does. The newest
    observation also becomes latest_price / price_checked_at."""
    when = datetime.now(UTC) - timedelta(days=days_ago)
    with psycopg.connect(db) as conn:
        [pid] = conn.execute(
            "SELECT id FROM catalog_product WHERE code = %s", (code,)
        ).fetchone()
        conn.execute(
            "INSERT INTO catalog_price VALUES (%s, %s, %s, %s)",
            (pid, price, currency, when),
        )
        conn.execute(
            """UPDATE catalog_product SET latest_price = %s, price_checked_at = %s,
                   unavailable_since = %s
               WHERE id = %s AND (price_checked_at IS NULL OR price_checked_at <= %s)""",
            (price, when, when if unavailable else None, pid, when),
        )


def settle(db):
    """Ignore the 5-colon pricing error so Walmart milk was bought at 1200/1000."""
    ignore(db, f"{3:050d}")


def only(result):
    [item] = result["drops"]
    return item


def rules_of(item):
    return {r["rule"]: r for r in item["rules"]}


def test_ten_percent_below_previous_price_is_a_drop(db):
    seed(db)
    settle(db)
    observe(db, "w-milk", "1100", days_ago=20)
    observe(db, "w-milk", "990")  # exactly 10% below 1100

    item = only(drops(db))

    assert item["store"] == "Walmart"
    assert item["current_price"]["price"] == "990"
    assert item["current_price"]["currency"] == "CRC"
    assert (
        item["current_price"]["checked"] == datetime.now(COSTA_RICA).date().isoformat()
    )
    assert item["current_price"]["price_per"] == {"amount": "990.00000", "unit": "L"}
    rule = rules_of(item)["price_drop"]
    assert rule["previous_price"] == "1100"
    assert rule["drop_percent"] == "10.0"
    assert set(rules_of(item)) == {"price_drop"}  # PriceSmart paid 900/L


def test_below_lowest_paid_is_a_drop_with_per_unit_comparison(db):
    seed(db)
    settle(db)
    observe(db, "w-milk", "850")  # no previous price; lowest paid is 900/L

    item = only(drops(db))

    rules = rules_of(item)
    assert set(rules) == {"below_lowest_paid"}
    assert rules["below_lowest_paid"]["lowest_paid"] == {
        "unit_price": "1800",  # a 2 L pack at PriceSmart: compared per litre
        "currency": "CRC",
        "date": "2026-02-20",
        "store": "PriceSmart",
        "price_per": {"amount": "900.00000", "unit": "L"},
    }


def test_both_rules_can_fire(db):
    seed(db)
    settle(db)
    observe(db, "w-milk", "1100", days_ago=20)
    observe(db, "w-milk", "850")

    assert set(rules_of(only(drops(db)))) == {"price_drop", "below_lowest_paid"}


def test_small_drop_above_lowest_paid_is_not_a_drop(db):
    seed(db)
    settle(db)
    observe(db, "w-milk", "1100", days_ago=20)
    observe(db, "w-milk", "1001")  # 9% down, and above the 900/L paid

    assert drops(db)["drops"] == []


def refresh_check(db, code):
    """The daily job re-checked the price today without it changing."""
    with psycopg.connect(db) as conn:
        conn.execute(
            "UPDATE catalog_product SET price_checked_at = now() WHERE code = %s",
            (code,),
        )


def test_previous_price_older_than_the_window_still_counts(db):
    seed(db)
    settle(db)
    observe(db, "w-milk", "2000", days_ago=70)  # sat there for 70 days
    observe(db, "w-milk", "1500", days_ago=1)  # dropped yesterday

    rule = rules_of(only(drops(db)))["price_drop"]

    assert rule["previous_price"] == "2000"
    assert rule["drop_percent"] == "25.0"


def test_drop_observed_before_the_window_is_not_a_deal(db):
    seed(db)
    settle(db)
    observe(db, "w-milk", "2000", days_ago=90)
    observe(db, "w-milk", "1500", days_ago=70)  # dropped long ago
    refresh_check(db, "w-milk")  # still checked today, price unchanged

    assert drops(db)["drops"] == []


def test_newest_observation_must_be_the_current_price(db):
    seed(db)
    settle(db)
    observe(db, "w-milk", "2000", days_ago=20)
    observe(db, "w-milk", "1500", days_ago=10)
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE catalog_product SET latest_price = 1400")

    assert drops(db)["drops"] == []


def test_stale_unavailable_and_unbought_products_are_skipped(db):
    seed(db)
    settle(db)
    observe(db, "w-milk", "1", days_ago=4)  # stale
    observe(db, "p-milk", "1", unavailable=True)
    assert drops(db)["drops"] == []


def test_other_currency_is_never_compared(db):
    seed(db)
    settle(db)
    observe(db, "w-milk", "1", currency="USD")  # cheaper numerically, not comparable

    assert drops(db)["drops"] == []


def test_ignored_lines_do_not_set_the_lowest_paid(db):
    seed(db)  # w3 (5 colones) NOT ignored here: it is the lowest paid
    observe(db, "w-milk", "850")

    assert drops(db)["drops"] == []  # 850 is not below the 5 paid
    settle(db)
    assert only(drops(db))["store"] == "Walmart"


def test_credit_note_lines_do_not_set_the_lowest_paid(db):
    seed(db)
    settle(db)
    with psycopg.connect(db) as conn:
        conn.execute(
            "UPDATE invoice SET document_type = 'NotaCreditoElectronica' WHERE clave = %s",
            (f"{4:050d}",),
        )
    observe(db, "w-milk", "950")  # PriceSmart's 900/L purchase no longer counts

    assert set(rules_of(only(drops(db)))) == {"below_lowest_paid"}


def test_purchases_older_than_12_months_do_not_count(db):
    seed(db)
    settle(db)
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE invoice SET issued_at = %s", (NOW - timedelta(days=1000),))
    observe(db, "w-milk", "1")

    assert drops(db)["drops"] == []


def test_other_owners_purchases_are_never_counted(db):
    seed(db)
    with psycopg.connect(db) as conn:
        conn.execute(
            "UPDATE invoice SET owner = 'other-owner' WHERE owner = 'test-owner'"
        )
    observe(db, "w-milk", "1")

    assert drops(db)["drops"] == []


def test_cheaper_at_names_the_cheaper_other_store(db):
    seed(db)
    settle(db)
    observe(db, "p-milk", "2200", days_ago=20)
    observe(db, "p-milk", "1900")  # 950/L: -13.6%; last bought at PriceSmart
    observe(db, "w-milk", "1000")  # Walmart 1000/L: dearer, no hint

    item = only(drops(db))
    assert item["store"] == "PriceSmart"
    assert "cheaper_at" not in item

    observe(db, "w-milk", "800")  # 800/L is 15.8% below PriceSmart's 950/L
    items = {i["store"]: i for i in drops(db)["drops"]}
    assert items["PriceSmart"]["cheaper_at"]["store"] == "Walmart"
    assert items["PriceSmart"]["cheaper_at"]["saving_percent"] == "15.8"


def test_tool_is_read_only_and_listed(db):
    async def run():
        async with client(db) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert tools["price_drops"].annotations.readOnlyHint is True

    anyio.run(run)
