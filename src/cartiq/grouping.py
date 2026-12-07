"""Cross-store grouping of Catalog Products into Canonical Products (issue #33).

Two Catalog Products from different Stores are the same Canonical Product
only when they share the full CABYS code, their embeddings are close, brand
and size agree when both are known, and each is the other's best candidate
in its Store. Assignments are sticky: groups never merge or split here.
"""

import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime

import psycopg

THRESHOLD = 0.92
STRICT_THRESHOLD = 0.95  # when brand or size is missing on either side
SIZE_TOLERANCE = 0.02

_SIZE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(kg|mg|g|gr|ml|cc|l|lt|unidades|unidad|und|un|pack)\b"
    r"|\bx\s*(\d+)\b"
)
_SCALE = {
    "kg": (1000, "g"),
    "g": (1, "g"),
    "gr": (1, "g"),
    "mg": (0.001, "g"),
    "l": (1000, "ml"),
    "lt": (1000, "ml"),
    "ml": (1, "ml"),
    "cc": (1, "ml"),
}


@dataclass(frozen=True)
class Candidate:
    id: int
    store_id: str
    cabys: str | None
    brand: str | None
    size: str | None
    embedding: list[float]


def normalize_brand(brand: str | None) -> str | None:
    if brand is None or not brand.strip():
        return None
    text = unicodedata.normalize("NFKD", brand.strip().lower())
    return "".join(c for c in text if not unicodedata.combining(c))


def parse_size(size: str | None) -> tuple[float, str] | None:
    """(amount, unit) in g, ml or a unit count; None when unparseable."""
    if not size:
        return None
    match = _SIZE.search(size.lower())
    if match is None:
        return None
    if match.group(3):
        return float(match.group(3)), "count"
    amount = float(match.group(1).replace(",", "."))
    scale, unit = _SCALE.get(match.group(2), (1, "count"))
    return amount * scale, unit


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def _similarity(a: Candidate, b: Candidate) -> float | None:
    """Cosine when every rule but mutual-best holds, else None."""
    if a.store_id == b.store_id or a.cabys is None or a.cabys != b.cabys:
        return None
    brand_a, brand_b = normalize_brand(a.brand), normalize_brand(b.brand)
    size_a, size_b = parse_size(a.size), parse_size(b.size)
    if brand_a and brand_b and brand_a != brand_b:
        return None
    if size_a and size_b:
        if size_a[1] != size_b[1]:
            return None
        if abs(size_a[0] - size_b[0]) > SIZE_TOLERANCE * max(size_a[0], size_b[0]):
            return None
    complete = all((brand_a, brand_b, size_a, size_b))
    cosine = _cosine(a.embedding, b.embedding)
    return cosine if cosine >= (THRESHOLD if complete else STRICT_THRESHOLD) else None


def pair_products(candidates: list[Candidate]) -> list[tuple[int, int]]:
    """Mutual-best pairs (lower id first), sorted, from in-memory candidates."""
    best: dict[tuple[int, str], tuple[float, int]] = {}
    for a in candidates:
        for b in candidates:
            score = _similarity(a, b)
            if score is None:
                continue
            key = (a.id, b.store_id)
            if key not in best or (-score, b.id) < (-best[key][0], best[key][1]):
                best[key] = (score, b.id)
    by_id = {c.id: c for c in candidates}
    pairs = set()
    for (a_id, _), (_, b_id) in best.items():
        back = best.get((b_id, by_id[a_id].store_id))
        if back is not None and back[1] == a_id:
            pairs.add((min(a_id, b_id), max(a_id, b_id)))
    return sorted(pairs)


GROUPING_LOCK = 3_300_033  # pg_advisory_xact_lock key: one pass at a time
NEIGHBORS = 10  # nearest same-CABYS products from other Stores per product

# A product's CABYS code is the most frequent one among its matched lines.
# Exempt from owner scoping (coding standard 1): it reads every owner's lines
# only to label shared catalog data; no purchase data leaves this query.
_CABYS = """CREATE TEMP TABLE product_cabys ON COMMIT DROP AS
    SELECT p.id, cabys.code
    FROM catalog_product p
    CROSS JOIN LATERAL (
        SELECT l.cabys_code AS code
        FROM product_match m
        JOIN invoice_line l USING (invoice_id, line_number)
        WHERE m.catalog_product_id = p.id AND l.cabys_code IS NOT NULL
        GROUP BY l.cabys_code
        ORDER BY count(*) DESC, l.cabys_code LIMIT 1
    ) cabys
    WHERE p.embedding IS NOT NULL"""

