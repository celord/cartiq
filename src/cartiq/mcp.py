"""Read-only MCP access to a single owner's purchases."""

import hmac
from base64 import b64encode
from datetime import date, datetime, time
from decimal import Decimal
from functools import wraps
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

import psycopg
from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from cartiq.sql_security import validate_select


def create_app(database_url: str, *, owner: str, bearer_token: str):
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

    def search_purchases(
        query: str | None = None,
        from_: Annotated[date | None, Field(alias="from")] = None,
        to: date | None = None,
        store: str | None = None,
    ) -> dict:
        """Search purchases using Spanish keywords; omit query to list purchases."""
        with psycopg.connect(database_url) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            rows = conn.execute(
                """SELECT (i.issued_at AT TIME ZONE 'America/Costa_Rica')::date,
                          s.name, COALESCE(p.name, l.description ||
                              CASE WHEN c.description IS NOT NULL THEN ' — ' || c.description ELSE '' END), l.quantity,
                          l.unit_price, l.line_total, i.currency, i.clave
                   FROM invoice_line l
                   JOIN invoice i ON i.id = l.invoice_id
                   JOIN store s ON s.id = i.store_id
                   LEFT JOIN product_match m USING (invoice_id, line_number)
                   LEFT JOIN catalog_product p ON p.id = m.catalog_product_id
                   LEFT JOIN cabys_category c ON c.code = l.cabys_code
                   WHERE i.owner = %s
                     AND (%s::date IS NULL OR (i.issued_at AT TIME ZONE 'America/Costa_Rica')::date >= %s::date)
                     AND (%s::date IS NULL OR (i.issued_at AT TIME ZONE 'America/Costa_Rica')::date <= %s::date)
                     AND (%s::text IS NULL OR strpos(lower(unaccent(s.name)), lower(unaccent(%s::text))) > 0)
                     AND (
                     %s = '' OR EXISTS (
                       SELECT 1 FROM unnest(ARRAY[l.description, p.name, c.description]) text
                       WHERE strpos(lower(unaccent(coalesce(text, ''))), lower(unaccent(%s))) > 0
                          OR word_similarity(lower(unaccent(%s)), lower(unaccent(coalesce(text, '')))) > 0.4
                          OR to_tsvector('spanish', lower(unaccent(coalesce(text, ''))))
                             @@ plainto_tsquery('spanish', lower(unaccent(%s)))
                     ))
                   ORDER BY i.issued_at DESC, i.id DESC, l.line_number
                   LIMIT 51""",
                (
                    owner,
                    from_,
                    from_,
                    to,
                    to,
                    store,
                    store,
                    (query or "").strip(),
                    (query or "").strip(),
                    (query or "").strip(),
                    (query or "").strip(),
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
                }
                for date, store, name, quantity, unit_price, amount_paid, currency, clave in rows[
                    :50
                ]
            ],
            "has_more": len(rows) > 50,
        }

    # FastMCP validates aliases but passes the alias, not the Python field name,
    # to the callable. Keep the public MCP parameter named "from".
    @wraps(search_purchases)
    def search_tool(**kwargs):
        kwargs["from_"] = kwargs.pop("from", None)
        return search_purchases(**kwargs)

    server.add_tool(
        search_tool,
        name="search_purchases",
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )

    def spending_summary(
        group_by: Literal["category", "store", "month"],
        from_: Annotated[date | None, Field(alias="from")] = None,
        to: date | None = None,
        query: str | None = None,
    ) -> dict:
        """Summarize spending, optionally filtered by Spanish keywords and dates."""
        group = {
            "category": "COALESCE(c.description, l.cabys_code)",
            "store": "s.name",
            "month": "to_char(i.issued_at AT TIME ZONE 'America/Costa_Rica', 'YYYY-MM')",
        }[group_by]
        with psycopg.connect(database_url) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            rows = conn.execute(
                f"""SELECT {group}, sum(l.line_total), i.currency
                    FROM invoice_line l JOIN invoice i ON i.id = l.invoice_id
                    JOIN store s ON s.id = i.store_id
                    LEFT JOIN product_match m USING (invoice_id, line_number)
                    LEFT JOIN catalog_product p ON p.id = m.catalog_product_id
                    LEFT JOIN cabys_category c ON c.code = l.cabys_code
                    WHERE i.owner = %s
                      AND (%s::date IS NULL OR (i.issued_at AT TIME ZONE 'America/Costa_Rica')::date >= %s::date)
                      AND (%s::date IS NULL OR (i.issued_at AT TIME ZONE 'America/Costa_Rica')::date <= %s::date)
                      AND (%s = '' OR EXISTS (
                          SELECT 1 FROM unnest(ARRAY[l.description, p.name, c.description]) text
                          WHERE strpos(lower(unaccent(coalesce(text, ''))), lower(unaccent(%s))) > 0
                             OR word_similarity(lower(unaccent(%s)), lower(unaccent(coalesce(text, '')))) > 0.4
                             OR to_tsvector('spanish', lower(unaccent(coalesce(text, ''))))
                                @@ plainto_tsquery('spanish', lower(unaccent(%s)))
                      ))
                    GROUP BY 1, i.currency ORDER BY 1, i.currency LIMIT 51""",
                (owner, from_, from_, to, to, *((query or "").strip(),) * 4),
            ).fetchall()
        return {
            "groups": [
                {"group": group, "total": str(total), "currency": currency}
                for group, total, currency in rows[:50]
            ],
            "has_more": len(rows) > 50,
        }

    @wraps(spending_summary)
    def spending_tool(**kwargs):
        kwargs["from_"] = kwargs.pop("from", None)
        return spending_summary(**kwargs)

    server.add_tool(
        spending_tool,
        name="spending_summary",
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )

    def price_history(query: str, store: str | None = None) -> dict:
        """Find prices paid for a product using Spanish keywords."""
        if not query.strip():
            raise ValueError("query must not be empty")
        return search_purchases(query=query, store=store)

    server.add_tool(
        price_history,
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )

    def get_invoice(clave: str) -> dict:
        """Return an Invoice, its lines and its Gmail link."""
        with psycopg.connect(database_url, row_factory=psycopg.rows.dict_row) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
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
                   WHERE l.invoice_id = %s ORDER BY l.line_number LIMIT 51""",
                (invoice.pop("id"),),
            ).fetchall()
        invoice["issued_at"] = (
            invoice["issued_at"].astimezone(ZoneInfo("America/Costa_Rica")).isoformat()
        )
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
        invoice["lines"] = lines[:50]
        return {"invoice": invoice, "has_more": len(lines) > 50}

    server.add_tool(
        get_invoice,
        annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )

    def run_sql(select: str) -> dict:
        """Run one read-only SELECT on the owner's purchases (maximum 50 rows)."""
        select = validate_select(select)
        with psycopg.connect(database_url) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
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
