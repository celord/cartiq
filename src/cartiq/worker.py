"""Worker: an in-process APScheduler keeping the data current (issue #20).

Schedule (decisions #11):

- ``ingest`` every 30 minutes: fetch new emails, parse, upsert Invoices and
  label the messages; when any Invoice Line carries an unknown CABYS code
  (the ``cabys_unknown`` flag from #17), a CABYS check runs immediately
  instead of waiting for the monthly one.
- ``match`` every 30 minutes: match lines with no Product Match, reusing the
  cached Catalog Products; lines whose last attempt is a week old are due for
  retry in the same pass. Then Catalog Products without an embedding are
  embedded (issue #29); an embedding outage is logged and never fails the
  match, and the next pass resumes. Then embedded Catalog Products are
  grouped into Canonical Products across Stores (issue #33), also non-fatal.
- ``retry-unmatched`` weekly (Mondays 06:00 UTC, midnight in Costa Rica):
  the explicit weekly retry pass over unmatched lines.
- ``check-cabys`` monthly (day 1, 06:00 UTC): detect an in-place revision of
  the BCCR file.
- ``refresh-prices`` daily around 03:00 Costa Rica time (up to
  ``PRICE_REFRESH_JITTER_SECONDS`` late): re-check the prices of recently
  bought Catalog Products (``cartiq.prices``, issue #49).

Every job body is wrapped (``wrap_job``) so a Gmail, Store-site, CABYS or
database error is logged and retried on the job's next run; the worker itself
never dies. Jobs never overlap: each has ``max_instances=1``, missed runs
coalesce into one, and the executor runs a single job at a time.
"""

import functools
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import psycopg
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from cartiq.cabys import DEFAULT_SOURCE_URL, check_cabys
from cartiq.catalog import PriceSmartCatalog, StoreCatalog, WalmartCatalog
from cartiq.config import Config, GmailSettings
from cartiq.embeddings import (
    EmbeddingClient,
    embed_catalog_products,
    embedding_client,
)
from cartiq.fallback import DEFAULT_LIMIT, Chooser, LLMChooser, match_fallback
from cartiq.gmail import GmailMailbox, build_gmail_service
from cartiq.grouping import group_catalog_products
from cartiq.http import HttpSource, UrllibHttpSource
from cartiq.mailbox import Mailbox
from cartiq.pipeline import ingest, match_products
from cartiq.prices import refresh_prices
from cartiq.timezone import COSTA_RICA

logger = logging.getLogger(__name__)

PIPELINE_MINUTES = 30
# 06:00 UTC is midnight in America/Costa_Rica (UTC-6, no DST): quiet hours
# for the weekly retry and the monthly CABYS check.
CRON_TIMEZONE = UTC
PRICE_REFRESH_HOUR = 3  # Costa Rica time
PRICE_REFRESH_JITTER_SECONDS = 30 * 60


def default_catalogs() -> dict[str, StoreCatalog]:
    return {"vtex": WalmartCatalog(), "bloomreach": PriceSmartCatalog()}