_COLUMNS = """p.id, p.store_id, c.code, p.brand, p.size, p.embedding::text,
    p.canonical_product_id, p.grouped_at"""


def group_catalog_products(database_url: str, *, now: datetime | None = None) -> int:
    """Group embedded, ungrouped Catalog Products; return how many joined a group.

    Idempotent: a product is attempted once it has a CABYS code (``grouped_at``),
    and products without one are retried on later passes. Only pending
    products are compared, against their nearest same-CABYS neighbours in
    other Stores (and those neighbours' own nearest, for the mutual-best rule).
    Concurrent passes are serialized by an advisory lock.
    """
    now = now or datetime.now(UTC)
    with psycopg.connect(database_url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (GROUPING_LOCK,))
        has_pending = conn.execute(
            """SELECT 1 FROM catalog_product p
               WHERE p.embedding IS NOT NULL AND p.grouped_at IS NULL
                 AND EXISTS (
                     SELECT 1 FROM product_match m
                     JOIN invoice_line l USING (invoice_id, line_number)
                     WHERE m.catalog_product_id = p.id
                       AND l.cabys_code IS NOT NULL)
               LIMIT 1"""
        ).fetchone()
        if has_pending is None:
            return 0
        conn.execute(_CABYS)
        rows = {
            row[0]: row
            for row in conn.execute(
                f"""SELECT {_COLUMNS} FROM catalog_product p
                    JOIN product_cabys c ON c.id = p.id
                    WHERE p.grouped_at IS NULL"""
            ).fetchall()
        }
        pending = set(rows)
        frontier = sorted(pending)
        for _ in range(2):  # neighbours, then neighbours' neighbours
            found = []
            for product_id in frontier:
                for row in conn.execute(
                    f"""SELECT {_COLUMNS} FROM catalog_product p
                        JOIN product_cabys c ON c.id = p.id
                        WHERE c.code = %s AND p.store_id <> %s
                        ORDER BY p.embedding <=> %s::halfvec, p.id LIMIT %s""",
                    (
                        rows[product_id][2],
                        rows[product_id][1],
                        rows[product_id][5],
                        NEIGHBORS,
                    ),
                ).fetchall():
                    if row[0] not in rows:
                        rows[row[0]] = row
                        found.append(row[0])
            frontier = found
        candidates = [
            Candidate(
                id, store, code, brand, size, [float(x) for x in vec[1:-1].split(",")]
            )
            for id, store, code, brand, size, vec, _, _ in rows.values()
        ]
        group = {id: row[6] for id, row in rows.items()}
        store = {id: row[1] for id, row in rows.items()}
        joined = 0
        for a, b in pair_products(candidates):
            if a not in pending and b not in pending:
                continue
            ga, gb = group[a], group[b]
            if ga is None and gb is None:
                [new] = conn.execute(
                    "INSERT INTO canonical_product (created_at) VALUES (%s) RETURNING id",
                    (now,),
                ).fetchone()
                for member in (a, b):
                    _assign(conn, member, new, group)
                joined += 2
            elif (ga is None) != (gb is None):
                lone, target = (a, gb) if ga is None else (b, ga)
                has_store = conn.execute(
                    "SELECT 1 FROM catalog_product"
                    " WHERE canonical_product_id = %s AND store_id = %s",
                    (target, store[lone]),
                ).fetchone()
                if has_store is None:
                    _assign(conn, lone, target, group)
                    joined += 1
        conn.execute(
            "UPDATE catalog_product SET grouped_at = %s WHERE id = ANY(%s)",
            (now, sorted(pending)),
        )
    return joined


def _assign(conn, product_id: int, canonical_id: int, group: dict) -> None:
    conn.execute(
        "UPDATE catalog_product SET canonical_product_id = %s WHERE id = %s",
        (canonical_id, product_id),
    )
    group[product_id] = canonical_id
