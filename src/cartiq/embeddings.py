"""Catalog Product embeddings for semantic search (issue #29).

Vectors come from OpenRouter's ``POST /embeddings`` (``qwen/qwen3-embedding-8b``,
4096 dims). pgvector's HNSW index caps ``halfvec`` at 4000 dims, so the
stored vector is the model's Matryoshka prefix: the first ``DIMENSIONS``
values, re-normalized (migration 026).
"""

import logging
import math
from pathlib import Path
from typing import Protocol

import httpx
import psycopg

DIMENSIONS = 2048
DEFAULT_MODEL = "qwen/qwen3-embedding-8b"


class EmbeddingError(Exception):
    """The endpoint failed or answered something unusable."""


class EmbeddingClient(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]: ...


class OpenRouterEmbeddings:
    """EmbeddingClient over an OpenAI-compatible ``/embeddings`` endpoint."""

    def __init__(
        self,
        base_url: str,
        key: str,
        *,
        model: str = DEFAULT_MODEL,
        http: httpx.Client | None = None,
    ):
        self.url = base_url.rstrip("/") + "/embeddings"
        self.key = key
        self.model = model
        self.http = http if http is not None else httpx.Client(timeout=120)

    def embed(self, texts: list[str]) -> list[list[float]]:
        try:
            response = self.http.post(
                self.url,
                headers={"Authorization": f"Bearer {self.key}"},
                json={"model": self.model, "input": texts},
            )
            response.raise_for_status()
            data = sorted(response.json()["data"], key=lambda item: item["index"])
            vectors = [prefix(item["embedding"]) for item in data]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            raise EmbeddingError(f"embedding request failed: {error}") from error
        if len(vectors) != len(texts):
            raise EmbeddingError(
                f"asked for {len(texts)} embeddings, received {len(vectors)}"
            )
        return vectors


class _KeyFileSettings(Protocol):
    base_url: str
    key_file: Path
    model: str


def embedding_client(
    settings: _KeyFileSettings | None, consequence: str
) -> EmbeddingClient | None:
    """An OpenRouter client from the ``[llm]`` key file; warn and skip if absent."""
    if settings is None:
        return None
    if not settings.key_file.is_file():
        logging.getLogger(__name__).warning(
            "No embedding key file at %s: %s; add it to enable semantic search",
            settings.key_file,
            consequence,
        )
        return None
    key = settings.key_file.read_text(encoding="utf-8").strip()
    return OpenRouterEmbeddings(settings.base_url, key, model=settings.model)


def prefix(vector: list[float]) -> list[float]:
    """The first DIMENSIONS values, scaled back to unit length."""
    head = [float(x) for x in vector[:DIMENSIONS]]
    norm = math.sqrt(sum(x * x for x in head))
    if len(head) != DIMENSIONS or norm == 0:
        raise ValueError(f"embedding shorter than {DIMENSIONS} dims or zero")
    return [x / norm for x in head]


def embed_catalog_products(
    database_url: str, client: EmbeddingClient, *, batch_size: int = 64
) -> int:
    """Embed Catalog Products that have no embedding yet; return how many.

    Products with no text to embed are skipped, so they cannot block the
    rows after them. Each batch commits on its own, so an outage keeps the
    batches already stored and never touches existing embeddings; the next
    run resumes.
    """
    embedded = 0
    with psycopg.connect(database_url, autocommit=True) as conn:
        while True:
            rows = conn.execute(
                """SELECT id, concat_ws(' ', name, brand, size)
                   FROM catalog_product
                   WHERE embedding IS NULL
                     AND concat_ws(' ', name, brand, size) ~ '\\S'
                   ORDER BY id LIMIT %s""",
                (batch_size,),
            ).fetchall()
            if not rows:
                return embedded
            vectors = client.embed([text for _, text in rows])
            with conn.transaction():
                for (product_id, _), vector in zip(rows, vectors, strict=True):
                    conn.execute(
                        "UPDATE catalog_product SET embedding = %s::halfvec"
                        " WHERE id = %s AND embedding IS NULL",
                        (str(vector), product_id),
                    )
            embedded += len(rows)
