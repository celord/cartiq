import hashlib
import os
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import psycopg
import pytest
from cabys_xlsx import build_cabys_xlsx

from cartiq.cabys import CabysSourceError, check_cabys, load_cabys
from cartiq.http import FakeHttpSource, HttpError, HttpResponse
from cartiq.mailbox import FakeMailbox, Message
from cartiq.pipeline import ingest

URL = "https://bccr.example.invalid/catalogo-de-bienes-servicios-1.xlsx"
LM1 = "Tue, 01 Apr 2025 12:00:00 GMT"
LM2 = "Sat, 06 Jun 2026 03:04:05 GMT"
LM3 = "Mon, 01 Jun 2026 00:00:00 GMT"
FIRST_LOAD = datetime(2026, 1, 1, tzinfo=UTC)
SECOND_LOAD = datetime(2026, 2, 1, tzinfo=UTC)
THIRD_LOAD = datetime(2026, 3, 1, tzinfo=UTC)

CAFE = ("2391102010200", "Café tostado, sin descafeinar, molido", "1%")
CAFE_RENAMED = ("2391102010200", "Café tostado molido", "1%")
INSECTICIDA = ("3466100019900", "Insecticida en pastilla", 0.13)
INSECTICIDA_RENAMED = ("3466100019900", "Insecticida en pastilla o vela", 0.13)


def responded(body: bytes, last_modified: str = LM1) -> HttpResponse:
    return HttpResponse(
        200,
        {"Last-Modified": last_modified, "Content-Length": str(len(body))},
        body,
    )


def head_only(body: bytes, last_modified: str = LM1) -> HttpResponse:
    return HttpResponse(
        200, {"Last-Modified": last_modified, "Content-Length": str(len(body))}
    )


def test_load_cabys_upserts_codes_hierarchy_and_version_stamp(db):
    body = build_cabys_xlsx([CAFE, INSECTICIDA])
    source = FakeHttpSource(get_response=responded(body))

    result = load_cabys(db, source, URL, now=FIRST_LOAD)

    assert result.sha256 == hashlib.sha256(body).hexdigest()
    assert (result.codes, result.nodes) == (2, 18)
    assert (result.added, result.changed, result.retired) == (18, 0, 0)
    assert source.calls == [("GET", URL)]
    with psycopg.connect(db) as conn:
        assert conn.execute(
            """SELECT code, description, tax, parent_code, retired
               FROM cabys_category
               WHERE code IN ('2', '23911020102', '2391102010200', '3466100019900')
               ORDER BY code"""
        ).fetchall() == [
            ("2", "Nivel 1 2", None, None, False),
            ("23911020102", "Nivel 8 23911020102", None, "239110201", False),
            (
                "2391102010200",
                "Café tostado, sin descafeinar, molido",
                Decimal("0.01"),
                "23911020102",
                False,
            ),
            (
                "3466100019900",
                "Insecticida en pastilla",
                Decimal("0.13"),
                "34661000199",
                False,
            ),
        ]
        assert conn.execute("SELECT count(*) FROM cabys_category").fetchone() == (18,)
        assert conn.execute(
            "SELECT sha256, last_modified, size_bytes, loaded_at FROM cabys_version"
        ).fetchone() == (hashlib.sha256(body).hexdigest(), LM1, len(body), FIRST_LOAD)
        assert conn.execute(
            "SELECT ok, problem, source_url FROM cabys_health"
        ).fetchone() == (True, None, URL)


def test_reloading_retires_missing_codes_never_deletes_and_revives_returns(db):
    first = build_cabys_xlsx([CAFE, INSECTICIDA])
    load_cabys(db, FakeHttpSource(get_response=responded(first)), URL, now=FIRST_LOAD)

    second = build_cabys_xlsx([INSECTICIDA_RENAMED])
    result = load_cabys(
        db, FakeHttpSource(get_response=responded(second, LM2)), URL, now=SECOND_LOAD
    )

    # The whole café subtree (leaf + 8 ancestors) is gone from the new file.
    assert (result.added, result.changed, result.retired) == (0, 1, 9)
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT count(*) FROM cabys_category WHERE retired"
        ).fetchone() == (9,)
        assert conn.execute(
            "SELECT retired FROM cabys_category WHERE code = '2391102010200'"
        ).fetchone() == (True,)
        assert conn.execute(
            "SELECT description FROM cabys_category WHERE code = '3466100019900'"
        ).fetchone() == ("Insecticida en pastilla o vela",)
        assert conn.execute("SELECT count(*) FROM cabys_category").fetchone() == (18,)
        assert conn.execute(
            "SELECT sha256, loaded_at FROM cabys_version"
        ).fetchone() == (hashlib.sha256(second).hexdigest(), SECOND_LOAD)

    third = build_cabys_xlsx([CAFE, INSECTICIDA_RENAMED])
    result = load_cabys(
        db, FakeHttpSource(get_response=responded(third, LM3)), URL, now=THIRD_LOAD
    )

    assert (result.added, result.changed, result.retired) == (0, 9, 0)
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT count(*) FROM cabys_category WHERE retired"
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT description FROM cabys_category WHERE code = '2391102010200'"
        ).fetchone() == ("Café tostado, sin descafeinar, molido",)