class Worker:
    """The job bodies; every external dependency is injectable for tests."""

    def __init__(
        self,
        database_url: str,
        *,
        owner: str,
        store_labels: Sequence[str] = (),
        gmail: GmailSettings | None = None,
        cabys_source_url: str = DEFAULT_SOURCE_URL,
        http: HttpSource | None = None,
        catalogs: Mapping[str, StoreCatalog] | None = None,
        mailbox_factory: Callable[[], Mailbox] | None = None,
        now: Callable[[], datetime] | None = None,
        embedder: EmbeddingClient | None = None,
        chooser: Chooser | None = None,
        fallback_limit: int = DEFAULT_LIMIT,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.database_url = database_url
        self.owner = owner
        self.store_labels = tuple(store_labels)
        self.gmail = gmail
        self.cabys_source_url = cabys_source_url
        self.http = http if http is not None else UrllibHttpSource()
        self.catalogs = catalogs if catalogs is not None else default_catalogs()
        self.mailbox_factory = (
            mailbox_factory if mailbox_factory is not None else self._gmail_mailbox
        )
        self.ingest_configured = mailbox_factory is not None or gmail is not None
        self.now = now if now is not None else (lambda: datetime.now(UTC))
        self.embedder = embedder
        self.chooser = chooser
        self.fallback_limit = fallback_limit
        self.sleep = sleep

    @classmethod
    def from_config(cls, database_url: str, config: Config) -> "Worker":
        return cls(
            database_url,
            owner=config.owner,
            store_labels=config.store_labels,
            gmail=config.gmail,
            cabys_source_url=config.cabys_source_url,
            embedder=_embedder(config),
            chooser=_chooser(config),
            fallback_limit=config.fallback_limit,
        )

    def run_ingest(self) -> None:
        """One ingestion pass, then an immediate CABYS check when due."""
        try:
            mailbox = self.mailbox_factory()
            ingest(self.database_url, mailbox, owner=self.owner)
        finally:
            # A Gmail error can occur after an Invoice transaction commits.
            # Check its unknown codes even when labeling that message fails.
            try:
                if self.has_unknown_cabys_codes():
                    logger.info(
                        "Invoice Lines with unknown CABYS codes: checking the CABYS source now"
                    )
                    self.run_cabys_check()
            except Exception:
                logger.exception("Immediate CABYS check failed; it will be retried")

    def run_match(self) -> None:
        """Code matching, then embedding, then the text fallback, then grouping.

        Embedding runs before the fallback so newly fetched Catalog Products
        are already candidates for the lines the code matcher left unmatched.
        """
        match_products(self.database_url, self.catalogs, now=self.now())
        if self.embedder is None:
            return
        try:
            count = embed_catalog_products(self.database_url, self.embedder)
        except Exception:
            logger.exception("Embedding Catalog Products failed; retried next pass")
        else:
            if count:
                logger.info("Embedded %s Catalog Products", count)
        if self.chooser is not None:
            try:
                count = match_fallback(
                    self.database_url,
                    self.embedder,
                    self.chooser,
                    owner=self.owner,
                    now=self.now(),
                    limit=self.fallback_limit,
                    sleep=self.sleep,
                )
            except Exception:
                logger.exception("Fallback matching failed; retried next pass")
            else:
                if count:
                    logger.info("Matched %s Invoice Lines by text/LLM", count)
        try:
            group_catalog_products(self.database_url, now=self.now())
        except Exception:
            logger.exception("Grouping Catalog Products failed; retried next pass")

    def run_price_refresh(self) -> None:
        refresh_prices(
            self.database_url, self.catalogs, owner=self.owner, now=self.now()
        )

    def run_cabys_check(self) -> None:
        result = check_cabys(
            self.database_url, self.http, self.cabys_source_url, now=self.now()
        )
        if result.problem is not None:
            logger.error("CABYS check: %s", result.problem)
        elif result.reloaded:
            load = result.load
            logger.info(
                "CABYS catalog reloaded: %s codes (%s added, %s changed, %s retired)",
                load.codes,
                load.added,
                load.changed,
                load.retired,
            )
        else:
            logger.info("CABYS catalog unchanged")

    def has_unknown_cabys_codes(self) -> bool:
        with psycopg.connect(self.database_url) as conn:
            return conn.execute(
                "SELECT EXISTS (SELECT 1 FROM invoice_line WHERE cabys_unknown)"
            ).fetchone()[0]

    def _gmail_mailbox(self) -> Mailbox:
        if self.gmail is None:
            raise ValueError(
                "config.toml has no [gmail] section: cannot read Gmail "
                "(see the README for Gmail setup)"
            )
        return GmailMailbox(
            build_gmail_service(self.gmail), store_labels=self.store_labels
        )


def _embedder(config: Config) -> EmbeddingClient | None:
    """An OpenRouter client when the key file exists; else warn and skip."""
    return embedding_client(
        config.embeddings,
        "the worker will not embed Catalog Products; add it to enable"
        " embeddings, grouping and the LLM fallback matcher",
    )


def _chooser(config: Config) -> Chooser | None:
    """The LLM chooser, sharing the ``[llm]`` endpoint and key file."""
    settings = config.embeddings
    if settings is None:
        return None
    if not settings.key_file.is_file():
        logger.warning(
            "No LLM key file at %s: the LLM fallback matcher is disabled",
            settings.key_file,
        )
        return None
    key = settings.key_file.read_text(encoding="utf-8").strip()
    return LLMChooser(settings.base_url, key, model=settings.matcher_model)


def wrap_job(job_id: str, func: Callable[[], Any]) -> Callable[[], None]:
    """Guard a scheduled job: log any failure; the next scheduled run retries.

    The worker must survive Gmail outages, Store-site changes, a broken
    CABYS source and transient database errors, so no job exception may
    escape and kill the scheduler.
    """

    @functools.wraps(func)
    def wrapped() -> None:
        try:
            func()
        except Exception:
            logger.exception(
                'Scheduled job "%s" failed; it will be retried on its next run',
                job_id,
            )

    return wrapped


def register_jobs(scheduler: Any, worker: Worker) -> None:
    """Register the issue #20 schedule on *scheduler* (APScheduler or a fake)."""
    jobs: list[tuple[str, Any, Callable[[], Any]]] = []
    if worker.ingest_configured:
        jobs.append(
            (
                "ingest",
                IntervalTrigger(minutes=PIPELINE_MINUTES),
                worker.run_ingest,
            )
        )
    else:
        logger.warning(
            "No [gmail] section in config.toml: the worker will not ingest; "
            "add the Gmail settings to enable the ingest job"
        )
    jobs.extend(
        [
            (
                "match",
                IntervalTrigger(minutes=PIPELINE_MINUTES),
                worker.run_match,
            ),
            (
                "retry-unmatched",
                CronTrigger(
                    day_of_week="mon", hour=6, minute=0, timezone=CRON_TIMEZONE
                ),
                worker.run_match,
            ),
            (
                "check-cabys",
                CronTrigger(day=1, hour=6, minute=0, timezone=CRON_TIMEZONE),
                worker.run_cabys_check,
            ),
            (
                "refresh-prices",
                CronTrigger(
                    hour=PRICE_REFRESH_HOUR,
                    minute=0,
                    timezone=COSTA_RICA,
                    jitter=PRICE_REFRESH_JITTER_SECONDS,
                ),
                worker.run_price_refresh,
            ),
        ]
    )
    for job_id, trigger, func in jobs:
        scheduler.add_job(
            wrap_job(job_id, func),
            trigger,
            id=job_id,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=None,
        )
        logger.info('Scheduled job "%s": %s', job_id, trigger)


def create_scheduler() -> BlockingScheduler:
    """The production scheduler: one worker thread, so jobs never overlap."""
    return BlockingScheduler(
        executors={"default": ThreadPoolExecutor(max_workers=1)},
        job_defaults={
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": None,
        },
    )


def run_worker(
    database_url: str,
    config: Config,
    *,
    make_scheduler: Callable[[], Any] = create_scheduler,
) -> None:
    """Register the schedule and block running jobs until the process stops."""
    worker = Worker.from_config(database_url, config)
    scheduler = make_scheduler()
    register_jobs(scheduler, worker)
    scheduler.start()
