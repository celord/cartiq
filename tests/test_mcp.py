import json
import socket
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import ClassVar

import anyio
import httpx
from cabys_xlsx import build_cabys_xlsx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_matching import FakeWalmartCatalog

from cartiq.cabys import load_cabys
from cartiq.catalog import CatalogProduct, walmart_ean13
from cartiq.embeddings import DIMENSIONS, embed_catalog_products
from cartiq.http import FakeHttpSource, HttpResponse
from cartiq.mailbox import FakeMailbox, Message
from cartiq.mcp import create_app
from cartiq.pipeline import ingest, match_products


@asynccontextmanager
async def client(db, token="test-secret", embedder=None, owner="test-owner"):
    app = create_app(db, owner=owner, bearer_token="test-secret", embedder=embedder)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": f"Bearer {token}"},
        ) as http,
        streamable_http_client("http://127.0.0.1:8000/mcp", http_client=http) as (
            read,
            write,
            _,
        ),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session


def test_fuzzy_search_across_description_product_and_cabys(db):
    body = build_cabys_xlsx(
        [
            ("1234567890123", "Cereales de grano", "1%"),
            ("9876543210987", "Pescado en conserva", "13%"),
        ]
    )
    load_cabys(
        db,
        FakeHttpSource(get_response=HttpResponse(200, {}, body)),
        "https://example.test",
    )
    fixtures = Path(__file__).parent / "fixtures"
    xml = (
        (fixtures / "walmart-factura.xml")
        .read_bytes()
        .replace(b"FRUTA FICTICIA", "Atún natural".encode())
    )
    ingest(db, FakeMailbox([Message("walmart", xml)]), owner="test-owner")
    catalog = FakeWalmartCatalog()
    catalog.products[walmart_ean13("0123456789012")] = CatalogProduct(
        name="Quinoa especial"
    )
    match_products(db, {"vtex": catalog})

    async def run():
        async with client(db) as session:
            for query, expected in [
                ("quinoaa", "Quinoa especial"),
                ("arroz", "Quinoa especial"),
                ("atun", "Atún natural — Pescado en conserva"),
                ("pescado", "Atún natural — Pescado en conserva"),
                ("pescados conservas", "Atún natural — Pescado en conserva"),
            ]:
                result = await session.call_tool("search_purchases", {"query": query})
                assert not result.isError
                assert [
                    p["name"] for p in json.loads(result.content[0].text)["purchases"]
                ] == [expected]

    anyio.run(run)


def test_optional_query_with_inclusive_dates_and_store_filter(db):
    fixtures = Path(__file__).parent / "fixtures"
    ingest(
        db,
        FakeMailbox(
            [
                Message("walmart", (fixtures / "walmart-factura.xml").read_bytes()),
                Message(
                    "pricesmart", (fixtures / "pricesmart-factura.xml").read_bytes()
                ),
            ]
        ),
        owner="test-owner",
    )

    async def run():
        async with client(db) as session:
            tools = await session.list_tools()
            search = next(
                tool for tool in tools.tools if tool.name == "search_purchases"
            )
            assert search.annotations.readOnlyHint is True
            schema = search.inputSchema
            assert {"query", "from", "to", "store"} <= set(schema["properties"])
            assert not schema.get("required")
            result = await session.call_tool(
                "search_purchases",
                {"from": "2025-11-16", "to": "2025-11-16", "store": "walmart"},
            )
            assert not result.isError
            purchases = json.loads(result.content[0].text)["purchases"]
            assert len(purchases) == 2
            assert {p["date"] for p in purchases} == {"2025-11-16"}
            assert {p["store"] for p in purchases} == {"Walmart Costa Rica"}
            result = await session.call_tool("search_purchases", {"from": "2025-11-17"})
            assert len(json.loads(result.content[0].text)["purchases"]) == 2

    anyio.run(run)


