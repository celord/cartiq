"""Worker seam: scheduled jobs against real Postgres, fakes for the outside.

Scheduling is exercised through an injectable job registry (FakeScheduler)
and injectable clocks (trigger ``get_next_fire_time`` from fixed datetimes,
the worker ``now`` callable) — never with real sleeps. Gmail, the Store
sites and the CABYS source are faked; every failure must be logged without
killing the worker and retried on the next run.
"""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
from cabys_xlsx import build_cabys_xlsx
from fake_scheduler import FakeScheduler

from cartiq.cabys import DEFAULT_SOURCE_URL, load_cabys
from cartiq.catalog import CatalogProduct, walmart_ean13
from cartiq.config import Config, GmailSettings
from cartiq.http import FakeHttpSource, HttpError, HttpResponse
from cartiq.mailbox import FakeMailbox, Message
from cartiq.pipeline import ingest
from cartiq.worker import Worker, register_jobs, run_worker, wrap_job

FIXTURES = Path(__file__).parent / "fixtures"
WALMART_XML = (FIXTURES / "walmart-factura.xml").read_bytes()
ARROZ = ("1234567890123", "Arroz ficticio", "13%")
FRUTA = ("9876543210987", "Fruta ficticia", "Exento")
ARROZ_EAN = walmart_ean13("0123456789012")
FRUTA_EAN = walmart_ean13("0987654321098")
GMAIL = GmailSettings(
    credentials_file=Path("credentials.json"), token_file=Path("token.json")
)
LM1 = "Tue, 01 Apr 2025 12:00:00 GMT"
LM2 = "Sat, 06 Jun 2026 03:04:05 GMT"
WEDNESDAY_NOON = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)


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


def catalog_source(*leaves) -> FakeHttpSource:
    """A CABYS source serving a workbook with *leaves*, unchanged on HEAD."""
    body = build_cabys_xlsx(list(leaves))
    return FakeHttpSource(head_response=head_only(body), get_response=responded(body))


class FakeCatalog:
    """Store catalog fake for both adapters: key -> product, or error to raise."""

    def __init__(self, products=None):
        self.products = dict(products or {})
        self.lookups = []

    def lookup_key(self, code_type, code):
        if code_type == "03":
            return walmart_ean13(code)
        return code if code_type == "01" else None

    def lookup(self, key):
        self.lookups.append(key)
        result = self.products.get(key)
        if isinstance(result, Exception):
            raise result
        return result


def make_worker(db, **overrides) -> Worker:
    kwargs = {
        "owner": "dueno",
        "store_labels": ("facturas/walmart",),
        "gmail": GMAIL,
        "mailbox_factory": lambda: FakeMailbox([Message("message-1", WALMART_XML)]),
    }
    kwargs.update(overrides)
    return Worker(db, **kwargs)


def registered(worker) -> FakeScheduler:
    scheduler = FakeScheduler()
    register_jobs(scheduler, worker)
    return scheduler


def test_registers_ingest_and_match_every_thirty_minutes(db):
    scheduler = registered(make_worker(db))

    assert set(scheduler.jobs) == {
        "ingest",
        "match",
        "retry-unmatched",
        "check-cabys",
        "refresh-prices",
    }
    for job_id in ("ingest", "match"):
        assert scheduler.jobs[job_id].trigger.interval == timedelta(minutes=30)
    # Jobs never overlap; missed runs collapse into one late run that still
    # happens however late it is.
    for job in scheduler.jobs.values():
        assert job.options["max_instances"] == 1
        assert job.options["coalesce"] is True
        assert job.options["misfire_grace_time"] is None


def test_weekly_retry_and_monthly_cabys_check_use_calendar_triggers(db):
    scheduler = registered(make_worker(db))

    weekly = scheduler.jobs["retry-unmatched"].trigger
    monthly = scheduler.jobs["check-cabys"].trigger
    # Injected clock: from a fixed Wednesday, the next fires are the Monday
    # and the first of the month, both 06:00 UTC (midnight in Costa Rica).
    assert weekly.get_next_fire_time(None, WEDNESDAY_NOON) == datetime(
        2026, 3, 9, 6, 0, tzinfo=UTC
    )
    assert monthly.get_next_fire_time(None, WEDNESDAY_NOON) == datetime(
        2026, 4, 1, 6, 0, tzinfo=UTC
    )


def test_the_ingest_job_runs_the_pipeline_and_labels_the_email(db):
    mailbox = FakeMailbox([Message("message-1", WALMART_XML)])
    scheduler = registered(
        make_worker(
            db,
            mailbox_factory=lambda: mailbox,
            http=catalog_source(ARROZ, FRUTA),
        )
    )

    scheduler.run("ingest")

    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT owner, gmail_message_id FROM invoice"
        ).fetchall() == [("dueno", "message-1")]
        assert conn.execute(
            "SELECT processed_count, error_count FROM ingestion_run"
        ).fetchall() == [(1, 0)]
    assert mailbox.labels["message-1"] == {"cartiq/processed"}


