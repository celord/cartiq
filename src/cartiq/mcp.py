"""Read-only MCP access to a single owner's purchases."""

import hmac
from datetime import date
from functools import wraps
from typing import Annotated

import psycopg
from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response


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
    app = server.streamable_http_app()

    async def authenticate(request, call_next):
        expected = f"Bearer {bearer_token}"
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=authenticate)
    return app
