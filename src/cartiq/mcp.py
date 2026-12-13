"""MCP access to a single owner's purchases.

Reads are read-only; the few write tools are narrow and audited (ADR-0001).
"""

import hmac
import json
from base64 import b64encode
from contextlib import contextmanager
from datetime import date, datetime, time
from decimal import Decimal
from functools import wraps
from itertools import pairwise
from statistics import median
from typing import Annotated, Literal

import psycopg
from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from psycopg import sql
from psycopg.types.json import Json
from pydantic import Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from cartiq.credits import CREDITED, NOT_CREDIT_NOTE
from cartiq.embeddings import EmbeddingClient, EmbeddingError
from cartiq.fallback import MIN_SIMILARITY, nearest_candidates
from cartiq.grouping import parse_size
from cartiq.pipeline import NOT_IGNORED
from cartiq.prices import (
    CATALOG_CURRENCY,
    FRESH_PRICE_DAYS,
    PRICE_DROP_MIN_DROP,
    PRICE_DROP_WINDOW_DAYS,
    RECENT_PURCHASE_DAYS,
    SUGGESTION_DUE_FRACTION,
    SUGGESTION_MIN_PURCHASES,
    Offer,
    cheaper_at,
)
from cartiq.sql_security import validate_select
from cartiq.timezone import COSTA_RICA

LOCAL_DATE = sql.SQL("(i.issued_at AT TIME ZONE {})::date").format(
    sql.Literal(COSTA_RICA.key)
)
# Only these fixed SQL expressions may be selected by the caller's group_by.
GROUP_EXPRESSIONS = {
    "category": sql.SQL("COALESCE(c.description, l.cabys_code)"),
    "store": sql.SQL("s.name"),
    # A Canonical Product is named after its earliest member (issue #33).
    "product": sql.SQL("""COALESCE((SELECT q.name FROM catalog_product q
        WHERE q.canonical_product_id = p.canonical_product_id
        ORDER BY q.id LIMIT 1), p.name, l.description)"""),
    "month": sql.SQL("to_char(i.issued_at AT TIME ZONE {}, 'YYYY-MM')").format(
        sql.Literal(COSTA_RICA.key)
    ),
}

# The same item across Stores shares a key; an ungrouped product is its own.
PRODUCT_GROUP = sql.SQL("COALESCE('c' || p.canonical_product_id, 'p' || p.id)")
# spending_summary groups products on identity, never on the display name:
# same-named products, and unmatched lines, stay apart (one per description).
PRODUCT_SUMMARY_KEY = sql.SQL(
    "COALESCE('c' || p.canonical_product_id, 'p' || p.id, 'l' || l.description)"
)


CLEANUP_CANDIDATES = 3
GUESS_LIMIT = 3
GUESS_MIN_SIMILARITY = Decimal("0.70")

# Visible markers for Pinned and Ignored Invoice Lines (ADR-0001); needs
# aliases m (product_match) and o (line_override).
MARKER = sql.SQL(
    "(CASE WHEN m.method = 'manual' THEN '📌 ' ELSE '' END"
    " || CASE WHEN o.ignored THEN '🚫 ' ELSE '' END)"
)
# Credit-note rows never count as purchases (ADR-0003); credited lines are
# marked ↩️. Both need aliases i and l.
NOT_CREDIT = sql.SQL(NOT_CREDIT_NOTE)
CREDIT = sql.SQL(CREDITED)
CREDIT_MARKER = sql.SQL("CASE WHEN {credit} > 0 THEN '↩️ ' ELSE '' END").format(
    credit=CREDIT
)
UNALLOCATED = "Crédito sin asignar"
# An Unallocated credit counts only while its invoice (alias i) has a counted
# line; with every line Ignored it is inert, so no group goes negative.
HAS_COUNTED_LINE = sql.SQL(
    "EXISTS (SELECT 1 FROM invoice_line l WHERE l.invoice_id = i.id AND {})"
).format(sql.SQL(NOT_IGNORED))
OVERRIDE_JOIN = sql.SQL(
    "LEFT JOIN line_override o"
    " ON o.invoice_clave = i.clave AND o.line_number = l.line_number"
)


def keyword_filter():
    """SQL predicate shared by purchase search and spending summaries."""
    return sql.SQL("""(%s = '' OR EXISTS (
        SELECT 1 FROM unnest(ARRAY[l.description, p.name, c.description]) text
        WHERE strpos(lower(unaccent(coalesce(text, ''))), lower(unaccent(%s))) > 0
           OR word_similarity(lower(unaccent(%s)), lower(unaccent(coalesce(text, '')))) > 0.4
           OR to_tsvector('spanish', lower(unaccent(coalesce(text, ''))))
              @@ plainto_tsquery('spanish', lower(unaccent(%s)))
    ))""")


_STANDARD_UNITS = {"g": ("kg", Decimal(1000)), "ml": ("L", Decimal(1000))}


def price_per_standard_unit(price: Decimal, size: str | None) -> dict | None:
    """Price per 1 kg, 1 L or 1 unit from a Catalog Product's size, if known."""
    parsed = parse_size(size)
    if parsed is None or parsed[0] <= 0:
        return None
    amount, unit = Decimal(str(parsed[0])), parsed[1]
    label, scale = _STANDARD_UNITS.get(unit, ("unit", Decimal(1)))
    per = (price * scale / amount).quantize(Decimal("0.00001"))
    return {"amount": str(per), "unit": label}


def _baseline_offer(stores: dict, offers: list[Offer]) -> Offer | None:
    """The Store the owner last bought at, as its lowest current offer per
    standard unit in the currency (and unit, when known) last paid."""
    bought = [s for s in stores.values() if "latest" in s]
    if not bought:
        return None
    last = max(bought, key=lambda s: s["latest"]["date"])
    unit = (last["latest"].get("price_per") or {}).get("unit")
    at_store = [
        o
        for o in offers
        if o.store == last["store"]
        and o.currency == last["latest"]["currency"]
        and unit in (None, o.unit)
    ]
    return min(at_store, key=lambda o: (o.unit, o.amount), default=None)


def _cheaper_hint(stores: dict, offers: list[Offer]) -> dict | None:
    """cheaper_at for a group, against the Store the owner last bought at."""
    baseline = _baseline_offer(stores, offers)
    if baseline is None:
        return None
    best = cheaper_at(baseline, offers)
    if best is None:
        return None
    saving = ((1 - best.amount / baseline.amount) * 100).quantize(Decimal("0.1"))
    return {
        "store": best.store,
        "price_per": {"amount": str(best.amount), "unit": best.unit},
        "currency": best.currency,
        "than_store": baseline.store,
        "saving_percent": str(saving),
    }


