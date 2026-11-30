import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import monotonic
from urllib.parse import parse_qs, urlsplit

import psycopg

from cartiq.catalog import (
    CatalogProduct,
    PriceSmartCatalog,
    RequestThrottle,
    WalmartCatalog,
    walmart_ean13,
)
from cartiq.mailbox import FakeMailbox, Message
from cartiq.pipeline import ingest, match_products


class FakeWalmartCatalog:
    def __init__(self):
        self.products = {}
        self.lookups = []

    def lookup_key(self, code_type, code):
        return walmart_ean13(code) if code_type == "03" else None

    def lookup(self, key):
        self.lookups.append(key)
        result = self.products.get(key)
        if isinstance(result, Exception):
            raise result
        return result


class FakePriceSmartCatalog:
    def __init__(self):
        self.products = {}
        self.lookups = []

    def lookup_key(self, code_type, code):
        return code if code_type == "01" else None

    def lookup(self, key):
        self.lookups.append(key)
        result = self.products.get(key)
        if isinstance(result, Exception):
            raise result
        return result


def test_pricesmart_lines_route_to_bloomreach_and_retry_weekly(db):
    xml = (Path(__file__).parent / "fixtures/pricesmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT id, name, catalog_adapter FROM store"
        ).fetchall() == [("3101231707", "Prismar de Costa Rica, S.A.", "bloomreach")]

    pricesmart = FakePriceSmartCatalog()
    walmart = FakeWalmartCatalog()
    catalogs = {"bloomreach": pricesmart, "vtex": walmart}
    pricesmart.products["389596"] = CatalogProduct(
        name="Arroz Jazmín de prueba",
        brand="Member's Selection",
        size="9.07 kg",
        url="https://www.pricesmart.com/es-cr/producto/arroz-jazmin",
        latest_price=Decimal("9995.00"),
    )
    pricesmart.products["112233"] = OSError("site unavailable")
    now = datetime(2026, 1, 1, tzinfo=UTC)

    match_products(db, catalogs, now=now)
    assert pricesmart.lookups == ["389596", "112233"]
    assert walmart.lookups == []
    with psycopg.connect(db) as conn:
        assert conn.execute("""
            SELECT l.line_number, p.store_id, p.code, p.name, p.brand, p.size,
                   p.url, p.latest_price, p.fetched_at, m.method, m.lookup_key, m.matched_at
            FROM product_match m JOIN invoice_line l USING (invoice_id, line_number)
            JOIN catalog_product p ON p.id = m.catalog_product_id
        """).fetchall() == [
            (
                1,
                "3101231707",
                "389596",
                "Arroz Jazmín de prueba",
                "Member's Selection",
                "9.07 kg",
                "https://www.pricesmart.com/es-cr/producto/arroz-jazmin",
                Decimal("9995.00"),
                now,
                "code",
                "389596",
                now,
            )
        ]
        assert conn.execute(
            "SELECT line_number, match_attempted_at FROM invoice_line ORDER BY line_number"
        ).fetchall() == [(1, now), (2, now)]

    # The failed lookup is retried only once the line is due (>= 7 days).
    match_products(db, catalogs, now=now + timedelta(days=6))
    assert pricesmart.lookups == ["389596", "112233"]
    pricesmart.products["112233"] = CatalogProduct(
        name="Atún de prueba", latest_price=Decimal("1550.00")
    )
    match_products(db, catalogs, now=now + timedelta(days=7))
    assert pricesmart.lookups == ["389596", "112233", "112233"]
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT line_number FROM product_match ORDER BY line_number"
        ).fetchall() == [(1,), (2,)]
        assert conn.execute(
            "SELECT match_attempted_at FROM invoice_line WHERE line_number = 2"
        ).fetchone() == (now + timedelta(days=7),)