def test_unreachable_source_is_recorded_as_a_health_problem(db):
    source = FakeHttpSource(get_response=HttpError("connection refused"))

    with pytest.raises(CabysSourceError, match="connection refused"):
        load_cabys(db, source, URL, now=FIRST_LOAD)

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT ok, problem FROM cabys_health").fetchone() == (
            False,
            f"could not download {URL}: connection refused",
        )
        assert conn.execute("SELECT count(*) FROM cabys_version").fetchone() == (0,)


def test_http_error_status_is_recorded_as_a_health_problem(db):
    source = FakeHttpSource(get_response=HttpResponse(404, {}, b"not found"))

    with pytest.raises(CabysSourceError, match="HTTP 404"):
        load_cabys(db, source, URL, now=FIRST_LOAD)

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT ok FROM cabys_health").fetchone() == (False,)


def test_non_xlsx_content_is_recorded_as_a_health_problem(db):
    html = b"<html><body>Moved</body></html>"
    source = FakeHttpSource(get_response=responded(html))

    with pytest.raises(CabysSourceError, match="not an xlsx"):
        load_cabys(db, source, URL, now=FIRST_LOAD)

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT ok, problem FROM cabys_health").fetchone() == (
            False,
            f"{URL} is not an xlsx file",
        )
        assert conn.execute("SELECT count(*) FROM cabys_category").fetchone() == (0,)


def test_an_empty_catalog_sheet_refuses_to_retire_everything(db):
    good = build_cabys_xlsx([CAFE])
    load_cabys(db, FakeHttpSource(get_response=responded(good)), URL, now=FIRST_LOAD)
    empty = build_cabys_xlsx([])

    with pytest.raises(CabysSourceError, match="no catalog rows"):
        load_cabys(
            db, FakeHttpSource(get_response=responded(empty, LM2)), URL, now=SECOND_LOAD
        )

    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT count(*) FROM cabys_category WHERE NOT retired"
        ).fetchone() == (9,)
        assert conn.execute(
            "SELECT sha256, loaded_at FROM cabys_version"
        ).fetchone() == (hashlib.sha256(good).hexdigest(), FIRST_LOAD)
        assert conn.execute("SELECT ok FROM cabys_health").fetchone() == (False,)


def test_check_cabys_skips_the_download_when_head_metadata_matches(db):
    body = build_cabys_xlsx([CAFE, INSECTICIDA])
    source = FakeHttpSource(get_response=responded(body))
    load_cabys(db, source, URL, now=FIRST_LOAD)
    source.calls.clear()
    source.head_response = head_only(body)

    result = check_cabys(db, source, URL, now=SECOND_LOAD)

    assert (result.reloaded, result.problem, result.load) == (False, None, None)
    assert source.calls == [("HEAD", URL)]
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT loaded_at FROM cabys_version").fetchone() == (
            FIRST_LOAD,
        )
        assert conn.execute("SELECT ok, problem FROM cabys_health").fetchone() == (
            True,
            None,
        )


def test_check_cabys_refreshes_metadata_without_reloading_when_sha_matches(db):
    body = build_cabys_xlsx([CAFE])
    source = FakeHttpSource(get_response=responded(body))
    load_cabys(db, source, URL, now=FIRST_LOAD)
    source.calls.clear()
    source.head_response = head_only(body, LM2)  # BCCR re-served the same file.
    source.get_response = responded(body, LM2)

    result = check_cabys(db, source, URL, now=SECOND_LOAD)

    assert (result.reloaded, result.problem) == (False, None)
    assert source.calls == [("HEAD", URL), ("GET", URL)]
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT sha256, last_modified, loaded_at FROM cabys_version"
        ).fetchone() == (hashlib.sha256(body).hexdigest(), LM2, FIRST_LOAD)