def test_spending_summary_groups_filtered_owner_lines(db):
    fixtures = Path(__file__).parent / "fixtures"
    ingest(
        db,
        FakeMailbox([Message("w", (fixtures / "walmart-factura.xml").read_bytes())]),
        owner="test-owner",
    )

    async def run():
        async with client(db) as session:
            result = await session.call_tool(
                "spending_summary",
                {
                    "group_by": "store",
                    "query": "arroz",
                    "from": "2025-11-16",
                    "to": "2025-11-16",
                },
            )
            assert not result.isError
            assert json.loads(result.content[0].text) == {
                "groups": [
                    {
                        "group": "Walmart Costa Rica",
                        "total": "226.27900",
                        "currency": "CRC",
                    }
                ],
                "has_more": False,
            }
            result = await session.call_tool(
                "spending_summary", {"group_by": "store", "from": "2025-11-17"}
            )
            assert not result.isError
            assert json.loads(result.content[0].text)["groups"] == []

    anyio.run(run)


def test_spending_summary_returns_all_groups(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    clave = b"00000000000000000000000000000000000000000000000001"
    messages = [
        Message(
            str(i),
            xml.replace(clave, f"{i:050d}".encode()).replace(
                b"1234567890123", f"{i:013d}".encode()
            ),
        )
        for i in range(1, 54)
    ]
    ingest(db, FakeMailbox(messages), owner="test-owner")

    async def run():
        async with client(db) as session:
            result = await session.call_tool(
                "spending_summary", {"group_by": "category"}
            )
            assert not result.isError
            data = json.loads(result.content[0].text)
            assert {group["group"] for group in data["groups"]} == {
                *(f"{i:013d}" for i in range(1, 54)),
                "9876543210987",
            }
            assert data["has_more"] is False

    anyio.run(run)


def test_spending_summary_category_and_month_respect_owner(db):
    body = build_cabys_xlsx(
        [("1234567890123", "Cereales", "1%"), ("9876543210987", "Frutas", "13%")]
    )
    load_cabys(
        db,
        FakeHttpSource(get_response=HttpResponse(200, {}, body)),
        "https://example.test",
    )
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("w", xml)]), owner="test-owner")
    other = xml.replace(
        b"00000000000000000000000000000000000000000000000001",
        b"00000000000000000000000000000000000000000000000002",
    )
    ingest(db, FakeMailbox([Message("other", other)]), owner="other-owner")

    async def run():
        async with client(db) as session:
            result = await session.call_tool(
                "spending_summary", {"group_by": "category"}
            )
            assert not result.isError
            data = json.loads(result.content[0].text)
            assert data["groups"] == [
                {"group": "Cereales", "total": "226.27900", "currency": "CRC"},
                {"group": "Frutas", "total": "303.303", "currency": "CRC"},
            ]
            result = await session.call_tool("spending_summary", {"group_by": "month"})
            assert json.loads(result.content[0].text)["groups"] == [
                {"group": "2025-11", "total": "529.58200", "currency": "CRC"}
            ]
            result = await session.call_tool(
                "spending_summary", {"group_by": "invalid"}
            )
            assert result.isError

    anyio.run(run)


def test_price_history_finds_purchases_with_spanish_keywords_and_store(db):
    fixtures = Path(__file__).parent / "fixtures"
    ingest(
        db,
        FakeMailbox([Message("w", (fixtures / "walmart-factura.xml").read_bytes())]),
        owner="test-owner",
    )

    async def run():
        async with client(db) as session:
            result = await session.call_tool(
                "price_history", {"query": "arroz", "store": "walmart"}
            )
            assert not result.isError
            data = json.loads(result.content[0].text)
            assert len(data["purchases"]) == 1
            assert data["purchases"][0]["unit_price"] == "100.12345"
            assert data["purchases"][0]["currency"] == "CRC"
            assert not data["has_more"]
            result = await session.call_tool(
                "price_history", {"query": "arroz", "store": "pricesmart"}
            )
            assert json.loads(result.content[0].text)["purchases"] == []

    anyio.run(run)


