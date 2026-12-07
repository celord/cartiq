"""Embedding seam: the OpenRouter client, the backfill, the worker and the CLI."""

import json
import logging
import math
import sys
from datetime import UTC, datetime

import httpx
import psycopg
import pytest
from fake_embeddings import FakeEmbeddings, outage

from cartiq.config import load_config
from cartiq.embeddings import (
    DIMENSIONS,
    EmbeddingError,
    OpenRouterEmbeddings,
    embed_catalog_products,
)
from cartiq.worker import Worker

NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)


def add_products(db, *products):
    with psycopg.connect(db) as conn:
        conn.execute(
            "INSERT INTO store (id, name) VALUES ('walmart', 'Walmart')"
            " ON CONFLICT DO NOTHING"
        )
        for code, name, brand, size in products:
            conn.execute(
                """INSERT INTO catalog_product (store_id, code, name, brand, size,
                       fetched_at)
                   VALUES ('walmart', %s, %s, %s, %s, %s)""",
                (code, name, brand, size, NOW),
            )


def embeddings(db) -> dict[str, str | None]:
    with psycopg.connect(db) as conn:
        return dict(
            conn.execute(
                "SELECT code, embedding::text FROM catalog_product ORDER BY code"
            ).fetchall()
        )


def test_client_posts_a_batch_and_keeps_the_normalized_prefix():
    requests = []

    def handler(request):
        requests.append(request)
        full = [3.0, 4.0] + [0.0] * (DIMENSIONS - 2) + [99.0] * 2048
        data = [
            {"index": 1, "embedding": [0.0, 1.0] + [0.0] * 4094},
            {"index": 0, "embedding": full},
        ]
        return httpx.Response(200, json={"data": data})

    client = OpenRouterEmbeddings(
        "https://openrouter.example/api/v1",
        "secret-key",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    vectors = client.embed(["leche", "café"])

    (request,) = requests
    assert str(request.url) == "https://openrouter.example/api/v1/embeddings"
    assert request.headers["Authorization"] == "Bearer secret-key"
    assert json.loads(request.content) == {
        "model": "qwen/qwen3-embedding-8b",
        "input": ["leche", "café"],
    }
    assert [len(v) for v in vectors] == [DIMENSIONS, DIMENSIONS]
    assert vectors[0][:2] == pytest.approx([0.6, 0.8])
    assert math.isclose(sum(x * x for x in vectors[0]), 1.0)
    assert vectors[1][:2] == [0.0, 1.0]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503, text="down"),
        httpx.Response(200, json={"data": []}),
        httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]}),
    ],
)
def test_client_raises_on_errors_and_malformed_replies(response):
    client = OpenRouterEmbeddings(
        "https://openrouter.example/api/v1",
        "k",
        http=httpx.Client(transport=httpx.MockTransport(lambda _: response)),
    )

    with pytest.raises(EmbeddingError):
        client.embed(["leche"])


def test_backfill_embeds_name_brand_and_size_once(db):
    add_products(db, ("1", "Leche", "Dos Pinos", "1 L"), ("2", "Arroz", None, None))
    fake = FakeEmbeddings()

    assert embed_catalog_products(db, fake) == 2
    assert fake.calls == [["Leche Dos Pinos 1 L", "Arroz"]]
    first = embeddings(db)
    assert all(first.values())

    assert embed_catalog_products(db, fake) == 0
    assert len(fake.calls) == 1
    assert embeddings(db) == first


def test_products_without_text_never_block_the_backfill(db):
    add_products(db, ("1", " ", None, ""), ("2", "Arroz", None, None))
    fake = FakeEmbeddings()

    assert embed_catalog_products(db, fake) == 1
    assert fake.calls == [["Arroz"]]


def test_a_failed_call_leaves_prior_embeddings_intact(db):
    add_products(db, ("1", "Leche", None, None))
    embed_catalog_products(db, FakeEmbeddings())
    before = embeddings(db)
    add_products(db, ("2", "Arroz", None, None))

    with pytest.raises(EmbeddingError):
        embed_catalog_products(db, FakeEmbeddings(error=outage()))

    assert embeddings(db) == {**before, "2": None}


def test_backfill_commits_each_batch(db):
    add_products(db, ("1", "Leche", None, None), ("2", "Arroz", None, None))

    class FailsSecondBatch(FakeEmbeddings):
        def embed(self, texts):
            if self.calls:
                self.error = outage()
            return super().embed(texts)

    with pytest.raises(EmbeddingError):
        embed_catalog_products(db, FailsSecondBatch(), batch_size=1)

    assert [code for code, v in embeddings(db).items() if v] == ["1"]


def test_worker_embeds_new_products_after_matching(db):
    add_products(db, ("1", "Leche", None, None))
    fake = FakeEmbeddings()
    worker = Worker(db, owner="dueno", catalogs={}, embedder=fake)

    worker.run_match()

    assert fake.calls == [["Leche"]]


def test_an_embedding_outage_never_fails_the_match_job(db, caplog):
    add_products(db, ("1", "Leche", None, None))
    worker = Worker(
        db, owner="dueno", catalogs={}, embedder=FakeEmbeddings(error=outage())
    )

    with caplog.at_level(logging.ERROR):
        worker.run_match()

    assert "Embedding" in caplog.text
    assert embeddings(db) == {"1": None}


def test_config_reads_embedding_settings_from_llm(tmp_path):
    (tmp_path / "config.toml").write_text(
        'owner = "dueno"\n[llm]\nbase_url = "https://x.example/v1"\n'
        'key_file = "or.key"\n',
        encoding="utf-8",
    )

    settings = load_config(tmp_path).embeddings

    assert settings.base_url == "https://x.example/v1"
    assert settings.key_file == tmp_path / "or.key"
    assert settings.model == "qwen/qwen3-embedding-8b"


def test_worker_skips_embedding_without_a_key_file(tmp_path, caplog):
    (tmp_path / "config.toml").write_text('owner = "dueno"\n', encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        worker = Worker.from_config("postgresql://unused", load_config(tmp_path))

    assert worker.embedder is None
    assert "openrouter.key" in caplog.text


def test_cli_embed_backfills_with_the_configured_key(db, tmp_path, monkeypatch, capsys):
    add_products(db, ("1", "Leche", None, None))
    (tmp_path / "config.toml").write_text('owner = "dueno"\n', encoding="utf-8")
    (tmp_path / "openrouter.key").write_text("secret\n", encoding="utf-8")
    built = []

    def fake_client(base_url, key, *, model):
        built.append((base_url, key, model))
        return FakeEmbeddings()

    monkeypatch.setattr("cartiq.cli.OpenRouterEmbeddings", fake_client)
    monkeypatch.setattr(
        sys,
        "argv",
        ["cartiq", "embed", "--database-url", db, "--config-dir", str(tmp_path)],
    )
    from cartiq.cli import main

    main()

    assert built == [
        ("https://openrouter.ai/api/v1", "secret", "qwen/qwen3-embedding-8b")
    ]
    assert "Embedded 1 Catalog Product" in capsys.readouterr().out
    assert embeddings(db)["1"]