def test_missing_head_headers_fall_back_to_the_content_hash(db):
    body = build_cabys_xlsx([CAFE])
    source = FakeHttpSource(get_response=responded(body))
    load_cabys(db, source, URL, now=FIRST_LOAD)
    source.calls.clear()
    source.head_response = HttpResponse(200, {})

    result = check_cabys(db, source, URL, now=SECOND_LOAD)

    assert (result.reloaded, result.problem) == (False, None)
    assert source.calls == [("HEAD", URL), ("GET", URL)]


def test_check_cabys_reloads_when_the_file_changed_in_place(db):
    first = build_cabys_xlsx([CAFE])
    source = FakeHttpSource(get_response=responded(first))
    load_cabys(db, source, URL, now=FIRST_LOAD)
    second = build_cabys_xlsx([CAFE, INSECTICIDA])
    # Same Last-Modified, different size: a silent in-place revision.
    source.head_response = head_only(second)
    source.get_response = responded(second)

    result = check_cabys(db, source, URL, now=SECOND_LOAD)

    assert (result.reloaded, result.problem) == (True, None)
    assert (result.load.codes, result.load.added) == (2, 9)
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM cabys_category").fetchone() == (18,)
        assert conn.execute(
            "SELECT sha256, loaded_at FROM cabys_version"
        ).fetchone() == (hashlib.sha256(second).hexdigest(), SECOND_LOAD)


def test_check_cabys_loads_the_catalog_the_first_time_without_a_head(db):
    body = build_cabys_xlsx([CAFE, INSECTICIDA])
    source = FakeHttpSource(head_response=head_only(body), get_response=responded(body))

    result = check_cabys(db, source, URL, now=FIRST_LOAD)

    assert (result.reloaded, result.problem) == (True, None)
    assert result.load.codes == 2
    assert source.calls == [("GET", URL)]


def test_broken_head_is_recorded_as_a_health_problem_without_touching_data(db):
    body = build_cabys_xlsx([CAFE])
    load_cabys(db, FakeHttpSource(get_response=responded(body)), URL, now=FIRST_LOAD)

    unreachable = FakeHttpSource(head_response=HttpError("connection refused"))
    result = check_cabys(db, unreachable, URL, now=SECOND_LOAD)
    assert (result.reloaded, result.load) == (False, None)
    assert "connection refused" in result.problem
    assert unreachable.calls == [("HEAD", URL)]

    missing = FakeHttpSource(head_response=HttpResponse(404, {}))
    result = check_cabys(db, missing, URL, now=SECOND_LOAD)
    assert result.problem == f"{URL} returned HTTP 404"

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT ok, problem FROM cabys_health").fetchone() == (
            False,
            f"{URL} returned HTTP 404",
        )
        assert conn.execute(
            "SELECT sha256, loaded_at FROM cabys_version"
        ).fetchone() == (
            hashlib.sha256(body).hexdigest(),
            FIRST_LOAD,
        )


def test_check_cabys_reports_problems_instead_of_raising(db):
    html = b"<html><body>Moved</body></html>"
    source = FakeHttpSource(get_response=responded(html))

    result = check_cabys(db, source, URL, now=FIRST_LOAD)

    assert (result.reloaded, result.load) == (False, None)
    assert result.problem == f"{URL} is not an xlsx file"
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT ok FROM cabys_health").fetchone() == (False,)
        assert conn.execute("SELECT count(*) FROM cabys_version").fetchone() == (0,)


def test_lines_are_flagged_unknown_when_the_catalog_does_not_have_their_codes(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()

    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")

    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT line_number, cabys_unknown FROM invoice_line ORDER BY line_number"
        ).fetchall() == [(1, True), (2, True)]


def test_a_catalog_revision_unflags_lines_whose_codes_arrived(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    arroz = ("1234567890123", "Arroz ficticio", "13%")
    body = build_cabys_xlsx([arroz])
    load_cabys(db, FakeHttpSource(get_response=responded(body)), URL, now=FIRST_LOAD)

    ingest(db, FakeMailbox([Message("message-1", xml)]), owner="test-owner")

    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT line_number, cabys_unknown FROM invoice_line ORDER BY line_number"
        ).fetchall() == [(1, False), (2, True)]

    revised = build_cabys_xlsx([arroz, ("9876543210987", "Fruta ficticia", "Exento")])
    result = load_cabys(
        db, FakeHttpSource(get_response=responded(revised, LM2)), URL, now=SECOND_LOAD
    )

    assert result.unflagged_lines == 1
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT cabys_unknown FROM invoice_line ORDER BY line_number"
        ).fetchall() == [(False,), (False,)]


