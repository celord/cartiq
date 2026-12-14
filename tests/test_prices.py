"""Daily catalog price refresh (issue #49, ADR-0004): real Postgres, fake Stores.

No test ever calls a real Store endpoint: FakeCatalog maps a lookup key to a
CatalogProduct, None (no longer listed) or an exception to raise (outage).
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.error import HTTPError, URLError

import psycopg
from fake_scheduler import FakeScheduler
from test_bot import echo_llm, make_bot, recording_telegram

from cartiq.catalog import CatalogProduct
from cartiq.prices import refresh_prices
from cartiq.timezone import COSTA_RICA
from cartiq.worker import Worker, register_jobs

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)  # 03:00 in Costa Rica
OWNER = "test-owner"


class FakeCatalog:
    def __init__(self, products=None):
        self.products = dict(products or {})
        self.lookups: list[str] = []

    def lookup_key(self, code_type, code):
        return code

    def lookup(self, key):
        self.lookups.append(key)
        result = self.products.get(key)
        if isinstance(result, Exception):
            raise result
        return result


def priced(price: str) -> CatalogProduct:
    return CatalogProduct(name="x", latest_price=Decimal(price))


def seed_stores(conn):
    conn.execute(
        "INSERT INTO store (id, name, catalog_adapter) VALUES"
        " ('walmart', 'Walmart', 'vtex'), ('pricesmart', 'PriceSmart', 'bloomreach')"
    )


def product(conn, store, code, price="1000", canonical=None) -> int:
    [product_id] = conn.execute(
        """INSERT INTO catalog_product (store_id, code, name, latest_price,
               fetched_at, canonical_product_id)
           VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
        (store, code, code, Decimal(price), NOW - timedelta(days=30), canonical),
    ).fetchone()
    return product_id


def canonical(conn) -> int:
    return conn.execute(
        "INSERT INTO canonical_product (created_at) VALUES (%s) RETURNING id", (NOW,)
    ).fetchone()[0]


_invoice_number = 0


def bought(
    conn,
    product_id,
    *,
    days_ago=10,
    owner=OWNER,
    store="walmart",
    document_type="FacturaElectronica",
    ignored=False,
):
    global _invoice_number
    _invoice_number += 1
    clave = f"{_invoice_number:050d}"
    [invoice] = conn.execute(
        """INSERT INTO invoice (clave, owner, store_id, document_type,
               numero_consecutivo, issued_at, currency, total, raw_xml,
               gmail_message_id, gmail_link)
           VALUES (%s, %s, %s, %s, %s, %s, 'CRC', 1000, '', %s, '')
           RETURNING id""",
        (
            clave,
            owner,
            store,
            document_type,
            clave,
            NOW - timedelta(days=days_ago),
            clave,
        ),
    ).fetchone()
    conn.execute(
        """INSERT INTO invoice_line (invoice_id, line_number, cabys_code,
               commercial_code_type, commercial_code, description,
               quantity, unit, unit_price, line_total)
           VALUES (%s, 1, '1', '04', '1', 'x', 1, 'Unid', 1000, 1000)""",
        (invoice,),
    )
    conn.execute(
        "INSERT INTO product_match VALUES (%s, 1, %s, 'code', 'k', %s)",
        (invoice, product_id, NOW),
    )
    if ignored:
        conn.execute(
            "INSERT INTO line_override (invoice_clave, line_number, ignored)"
            " VALUES (%s, 1, true)",
            (clave,),
        )


def history(db, product_id):
    with psycopg.connect(db) as conn:
        return conn.execute(
            """SELECT price, currency, observed_at FROM catalog_price
               WHERE catalog_product_id = %s ORDER BY observed_at""",
            (product_id,),
        ).fetchall()


def row(db, product_id):
    with psycopg.connect(db) as conn:
        return conn.execute(
            """SELECT latest_price, fetched_at, price_checked_at, unavailable_since
               FROM catalog_product WHERE id = %s""",
            (product_id,),
        ).fetchone()


def run(db, walmart=None, pricesmart=None, now=NOW):
    catalogs = {
        "vtex": walmart if walmart is not None else FakeCatalog(),
        "bloomreach": pricesmart if pricesmart is not None else FakeCatalog(),
    }
    refresh_prices(db, catalogs, owner=OWNER, now=now)
    return catalogs


def test_scope_is_recent_unignored_purchases_plus_canonical_siblings(db):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        group = canonical(conn)
        recent = product(conn, "walmart", "recent", canonical=group)
        sibling = product(conn, "pricesmart", "sibling", canonical=group)
        old = product(conn, "walmart", "old")
        ignored = product(conn, "walmart", "ignored")
        credited = product(conn, "walmart", "credited")
        other_owner = product(conn, "walmart", "other-owner")
        product(conn, "walmart", "never-bought")
        bought(conn, recent)
        bought(conn, old, days_ago=400)
        bought(conn, ignored, ignored=True)
        bought(conn, credited, document_type="NotaCreditoElectronica")
        bought(conn, other_owner, owner="someone-else")

    catalogs = run(db)

    assert catalogs["vtex"].lookups == ["recent"]
    assert catalogs["bloomreach"].lookups == ["sibling"]
    assert row(db, sibling)[2] == NOW