def _cheapest_store(stores: dict, offers: list[Offer]) -> dict | None:
    """The cheaper_at hint, or the last-bought Store itself (no saving) when it
    is already the cheapest; None without a fresh offer there."""
    hint = _cheaper_hint(stores, offers)
    if hint is not None:
        return hint
    baseline = _baseline_offer(stores, offers)
    if baseline is None:
        return None
    return {
        "store": baseline.store,
        "price_per": {"amount": str(baseline.amount), "unit": baseline.unit},
        "currency": baseline.currency,
    }


def summarize_purchases(rows) -> dict[str, dict]:
    """Group purchase rows (oldest first) into product groups with, per Store
    and currency, the latest and lowest unit price paid."""
    groups: dict[str, dict] = {}
    for key, name, store_name, day, price, currency, size, *_ in rows:
        entry = {"date": str(day), "unit_price": str(price), "currency": currency}
        per = price_per_standard_unit(price, size)
        if per is not None:
            entry["price_per"] = per
        stores = groups.setdefault(key, {"name": name, "stores": {}})["stores"]
        # A Store's currencies are never mixed: each gets its own summary.
        seen = stores.setdefault((store_name, currency), {"store": store_name})
        # Rows arrive oldest first: the last is the latest, and a tie on
        # price goes to the more recent purchase.
        seen["latest"] = entry
        if "lowest" not in seen or Decimal(entry["unit_price"]) <= Decimal(
            seen["lowest"]["unit_price"]
        ):
            seen["lowest"] = entry
    return groups


def current_prices(conn, group_keys: list[str]) -> list[dict]:
    """Fresh, available catalog prices for the products of the given groups.

    Each: product id, group key, store, price, currency (of the newest price
    observation, else the catalog's), checked date and price_per when the size parses.
    """
    return _fresh_prices(conn, sql.SQL("{group} = ANY(%s)"), group_keys)


def _fresh_prices(conn, condition: sql.Composable, selector) -> list[dict]:
    rows = conn.execute(
        sql.SQL("""SELECT {group}, s.name, p.latest_price, p.size,
                  (p.price_checked_at AT TIME ZONE {tz})::date,
                  (SELECT h.currency FROM catalog_price h
                   WHERE h.catalog_product_id = p.id
                   ORDER BY h.observed_at DESC LIMIT 1), p.id
           FROM catalog_product p JOIN store s ON s.id = p.store_id
           WHERE {condition} AND p.unavailable_since IS NULL
             AND p.latest_price IS NOT NULL
             AND p.price_checked_at >= now() - make_interval(days => %s)
           ORDER BY p.id""").format(
            group=PRODUCT_GROUP,
            condition=condition.format(group=PRODUCT_GROUP),
            tz=sql.Literal(COSTA_RICA.key),
        ),
        (selector, FRESH_PRICE_DAYS),
    ).fetchall()
    return [
        {
            "id": product_id,
            "key": key,
            "store": store_name,
            "price": price,
            "currency": currency or CATALOG_CURRENCY,
            "checked": str(checked),
            "per": price_per_standard_unit(price, size),
        }
        for key, store_name, price, size, checked, currency, product_id in rows
    ]


def guesses_for_group(conn, key: str, bought_at: set[str]) -> list[dict]:
    """Semantic guesses (ADR-0005) at Stores the owner has not bought *key* at.

    Nearest embedded Catalog Products to the group's members, at least
    GUESS_MIN_SIMILARITY similar, at most GUESS_LIMIT per Store, never a member.
    """
    members = conn.execute(
        sql.SQL(
            "SELECT p.id, p.embedding::text FROM catalog_product p WHERE {group} = %s"
        ).format(group=PRODUCT_GROUP),
        (key,),
    ).fetchall()
    member_ids = {pid for pid, _ in members}
    vectors = [json.loads(text) for _, text in members if text is not None]
    stores = conn.execute(
        "SELECT id, name FROM store WHERE name <> ALL(%s) ORDER BY id",
        (list(bought_at),),
    ).fetchall()
    guesses = []
    for store_id, store_name in stores:
        best: dict[int, dict] = {}
        for vector in vectors:
            for c in nearest_candidates(
                conn, store_id, vector, GUESS_LIMIT + len(member_ids)
            ):
                c["similarity"] = Decimal(str(c["similarity"]))
                if c["id"] in member_ids or c["similarity"] < GUESS_MIN_SIMILARITY:
                    continue
                if c["id"] not in best or c["similarity"] > best[c["id"]]["similarity"]:
                    best[c["id"]] = c
        top = sorted(best.values(), key=lambda c: (-c["similarity"], c["id"]))
        guesses += [{**c, "store": store_name} for c in top[:GUESS_LIMIT]]
    if not guesses:
        return []
    fresh = {
        c["id"]: c
        for c in _fresh_prices(
            conn, sql.SQL("p.id = ANY(%s)"), [g["id"] for g in guesses]
        )
    }
    result = []
    for g in guesses:
        entry = {
            "name": g["name"],
            "store": g["store"],
            "similarity": str(g["similarity"].quantize(Decimal("0.01"))),
            "guess": True,
        }
        if g["id"] in fresh:
            entry["current_price"] = current_price_entry(fresh[g["id"]])
        result.append(entry)
    return result


def current_price_entry(current: dict) -> dict:
    entry = {
        "price": str(current["price"]),
        "currency": current["currency"],
        "checked": current["checked"],
    }
    if current["per"] is not None:
        entry["price_per"] = current["per"]
    return entry


def offers_by_group(current: list[dict]) -> dict[str, list[Offer]]:
    offers: dict[str, list[Offer]] = {}
    for c in current:
        if c["per"] is not None:
            offers.setdefault(c["key"], []).append(
                Offer(
                    c["store"],
                    Decimal(c["per"]["amount"]),
                    c["per"]["unit"],
                    c["currency"],
                )
            )
    return offers


def recent_purchases(conn, owner: str) -> list[tuple]:
    """The owner's counted purchases of the last 12 months matched to a Catalog
    Product, oldest first: group key, name, Store, Costa Rica day, unit price,
    currency, size, product id, quantity. Ignored lines, credit notes and fully
    credited lines are excluded."""
    return conn.execute(
        sql.SQL("""SELECT {group}, {name}, s.name, {local_date},
                  l.unit_price, i.currency, p.size, p.id, l.quantity
           FROM invoice_line l
           JOIN invoice i ON i.id = l.invoice_id
           JOIN store s ON s.id = i.store_id
           JOIN product_match m USING (invoice_id, line_number)
           JOIN catalog_product p ON p.id = m.catalog_product_id
           WHERE i.owner = %s AND {not_ignored} AND {not_credit}
             AND {credit} < l.line_total
             AND i.issued_at >= now() - make_interval(days => %s)
           ORDER BY i.issued_at, i.id, l.line_number""").format(
            group=PRODUCT_GROUP,
            name=GROUP_EXPRESSIONS["product"],
            local_date=LOCAL_DATE,
            not_ignored=sql.SQL(NOT_IGNORED),
            not_credit=NOT_CREDIT,
            credit=CREDIT,
        ),
        (owner, RECENT_PURCHASE_DAYS),
    ).fetchall()