def test_the_match_job_matches_and_stamps_the_injected_clock_time(db):
    ingest(db, FakeMailbox([Message("message-1", WALMART_XML)]), owner="dueno")
    clock = datetime(2026, 5, 4, 8, 0, tzinfo=UTC)
    catalog = FakeCatalog({ARROZ_EAN: CatalogProduct(name="Arroz de prueba")})
    scheduler = registered(
        make_worker(db, catalogs={"vtex": catalog}, now=lambda: clock)
    )

    scheduler.run("match")

    assert catalog.lookups == [ARROZ_EAN, FRUTA_EAN]
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT lookup_key, matched_at FROM product_match"
        ).fetchall() == [(ARROZ_EAN, clock)]


def test_an_unknown_cabys_code_triggers_an_immediate_check(db):
    http = catalog_source(ARROZ)  # Only line 1's code is in the catalog.
    scheduler = registered(make_worker(db, http=http))

    scheduler.run("ingest")

    # No stamp existed, so the check downloaded the catalog right away.
    assert http.calls == [("GET", DEFAULT_SOURCE_URL)]
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT cabys_unknown FROM invoice_line ORDER BY line_number"
        ).fetchall() == [(False,), (True,)]
        assert conn.execute("SELECT ok, problem FROM cabys_health").fetchone() == (
            True,
            None,
        )


def test_no_immediate_check_while_every_code_is_known(db):
    body = build_cabys_xlsx([ARROZ, FRUTA])
    load_cabys(db, FakeHttpSource(get_response=responded(body)), DEFAULT_SOURCE_URL)
    http = FakeHttpSource()  # Any call would raise.
    scheduler = registered(make_worker(db, http=http))

    scheduler.run("ingest")

    assert http.calls == []
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT count(*) FROM invoice_line WHERE cabys_unknown"
        ).fetchone() == (0,)


def test_immediate_check_runs_when_gmail_fails_after_invoice_commit(db, caplog):
    class BrokenLabels(FakeMailbox):
        def add_label(self, message_id, label):
            raise OSError("Gmail label unavailable")

    http = catalog_source(ARROZ, FRUTA)
    scheduler = registered(
        make_worker(
            db,
            mailbox_factory=lambda: BrokenLabels([Message("message-1", WALMART_XML)]),
            http=http,
        )
    )
    scheduler.run("ingest")

    assert "Gmail label unavailable" in caplog.text
    assert http.calls == [("GET", DEFAULT_SOURCE_URL)]
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT ok FROM cabys_health").fetchone() == (True,)
        assert conn.execute(
            "SELECT count(*) FROM invoice_line WHERE cabys_unknown"
        ).fetchone() == (0,)


def test_the_monthly_check_job_reloads_a_revised_catalog(db):
    first = build_cabys_xlsx([ARROZ])
    load_cabys(db, FakeHttpSource(get_response=responded(first)), DEFAULT_SOURCE_URL)
    revised = build_cabys_xlsx([ARROZ, FRUTA])
    http = FakeHttpSource(
        head_response=head_only(revised, LM2), get_response=responded(revised, LM2)
    )
    scheduler = registered(make_worker(db, http=http))

    scheduler.run("check-cabys")

    assert http.calls == [
        ("HEAD", DEFAULT_SOURCE_URL),
        ("GET", DEFAULT_SOURCE_URL),
    ]
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM cabys_category").fetchone() == (18,)
        assert conn.execute(
            "SELECT count(*) FROM invoice_line WHERE cabys_unknown"
        ).fetchone() == (0,)


def test_a_broken_cabys_source_is_recorded_in_cabys_health_not_fatal(db):
    http = FakeHttpSource(get_response=HttpError("BCCR unreachable"))
    scheduler = registered(make_worker(db, http=http))

    scheduler.run("ingest")  # The immediate check must not kill the job.

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM invoice").fetchone() == (1,)
        assert conn.execute("SELECT ok, problem FROM cabys_health").fetchone() == (
            False,
            f"could not download {DEFAULT_SOURCE_URL}: BCCR unreachable",
        )
        assert conn.execute(
            "SELECT count(*) FROM invoice_line WHERE cabys_unknown"
        ).fetchone() == (2,)