def test_one_run_matches_each_store_with_its_own_adapter(db):
    walmart_xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    pricesmart_xml = (
        Path(__file__).parent / "fixtures/pricesmart-factura.xml"
    ).read_bytes()
    ingest(
        db,
        FakeMailbox(
            [Message("message-1", walmart_xml), Message("message-2", pricesmart_xml)]
        ),
        owner="test-owner",
    )
    walmart = FakeWalmartCatalog()
    pricesmart = FakePriceSmartCatalog()
    walmart.products[walmart_ean13("0123456789012")] = CatalogProduct(
        name="Arroz Walmart"
    )
    walmart.products[walmart_ean13("0987654321098")] = CatalogProduct(
        name="Fruta Walmart"
    )
    pricesmart.products["389596"] = CatalogProduct(name="Arroz PriceSmart")
    pricesmart.products["112233"] = CatalogProduct(name="Atún PriceSmart")

    match_products(db, {"vtex": walmart, "bloomreach": pricesmart})

    assert pricesmart.lookups == ["389596", "112233"]
    assert walmart.lookups == [
        walmart_ean13("0123456789012"),
        walmart_ean13("0987654321098"),
    ]
    with psycopg.connect(db) as conn:
        assert conn.execute("""
            SELECT s.catalog_adapter, p.name FROM product_match m
            JOIN invoice_line l USING (invoice_id, line_number)
            JOIN invoice i ON i.id = l.invoice_id
            JOIN store s ON s.id = i.store_id
            JOIN catalog_product p ON p.id = m.catalog_product_id
            ORDER BY p.name
        """).fetchall() == [
            ("bloomreach", "Arroz PriceSmart"),
            ("vtex", "Arroz Walmart"),
            ("bloomreach", "Atún PriceSmart"),
            ("vtex", "Fruta Walmart"),
        ]