def with_from_alias(function):
    # FastMCP passes validated aliases rather than Python field names.
    @wraps(function)
    def wrapper(**kwargs):
        kwargs["from_"] = kwargs.pop("from", None)
        return function(**kwargs)

    return wrapper


def create_app(
    database_url: str,
    *,
    owner: str,
    bearer_token: str,
    embedder: EmbeddingClient | None = None,
):
    if not owner.strip() or not bearer_token.strip():
        raise ValueError("owner and bearer token must not be empty")

    server = FastMCP(
        "cartiq",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[
                "localhost:*",
                "127.0.0.1:*",
                "mcp:*",
                "localhost",
                "127.0.0.1",
                "mcp",
            ],
            allowed_origins=["http://localhost:*", "http://127.0.0.1:*"],
        ),
    )

    @contextmanager
    def read_only_connection(**kwargs):
        with psycopg.connect(database_url, **kwargs) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            yield conn

    def find_purchases(query, from_, to, store, *, widen: bool) -> dict:
        """Keyword search; with widen, also every line of a hit's product group."""
        keyword = (query or "").strip()
        with read_only_connection() as conn:
            rows = conn.execute(
                sql.SQL("""WITH hits AS (
                       SELECT DISTINCT {group} AS key
                       FROM invoice_line l
                       JOIN invoice i ON i.id = l.invoice_id
                       JOIN product_match m USING (invoice_id, line_number)
                       JOIN catalog_product p ON p.id = m.catalog_product_id
                       LEFT JOIN cabys_category c ON c.code = l.cabys_code
                       WHERE %s AND i.owner = %s AND {not_credit} AND {keyword})
                   SELECT {local_date},
                          s.name, {marker} || {credit_marker} || COALESCE(p.name, l.description ||
                              CASE WHEN c.description IS NOT NULL THEN ' — ' || c.description ELSE '' END), l.quantity,
                          l.unit_price, l.line_total, i.currency, i.clave,
                          {group}, l.line_number, m.catalog_product_id, {credit}
                   FROM invoice_line l
                   JOIN invoice i ON i.id = l.invoice_id
                   JOIN store s ON s.id = i.store_id
                   LEFT JOIN product_match m USING (invoice_id, line_number)
                   LEFT JOIN catalog_product p ON p.id = m.catalog_product_id
                   LEFT JOIN cabys_category c ON c.code = l.cabys_code
                   {override_join}
                   WHERE i.owner = %s AND {not_credit}
                     AND (NOT %s OR {credit} < l.line_total)
                     AND (%s::date IS NULL OR {local_date} >= %s::date)
                     AND (%s::date IS NULL OR {local_date} <= %s::date)
                     AND (%s::text IS NULL OR strpos(lower(unaccent(s.name)), lower(unaccent(%s::text))) > 0)
                     AND ({keyword} OR {group} IN (SELECT key FROM hits))
                   ORDER BY i.issued_at DESC, i.id DESC, l.line_number
                   LIMIT 51""").format(
                    local_date=LOCAL_DATE,
                    keyword=keyword_filter(),
                    group=PRODUCT_GROUP,
                    marker=MARKER,
                    override_join=OVERRIDE_JOIN,
                    not_credit=NOT_CREDIT,
                    credit=CREDIT,
                    credit_marker=CREDIT_MARKER,
                ),
                (
                    widen,
                    owner,
                    *(keyword,) * 4,
                    owner,
                    # price_history drops fully credited lines (ADR-0003).
                    widen,
                    from_,
                    from_,
                    to,
                    to,
                    store,
                    store,
                    *(keyword,) * 4,
                ),
            ).fetchall()
        return {
            "purchases": [
                {
                    "date": str(date),
                    "store": store,
                    "name": name,
                    "quantity": str(quantity),
                    "unit_price": str(unit_price),
                    "amount_paid": str(amount_paid),
                    "currency": currency,
                    "clave": clave,
                    "product_group": product_group,
                    "line_number": line_number,
                    "catalog_product_id": catalog_product_id,
                    "amount_credited": str(credited),
                }
                for date, store, name, quantity, unit_price, amount_paid, currency, clave, product_group, line_number, catalog_product_id, credited in rows[
                    :50
                ]
            ],
            "has_more": len(rows) > 50,
        }

    def search_purchases(
        query: str | None = None,
        from_: Annotated[date | None, Field(alias="from")] = None,
        to: date | None = None,
        store: str | None = None,
    ) -> dict:
        """Search purchases using Spanish keywords; omit query to list purchases.

        product_group is shared by the same item bought at different Stores.
        """
        return find_purchases(query, from_, to, store, widen=False)

    server.add_tool(
        with_from_alias(search_purchases),
        name="search_purchases",
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )

    def semantic_search(
        query: str,
        from_: Annotated[date | None, Field(alias="from")] = None,
        to: date | None = None,
        store: str | None = None,
    ) -> dict:
        """Find purchases by meaning (e.g. "lácteos") when keywords miss.

        Only purchases matched to an embedded Catalog Product are ranked;
        use search_purchases for keyword search over every Invoice Line.
        """
        if not query.strip():
            raise ValueError("query must not be empty")
        if embedder is None:
            raise ValueError(
                "semantic search is not configured; use search_purchases instead"
            )
        try:
            [vector] = embedder.embed([query.strip()])
        except EmbeddingError as error:
            raise ValueError(
                f"semantic search unavailable ({error}); use search_purchases"
            ) from error
        with read_only_connection() as conn:
            rows = conn.execute(
                sql.SQL("""SELECT {local_date}, s.name,
                          {marker} || {credit_marker} || p.name, l.quantity,
                          l.unit_price, l.line_total, i.currency, i.clave,
                          p.embedding <=> %s::halfvec AS distance,
                          l.line_number, m.catalog_product_id, {credit}
                   FROM invoice_line l
                   JOIN invoice i ON i.id = l.invoice_id
                   JOIN store s ON s.id = i.store_id
                   JOIN product_match m USING (invoice_id, line_number)
                   JOIN catalog_product p ON p.id = m.catalog_product_id
                   {override_join}
                   WHERE i.owner = %s AND p.embedding IS NOT NULL AND {not_credit}
                     AND (%s::date IS NULL OR {local_date} >= %s::date)
                     AND (%s::date IS NULL OR {local_date} <= %s::date)
                     AND (%s::text IS NULL OR strpos(lower(unaccent(s.name)), lower(unaccent(%s::text))) > 0)
                   ORDER BY distance, i.issued_at DESC, i.id DESC, l.line_number
                   LIMIT 51""").format(
                    local_date=LOCAL_DATE,
                    marker=MARKER,
                    override_join=OVERRIDE_JOIN,
                    not_credit=NOT_CREDIT,
                    credit=CREDIT,
                    credit_marker=CREDIT_MARKER,
                ),
                (str(vector), owner, from_, from_, to, to, store, store),
            ).fetchall()
        return {
            "purchases": [
                {
                    "date": str(day),
                    "store": store_name,
                    "name": name,
                    "quantity": str(quantity),
                    "unit_price": str(unit_price),
                    "amount_paid": str(amount_paid),
                    "currency": currency,
                    "clave": clave,
                    "distance": f"{Decimal(f'{distance:.4f}').normalize():f}",
                    "line_number": line_number,
                    "catalog_product_id": catalog_product_id,
                    "amount_credited": str(credited),
                }
                for day, store_name, name, quantity, unit_price, amount_paid, currency, clave, distance, line_number, catalog_product_id, credited in rows[
                    :50
                ]
            ],
            "has_more": len(rows) > 50,
        }

    server.add_tool(
        with_from_alias(semantic_search),
        name="semantic_search",
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )

    def spending_summary(
        group_by: Literal["category", "store", "month", "product"],
        from_: Annotated[date | None, Field(alias="from")] = None,
        to: date | None = None,
        query: str | None = None,
    ) -> dict:
        """Summarize spending, optionally filtered by Spanish keywords and dates.

        group_by="product" counts the same item bought at different Stores once.
        Each product group carries a ``product_group`` identity key, since
        different products can share a display name. Credits from Notas de
        Crédito are netted; Unallocated credits come off their Store and month
        and show as "Crédito sin asignar" by category or product, and are left
        out when a keyword query is given.
        """
        group = GROUP_EXPRESSIONS[group_by]
        by_product = group_by == "product"
        key = PRODUCT_SUMMARY_KEY if by_product else sql.SQL("NULL::text")
        # Unallocated credits belong to no line: they come off the invoice's
        # Store and month, and form their own group otherwise (ADR-0003).
        if group_by in ("store", "month"):
            unallocated_group = group
        else:
            unallocated_group = sql.Literal(UNALLOCATED)
        unallocated_key = sql.Literal(UNALLOCATED) if by_product else key
        keyword = (query or "").strip()
        with read_only_connection() as conn:
            rows = conn.execute(
                sql.SQL("""SELECT name, product_group, sum(amount), currency FROM (
                    SELECT {group} AS name, {key} AS product_group,
                           l.line_total - {credit} AS amount, i.currency
                    FROM invoice_line l JOIN invoice i ON i.id = l.invoice_id
                    JOIN store s ON s.id = i.store_id
                    LEFT JOIN product_match m USING (invoice_id, line_number)
                    LEFT JOIN catalog_product p ON p.id = m.catalog_product_id
                    LEFT JOIN cabys_category c ON c.code = l.cabys_code
                    WHERE i.owner = %s AND {not_ignored} AND {not_credit}
                      AND (%s::date IS NULL OR {local_date} >= %s::date)
                      AND (%s::date IS NULL OR {local_date} <= %s::date)
                      AND {keyword}
                    UNION ALL
                    SELECT {unallocated_group}, {unallocated_key}, -lc.amount,
                           i.currency
                    FROM line_credit lc JOIN invoice i ON i.clave = lc.invoice_clave
                    JOIN store s ON s.id = i.store_id
                    WHERE lc.invoice_line IS NULL AND i.owner = %s AND {not_credit}
                      AND {has_counted_line}
                      AND (%s::date IS NULL OR {local_date} >= %s::date)
                      AND (%s::date IS NULL OR {local_date} <= %s::date)
                      AND %s = '') totals
                    GROUP BY 1, 2, 4 ORDER BY 1, 2, 4""").format(
                    group=group,
                    key=key,
                    local_date=LOCAL_DATE,
                    keyword=keyword_filter(),
                    not_ignored=sql.SQL(NOT_IGNORED),
                    not_credit=NOT_CREDIT,
                    credit=CREDIT,
                    unallocated_group=unallocated_group,
                    unallocated_key=unallocated_key,
                    has_counted_line=HAS_COUNTED_LINE,
                ),
                (
                    owner,
                    from_,
                    from_,
                    to,
                    to,
                    *(keyword,) * 4,
                    owner,
                    from_,
                    from_,
                    to,
                    to,
                    keyword,
                ),
            ).fetchall()
        groups = []
        for name, product_group, total, currency in rows:
            entry = {"group": name, "total": str(total), "currency": currency}
            if by_product:
                entry["product_group"] = product_group
            groups.append(entry)
        return {
            "groups": groups,
            "has_more": False,
        }

    server.add_tool(
        with_from_alias(spending_summary),
        name="spending_summary",
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )

    def price_history(query: str, store: str | None = None) -> dict:
        """Find prices paid for a product using Spanish keywords.

        A matched product's purchases at every Store are included.
        """
        if not query.strip():
            raise ValueError("query must not be empty")
        return find_purchases(query, None, None, store, widen=True)

    server.add_tool(
        price_history,
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )

    def compare_prices(query: str, store: str | None = None) -> dict:
        """Compare prices paid for a product across Stores.

        Spanish keywords resolve to product groups. Per group and Store it
        gives the latest and lowest unit price paid (with dates), plus a price
        per kg, L or unit when the product's size is known. cross_store is true
        when the owner bought the group at more than one Store. Ignored lines
        are excluded; a Store filter only selects which groups are found.
        Each Store may also carry current_price (the catalog's price, with the
        date it was checked, omitted if older than 3 days or unavailable), and
        a group cheaper_at when another Store's current price is at least 5%
        lower per kg, L or unit than that of the Store last bought at.
        A group with cross_store false may carry similar_elsewhere: up to 3
        guesses per other Store (name, store, similarity, guess: true, and a
        fresh current_price). They are semantic guesses, only possibly
        equivalent, never the same product, and feed no other tool.
        """
        keyword = query.strip()
        if not keyword:
            raise ValueError("query must not be empty")
        with read_only_connection() as conn:
            rows = conn.execute(
                sql.SQL("""WITH hits AS (
                       SELECT DISTINCT {group} AS key
                       FROM invoice_line l
                       JOIN invoice i ON i.id = l.invoice_id
                       JOIN store s ON s.id = i.store_id
                       JOIN product_match m USING (invoice_id, line_number)
                       JOIN catalog_product p ON p.id = m.catalog_product_id
                       LEFT JOIN cabys_category c ON c.code = l.cabys_code
                       WHERE i.owner = %s AND {not_ignored} AND {not_credit}
                         AND {credit} < l.line_total AND {keyword}
                         AND (%s::text IS NULL OR strpos(lower(unaccent(s.name)),
                                                         lower(unaccent(%s::text))) > 0)
                       ORDER BY key LIMIT 51)
                   SELECT {group}, {name}, s.name, {local_date}, l.unit_price,
                          i.currency, p.size
                   FROM invoice_line l
                   JOIN invoice i ON i.id = l.invoice_id
                   JOIN store s ON s.id = i.store_id
                   JOIN product_match m USING (invoice_id, line_number)
                   JOIN catalog_product p ON p.id = m.catalog_product_id
                   LEFT JOIN cabys_category c ON c.code = l.cabys_code
                   WHERE i.owner = %s AND {not_ignored} AND {not_credit}
                     AND {credit} < l.line_total
                     AND {group} IN (SELECT key FROM hits)
                   ORDER BY i.issued_at, i.id, l.line_number""").format(
                    group=PRODUCT_GROUP,
                    name=GROUP_EXPRESSIONS["product"],
                    local_date=LOCAL_DATE,
                    keyword=keyword_filter(),
                    not_ignored=sql.SQL(NOT_IGNORED),
                    not_credit=NOT_CREDIT,
                    credit=CREDIT,
                ),
                (owner, *(keyword,) * 4, store, store, owner),
            ).fetchall()
            current = current_prices(conn, list({row[0] for row in rows}))
        groups = summarize_purchases(rows)
        for c in current:
            stores = groups[c["key"]]["stores"]
            seen = stores.setdefault((c["store"], c["currency"]), {"store": c["store"]})
            seen["current_price"] = current_price_entry(c)
        offers = offers_by_group(current)
        ordered = sorted(groups.items(), key=lambda item: item[0])
        result = []
        for key, group in ordered[:50]:
            item = {
                "product_group": key,
                "name": group["name"],
                # Purchases only: a Store with just a current price doesn't count.
                "cross_store": len(
                    {n for (n, _), s in group["stores"].items() if "latest" in s}
                )
                > 1,
                "stores": list(group["stores"].values()),
            }
            if not item["cross_store"]:
                with read_only_connection() as conn:
                    guesses = guesses_for_group(
                        conn,
                        key,
                        {n for (n, _), s in group["stores"].items() if "latest" in s},
                    )
                if guesses:
                    item["similar_elsewhere"] = guesses
            hint = _cheaper_hint(group["stores"], offers.get(key, []))
            if hint:
                item["cheaper_at"] = hint
            result.append(item)
        return {
            "groups": result,
            "has_more": len(ordered) > 50,
        }

    server.add_tool(
        compare_prices,
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )

    def price_drops() -> dict:
        """Products the owner buys whose current catalog price is a deal.

        A drop fires when the current price (checked within 3 days, product
        not unavailable) is at least 10% below the price recorded before it,
        however old, when that change was observed in the last 60 days (rule
        price_drop), or below the lowest unit price the
        owner paid in the last 12 months (rule below_lowest_paid). Prices are
        compared per kg, L or unit when sizes parse, in the same currency only.
        Ignored lines and credit notes are excluded. Each drop lists the rules
        that fired and a cheaper_at hint when another Store's current price is
        at least 5% lower than that of the Store last bought at.
        """
        with read_only_connection() as conn:
            rows = recent_purchases(conn, owner)
            current = current_prices(conn, list({row[0] for row in rows}))
            bought = {row[7] for row in rows}
            candidates = [c for c in current if c["id"] in bought]
            history = conn.execute(
                """SELECT catalog_product_id, price, currency,
                          (observed_at AT TIME ZONE %s)::date,
                          observed_at >= now() - make_interval(days => %s)
                   FROM (SELECT *, row_number() OVER (
                             PARTITION BY catalog_product_id
                             ORDER BY observed_at DESC) AS n
                         FROM catalog_price
                         WHERE catalog_product_id = ANY(%s)) h
                   WHERE n <= 2
                   ORDER BY catalog_product_id, observed_at DESC""",
                (COSTA_RICA.key, PRICE_DROP_WINDOW_DAYS, [c["id"] for c in candidates]),
            ).fetchall()
        newest_first: dict[int, list] = {}
        for product_id, price, currency, day, recent in history:
            newest_first.setdefault(product_id, []).append(
                (price, currency, day, recent)
            )
        groups = summarize_purchases(rows)
        offers = offers_by_group(current)

        def comparable(price, size, product_id):
            # Per kg/L/unit when the size parses, else only the same product.
            per = price_per_standard_unit(price, size)
            if per is None:
                return f"p{product_id}", price
            return per["unit"], Decimal(per["amount"])

        drops = []
        for c in sorted(candidates, key=lambda c: (c["key"], c["id"])):
            rules = []
            observations = newest_first.get(c["id"], [])
            if len(observations) >= 2:
                newest_price, newest_currency, _, recent = observations[0]
                previous, previous_currency, previous_day, _ = observations[1]
                if (
                    recent
                    and newest_price == c["price"]
                    and newest_currency == c["currency"] == previous_currency
                    and c["price"] <= previous * (1 - PRICE_DROP_MIN_DROP)
                ):
                    drop = (1 - c["price"] / previous) * 100
                    rules.append(
                        {
                            "rule": "price_drop",
                            "previous_price": str(previous),
                            "previous_date": str(previous_day),
                            "drop_percent": str(drop.quantize(Decimal("0.1"))),
                        }
                    )
            unit = (c["per"] or {}).get("unit", f"p{c['id']}")
            amount = Decimal(c["per"]["amount"]) if c["per"] else c["price"]
            lowest = None
            for key, _, store_name, day, price, currency, size, product_id, _ in rows:
                if key != c["key"] or currency != c["currency"]:
                    continue
                paid_unit, paid_amount = comparable(price, size, product_id)
                if paid_unit == unit and (lowest is None or paid_amount <= lowest[0]):
                    lowest = (paid_amount, store_name, day, price, size)
            if lowest is not None and amount < lowest[0]:
                _, store_name, day, price, size = lowest
                entry = {
                    "unit_price": str(price),
                    "currency": c["currency"],
                    "date": str(day),
                    "store": store_name,
                }
                per = price_per_standard_unit(price, size)
                if per is not None:
                    entry["price_per"] = per
                rules.append({"rule": "below_lowest_paid", "lowest_paid": entry})
            if not rules:
                continue
            item = {
                "product_group": c["key"],
                "name": groups[c["key"]]["name"],
                "store": c["store"],
                "current_price": current_price_entry(c),
                "rules": rules,
            }
            hint = _cheaper_hint(groups[c["key"]]["stores"], offers.get(c["key"], []))
            if hint and hint["store"] != c["store"]:
                item["cheaper_at"] = hint
            drops.append(item)
        return {"drops": drops[:50], "has_more": len(drops) > 50}

    server.add_tool(
        price_drops,
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )

    def shopping_suggestions() -> dict:
        """Product groups the owner is probably due to buy again.

        Considers groups bought on at least 3 distinct Costa Rica days in the
        last 12 months (Ignored lines, credit notes and fully credited lines
        excluded). A group is due once the days since its last purchase reach
        90% of the median gap between its purchase days. Each suggestion has the
        typical quantity (median quantity bought), days_since_last,
        median_gap_days and cheapest_store: the cheaper_at hint from fresh
        current prices (the last-bought Store itself, without a saving, when it is
        already cheapest; null without fresh offers there). Nothing is persisted.
        """
        with read_only_connection() as conn:
            rows = recent_purchases(conn, owner)
            current = current_prices(conn, list({row[0] for row in rows}))
        today = datetime.now(COSTA_RICA).date()
        offers = offers_by_group(current)
        groups = summarize_purchases(rows)
        days: dict[str, set[date]] = {}
        per_day: dict[str, dict[date, Decimal]] = {}
        for row in rows:
            key, day, quantity = row[0], row[3], row[8]
            days.setdefault(key, set()).add(day)
            totals = per_day.setdefault(key, {})
            totals[day] = totals.get(day, Decimal(0)) + quantity
        due = []
        for key, group_days in days.items():
            if len(group_days) < SUGGESTION_MIN_PURCHASES:
                continue
            ordered = sorted(group_days)
            median_gap = median([Decimal((b - a).days) for a, b in pairwise(ordered)])
            since_last = (today - ordered[-1]).days
            if since_last < median_gap * SUGGESTION_DUE_FRACTION:
                continue
            due.append(
                {
                    "product_group": key,
                    "name": groups[key]["name"],
                    "typical_quantity": f"{median(per_day[key].values()).normalize():f}",
                    "days_since_last": since_last,
                    "median_gap_days": f"{median_gap.normalize():f}",
                    "cheapest_store": _cheapest_store(
                        groups[key]["stores"], offers.get(key, [])
                    ),
                }
            )
        due.sort(key=lambda d: (-d["days_since_last"], d["product_group"]))
        return {"suggestions": due[:50], "has_more": len(due) > 50}

    server.add_tool(
        shopping_suggestions,
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )

    def get_invoice(clave: str) -> dict:
        """Return an Invoice, its lines and its Gmail link.

        credits lists the Notas de Crédito applied (amount and reason) and
        net_total the total after them; credits on Ignored lines (🚫) do not
        count while ignored. A Nota de Crédito lists its references instead.
        """
        with read_only_connection(row_factory=psycopg.rows.dict_row) as conn:
            invoice = conn.execute(
                """SELECT i.id, i.clave, i.document_type, i.numero_consecutivo,
                          i.issued_at, s.name AS store, i.currency, i.total,
                          i.gmail_message_id, i.gmail_link
                   FROM invoice i JOIN store s ON s.id = i.store_id
                   WHERE i.owner = %s AND i.clave = %s""",
                (owner, clave),
            ).fetchone()
            if invoice is None:
                return {"invoice": None}
            lines = conn.execute(
                """SELECT l.line_number, l.cabys_code, c.description AS category,
                          l.commercial_code_type, l.commercial_code,
                          (CASE WHEN m.method = 'manual' THEN '📌 ' ELSE '' END
                           || CASE WHEN o.ignored THEN '🚫 ' ELSE '' END
                           || l.description) AS description,
                          p.name AS product_name, m.catalog_product_id,
                          l.quantity, l.unit, l.unit_price,
                          l.tax_rate, l.tax_amount, l.line_total,
                          (SELECT COALESCE(sum(lc.amount), 0) FROM line_credit lc
                           WHERE lc.invoice_clave = %s
                             AND lc.invoice_line = l.line_number) AS amount_credited
                   FROM invoice_line l
                   LEFT JOIN product_match m USING (invoice_id, line_number)
                   LEFT JOIN catalog_product p ON p.id = m.catalog_product_id
                   LEFT JOIN cabys_category c ON c.code = l.cabys_code
                   LEFT JOIN line_override o
                     ON o.invoice_clave = %s AND o.line_number = l.line_number
                    WHERE l.invoice_id = %s ORDER BY l.line_number""",
                (clave, clave, invoice.pop("id")),
            ).fetchall()
            credits = conn.execute(
                sql.SQL("""SELECT lc.credit_clave AS clave, sum(lc.amount) AS amount,
                          sum(lc.amount) FILTER (WHERE (lc.invoice_line IS NULL
                                  AND {has_counted_line})
                              OR (lc.invoice_line IS NOT NULL AND NOT EXISTS (SELECT 1 FROM line_override o
                                  WHERE o.invoice_clave = lc.invoice_clave
                                    AND o.line_number = lc.invoice_line
                                    AND o.ignored))) AS counted,
                          (SELECT string_agg(r.reason, '; ' ORDER BY r.position)
                           FROM credit_reference r
                           WHERE r.credit_clave = lc.credit_clave
                             AND r.invoice_clave = lc.invoice_clave) AS reason
                   FROM line_credit lc
                   JOIN invoice n ON n.clave = lc.credit_clave AND n.owner = %s
                   JOIN invoice i ON i.clave = lc.invoice_clave
                   WHERE lc.invoice_clave = %s
                   GROUP BY lc.credit_clave, lc.invoice_clave, i.id
                   ORDER BY lc.credit_clave""").format(
                    has_counted_line=HAS_COUNTED_LINE
                ),
                (owner, clave),
            ).fetchall()
            references = conn.execute(
                """SELECT r.numero, r.document_type, r.code, r.reason,
                          r.invoice_clave, n.held_reason
                   FROM credit_reference r
                   LEFT JOIN credit_note n ON n.clave = r.credit_clave
                   WHERE r.credit_clave = %s ORDER BY r.position""",
                (clave,),
            ).fetchall()
        invoice["issued_at"] = invoice["issued_at"].astimezone(COSTA_RICA).isoformat()
        invoice["total"] = str(invoice["total"])
        for line in lines:
            for key in (
                "quantity",
                "unit_price",
                "tax_rate",
                "tax_amount",
                "line_total",
                "amount_credited",
            ):
                if line[key] is not None:
                    line[key] = str(line[key])
        invoice["lines"] = lines
        counted = sum(
            (credit.pop("counted") or Decimal(0) for credit in credits), Decimal(0)
        )
        invoice["credits"] = [
            {**credit, "amount": str(credit["amount"])} for credit in credits
        ]
        invoice["net_total"] = str(Decimal(invoice["total"]) - counted)
        if references:
            invoice["references"] = references
        return {"invoice": invoice}

    server.add_tool(
        get_invoice,
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )

    def run_sql(select: str) -> dict:
        """Run one read-only SELECT on the owner's purchases (maximum 50 rows)."""
        select = validate_select(select)
        with read_only_connection() as conn:
            conn.execute("SELECT set_config('cartiq.owner', %s, true)", (owner,))
            conn.execute("SET LOCAL statement_timeout = '1s'")
            conn.execute("SET LOCAL search_path = pg_catalog")
            conn.execute("SET LOCAL ROLE cartiq_sql_reader")
            with conn.cursor(
                name="cartiq_read", row_factory=psycopg.rows.dict_row
            ) as cursor:
                cursor.execute(select)
                rows = cursor.fetchmany(51)

        def encode(value):
            if isinstance(value, (Decimal, date, datetime, time)):
                return str(value)
            if isinstance(value, bytes):
                return b64encode(value).decode("ascii")
            if isinstance(value, list):
                return [encode(item) for item in value]
            if isinstance(value, dict):
                return {key: encode(item) for key, item in value.items()}
            return value

        return {
            "rows": [
                {key: encode(value) for key, value in row.items()} for row in rows[:50]
            ],
            "has_more": len(rows) > 50,
        }

    server.add_tool(
        run_sql,
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )
    # Write tools (ADR-0001): narrow, owner-scoped, idempotent, and audited
    # in the same transaction. Never a generic SQL write path.
    write_annotations = types.ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )

    @contextmanager
    def write_line(invoice_clave: str, line_number: int):
        """Lock the owner's Invoice Line; yield (conn, state) for one write."""
        with psycopg.connect(database_url) as conn:
            row = conn.execute(
                """SELECT l.invoice_id, m.catalog_product_id, m.method,
                          COALESCE(o.ignored, false), l.description, p.name
                   FROM invoice i
                   JOIN invoice_line l ON l.invoice_id = i.id
                   LEFT JOIN product_match m USING (invoice_id, line_number)
                   LEFT JOIN catalog_product p ON p.id = m.catalog_product_id
                   LEFT JOIN line_override o
                     ON o.invoice_clave = i.clave AND o.line_number = l.line_number
                   WHERE i.owner = %s AND i.clave = %s AND l.line_number = %s
                     AND """
                + NOT_CREDIT_NOTE  # credit-note lines are never overridden
                + """
                   FOR UPDATE OF l""",
                (owner, invoice_clave, line_number),
            ).fetchone()
            if row is None:
                raise ValueError("Invoice Line not found")
            invoice_id, product_id, method, ignored, description, product_name = row
            yield (
                conn,
                {
                    "invoice_id": invoice_id,
                    "catalog_product_id": product_id,
                    "method": method,
                    "ignored": ignored,
                    "description": description,
                    "product_name": product_name,
                },
            )

    def record(conn, tool, invoice_clave, line_number, old, new) -> dict:
        conn.execute(
            """INSERT INTO change_log (owner, tool, invoice_clave, line_number, old, new)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (owner, tool, invoice_clave, line_number, Json(old), Json(new)),
        )
        return {
            "changed": True,
            "invoice_clave": invoice_clave,
            "line_number": line_number,
        }

    def unchanged(invoice_clave, line_number) -> dict:
        return {
            "changed": False,
            "invoice_clave": invoice_clave,
            "line_number": line_number,
        }

    def preview_result(line_number, line, old, new) -> dict:
        """A write tool's dry run: readable old → new text, nothing written."""
        return {
            "preview": f"Línea {line_number} «{line['description']}»: {old} → {new}",
            "changed": old != new,
        }

    def current_match(line) -> str:
        if line["product_name"] is None:
            return "(sin producto)"
        return ("📌 " if line["method"] == "manual" else "") + line["product_name"]

    def drop_empty_override(conn, invoice_clave, line_number):
        conn.execute(
            """DELETE FROM line_override WHERE invoice_clave = %s AND line_number = %s
               AND pinned_catalog_product_id IS NULL AND NOT ignored""",
            (invoice_clave, line_number),
        )

    def pin_product_match(
        invoice_clave: str,
        line_number: int,
        catalog_product_id: int,
        preview: bool = False,
    ) -> dict:
        """Fix an Invoice Line's Product Match to an existing Catalog Product.

        The pin survives matching and re-ingestion until unpinned. Identify
        the line by clave and line_number (from get_invoice or search).
        With preview true, validate and describe the change without writing.
        """
        with write_line(invoice_clave, line_number) as (conn, line):
            product = conn.execute(
                "SELECT name FROM catalog_product WHERE id = %s", (catalog_product_id,)
            ).fetchone()
            if not product:
                raise ValueError("Catalog Product not found")
            if preview:
                new = f"📌 {product[0]}"
                if (
                    line["method"] == "manual"
                    and line["catalog_product_id"] == catalog_product_id
                ):
                    new = current_match(line)
                return preview_result(line_number, line, current_match(line), new)
            if line["method"] == "manual" and (
                line["catalog_product_id"] == catalog_product_id
            ):
                return unchanged(invoice_clave, line_number)
            conn.execute(
                """INSERT INTO line_override
                       (invoice_clave, line_number, pinned_catalog_product_id)
                   VALUES (%s, %s, %s)
                   ON CONFLICT (invoice_clave, line_number) DO UPDATE
                   SET pinned_catalog_product_id = EXCLUDED.pinned_catalog_product_id""",
                (invoice_clave, line_number, catalog_product_id),
            )
            conn.execute(
                """INSERT INTO product_match (invoice_id, line_number,
                       catalog_product_id, method, lookup_key, matched_at)
                   VALUES (%s, %s, %s, 'manual', 'manual', now())
                   ON CONFLICT (invoice_id, line_number) DO UPDATE SET
                       catalog_product_id = EXCLUDED.catalog_product_id,
                       method = 'manual', lookup_key = 'manual',
                       matched_at = EXCLUDED.matched_at""",
                (line["invoice_id"], line_number, catalog_product_id),
            )
            return record(
                conn,
                "pin_product_match",
                invoice_clave,
                line_number,
                {
                    "catalog_product_id": line["catalog_product_id"],
                    "method": line["method"],
                },
                {"catalog_product_id": catalog_product_id, "method": "manual"},
            )

    def unpin_product_match(
        invoice_clave: str, line_number: int, preview: bool = False
    ) -> dict:
        """Remove a pin; the line is re-matched automatically on the next match run.

        With preview true, describe the change without writing.
        """
        with write_line(invoice_clave, line_number) as (conn, line):
            if line["method"] != "manual":
                if preview:
                    text = current_match(line)
                    return preview_result(line_number, line, text, text)
                return unchanged(invoice_clave, line_number)
            if preview:
                return preview_result(
                    line_number, line, current_match(line), "(sin producto)"
                )
            conn.execute(
                """UPDATE line_override SET pinned_catalog_product_id = NULL
                   WHERE invoice_clave = %s AND line_number = %s""",
                (invoice_clave, line_number),
            )
            drop_empty_override(conn, invoice_clave, line_number)
            conn.execute(
                "DELETE FROM product_match WHERE invoice_id = %s AND line_number = %s",
                (line["invoice_id"], line_number),
            )
            # Make the line eligible for the code matcher and LLM fallback now.
            conn.execute(
                """UPDATE invoice_line SET match_attempted_at = NULL,
                       fallback_attempted_at = NULL
                   WHERE invoice_id = %s AND line_number = %s""",
                (line["invoice_id"], line_number),
            )
            return record(
                conn,
                "unpin_product_match",
                invoice_clave,
                line_number,
                {"catalog_product_id": line["catalog_product_id"], "method": "manual"},
                {"catalog_product_id": None, "method": None},
            )

    def set_ignored(
        tool: str, invoice_clave: str, line_number: int, ignored: bool, preview: bool
    ):
        with write_line(invoice_clave, line_number) as (conn, line):
            if preview:
                label = {True: "🚫 ignorada", False: "contada en los totales"}
                return preview_result(
                    line_number, line, label[line["ignored"]], label[ignored]
                )
            if line["ignored"] is ignored:
                return unchanged(invoice_clave, line_number)
            conn.execute(
                """INSERT INTO line_override (invoice_clave, line_number, ignored)
                   VALUES (%s, %s, %s)
                   ON CONFLICT (invoice_clave, line_number) DO UPDATE
                   SET ignored = EXCLUDED.ignored""",
                (invoice_clave, line_number, ignored),
            )
            drop_empty_override(conn, invoice_clave, line_number)
            return record(
                conn,
                tool,
                invoice_clave,
                line_number,
                {"ignored": not ignored},
                {"ignored": ignored},
            )

    def ignore_invoice_line(
        invoice_clave: str, line_number: int, preview: bool = False
    ) -> dict:
        """Exclude an Invoice Line from spending totals and matching.

        The line stays visible in search results, marked 🚫. With preview
        true, describe the change without writing.
        """
        return set_ignored(
            "ignore_invoice_line", invoice_clave, line_number, True, preview
        )

    def unignore_invoice_line(
        invoice_clave: str, line_number: int, preview: bool = False
    ) -> dict:
        """Count an ignored Invoice Line in spending totals again.

        With preview true, describe the change without writing.
        """
        return set_ignored(
            "unignore_invoice_line", invoice_clave, line_number, False, preview
        )

    for tool in (
        pin_product_match,
        unpin_product_match,
        ignore_invoice_line,
        unignore_invoice_line,
    ):
        server.add_tool(tool, annotations=write_annotations)

    def list_changes(limit: Annotated[int, Field(ge=1, le=50)] = 20) -> dict:
        """The most recent Chat corrections (pins and ignores), newest first."""
        with read_only_connection(row_factory=psycopg.rows.dict_row) as conn:
            rows = conn.execute(
                """SELECT changed_at, tool, invoice_clave, line_number, old, new
                   FROM change_log WHERE owner = %s ORDER BY id DESC LIMIT %s""",
                (owner, limit),
            ).fetchall()
        for row in rows:
            row["changed_at"] = row["changed_at"].astimezone(COSTA_RICA).isoformat()
        return {"changes": rows}

    def list_overrides(condition: sql.SQL) -> dict:
        with read_only_connection(row_factory=psycopg.rows.dict_row) as conn:
            rows = conn.execute(
                sql.SQL("""SELECT o.invoice_clave, o.line_number, l.description,
                          p.id AS catalog_product_id, p.name AS product_name
                   FROM line_override o
                   JOIN invoice i ON i.clave = o.invoice_clave
                   JOIN invoice_line l
                     ON l.invoice_id = i.id AND l.line_number = o.line_number
                   LEFT JOIN catalog_product p ON p.id = o.pinned_catalog_product_id
                   WHERE i.owner = %s AND {condition}
                   ORDER BY i.issued_at DESC, o.line_number LIMIT 50""").format(
                    condition=condition
                ),
                (owner,),
            ).fetchall()
        return {"lines": rows}

    def list_pinned() -> dict:
        """Invoice Lines whose Product Match the user pinned (📌)."""
        return list_overrides(sql.SQL("o.pinned_catalog_product_id IS NOT NULL"))

    def list_ignored() -> dict:
        """Invoice Lines the user excluded from spending totals (🚫)."""
        return list_overrides(sql.SQL("o.ignored"))

    def find_cleanup_candidates(
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> dict:
        """Invoice Lines worth fixing: unmatched first, then LLM-matched.

        Newest first; Pinned and Ignored lines are excluded. Each line lists up
        to 3 same-Store Catalog Product candidates for pin_product_match.
        """
        with read_only_connection() as conn:
            rows = conn.execute(
                sql.SQL("""SELECT i.clave, l.line_number, l.description, s.name,
                          s.id, {local_date}, m.catalog_product_id, p.name
                   FROM invoice_line l
                   JOIN invoice i ON i.id = l.invoice_id
                   JOIN store s ON s.id = i.store_id
                   LEFT JOIN product_match m USING (invoice_id, line_number)
                   LEFT JOIN catalog_product p ON p.id = m.catalog_product_id
                   WHERE i.owner = %s AND {not_ignored} AND {not_credit}
                     AND (m.invoice_id IS NULL OR m.method = 'llm')
                   ORDER BY (m.invoice_id IS NULL) DESC, i.issued_at DESC,
                            i.id DESC, l.line_number
                   LIMIT %s""").format(
                    local_date=LOCAL_DATE,
                    not_ignored=sql.SQL(NOT_IGNORED),
                    not_credit=NOT_CREDIT,
                ),
                (owner, limit),
            ).fetchall()
            vectors: list | None = None
            if embedder is not None and rows:
                try:
                    vectors = embedder.embed([row[2] for row in rows])
                    if len(vectors) != len(rows):
                        vectors = None
                except EmbeddingError:
                    vectors = None
            lines = []
            for index, row in enumerate(rows):
                clave, number, description, store_name, store_id, day, mid, mname = row
                candidates = []
                if vectors is not None:
                    candidates = [
                        {
                            key: value
                            for key, value in candidate.items()
                            if key not in ("code", "similarity")
                        }
                        for candidate in nearest_candidates(
                            conn, store_id, vectors[index], CLEANUP_CANDIDATES
                        )
                        if candidate["similarity"] >= MIN_SIMILARITY
                    ]
                lines.append(
                    {
                        "invoice_clave": clave,
                        "line_number": number,
                        "description": description,
                        "store": store_name,
                        "date": str(day),
                        "current_match": None
                        if mid is None
                        else {"catalog_product_id": mid, "name": mname},
                        "candidates": candidates,
                    }
                )
        result: dict = {"lines": lines}
        if vectors is None and lines:
            result["note"] = (
                "candidates unavailable; use search_purchases or semantic_search "
                "to find the Catalog Product"
            )
        return result

    for tool in (list_changes, list_pinned, list_ignored, find_cleanup_candidates):
        server.add_tool(
            tool,
            annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
        )

    app = server.streamable_http_app()

    async def authenticate(request, call_next):
        expected = f"Bearer {bearer_token}"
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=authenticate)
    return app
