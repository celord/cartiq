"""CABYS catalog: parse the BCCR xlsx, load it, and detect in-place revisions.

The published workbook (research/cabys-catalog) has a ``Catálogo`` sheet whose
first row is empty and whose second row is the header; every data row is one
13-digit leaf code with all nine ancestor levels flattened into it. The
hierarchy is therefore a prefix tree with level code lengths 1,2,3,4,5,7,9,11,13.
"""

import io
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from openpyxl import load_workbook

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