def test_history_gets_a_row_only_when_the_price_changes(db):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        rice = product(conn, "walmart", "rice", price="1000")
        bought(conn, rice)
    # The migration seeds history from the cache; an empty table here.
    with psycopg.connect(db) as conn:
        conn.execute("DELETE FROM catalog_price")

    run(db, FakeCatalog({"rice": priced("1000")}))
    run(db, FakeCatalog({"rice": priced("1000")}), now=NOW + timedelta(days=1))
    later = NOW + timedelta(days=2)
    run(db, FakeCatalog({"rice": priced("950.50")}), now=later)

    assert history(db, rice) == [
        (Decimal(1000), "CRC", NOW),
        (Decimal("950.50"), "CRC", later),
    ]
    assert row(db, rice) == (Decimal("950.50"), later, later, None)


def test_an_unchanged_price_only_bumps_the_check_time(db):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        rice = product(conn, "walmart", "rice", price="1000")
        bought(conn, rice)
        conn.execute(
            "INSERT INTO catalog_price VALUES (%s, 1000, 'CRC', %s)",
            (rice, NOW - timedelta(days=30)),
        )
    before = history(db, rice)

    run(db, FakeCatalog({"rice": priced("1000")}))

    assert history(db, rice) == before
    latest, _, checked, unavailable = row(db, rice)
    assert (latest, checked, unavailable) == (Decimal(1000), NOW, None)


def test_migration_seeds_history_from_the_cached_price(db):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        conn.execute("DELETE FROM schema_migration WHERE name LIKE '031%'")
        conn.execute("DROP TABLE catalog_price, store_price_refresh")
        conn.execute(
            "ALTER TABLE catalog_product DROP COLUMN price_checked_at,"
            " DROP COLUMN unavailable_since"
        )
        rice = product(conn, "walmart", "rice", price="1000")
    from cartiq.migrations import migrate

    migrate(db)

    assert history(db, rice) == [(Decimal(1000), "CRC", NOW - timedelta(days=30))]


def test_unlisted_product_is_unavailable_rechecked_weekly_and_cleared(db):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        rice = product(conn, "walmart", "rice", price="1000")
        bought(conn, rice)

    run(db, FakeCatalog({}))
    assert row(db, rice)[0] == Decimal(1000)  # keeps its last price
    assert row(db, rice)[2:] == (NOW, NOW)

    six_days = run(db, FakeCatalog({}), now=NOW + timedelta(days=6))
    assert six_days["vtex"].lookups == []

    week = NOW + timedelta(days=7)
    run(db, FakeCatalog({}), now=week)
    assert row(db, rice)[2:] == (week, NOW)  # still unavailable since NOW

    back = NOW + timedelta(days=14)
    run(db, FakeCatalog({"rice": priced("1100")}), now=back)
    assert row(db, rice) == (Decimal(1100), back, back, None)


def test_outage_stops_that_stores_run_and_changes_nothing(db):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        first = product(conn, "walmart", "a")
        second = product(conn, "walmart", "b")
        other = product(conn, "pricesmart", "c")
        for product_id in (first, second):
            bought(conn, product_id)
        bought(conn, other, store="pricesmart")
    before = (row(db, first), row(db, second))
    error = HTTPError("u", 503, "Service Unavailable", {}, None)

    catalogs = run(
        db,
        FakeCatalog({"a": error, "b": priced("1")}),
        FakeCatalog({"c": priced("2")}),
    )

    assert catalogs["vtex"].lookups == ["a"]
    assert (row(db, first), row(db, second)) == before
    assert row(db, other)[0] == Decimal(2)  # the other Store still refreshed


def test_outage_after_some_successes_keeps_them(db):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        first = product(conn, "walmart", "a")
        second = product(conn, "walmart", "b")
        for product_id in (first, second):
            bought(conn, product_id)

    run(db, FakeCatalog({"a": priced("5"), "b": TimeoutError()}))

    assert row(db, first)[0] == Decimal(5)
    assert row(db, second)[2] is None


def test_a_malformed_product_is_skipped_without_stopping_the_run(db, caplog):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        bad = product(conn, "walmart", "a")
        good = product(conn, "walmart", "b")
        for product_id in (bad, good):
            bought(conn, product_id)
    before = row(db, bad)

    for night in range(3):
        catalogs = run(
            db,
            FakeCatalog({"a": KeyError("productName"), "b": priced("5")}),
            now=NOW + timedelta(days=night),
        )
        assert catalogs["vtex"].lookups == ["a", "b"]

    assert row(db, bad) == before  # no price change, no check-time bump
    assert row(db, good)[0] == Decimal(5)
    assert broken(db) == {"walmart": 0}
    assert f"catalog_product {bad}" in caplog.text


