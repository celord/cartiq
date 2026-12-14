"""Daily catalog price refresh and price history (ADR-0004, issue #49).

Scope: Catalog Products matched (any method) to the owner's Invoice Lines
bought in the last 12 months, excluding Ignored and credit-note lines, plus
every other member of each one's Canonical Product. Each is looked up again
through its Store's catalog adapter by its stored code:

- a product returned is a price observation: ``price_checked_at`` moves, the
  ``latest_price`` cache updates, and ``catalog_price`` gets a row only when
  the price differs from the newest one;
- ``None`` means the Store no longer lists it: it keeps its last price, is
  marked ``unavailable_since`` and re-checked weekly instead of daily;
- a transport or HTTP error (timeout, 429, 5xx: OSError) is an outage: that
  Store's run stops with its remaining prices unchanged; the next night
  retries. Every request failing on ``BREAKAGE_NIGHTS`` consecutive nights
  is Store breakage, shown in ``/estado``.
"""

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

import psycopg

from cartiq.catalog import StoreCatalog
from cartiq.credits import NOT_CREDIT_NOTE
from cartiq.pipeline import NOT_IGNORED
from cartiq.timezone import COSTA_RICA

logger = logging.getLogger(__name__)

RECENT_PURCHASE_DAYS = 365  # 12 months
UNAVAILABLE_RECHECK_DAYS = 7
BREAKAGE_NIGHTS = 3
# Both adapters return Costa Rican colones; the store table records no currency.
CATALOG_CURRENCY = "CRC"
# Hints and deals use only prices checked this recently, never unavailable ones.
FRESH_PRICE_DAYS = 3
CHEAPER_AT_MIN_SAVING = Decimal("0.05")
# Deals (price_drops): a drop is at least this far below the previous recorded
# price (however old) when it was observed within PRICE_DROP_WINDOW_DAYS, or below the lowest unit price paid in
# RECENT_PURCHASE_DAYS.
PRICE_DROP_MIN_DROP = Decimal("0.10")
PRICE_DROP_WINDOW_DAYS = 60
# Shopping suggestions: a group bought on at least this many distinct days in
# RECENT_PURCHASE_DAYS is due once the days since its last purchase reach this
# fraction of the median gap between purchase days.
# /estado warns (ADR-0005 amendment, #53) when less of what is bought than this
# has a Canonical Product with a member at another Store.
COVERAGE_TARGET = Decimal("0.60")
SUGGESTION_MIN_PURCHASES = 3
SUGGESTION_DUE_FRACTION = Decimal("0.9")


@dataclass(frozen=True)
class Offer:
    """A Store's current price per standard unit (kg, L or unit)."""

    store: str
    amount: Decimal
    unit: str
    currency: str


def cheaper_at(baseline: Offer, others: Iterable[Offer]) -> Offer | None:
    """The cheapest other Store at least 5% below the baseline, if any.

    Only offers in the baseline's currency and standard unit are comparable.
    """
    limit = baseline.amount * (1 - CHEAPER_AT_MIN_SAVING)
    best = None
    for offer in others:
        if (
            offer.store != baseline.store
            and offer.unit == baseline.unit
            and offer.currency == baseline.currency
            and offer.amount <= limit
            and (best is None or offer.amount < best.amount)
        ):
            best = offer
    return best


def refresh_prices(
    database_url: str,
    catalogs: Mapping[str, StoreCatalog],
    *,
    owner: str,
    now: datetime,
) -> None:
    with psycopg.connect(database_url) as conn:
        rows = conn.execute(
            f"""WITH bought AS (
                   SELECT DISTINCT m.catalog_product_id AS id
                   FROM product_match m
                   JOIN invoice_line l USING (invoice_id, line_number)
                   JOIN invoice i ON i.id = l.invoice_id
                   WHERE i.owner = %s AND i.issued_at >= %s
                     AND {NOT_IGNORED} AND {NOT_CREDIT_NOTE}
               ), scope AS (
                   SELECT id FROM bought
                   UNION
                   SELECT c.id FROM catalog_product c
                   JOIN catalog_product b ON b.canonical_product_id = c.canonical_product_id
                   WHERE b.id IN (SELECT id FROM bought)
               )
               SELECT c.id, c.store_id, s.catalog_adapter, c.code
               FROM catalog_product c JOIN store s ON s.id = c.store_id
               WHERE c.id IN (SELECT id FROM scope)
                 AND (c.unavailable_since IS NULL OR c.price_checked_at IS NULL
                      OR c.price_checked_at <= %s)
               ORDER BY c.store_id, c.id""",
            (
                owner,
                now - timedelta(days=RECENT_PURCHASE_DAYS),
                now - timedelta(days=UNAVAILABLE_RECHECK_DAYS),
            ),
        ).fetchall()

    by_store: dict[str, list[tuple[int, str]]] = {}
    adapters: dict[str, str | None] = {}
    for product_id, store_id, adapter, code in rows:
        by_store.setdefault(store_id, []).append((product_id, code))
        adapters[store_id] = adapter
    for store_id, products in by_store.items():
        catalog = catalogs.get(adapters[store_id])
        if catalog is None:
            logger.warning(
                "Store %s has no catalog adapter configured: skipping its"
                " price refresh (%s products)",
                store_id,
                len(products),
            )
            continue
        _refresh_store(database_url, store_id, catalog, products, now)


