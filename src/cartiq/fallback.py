"""Text/LLM fallback matcher for lines the code matcher left unmatched (#34).

Hybrid: the Invoice Line description is embedded and the five nearest cached
Catalog Products of the same Store become candidates; an LLM then picks one
of them or none. Matches are stored with ``method = 'llm'``.
"""

import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx
import psycopg

from cartiq.credits import NOT_CREDIT_NOTE
from cartiq.embeddings import EmbeddingClient
from cartiq.pipeline import NOT_IGNORED

logger = logging.getLogger(__name__)

DEFAULT_MATCHER_MODEL = "qwen/qwen3.8-27b"
DEFAULT_LIMIT = 50
CANDIDATES = 5
MAX_SIBLINGS = 10
MIN_SIMILARITY = 0.55
MIN_CONFIDENCE = 0.85
RETRY_AFTER = timedelta(days=7)

Choice = tuple[int | None, float]


class Chooser(Protocol):
    def choose(
        self, line: dict[str, Any], siblings: list[str], candidates: list[dict]
    ) -> Choice: ...


PROMPT = """You match a Costa Rican supermarket invoice line to a store catalog \
product. Answer with JSON only: {"catalog_product_id": <id or null>, \
"confidence": <0..1>}. Answer null unless brand, product and size all agree. \
The id must be one of the candidates."""


class LLMChooser:
    """Chooser over an OpenAI-compatible ``/chat/completions`` endpoint."""

    def __init__(
        self,
        base_url: str,
        key: str,
        *,
        model: str = DEFAULT_MATCHER_MODEL,
        http: httpx.Client | None = None,
    ):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.key = key
        self.model = model
        self.http = http if http is not None else httpx.Client(timeout=120)

    def choose(self, line, siblings, candidates) -> Choice:
        """Raise on transport failure; an unusable answer is ``(None, 0.0)``."""
        payload = {
            "line": line,
            "other_lines_on_invoice": siblings,
            "candidates": candidates,
        }
        response = self.http.post(
            self.url,
            headers={"Authorization": f"Bearer {self.key}"},
            json={
                "model": self.model,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": PROMPT},
                    {"role": "user", "content": json.dumps(payload, default=str)},
                ],
            },
        )
        response.raise_for_status()
        try:
            content = response.json()["choices"][0]["message"]["content"]
            answer = json.loads(content)
            product_id = answer["catalog_product_id"]
            confidence = float(answer["confidence"])
            if product_id is not None and (
                isinstance(product_id, bool) or not isinstance(product_id, int)
            ):
                return None, 0.0
        except (ValueError, KeyError, TypeError, IndexError):
            return None, 0.0
        return product_id, confidence


def nearest_candidates(
    conn: psycopg.Connection,
    store_id: str,
    vector: list[float],
    limit: int = CANDIDATES,
) -> list[dict[str, Any]]:
    """The *limit* embedded Catalog Products of one Store nearest to *vector*."""
    return [
        {
            "id": cid,
            "code": code,
            "name": name,
            "brand": brand,
            "size": size,
            "latest_price": None if price is None else str(price),
            "similarity": similarity,
        }
        for cid, code, name, brand, size, price, similarity in conn.execute(
            """SELECT id, code, name, brand, size, latest_price,
                      1 - (embedding <=> %s::halfvec)
               FROM catalog_product
               WHERE store_id = %s AND embedding IS NOT NULL
               ORDER BY embedding <=> %s::halfvec, id LIMIT %s""",
            (str(vector), store_id, str(vector), limit),
        ).fetchall()
    ]


