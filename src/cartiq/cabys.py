"""CABYS catalog: parse the BCCR xlsx, load it, and detect in-place revisions.

The published workbook (research/cabys-catalog) has a ``Catálogo`` sheet whose
first row is empty and whose second row is the header; every data row is one
13-digit leaf code with all nine ancestor levels flattened into it. The
hierarchy is therefore a prefix tree with level code lengths 1,2,3,4,5,7,9,11,13.
"""

import hashlib
import io
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

import psycopg
from openpyxl import load_workbook

from cartiq.http import HttpError, HttpResponse, HttpSource

logger = logging.getLogger(__name__)

DEFAULT_SOURCE_URL = (
    "https://www.bccr.fi.cr/content/dam/bccr/bccr-espanol/noticias/2025/"
    "2025-04-01-catalogo-de-bienes-servicios-1.xlsx"
)
SHEET_NAME = "Catálogo"
LEVEL_LENGTHS = (1, 2, 3, 4, 5, 7, 9, 11, 13)
LOGGED_CODES = 20


class CabysSourceError(Exception):
    """The CABYS source could not be downloaded, or is not the expected catalog."""


@dataclass(frozen=True)
class CabysNode:
    """One catalog node: a 13-digit leaf code or one of its prefix ancestors."""

    code: str
    description: str
    tax: Decimal | None
    parent_code: str | None


@dataclass(frozen=True)
class CabysDiff:
    added: list[str]
    changed: list[str]
    retired: list[str]


@dataclass(frozen=True)
class CabysLoadResult:
    sha256: str
    codes: int
    nodes: int
    added: int
    changed: int
    retired: int
    unflagged_lines: int


@dataclass(frozen=True)
class CabysStamp:
    sha256: str
    last_modified: str | None
    size_bytes: int
    loaded_at: datetime


@dataclass(frozen=True)
class CabysCheckResult:
    reloaded: bool
    problem: str | None = None
    load: CabysLoadResult | None = None