def _refresh_store(database_url, store_id, catalog, products, now) -> None:
    succeeded = outage = False
    for product_id, code in products:
        try:
            result = catalog.lookup(code)
        except OSError:
            # urllib's HTTPError (429, 5xx), URLError and timeouts.
            logger.warning(
                "Price refresh outage at Store %s (%s): stopping its run",
                store_id,
                code,
                exc_info=True,
            )
            outage = True
            break
        except Exception:
            # A malformed record for this product, not an outage: skip it.
            logger.warning(
                "Price refresh skipped catalog_product %s at Store %s",
                product_id,
                store_id,
                exc_info=True,
            )
            continue
        succeeded = True
        with psycopg.connect(database_url) as conn:
            if result is None:
                conn.execute(
                    """UPDATE catalog_product SET price_checked_at = %s,
                           unavailable_since = COALESCE(unavailable_since, %s)
                       WHERE id = %s""",
                    (now, now, product_id),
                )
                continue
            price = result.latest_price
            conn.execute(
                """UPDATE catalog_product SET price_checked_at = %s, fetched_at = %s,
                       unavailable_since = NULL,
                       latest_price = COALESCE(%s, latest_price)
                   WHERE id = %s""",
                (now, now, price, product_id),
            )
            if price is None:
                continue
            last = conn.execute(
                """SELECT price FROM catalog_price WHERE catalog_product_id = %s
                   ORDER BY observed_at DESC LIMIT 1""",
                (product_id,),
            ).fetchone()
            if last is None or last[0] != price:
                conn.execute(
                    """INSERT INTO catalog_price
                       (catalog_product_id, price, currency, observed_at)
                       VALUES (%s, %s, %s, %s)""",
                    (product_id, price, CATALOG_CURRENCY, now),
                )
    if succeeded or outage:
        _record_night(database_url, store_id, succeeded, now)


def _record_night(database_url, store_id, succeeded, now) -> None:
    """Count consecutive all-failed nights (once per Costa Rica date)."""
    night = now.astimezone(COSTA_RICA).date()
    with psycopg.connect(database_url) as conn:
        if succeeded:
            conn.execute(
                """INSERT INTO store_price_refresh (store_id, failed_nights)
                   VALUES (%s, 0) ON CONFLICT (store_id) DO UPDATE
                   SET failed_nights = 0, last_failed_on = NULL""",
                (store_id,),
            )
        else:
            conn.execute(
                """INSERT INTO store_price_refresh AS r
                       (store_id, failed_nights, last_failed_on)
                   VALUES (%s, 1, %s) ON CONFLICT (store_id) DO UPDATE
                   SET failed_nights = r.failed_nights + 1, last_failed_on = %s
                   WHERE r.last_failed_on IS DISTINCT FROM %s""",
                (store_id, night, night, night),
            )


def broken_stores(conn: psycopg.Connection) -> list[tuple[str, int]]:
    """Stores flagged with breakage: (name, consecutive failed nights)."""
    return conn.execute(
        """SELECT s.name, r.failed_nights FROM store_price_refresh r
           JOIN store s ON s.id = r.store_id
           WHERE r.failed_nights >= %s ORDER BY s.name""",
        (BREAKAGE_NIGHTS,),
    ).fetchall()


def coverage_warning(conn: psycopg.Connection, owner: str, now: datetime) -> str:
    """The /estado line when cross-Store coverage is below COVERAGE_TARGET."""
    x, y = conn.execute(
        f"""WITH bought AS (
               SELECT DISTINCT c.id, c.store_id, c.canonical_product_id
               FROM product_match m
               JOIN invoice_line l USING (invoice_id, line_number)
               JOIN invoice i ON i.id = l.invoice_id
               JOIN catalog_product c ON c.id = m.catalog_product_id
               WHERE i.owner = %s AND i.issued_at >= %s
                 AND {NOT_IGNORED} AND {NOT_CREDIT_NOTE}
           )
           SELECT count(*) FILTER (WHERE EXISTS (
                      SELECT 1 FROM catalog_product o
                      WHERE o.canonical_product_id = b.canonical_product_id
                        AND o.store_id <> b.store_id)),
                  count(*)
           FROM bought b""",
        (owner, now - timedelta(days=RECENT_PURCHASE_DAYS)),
    ).fetchone()
    if y == 0 or Decimal(x) / y >= COVERAGE_TARGET:
        return ""
    return f"\nCobertura entre tiendas baja: {x * 100 // y}% ({x} de {y}) → revisar #53"