def test_a_malformed_first_product_alone_is_not_breakage(db):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        bought(conn, product(conn, "walmart", "a"))

    for night in range(3):
        run(db, FakeCatalog({"a": KeyError("x")}), now=NOW + timedelta(days=night))

    assert broken(db) in ({}, {"walmart": 0})


def test_unconfigured_adapter_is_logged(db, caplog):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        bought(conn, product(conn, "walmart", "a"))

    refresh_prices(db, {}, owner=OWNER, now=NOW)

    assert "no catalog adapter" in caplog.text


def broken(db):
    with psycopg.connect(db) as conn:
        return dict(
            conn.execute(
                "SELECT store_id, failed_nights FROM store_price_refresh"
            ).fetchall()
        )


def test_three_all_failed_nights_flag_breakage_and_a_success_clears_it(db):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        rice = product(conn, "walmart", "rice")
        bought(conn, rice)
    down = FakeCatalog({"rice": URLError("down")})

    run(db, down)
    run(db, down, now=NOW + timedelta(hours=1))  # same night counts once
    run(db, down, now=NOW + timedelta(days=1))
    assert broken(db) == {"walmart": 2}
    bot = make_bot(None, echo_llm([]), recording_telegram([]), db, owner=OWNER)
    assert "Tiendas" not in bot.status()

    run(db, down, now=NOW + timedelta(days=2))
    assert broken(db) == {"walmart": 3}
    assert "Tiendas: Walmart sin precios (3 noches fallidas)" in bot.status()

    run(db, FakeCatalog({"rice": priced("1")}), now=NOW + timedelta(days=3))
    assert broken(db) == {"walmart": 0}
    assert "Tiendas" not in bot.status()


def test_refresh_job_registered_daily_around_three_costa_rica_with_jitter(db):
    worker = Worker(db, owner=OWNER, catalogs={})
    scheduler = FakeScheduler()
    register_jobs(scheduler, worker)

    trigger = scheduler.jobs["refresh-prices"].trigger
    assert trigger.jitter and trigger.jitter > 0
    trigger.jitter = None  # compute the un-jittered fire time
    fire = trigger.get_next_fire_time(None, NOW + timedelta(minutes=1))
    assert fire.astimezone(COSTA_RICA).hour == 3
    assert fire.astimezone(COSTA_RICA).date() == datetime(2026, 12, 12).date()


def test_refresh_job_runs_the_refresh(db):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        rice = product(conn, "walmart", "rice")
        bought(conn, rice)
    worker = Worker(
        db,
        owner=OWNER,
        catalogs={"vtex": FakeCatalog({"rice": priced("7")})},
        now=lambda: NOW,
    )
    scheduler = FakeScheduler()
    register_jobs(scheduler, worker)

    scheduler.run("refresh-prices")

    assert row(db, rice)[0] == Decimal(7)


def coverage_status(db, *, setup):
    with psycopg.connect(db) as conn:
        seed_stores(conn)
        setup(conn)
    bot = make_bot(None, echo_llm([]), recording_telegram([]), db, owner=OWNER)
    return bot.status()


def test_status_warns_when_cross_store_coverage_is_below_target(db):
    def setup(conn):
        shared = canonical(conn)
        bought(conn, product(conn, "walmart", "a", canonical=shared))
        product(conn, "pricesmart", "a", canonical=shared)
        for code in ("b", "c"):
            bought(conn, product(conn, "walmart", code))
        # excluded: ignored, credit note, too old, other owner
        bought(conn, product(conn, "walmart", "d"), ignored=True)
        bought(
            conn,
            product(conn, "walmart", "e"),
            document_type="NotaCreditoElectronica",
        )
        bought(conn, product(conn, "walmart", "f"), days_ago=400)
        bought(conn, product(conn, "walmart", "g"), owner="someone-else")

    text = coverage_status(db, setup=setup)

    assert "Cobertura entre tiendas baja: 33% (1 de 3) → revisar #53" in text


def test_status_is_silent_at_or_above_the_coverage_target(db):
    def setup(conn):
        for code in ("a", "b", "c"):
            shared = canonical(conn)
            bought(conn, product(conn, "walmart", code, canonical=shared))
            if code != "c":
                product(conn, "pricesmart", code, canonical=shared)
        # 2 of 3 = 66% is above the target; exactly 60% also stays silent

    assert "Cobertura" not in coverage_status(db, setup=setup)


def test_status_is_silent_without_recent_purchases(db):
    assert "Cobertura" not in coverage_status(db, setup=lambda conn: None)