def test_get_invoice_returns_lines_and_link_only_for_owner(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")
    other = xml.replace(
        b"00000000000000000000000000000000000000000000000001",
        b"00000000000000000000000000000000000000000000000002",
    )
    ingest(db, FakeMailbox([Message("other", other)]), owner="other-owner")

    async def run():
        async with client(db) as session:
            result = await session.call_tool(
                "get_invoice",
                {"clave": "00000000000000000000000000000000000000000000000001"},
            )
            assert not result.isError
            data = json.loads(result.content[0].text)
            assert data["invoice"]["total"] == "529.582"
            assert "message-1" in data["invoice"]["gmail_link"]
            assert len(data["invoice"]["lines"]) == 2
            assert data["invoice"]["lines"][0]["unit_price"] == "100.12345"
            result = await session.call_tool(
                "get_invoice",
                {"clave": "00000000000000000000000000000000000000000000000002"},
            )
            assert json.loads(result.content[0].text)["invoice"] is None

    anyio.run(run)


def test_get_invoice_returns_every_line(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    first = xml[
        xml.index(b"<LineaDetalle>") : xml.index(b"</LineaDetalle>")
        + len(b"</LineaDetalle>")
    ]
    extra = b"".join(
        first.replace(
            b"<NumeroLinea>1</NumeroLinea>", f"<NumeroLinea>{n}</NumeroLinea>".encode()
        )
        for n in range(3, 54)
    )
    ingest(
        db,
        FakeMailbox(
            [
                Message(
                    "large",
                    xml.replace(b"</DetalleServicio>", extra + b"</DetalleServicio>"),
                )
            ]
        ),
        owner="test-owner",
    )

    async def run():
        async with client(db) as session:
            result = await session.call_tool("get_invoice", {"clave": f"{1:050d}"})
            assert not result.isError
            data = json.loads(result.content[0].text)
            assert [line["line_number"] for line in data["invoice"]["lines"]] == list(
                range(1, 54)
            )
            assert "has_more" not in data

    anyio.run(run)


def test_run_sql_enforces_read_only_owner_timeout_and_cap(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("w", xml)]), owner="test-owner")
    clave = b"00000000000000000000000000000000000000000000000001"
    ingest(
        db,
        FakeMailbox(
            [
                Message(str(i), xml.replace(clave, f"{i:050d}".encode()))
                for i in range(3, 10)
            ]
        ),
        owner="test-owner",
    )
    other = xml.replace(
        b"00000000000000000000000000000000000000000000000001",
        b"00000000000000000000000000000000000000000000000002",
    )
    ingest(db, FakeMailbox([Message("other", other)]), owner="other-owner")
    catalog = FakeWalmartCatalog()
    catalog.products[walmart_ean13("0123456789012")] = CatalogProduct(name="Arroz")
    match_products(db, {"vtex": catalog})

    async def run():
        async with client(db) as session:
            result = await session.call_tool(
                "run_sql", {"select": "SELECT current_user AS role"}
            )
            assert json.loads(result.content[0].text)["rows"] == [
                {"role": "cartiq_sql_reader"}
            ]
            result = await session.call_tool(
                "run_sql", {"select": "SELECT owner FROM invoice"}
            )
            assert not result.isError
            assert (
                json.loads(result.content[0].text)["rows"]
                == [{"owner": "test-owner"}] * 8
            )
            for table in ("invoice_line", "product_match"):
                result = await session.call_tool(
                    "run_sql", {"select": f"SELECT * FROM {table}"}
                )
                assert not result.isError
                assert len(json.loads(result.content[0].text)["rows"]) == (
                    16 if table == "invoice_line" else 8
                )
            result = await session.call_tool(
                "run_sql",
                {
                    "select": "WITH mine AS (SELECT * FROM invoice) SELECT count(*) AS n FROM mine"
                },
            )
            assert json.loads(result.content[0].text)["rows"] == [{"n": 8}]
            result = await session.call_tool(
                "run_sql",
                {"select": "SELECT * FROM invoice WHERE owner = 'other-owner'"},
            )
            assert json.loads(result.content[0].text)["rows"] == []
            for statement in (
                "DELETE FROM invoice",
                "CREATE TABLE evil (x int)",
                "SELECT 1; DELETE FROM invoice",
                "WITH x AS (DELETE FROM invoice RETURNING *) SELECT * FROM x",
                "SELECT set_config('cartiq.owner', 'other-owner', true)",
                "SELECT set_config('role', 'none', true)",
                "SELECT set_config('statement_timeout', '0', true)",
                "SELECT * FROM ingestion_run",
                "SELECT * FROM pg_catalog.pg_class",
                "SELECT pg_catalog.pg_read_file('/etc/passwd')",
            ):
                result = await session.call_tool("run_sql", {"select": statement})
                assert result.isError, statement
            result = await session.call_tool(
                "run_sql", {"select": "SELECT pg_sleep(0)"}
            )
            assert result.isError
            assert "function is not permitted" in result.content[0].text
            result = await session.call_tool(
                "run_sql", {"select": "SELECT generate_series(1, 100) AS n"}
            )
            assert result.isError
            assert "function is not permitted" in result.content[0].text
            result = await session.call_tool(
                "run_sql",
                {"select": "SELECT a.clave FROM invoice a CROSS JOIN invoice b"},
            )
            assert not result.isError
            data = json.loads(result.content[0].text)
            assert len(data["rows"]) == 50
            assert data["has_more"] is True

    anyio.run(run)