def test_matching_caches_products_and_retries_unmatched_lines_weekly(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")
    catalog = FakeWalmartCatalog()
    first_key = walmart_ean13("0123456789012")
    second_key = walmart_ean13("0987654321098")
    catalog.products[first_key] = CatalogProduct(
        name="Arroz de prueba",
        brand="Marca",
        size="1 kg",
        url="https://www.walmart.co.cr/arroz/p",
        latest_price=Decimal("1250.50"),
    )
    now = datetime(2026, 1, 1, tzinfo=UTC)

    match_products(db, {"vtex": catalog}, now=now)
    with psycopg.connect(db) as conn:
        assert conn.execute("""
            SELECT l.line_number, p.store_id, p.code, p.name, p.brand, p.size,
                   p.url, p.latest_price, p.fetched_at, m.method, m.lookup_key, m.matched_at
            FROM product_match m JOIN invoice_line l USING (invoice_id, line_number)
            JOIN catalog_product p ON p.id = m.catalog_product_id
        """).fetchall() == [
            (
                1,
                "3102007223",
                first_key,
                "Arroz de prueba",
                "Marca",
                "1 kg",
                "https://www.walmart.co.cr/arroz/p",
                Decimal("1250.50"),
                now,
                "code",
                first_key,
                now,
            )
        ]
        assert conn.execute(
            "SELECT line_number, match_attempted_at FROM invoice_line ORDER BY line_number"
        ).fetchall() == [(1, now), (2, now)]

    match_products(db, {"vtex": catalog}, now=now + timedelta(days=6))
    assert catalog.lookups == [first_key, second_key]
    catalog.products[second_key] = CatalogProduct(name="Fruta de prueba")
    match_products(db, {"vtex": catalog}, now=now + timedelta(days=7))
    assert catalog.lookups == [first_key, second_key, second_key]
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM product_match").fetchone() == (2,)

    # A new invoice with the same codes uses the shared cache, without HTTP.
    new_xml = xml.replace(
        b"00000000000000000000000000000000000000000000000001",
        b"00000000000000000000000000000000000000000000000002",
    )
    ingest(db, FakeMailbox([Message("message-2", new_xml)]), owner="another-owner")
    match_products(db, {"vtex": catalog}, now=now + timedelta(days=8))
    assert catalog.lookups == [first_key, second_key, second_key]
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM product_match").fetchone() == (4,)
        assert conn.execute("SELECT count(*) FROM catalog_product").fetchone() == (2,)


def test_walmart_http_adapter_filters_exact_ean_and_fails_soft(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")
    first_key = walmart_ean13("0123456789012")
    second_key = walmart_ean13("0987654321098")
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((monotonic(), self.path, self.headers.get("User-Agent")))
            key = parse_qs(urlsplit(self.path).query)["fq"][0].split(":", 1)[1]
            if key == second_key:
                self.send_response(503)
                self.end_headers()
                return
            data = [
                {"productName": "Wrong", "items": [{"ean": first_key[:-1] + "9"}]},
                {
                    "productName": "Arroz exacto",
                    "brand": "Marca",
                    "link": "https://www.walmart.co.cr/arroz/p",
                    "Tamaño": ["1 kg"],
                    "items": [
                        {
                            "ean": "9999999999999",
                            "sellers": [{"commertialOffer": {"Price": 1}}],
                        },
                        {
                            "ean": first_key,
                            "sellers": [{"commertialOffer": {"Price": 1250.5}}],
                        },
                    ],
                },
            ]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        catalog = WalmartCatalog(base_url=f"http://127.0.0.1:{server.server_port}")
        now = datetime(2026, 1, 1, tzinfo=UTC)
        match_products(db, {"vtex": catalog}, now=now)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

    assert len(requests) == 2
    assert requests[1][0] - requests[0][0] >= 0.9
    assert all("cartiq" in user_agent.lower() for _, _, user_agent in requests)
    assert all(
        urlsplit(path).path == "/api/catalog_system/pub/products/search"
        for _, path, _ in requests
    )
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT name, brand, size, url, latest_price FROM catalog_product"
        ).fetchall() == [
            (
                "Arroz exacto",
                "Marca",
                "1 kg",
                "https://www.walmart.co.cr/arroz/p",
                Decimal("1250.5"),
            )
        ]
        assert conn.execute(
            "SELECT line_number, lookup_key FROM product_match"
        ).fetchall() == [(1, first_key)]
        assert conn.execute(
            "SELECT match_attempted_at FROM invoice_line WHERE line_number = 2"
        ).fetchone() == (now,)


def test_site_errors_do_not_block_other_lines_and_are_retried(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")
    catalog = FakeWalmartCatalog()
    first_key = walmart_ean13("0123456789012")
    second_key = walmart_ean13("0987654321098")
    catalog.products[first_key] = OSError("site unavailable")
    catalog.products[second_key] = CatalogProduct(name="Fruta")
    now = datetime(2026, 1, 1, tzinfo=UTC)
    match_products(db, {"vtex": catalog}, now=now)
    match_products(db, {"vtex": catalog}, now=now + timedelta(days=6))
    assert catalog.lookups == [first_key, second_key]
    catalog.products[first_key] = CatalogProduct(name="Arroz")
    match_products(db, {"vtex": catalog}, now=now + timedelta(days=7))
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT line_number FROM product_match ORDER BY line_number"
        ).fetchall() == [(1,), (2,)]


def test_match_command_runs_separately_from_ingestion(db):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from cartiq.cli import main; main()",
            "match",
            "--database-url",
            db,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_vtex_inexact_hits_and_invalid_response_stay_unmatched(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")
    first_key = walmart_ean13("0123456789012")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            key = parse_qs(urlsplit(self.path).query)["fq"][0].split(":", 1)[1]
            self.send_response(200)
            self.end_headers()
            if key == first_key:
                self.wfile.write(
                    json.dumps(
                        [
                            {
                                "productName": "Wrong result",
                                "items": [{"ean": "9999999999999"}],
                            }
                        ]
                    ).encode()
                )
            else:
                self.wfile.write(b"{broken json")

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        catalog = WalmartCatalog(
            base_url=f"http://127.0.0.1:{server.server_port}",
            throttle=RequestThrottle(0),
        )
        match_products(db, {"vtex": catalog})
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM product_match").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM catalog_product").fetchone() == (0,)
        assert conn.execute(
            "SELECT count(*) FROM invoice_line WHERE match_attempted_at IS NOT NULL"
        ).fetchone() == (2,)


def test_does_not_match_unsupported_codes_or_stores(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    xml = xml.replace(b"<Tipo>03</Tipo>", b"<Tipo>01</Tipo>")
    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")
    unknown = (
        xml.replace(b"3102007223", b"9999999999")
        .replace(
            b"00000000000000000000000000000000000000000000000001",
            b"00000000000000000000000000000000000000000000000002",
        )
        .replace(b"<Tipo>01</Tipo>", b"<Tipo>03</Tipo>")
    )
    ingest(db, FakeMailbox([Message("message-2", unknown)]), owner="test-owner")
    catalog = FakeWalmartCatalog()
    match_products(db, {"vtex": catalog})
    assert catalog.lookups == []
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM product_match").fetchone() == (0,)


def test_pricesmart_http_adapter_matches_exact_pid_and_converts_minor_units(db):
    xml = (Path(__file__).parent / "fixtures/pricesmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(
                (monotonic(), self.path, self.headers.get("User-Agent"), body)
            )
            if body[0]["q"] == "112233":
                self.send_response(503)
                self.end_headers()
                return
            payload = {
                "response": {
                    "numFound": 2,
                    "docs": [
                        {
                            "pid": "999999",
                            "title": "Wrong product",
                            "price_CR": 100,
                            "fractionDigits": 2,
                        },
                        {
                            "pid": "389596",
                            "title": "Arroz Jazmín Exacto",
                            "brand": "Member's Selection",
                            "slug": "arroz-jazmin-exacto",
                            "currency": "CRC",
                            "price_CR": 999500,
                            "fractionDigits": 2,
                        },
                    ],
                }
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        catalog = PriceSmartCatalog(base_url=f"http://127.0.0.1:{server.server_port}")
        now = datetime(2026, 1, 1, tzinfo=UTC)
        match_products(db, {"bloomreach": catalog}, now=now)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

    assert len(requests) == 2
    assert requests[1][0] - requests[0][0] >= 0.9
    assert all("cartiq" in user_agent.lower() for _, _, user_agent, _ in requests)
    assert all(
        path == "/api/br_discovery/getProductsByKeyword" for _, path, _, _ in requests
    )
    search = requests[0][3]
    assert isinstance(search, list) and len(search) == 1
    assert search[0]["q"] == "389596"
    assert search[0]["search_type"] == "keyword"
    assert search[0]["account_id"] == "7024"
    assert search[0]["auth_key"] == "ev7libhybjg5h1d1"
    assert search[0]["domain_key"] == "pricesmart_bloomreach_io_es"
    assert search[0]["view_id"] == "CR"
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT name, brand, size, url, latest_price FROM catalog_product"
        ).fetchall() == [
            (
                "Arroz Jazmín Exacto",
                "Member's Selection",
                None,
                f"http://127.0.0.1:{server.server_port}/es-cr/producto/arroz-jazmin-exacto",
                Decimal("9995.00"),
            )
        ]
        assert conn.execute(
            "SELECT line_number, lookup_key FROM product_match"
        ).fetchall() == [(1, "389596")]
        assert conn.execute(
            "SELECT match_attempted_at FROM invoice_line WHERE line_number = 2"
        ).fetchone() == (now,)


def test_bloomreach_inexact_hits_and_invalid_response_stay_unmatched(db):
    xml = (Path(__file__).parent / "fixtures/pricesmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()
            if body[0]["q"] == "389596":
                self.wfile.write(
                    json.dumps(
                        {
                            "response": {
                                "numFound": 1,
                                "docs": [{"pid": "999999", "title": "Wrong"}],
                            }
                        }
                    ).encode()
                )
            else:
                self.wfile.write(b"{broken json")

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        catalog = PriceSmartCatalog(
            base_url=f"http://127.0.0.1:{server.server_port}",
            throttle=RequestThrottle(0),
        )
        match_products(db, {"bloomreach": catalog})
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM product_match").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM catalog_product").fetchone() == (0,)
        assert conn.execute(
            "SELECT count(*) FROM invoice_line WHERE match_attempted_at IS NOT NULL"
        ).fetchone() == (2,)