def normalize_tax(value: object) -> Decimal | None:
    """Normalize the messy ``Impuesto`` column: 0.13, ``13%``, ``Exento``, ``na``."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if not isinstance(value, str):
        logger.warning("Unrecognized CABYS tax value %r", value)
        return None
    text = value.strip()
    if not text or text.lower() == "na":
        return None
    if text.lower() == "exento":
        return Decimal(0)
    percent = text.endswith("%")
    if percent:
        text = text[:-1].strip()
    try:
        number = Decimal(text)
    except InvalidOperation:
        logger.warning("Unrecognized CABYS tax value %r", value)
        return None
    return number / 100 if percent else number


def parse_cabys_workbook(data: bytes) -> list[CabysNode]:
    """Parse the ``Catálogo`` sheet into nodes, parents ordered before children."""
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as error:
        raise CabysSourceError(f"not a readable xlsx workbook: {error}") from error
    try:
        if SHEET_NAME not in workbook.sheetnames:
            raise CabysSourceError(f"workbook has no {SHEET_NAME!r} sheet")
        rows = workbook[SHEET_NAME].iter_rows(values_only=True)
        next(rows, None)  # Row 1 of the published file is empty.
        columns = _catalog_columns(next(rows, None))
        nodes: dict[str, CabysNode] = {}
        for row in rows:
            _add_row(nodes, columns, row)
    finally:
        workbook.close()
    if not nodes:
        raise CabysSourceError(f"{SHEET_NAME!r} sheet has no catalog rows")
    return sorted(nodes.values(), key=lambda node: (len(node.code), node.code))


def diff_cabys(
    existing: Mapping[str, tuple[str, Decimal | None, bool]],
    nodes: Sequence[CabysNode],
) -> CabysDiff:
    """Compare stored state (code → description, tax, retired) with parsed nodes.

    Codes are never deleted: missing ones are reported retired once, and codes
    that reappear after retirement are reported changed.
    """
    current = {node.code: node for node in nodes}
    added = sorted(set(current) - set(existing))
    changed = sorted(
        code
        for code, node in current.items()
        if code in existing and existing[code] != (node.description, node.tax, False)
    )
    retired = sorted(
        code for code, state in existing.items() if code not in current and not state[2]
    )
    return CabysDiff(added, changed, retired)


def load_cabys(
    database_url: str,
    source: HttpSource,
    url: str = DEFAULT_SOURCE_URL,
    *,
    now: datetime | None = None,
) -> CabysLoadResult:
    """Download the catalog xlsx and upsert codes, hierarchy and stamp atomically.

    Codes missing from the file are marked retired, never deleted. Failures are
    recorded as a CABYS health problem and raised as CabysSourceError.
    """
    response = _download(database_url, source, url)
    return _store(database_url, url, response, now=now)


def check_cabys(
    database_url: str,
    source: HttpSource,
    url: str = DEFAULT_SOURCE_URL,
    *,
    now: datetime | None = None,
) -> CabysCheckResult:
    """Reload only if HEAD Last-Modified/size, then SHA-256, show the file changed.

    Source problems never raise: they are recorded as CABYS health problems and
    returned, so an unattended check logs and moves on.
    """
    now = now or datetime.now(UTC)
    stamp = _read_stamp(database_url)
    if stamp is not None:
        try:
            head = source.head(url)
        except HttpError as error:
            problem = _record_problem(
                database_url, url, f"could not check {url}: {error}"
            )
            return CabysCheckResult(False, problem)
        if head.status != 200:
            problem = _record_problem(
                database_url, url, f"{url} returned HTTP {head.status}"
            )
            return CabysCheckResult(False, problem)
        last_modified = head.header("Last-Modified")
        size = head.header("Content-Length")
        if (
            last_modified is not None
            and size is not None
            and size.isdigit()
            and last_modified == stamp.last_modified
            and int(size) == stamp.size_bytes
        ):
            _record_health(database_url, url, None)
            logger.info("CABYS catalog unchanged at %s", url)
            return CabysCheckResult(False)
    try:
        response = _download(database_url, source, url)
        if (
            stamp is not None
            and hashlib.sha256(response.body).hexdigest() == stamp.sha256
        ):
            _touch_stamp(database_url, response)
            _record_health(database_url, url, None)
            logger.info("CABYS file at %s changed metadata but not content", url)
            return CabysCheckResult(False)
        load = _store(database_url, url, response, now=now)
    except CabysSourceError as error:
        return CabysCheckResult(False, str(error))
    return CabysCheckResult(True, None, load)


def _download(database_url: str, source: HttpSource, url: str) -> HttpResponse:
    try:
        response = source.get(url)
    except HttpError as error:
        problem = _record_problem(
            database_url, url, f"could not download {url}: {error}"
        )
        raise CabysSourceError(problem) from error
    if response.status != 200:
        problem = _record_problem(
            database_url, url, f"{url} returned HTTP {response.status}"
        )
        raise CabysSourceError(problem)
    if not response.body.startswith(b"PK"):
        problem = _record_problem(database_url, url, f"{url} is not an xlsx file")
        raise CabysSourceError(problem)
    return response


def _store(
    database_url: str,
    url: str,
    response: HttpResponse,
    *,
    now: datetime | None = None,
) -> CabysLoadResult:
    now = now or datetime.now(UTC)
    data = response.body
    sha256 = hashlib.sha256(data).hexdigest()
    try:
        nodes = parse_cabys_workbook(data)
    except CabysSourceError as error:
        raise CabysSourceError(
            _record_problem(database_url, url, str(error))
        ) from error
    with psycopg.connect(database_url) as conn, conn.transaction():
        existing = {
            code: (description, tax, retired)
            for code, description, tax, retired in conn.execute(
                "SELECT code, description, tax, retired FROM cabys_category"
            )
        }
        diff = diff_cabys(existing, nodes)
        with conn.cursor() as cursor:
            cursor.executemany(
                """INSERT INTO cabys_category (code, description, tax, parent_code, retired)
                   VALUES (%s, %s, %s, %s, false)
                   ON CONFLICT (code) DO UPDATE SET description = EXCLUDED.description,
                     tax = EXCLUDED.tax, parent_code = EXCLUDED.parent_code,
                     retired = false""",
                [
                    (node.code, node.description, node.tax, node.parent_code)
                    for node in nodes
                ],
            )
        if diff.retired:
            conn.execute(
                "UPDATE cabys_category SET retired = true WHERE code = ANY(%s)",
                (diff.retired,),
            )
        conn.execute(
            """INSERT INTO cabys_version (id, sha256, last_modified, size_bytes, loaded_at)
               VALUES (1, %s, %s, %s, %s)
               ON CONFLICT (id) DO UPDATE SET sha256 = EXCLUDED.sha256,
                 last_modified = EXCLUDED.last_modified, size_bytes = EXCLUDED.size_bytes,
                 loaded_at = EXCLUDED.loaded_at""",
            (sha256, response.header("Last-Modified"), len(data), now),
        )
        unflagged = conn.execute(
            """UPDATE invoice_line SET cabys_unknown = false
               WHERE cabys_unknown
                 AND cabys_code IN (SELECT code FROM cabys_category)"""
        ).rowcount
        conn.execute(
            """INSERT INTO cabys_health (id, ok, problem, source_url, checked_at)
               VALUES (1, true, NULL, %s, %s)
               ON CONFLICT (id) DO UPDATE SET ok = true, problem = NULL,
                 source_url = EXCLUDED.source_url, checked_at = EXCLUDED.checked_at""",
            (url, now),
        )
    _log_diff(diff)
    leaves = sum(1 for node in nodes if len(node.code) == LEVEL_LENGTHS[-1])
    logger.info(
        "Loaded %s CABYS codes (%s categories) from %s", leaves, len(nodes), url
    )
    return CabysLoadResult(
        sha256,
        leaves,
        len(nodes),
        len(diff.added),
        len(diff.changed),
        len(diff.retired),
        unflagged,
    )


def _record_problem(database_url: str, url: str, problem: str) -> str:
    logger.error("CABYS: %s", problem)
    _record_health(database_url, url, problem)
    return problem


def _read_stamp(database_url: str) -> CabysStamp | None:
    with psycopg.connect(database_url) as conn:
        row = conn.execute(
            "SELECT sha256, last_modified, size_bytes, loaded_at"
            " FROM cabys_version WHERE id = 1"
        ).fetchone()
    return CabysStamp(*row) if row is not None else None


def _touch_stamp(database_url: str, response: HttpResponse) -> None:
    """Record re-served metadata so the next HEAD check short-circuits again."""
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "UPDATE cabys_version SET last_modified = %s, size_bytes = %s WHERE id = 1",
            (response.header("Last-Modified"), len(response.body)),
        )


def _record_health(database_url: str, url: str, problem: str | None) -> None:
    with psycopg.connect(database_url) as conn:
        conn.execute(
            """INSERT INTO cabys_health (id, ok, problem, source_url, checked_at)
               VALUES (1, %s, %s, %s, %s)
               ON CONFLICT (id) DO UPDATE SET ok = EXCLUDED.ok,
                 problem = EXCLUDED.problem, source_url = EXCLUDED.source_url,
                 checked_at = EXCLUDED.checked_at""",
            (problem is None, problem, url, datetime.now(UTC)),
        )


def _log_diff(diff: CabysDiff) -> None:
    for label, codes in (
        ("added", diff.added),
        ("changed", diff.changed),
        ("retired", diff.retired),
    ):
        if not codes:
            continue
        shown = ", ".join(codes[:LOGGED_CODES])
        more = (
            f" … and {len(codes) - LOGGED_CODES} more"
            if len(codes) > LOGGED_CODES
            else ""
        )
        logger.info("CABYS codes %s (%s): %s%s", label, len(codes), shown, more)
        logger.debug("CABYS codes %s: %s", label, ", ".join(codes))


def _catalog_columns(header: Sequence[object] | None) -> dict[object, int]:
    if header is None:
        raise CabysSourceError(f"{SHEET_NAME!r} sheet is empty")
    normalized = [
        str(cell).strip().lower() if cell is not None else "" for cell in header
    ]
    columns: dict[object, int] = {}
    for name, key in (
        *[(f"categoría {level}", level) for level in range(1, 10)],
        *[
            (f"descripción (categoría {level})", f"description-{level}")
            for level in range(1, 10)
        ],
        ("impuesto", "tax"),
    ):
        if name not in normalized:
            raise CabysSourceError(f"{SHEET_NAME!r} sheet has no {name!r} column")
        columns[key] = normalized.index(name)
    return columns


def _add_row(
    nodes: dict[str, CabysNode], columns: Mapping[object, int], row: Sequence[object]
) -> None:
    code = _code_text(_cell(row, columns[9]))
    if code is None:
        return  # Blank trailing row.
    if len(code) != 13 or not code.isdigit():
        logger.warning("Skipping CABYS row with invalid code %r", code)
        return
    tax = normalize_tax(_cell(row, columns["tax"]))
    parsed = []
    for level, length in enumerate(LEVEL_LENGTHS, start=1):
        description = _cell(row, columns[f"description-{level}"])
        description = str(description).strip() if description is not None else ""
        if not description:
            logger.warning(
                "Skipping CABYS code %s: no level %s description", code, level
            )
            return
        parsed.append(
            CabysNode(
                code=code[:length],
                description=description,
                tax=tax if level == len(LEVEL_LENGTHS) else None,
                parent_code=code[: LEVEL_LENGTHS[level - 2]] if level > 1 else None,
            )
        )
    for node in parsed:
        known = nodes.get(node.code)
        if known is None:
            nodes[node.code] = node
        elif known != node:
            logger.warning(
                "Conflicting CABYS rows for %s; keeping the first", node.code
            )


def _cell(row: Sequence[object], index: int) -> object:
    return row[index] if index < len(row) else None


def _code_text(value: object) -> str | None:
    """Read a code cell as text; Excel stores codes with leading zeros as text."""
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int):
        return str(value)
    return str(value).strip() or None