def test_search_is_owner_scoped_and_caps_results_at_50(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    clave = b"00000000000000000000000000000000000000000000000001"
    messages = [
        Message(str(i), xml.replace(clave, f"{i:050d}".encode())) for i in range(1, 27)
    ]
    ingest(db, FakeMailbox(messages), owner="test-owner")
    ingest(
        db,
        FakeMailbox([Message("other", xml.replace(clave, f"{99:050d}".encode()))]),
        owner="other-owner",
    )

    async def run():
        async with client(db) as session:
            result = await session.call_tool("search_purchases", {})
            data = json.loads(result.content[0].text)
            assert len(data["purchases"]) == 50
            assert data["has_more"] is True
            assert f"{99:050d}" not in {p["clave"] for p in data["purchases"]}
            result = await session.call_tool("search_purchases", {"query": "arroz"})
            data = json.loads(result.content[0].text)
            assert len(data["purchases"]) == 26
            assert data["has_more"] is False
            assert f"{99:050d}" not in {p["clave"] for p in data["purchases"]}

    anyio.run(run)


def test_http_rejects_missing_or_incorrect_bearer_token(db):
    async def run():
        app = create_app(db, owner="test-owner", bearer_token="test-secret")
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http,
        ):
            for headers in [
                {},
                {"Authorization": "Bearer wrong"},
                {"Authorization": "test-secret"},
            ]:
                response = await http.post("http://127.0.0.1:8000/mcp", headers=headers)
                assert response.status_code == 401
                assert response.headers["www-authenticate"] == "Bearer"
            response = await http.get(
                "http://attacker.example/mcp",
                headers={"Authorization": "Bearer test-secret"},
            )
            assert response.status_code == 421

    anyio.run(run)


def test_mcp_command_rejects_empty_token_file(db, tmp_path):
    (tmp_path / "config.toml").write_text(
        'owner = "test-owner"\n[mcp]\nbearer_token_file = "mcp-token"\n'
    )
    (tmp_path / "mcp-token").write_text("\n")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from cartiq.cli import main; main()",
            "mcp",
            "--database-url",
            db,
            "--config-dir",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode != 0
    assert "token" in result.stderr.lower()