def run_cli(command: str, db: str, url: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from cartiq.cli import main; main()",
            command,
            "--database-url",
            db,
            "--source-url",
            url,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_load_and_check_commands_run_from_the_cli(db):
    body = build_cabys_xlsx([CAFE, INSECTICIDA])
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append("GET")
            self.send_response(200)
            self.send_header("Last-Modified", LM1)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):
            requests.append("HEAD")
            self.send_response(200)
            self.send_header("Last-Modified", LM1)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/catalogo.xlsx"
    try:
        loaded = run_cli("load-cabys", db, url)
        assert loaded.returncode == 0, loaded.stderr
        assert "Loaded 2 CABYS codes" in loaded.stdout

        checked = run_cli("check-cabys", db, url)
        assert checked.returncode == 0, checked.stderr
        assert "unchanged" in checked.stdout
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

    # The check short-circuited on HEAD metadata: only the load downloaded.
    assert requests == ["GET", "HEAD"]
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM cabys_category").fetchone() == (18,)
        assert conn.execute("SELECT ok, source_url FROM cabys_health").fetchone() == (
            True,
            url,
        )


def test_load_command_exits_with_a_message_when_the_source_is_broken(db):
    result = run_cli("load-cabys", db, "http://127.0.0.1:1/catalogo.xlsx")

    assert result.returncode == 1
    assert "could not download" in result.stderr
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT ok FROM cabys_health").fetchone() == (False,)


@contextmanager
def serving(body: bytes):
    """Serve *body* over local HTTP for GET/HEAD; yields (url, requests)."""
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append("GET")
            self.send_response(200)
            self.send_header("Last-Modified", LM1)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):
            requests.append("HEAD")
            self.send_response(200)
            self.send_header("Last-Modified", LM1)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/catalogo.xlsx", requests
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def write_config(directory: Path, source_url: str) -> None:
    (directory / "config.toml").write_text(
        'owner = "dueno"\nstore_labels = ["facturas/walmart"]\n\n'
        f'[cabys]\nsource_url = "{source_url}"\n',
        encoding="utf-8",
    )


def run_configured_cli(db, config_dir, command, *flags, env=None):
    environ = dict(os.environ)
    environ["CARTIQ_CONFIG_DIR"] = str(config_dir)
    environ.update(env or {})
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from cartiq.cli import main; main()",
            command,
            "--database-url",
            db,
            *flags,
        ],
        capture_output=True,
        text=True,
        check=False,
        env=environ,
    )


def test_load_command_reads_the_source_url_from_config(db, tmp_path):
    body = build_cabys_xlsx([CAFE, INSECTICIDA])
    with serving(body) as (url, requests):
        write_config(tmp_path, url)

        result = run_configured_cli(db, tmp_path, "load-cabys")

        assert result.returncode == 0, result.stderr
        assert "Loaded 2 CABYS codes" in result.stdout
    assert requests == ["GET"]
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT source_url FROM cabys_health").fetchone() == (url,)


def test_load_command_needs_no_gmail_or_owner_settings(db, tmp_path):
    with serving(build_cabys_xlsx([CAFE])) as (url, _):
        (tmp_path / "config.toml").write_text(
            f'[cabys]\nsource_url = "{url}"\n', encoding="utf-8"
        )
        result = run_configured_cli(db, tmp_path, "load-cabys")
        assert result.returncode == 0, result.stderr
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT source_url FROM cabys_health").fetchone() == (url,)


def test_flag_and_env_win_over_the_config_source_url(db, tmp_path):
    body = build_cabys_xlsx([CAFE])
    with serving(body) as (url, requests):
        write_config(tmp_path, "http://127.0.0.1:1/broken.xlsx")

        flagged = run_configured_cli(db, tmp_path, "load-cabys", "--source-url", url)
        assert flagged.returncode == 0, flagged.stderr

        from_env = run_configured_cli(
            db, tmp_path, "load-cabys", env={"CABYS_SOURCE_URL": url}
        )
        assert from_env.returncode == 0, from_env.stderr
    assert requests == ["GET", "GET"]