def match_fallback(
    database_url: str,
    embedder: EmbeddingClient,
    chooser: Chooser,
    *,
    owner: str,
    now: datetime | None = None,
    limit: int = DEFAULT_LIMIT,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Match eligible unmatched lines by text; return how many were matched.

    Only *owner*'s lines are considered. Every decision, and a request the
    LLM endpoint rejects (4xx other than 429), stamps ``fallback_attempted_at``
    (retried after a week). An embedding or LLM outage (transport error, 429
    or 5xx) leaves it unchanged and stops the run, so the next run retries.
    """
    now = now or datetime.now(UTC)
    with psycopg.connect(database_url) as conn:
        lines = conn.execute(
            f"""SELECT l.invoice_id, l.line_number, i.store_id, l.description,
                      l.cabys_code, l.quantity, l.unit, l.unit_price
               FROM invoice_line l JOIN invoice i ON i.id = l.invoice_id
               LEFT JOIN product_match m USING (invoice_id, line_number)
               WHERE i.owner = %s AND m.invoice_id IS NULL AND {NOT_IGNORED} AND {NOT_CREDIT_NOTE}
                 AND l.match_attempted_at IS NOT NULL
                 AND (l.fallback_attempted_at IS NULL
                      OR l.fallback_attempted_at <= %s)
               ORDER BY l.invoice_id, l.line_number LIMIT %s""",
            (owner, now - RETRY_AFTER, limit),
        ).fetchall()
    if not lines:
        return 0
    try:
        vectors = embedder.embed([row[3] for row in lines])
        if len(vectors) != len(lines):
            raise ValueError(f"{len(vectors)} vectors for {len(lines)} lines")
    except Exception:
        logger.exception("Embedding Invoice Lines failed; fallback retried next run")
        return 0

    matched = 0
    called = False
    for row, vector in zip(lines, vectors, strict=True):
        invoice_id, line_number, store_id, description = row[:4]
        with psycopg.connect(database_url) as conn:
            candidates = nearest_candidates(conn, store_id, vector)
            chosen = None
            if candidates and candidates[0]["similarity"] >= MIN_SIMILARITY:
                siblings = [
                    text
                    for (text,) in conn.execute(
                        """SELECT description FROM invoice_line
                           WHERE invoice_id = %s AND line_number <> %s
                           ORDER BY line_number LIMIT %s""",
                        (invoice_id, line_number, MAX_SIBLINGS),
                    ).fetchall()
                ]
                line = {
                    "description": description,
                    "cabys_code": row[4],
                    "quantity": str(row[5]),
                    "unit": row[6],
                    "unit_price": str(row[7]),
                }
                if called:
                    sleep(1.0)
                called = True
                try:
                    product_id, confidence = chooser.choose(
                        line,
                        siblings,
                        [
                            {k: v for k, v in c.items() if k != "similarity"}
                            for c in candidates
                        ],
                    )
                except Exception as error:
                    if not _rejected(error):
                        logger.warning(
                            "Fallback chooser unavailable at line %s/%s;"
                            " retried next run",
                            invoice_id,
                            line_number,
                            exc_info=True,
                        )
                        break
                    logger.warning(
                        "Fallback chooser rejected line %s/%s; retried in a week",
                        invoice_id,
                        line_number,
                        exc_info=True,
                    )
                    product_id, confidence = None, 0.0
                by_id = {c["id"]: c for c in candidates}
                if product_id in by_id and confidence >= MIN_CONFIDENCE:
                    chosen = by_id[product_id]
            conn.execute(
                """UPDATE invoice_line SET fallback_attempted_at = %s
                   WHERE invoice_id = %s AND line_number = %s""",
                (now, invoice_id, line_number),
            )
            if chosen is not None:
                inserted = conn.execute(
                    """INSERT INTO product_match (invoice_id, line_number,
                           catalog_product_id, method, lookup_key, matched_at)
                       VALUES (%s, %s, %s, 'llm', %s, %s)
                       ON CONFLICT (invoice_id, line_number) DO NOTHING""",
                    (invoice_id, line_number, chosen["id"], chosen["code"], now),
                )
                matched += inserted.rowcount
    return matched


def _rejected(error: Exception) -> bool:
    """A 4xx other than 429: retrying soon would fail the same way."""
    if not isinstance(error, httpx.HTTPStatusError):
        return False
    status = error.response.status_code
    return 400 <= status < 500 and status != 429