def test_mcp_command_serves_with_owner_and_secret_from_config(db, tmp_path):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("walmart", xml)]), owner="test-owner")
    (tmp_path / "config.toml").write_text(
        'owner = "test-owner"\n[mcp]\nbearer_token_file = "mcp-token"\n'
    )
    (tmp_path / "mcp-token").write_text("test-secret\n")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from cartiq.cli import main; main()",
            "mcp",
            "--database-url",
            db,
            "--config-dir",
            str(tmp_path),
            "--port",
            str(port),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    async def run():
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx.AsyncClient(
            headers={"Authorization": "Bearer test-secret"}
        ) as http:
            for attempt in range(100):
                try:
                    await http.get(url)
                    break
                except httpx.ConnectError:
                    if process.poll() is not None or attempt == 99:
                        raise
                    await anyio.sleep(0.1)
            async with (
                streamable_http_client(url, http_client=http) as (read, write, _),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                result = await session.call_tool("search_purchases", {})
                assert not result.isError
                assert len(json.loads(result.content[0].text)["purchases"]) == 2

    try:
        anyio.run(run)
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_search_purchases_returns_exact_purchase_from_matched_product(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")
    catalog = FakeWalmartCatalog()
    catalog.products[walmart_ean13("0123456789012")] = CatalogProduct(
        name="Arroz Jazmín"
    )
    match_products(db, {"vtex": catalog})

    async def run():
        async with client(db) as session:
            result = await session.call_tool("search_purchases", {"query": "jazmin"})
            assert not result.isError
            assert json.loads(result.content[0].text) == {
                "purchases": [
                    {
                        "date": "2025-11-16",
                        "store": "Walmart Costa Rica",
                        "name": "Arroz Jazmín",
                        "quantity": "2",
                        "unit_price": "100.12345",
                        "amount_paid": "226.27900",
                        "currency": "CRC",
                        "clave": "00000000000000000000000000000000000000000000000001",
                        "product_group": "p1",
                        "line_number": 1,
                        "catalog_product_id": 1,
                        "amount_credited": "0",
                    }
                ],
                "has_more": False,
            }

    anyio.run(run)


class ConceptEmbeddings:
    """Embeds texts onto concept axes, so related words share a vector."""

    CONCEPTS: ClassVar[dict[str, int]] = {
        "lácteos": 1,
        "leche": 1,
        "cereal": 2,
        "arroz": 2,
    }

    def __init__(self):
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        vectors = []
        for text in texts:
            vector = [0.0] * DIMENSIONS
            axes = [a for w, a in self.CONCEPTS.items() if w in text.lower()]
            vector[axes[0] if axes else 0] = 1.0
            vectors.append(vector)
        return vectors


def semantic_fixture(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    clave = b"00000000000000000000000000000000000000000000000001"
    ingest(db, FakeMailbox([Message("mine", xml)]), owner="test-owner")
    other = xml.replace(clave, f"{99:050d}".encode())
    ingest(db, FakeMailbox([Message("other", other)]), owner="other-owner")
    catalog = FakeWalmartCatalog()
    catalog.products[walmart_ean13("0123456789012")] = CatalogProduct(
        name="Leche entera"
    )
    match_products(db, {"vtex": catalog})
    embedder = ConceptEmbeddings()
    embed_catalog_products(db, embedder)
    return embedder


def test_semantic_search_finds_purchase_without_lexical_overlap(db):
    embedder = semantic_fixture(db)

    async def run():
        async with client(db, embedder=embedder) as session:
            lexical = await session.call_tool("search_purchases", {"query": "lácteos"})
            assert json.loads(lexical.content[0].text)["purchases"] == []
            result = await session.call_tool("semantic_search", {"query": "lácteos"})
            assert not result.isError
            data = json.loads(result.content[0].text)
            assert data["has_more"] is False
            assert data["purchases"][0] == {
                "date": "2025-11-16",
                "store": "Walmart Costa Rica",
                "name": "Leche entera",
                "quantity": "2",
                "unit_price": "100.12345",
                "amount_paid": "226.27900",
                "currency": "CRC",
                "clave": "00000000000000000000000000000000000000000000000001",
                "distance": "0",
                "line_number": 1,
                "catalog_product_id": 1,
                "amount_credited": "0",
            }
            assert embedder.calls[-1] == ["lácteos"]

    anyio.run(run)


def test_semantic_search_is_owner_scoped_and_read_only(db):
    embedder = semantic_fixture(db)

    async def run():
        async with client(db, embedder=embedder) as session:
            tools = await session.list_tools()
            tool = next(t for t in tools.tools if t.name == "semantic_search")
            assert tool.annotations.readOnlyHint is True
            assert {"query", "from", "to", "store"} <= set(
                tool.inputSchema["properties"]
            )
            result = await session.call_tool("semantic_search", {"query": "leche"})
            purchases = json.loads(result.content[0].text)["purchases"]
            assert purchases
            assert f"{99:050d}" not in {p["clave"] for p in purchases}

    anyio.run(run)


def test_semantic_search_without_embedder_reports_unavailable(db):
    semantic_fixture(db)

    async def run():
        async with client(db) as session:
            result = await session.call_tool("semantic_search", {"query": "leche"})
            assert result.isError
            assert "search_purchases" in result.content[0].text

    anyio.run(run)
