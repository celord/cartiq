"""Read-only MCP access to a single owner's purchases."""

import hmac
from base64 import b64encode
from contextlib import contextmanager
from datetime import date, datetime, time
from decimal import Decimal
from functools import wraps
from typing import Annotated, Literal

import psycopg
from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from psycopg import sql
from pydantic import Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from cartiq.embeddings import EmbeddingClient, EmbeddingError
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


def keyword_filter():
    """SQL predicate shared by purchase search and spending summaries."""
    return sql.SQL("""(%s = '' OR EXISTS (
        SELECT 1 FROM unnest(ARRAY[l.description, p.name, c.description]) text
        WHERE strpos(lower(unaccent(coalesce(text, ''))), lower(unaccent(%s))) > 0
           OR word_similarity(lower(unaccent(%s)), lower(unaccent(coalesce(text, '')))) > 0.4
           OR to_tsvector('spanish', lower(unaccent(coalesce(text, ''))))
              @@ plainto_tsquery('spanish', lower(unaccent(%s)))
    ))""")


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
                       WHERE %s AND i.owner = %s AND {keyword})
                   SELECT {local_date},
                          s.name, COALESCE(p.name, l.description ||
                              CASE WHEN c.description IS NOT NULL THEN ' — ' || c.description ELSE '' END), l.quantity,
                          l.unit_price, l.line_total, i.currency, i.clave,
                          {group}
                   FROM invoice_line l
                   JOIN invoice i ON i.id = l.invoice_id
                   JOIN store s ON s.id = i.store_id
                   LEFT JOIN product_match m USING (invoice_id, line_number)
                   LEFT JOIN catalog_product p ON p.id = m.catalog_product_id
                   LEFT JOIN cabys_category c ON c.code = l.cabys_code
                   WHERE i.owner = %s
                     AND (%s::date IS NULL OR {local_date} >= %s::date)
                     AND (%s::date IS NULL OR {local_date} <= %s::date)
                     AND (%s::text IS NULL OR strpos(lower(unaccent(s.name)), lower(unaccent(%s::text))) > 0)
                     AND ({keyword} OR {group} IN (SELECT key FROM hits))
                   ORDER BY i.issued_at DESC, i.id DESC, l.line_number
                   LIMIT 51""").format(
                    local_date=LOCAL_DATE, keyword=keyword_filter(), group=PRODUCT_GROUP
                ),
                (
                    widen,
                    owner,
                    *(keyword,) * 4,
                    owner,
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
                }
                for date, store, name, quantity, unit_price, amount_paid, currency, clave, product_group in rows[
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
                sql.SQL("""SELECT {local_date}, s.name, p.name, l.quantity,
                          l.unit_price, l.line_total, i.currency, i.clave,
                          p.embedding <=> %s::halfvec AS distance
                   FROM invoice_line l
                   JOIN invoice i ON i.id = l.invoice_id
                   JOIN store s ON s.id = i.store_id
                   JOIN product_match m USING (invoice_id, line_number)
                   JOIN catalog_product p ON p.id = m.catalog_product_id
                   WHERE i.owner = %s AND p.embedding IS NOT NULL
                     AND (%s::date IS NULL OR {local_date} >= %s::date)
                     AND (%s::date IS NULL OR {local_date} <= %s::date)
                     AND (%s::text IS NULL OR strpos(lower(unaccent(s.name)), lower(unaccent(%s::text))) > 0)
                   ORDER BY distance, i.issued_at DESC, i.id DESC, l.line_number
                   LIMIT 51""").format(local_date=LOCAL_DATE),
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
                }
                for day, store_name, name, quantity, unit_price, amount_paid, currency, clave, distance in rows[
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
        different products can share a display name.
        """
        group = GROUP_EXPRESSIONS[group_by]
        by_product = group_by == "product"
        key = PRODUCT_SUMMARY_KEY if by_product else sql.SQL("NULL::text")
        with read_only_connection() as conn:
            rows = conn.execute(
                sql.SQL("""SELECT {group}, {key}, sum(l.line_total), i.currency
                    FROM invoice_line l JOIN invoice i ON i.id = l.invoice_id
                    JOIN store s ON s.id = i.store_id
                    LEFT JOIN product_match m USING (invoice_id, line_number)
                    LEFT JOIN catalog_product p ON p.id = m.catalog_product_id
                    LEFT JOIN cabys_category c ON c.code = l.cabys_code
                    WHERE i.owner = %s
                      AND (%s::date IS NULL OR {local_date} >= %s::date)
                      AND (%s::date IS NULL OR {local_date} <= %s::date)
                      AND {keyword}
                    GROUP BY 1, 2, i.currency ORDER BY 1, 2, i.currency""").format(
                    group=group,
                    key=key,
                    local_date=LOCAL_DATE,
                    keyword=keyword_filter(),
                ),
                (owner, from_, from_, to, to, *((query or "").strip(),) * 4),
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

    def get_invoice(clave: str) -> dict:
        """Return an Invoice, its lines and its Gmail link."""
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
                          l.commercial_code_type, l.commercial_code, l.description,
                          p.name AS product_name, l.quantity, l.unit, l.unit_price,
                          l.tax_rate, l.tax_amount, l.line_total
                   FROM invoice_line l
                   LEFT JOIN product_match m USING (invoice_id, line_number)
                   LEFT JOIN catalog_product p ON p.id = m.catalog_product_id
                   LEFT JOIN cabys_category c ON c.code = l.cabys_code
                    WHERE l.invoice_id = %s ORDER BY l.line_number""",
                (invoice.pop("id"),),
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
            ):
                if line[key] is not None:
                    line[key] = str(line[key])
        invoice["lines"] = lines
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
    app = server.streamable_http_app()

    async def authenticate(request, call_next):
        expected = f"Bearer {bearer_token}"
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=authenticate)
    return app