def test_a_gmail_outage_is_logged_and_the_next_run_recovers(db, caplog):
    mailbox = FakeMailbox([Message("message-1", WALMART_XML)])
    attempts = []

    def flaky_mailbox():
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("Gmail API returned 503")
        return mailbox

    scheduler = registered(
        make_worker(
            db, mailbox_factory=flaky_mailbox, http=catalog_source(ARROZ, FRUTA)
        )
    )

    scheduler.run("ingest")  # The outage: logged, not raised, worker lives.

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM invoice").fetchone() == (0,)
    assert "ingest" in caplog.text
    assert "Gmail API returned 503" in caplog.text

    scheduler.run("ingest")  # The next scheduled run retries the messages.

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM invoice").fetchone() == (1,)
    assert mailbox.labels["message-1"] == {"cartiq/processed"}


def test_a_store_site_outage_never_kills_the_match_job(db, caplog):
    ingest(db, FakeMailbox([Message("message-1", WALMART_XML)]), owner="dueno")
    catalog = FakeCatalog(
        {ARROZ_EAN: OSError("walmart.co.cr unavailable"), FRUTA_EAN: OSError("down")}
    )
    scheduler = registered(make_worker(db, catalogs={"vtex": catalog}))

    scheduler.run("match")

    assert "Catalog lookup failed" in caplog.text
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM product_match").fetchone() == (0,)
        # A site failure is not a confirmed missing product: retry next run.
        assert conn.execute(
            "SELECT count(*) FROM invoice_line WHERE match_attempted_at IS NOT NULL"
        ).fetchone() == (0,)

    catalog.products[ARROZ_EAN] = CatalogProduct(name="Recovered product")
    scheduler.run("match")
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT name FROM catalog_product").fetchall() == [
            ("Recovered product",)
        ]


def test_wrap_job_logs_failures_and_lets_the_worker_live(caplog):
    def explode():
        raise OSError("store site down")

    wrap_job("match", explode)()  # Must not raise.

    assert "match" in caplog.text
    assert "store site down" in caplog.text


def test_without_gmail_config_the_worker_skips_ingest_but_keeps_the_rest(db, caplog):
    worker = Worker(db, owner="dueno")

    scheduler = registered(worker)

    assert set(scheduler.jobs) == {
        "match",
        "retry-unmatched",
        "check-cabys",
        "refresh-prices",
    }
    assert "[gmail]" in caplog.text


def test_a_full_worker_cycle_ingests_matches_and_checks_cabys(db):
    mailbox = FakeMailbox([Message("message-1", WALMART_XML)])
    catalog = FakeCatalog({ARROZ_EAN: CatalogProduct(name="Arroz de prueba")})
    http = catalog_source(ARROZ, FRUTA)
    scheduler = registered(
        make_worker(
            db,
            mailbox_factory=lambda: mailbox,
            catalogs={"vtex": catalog},
            http=http,
        )
    )

    scheduler.run("ingest")
    scheduler.run("match")

    with psycopg.connect(db) as conn:
        invoices = conn.execute("SELECT count(*) FROM invoice").fetchone()[0]
        matches = conn.execute("SELECT name FROM catalog_product").fetchall()
        unknown = conn.execute(
            "SELECT count(*) FROM invoice_line WHERE cabys_unknown"
        ).fetchone()[0]
    assert (invoices, unknown) == (1, 0)
    assert matches == [("Arroz de prueba",)]


def test_run_worker_registers_the_schedule_and_starts(db):
    config = Config(
        owner="dueno",
        store_labels=("facturas/walmart",),
        gmail=GMAIL,
        cabys_source_url=DEFAULT_SOURCE_URL,
    )
    scheduler = FakeScheduler()

    run_worker(db, config, make_scheduler=lambda: scheduler)

    assert scheduler.start_calls == 1
    assert set(scheduler.jobs) == {
        "ingest",
        "match",
        "retry-unmatched",
        "check-cabys",
        "refresh-prices",
    }


def test_worker_command_wires_the_config_into_run_worker(db, tmp_path, monkeypatch):
    from cartiq.cli import main

    (tmp_path / "config.toml").write_text(
        'owner = "dueno"\n\n'
        '[cabys]\nsource_url = "https://bccr.example.invalid/cabys.xlsx"\n',
        encoding="utf-8",
    )
    captured = {}

    def fake_run_worker(database_url, config, **kwargs):
        captured["database_url"] = database_url
        captured["config"] = config

    monkeypatch.setattr("cartiq.cli.run_worker", fake_run_worker)
    monkeypatch.setattr(
        sys,
        "argv",
        ["cartiq", "worker", "--database-url", db, "--config-dir", str(tmp_path)],
    )

    main()

    assert captured["database_url"] == db
    assert captured["config"].owner == "dueno"
    assert captured["config"].gmail is None
    assert (
        captured["config"].cabys_source_url == "https://bccr.example.invalid/cabys.xlsx"
    )
