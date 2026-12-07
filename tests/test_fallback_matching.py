"""Fallback matcher seam: embedding retrieval, then an LLM choice (issue #34)."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import psycopg
import pytest
from fake_embeddings import outage

from cartiq.config import load_config
from cartiq.embeddings import DIMENSIONS
from cartiq.fallback import LLMChooser, match_fallback
from cartiq.pipeline import match_products
from cartiq.worker import Worker

NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)


def axis(i: int, j: int | None = None, weight: float = 0.0) -> list[float]:
    """A unit vector on axis *i*, optionally tilted toward axis *j*."""
    vector = [0.0] * DIMENSIONS
    vector[i] = 1.0
    if j is not None:
        vector[i] = (1 - weight**2) ** 0.5
        vector[j] = weight
    return vector


class TableEmbedder:
    """Embeds each text to the vector scripted for it."""

    def __init__(self, vectors: dict[str, list[float]], error=None):
        self.vectors = vectors
        self.error = error
        self.calls: list[list[str]] = []

    def embed(self, texts):
        self.calls.append(list(texts))
        if self.error is not None:
            raise self.error
        return [self.vectors[text] for text in texts]


class FakeChooser:
    """Answers each choice with the scripted (id-by-code, confidence)."""

    def __init__(self, answer=None, *, code_ids=None, error=None):
        self.answer = answer
        self.error = error
        self.calls = []

    def choose(self, line, siblings, candidates):
        self.calls.append((line, siblings, candidates))
        if self.error is not None:
            raise self.error
        return self.answer(candidates) if callable(self.answer) else self.answer


def pick(code, confidence):
    def answer(candidates):
        for candidate in candidates:
            if candidate["code"] == code:
                return candidate["id"], confidence
        return None, confidence

    return answer


def setup(db, *, attempted=NOW, lines=("LECHE DOS PINOS 1L",)):
    with psycopg.connect(db) as conn:
        conn.execute("INSERT INTO store (id, name) VALUES ('walmart', 'Walmart')")
        conn.execute("INSERT INTO store (id, name) VALUES ('other', 'Other')")
        invoice = conn.execute(
            """INSERT INTO invoice (clave, owner, store_id, document_type,
                   numero_consecutivo, issued_at, currency, total, raw_xml,
                   gmail_message_id, gmail_link)
               VALUES ('c1', 'cesar', 'walmart', 'FE', '1', %s, 'CRC', 1000,
                       '', 'm', 'l') RETURNING id""",
            (NOW,),
        ).fetchone()[0]
        for number, description in enumerate(lines, 1):
            conn.execute(
                """INSERT INTO invoice_line (invoice_id, line_number, cabys_code,
                       commercial_code_type, commercial_code, description,
                       quantity, unit, unit_price, line_total, match_attempted_at)
                   VALUES (%s, %s, '2211', '04', 'X', %s, 1, 'Unid', 950, 950, %s)""",
                (invoice, number, description, attempted),
            )
        return invoice


def add_product(db, code, name, vector, store="walmart"):
    with psycopg.connect(db) as conn:
        conn.execute(
            """INSERT INTO catalog_product (store_id, code, name, latest_price,
                   fetched_at, embedding)
               VALUES (%s, %s, %s, 950, %s, %s::halfvec)""",
            (store, code, name, NOW, str(vector)),
        )


def matches(db):
    with psycopg.connect(db) as conn:
        return conn.execute(
            """SELECT m.line_number, p.code, m.method, m.lookup_key
               FROM product_match m JOIN catalog_product p
                 ON p.id = m.catalog_product_id ORDER BY 1"""
        ).fetchall()


def attempts(db):
    with psycopg.connect(db) as conn:
        return [
            row[0]
            for row in conn.execute(
                "SELECT fallback_attempted_at FROM invoice_line ORDER BY line_number"
            ).fetchall()
        ]


def standard(db, **kwargs):
    setup(db, **kwargs)
    add_product(db, "111", "Leche Dos Pinos 1 L", axis(1))
    add_product(db, "222", "Leche Coronado 1 L", axis(2))
    return TableEmbedder({"LECHE DOS PINOS 1L": axis(1, 2, 0.3)})


def test_an_unmatched_line_resolves_to_the_chosen_catalog_product(db):
    embedder = standard(db)
    chooser = FakeChooser(pick("111", 0.95))

    match_fallback(db, embedder, chooser, now=NOW, sleep=lambda _: None, owner="cesar")

    assert matches(db) == [(1, "111", "llm", "111")]
    assert attempts(db) == [NOW]
    line, _siblings, candidates = chooser.calls[0]
    assert line["description"] == "LECHE DOS PINOS 1L"
    assert [c["code"] for c in candidates] == ["111", "222"]


def test_a_low_confidence_answer_stays_unmatched_but_is_stamped(db):
    embedder = standard(db)

    match_fallback(
        db,
        embedder,
        FakeChooser(pick("111", 0.6)),
        now=NOW,
        sleep=lambda _: None,
        owner="cesar",
    )

    assert matches(db) == []
    assert attempts(db) == [NOW]


def test_null_or_unknown_ids_are_no_match(db):
    embedder = standard(db)
    for answer in [(None, 0.99), (999999, 0.99)]:
        match_fallback(
            db,
            embedder,
            FakeChooser(answer),
            now=NOW - timedelta(days=30),
            sleep=lambda _: None,
            owner="cesar",
        )
        with psycopg.connect(db) as conn:
            conn.execute("UPDATE invoice_line SET fallback_attempted_at = NULL")
    assert matches(db) == []


def test_below_similarity_threshold_skips_the_chooser(db):
    setup(db)
    add_product(db, "111", "Arroz", axis(1))
    embedder = TableEmbedder({"LECHE DOS PINOS 1L": axis(5, 1, 0.3)})
    chooser = FakeChooser(pick("111", 0.99))

    match_fallback(db, embedder, chooser, now=NOW, sleep=lambda _: None, owner="cesar")

    assert chooser.calls == []
    assert matches(db) == []
    assert attempts(db) == [NOW]


def test_candidates_come_only_from_the_invoice_store(db):
    setup(db)
    add_product(db, "999", "Leche Dos Pinos 1 L", axis(1), store="other")
    chooser = FakeChooser(pick("999", 0.99))

    match_fallback(
        db,
        TableEmbedder({"LECHE DOS PINOS 1L": axis(1)}),
        chooser,
        now=NOW,
        sleep=lambda _: None,
        owner="cesar",
    )

    assert chooser.calls == []
    assert matches(db) == []


def test_outages_leave_the_attempt_time_unchanged(db):
    embedder = standard(db)
    embedder.error = outage()
    match_fallback(
        db, embedder, FakeChooser(), now=NOW, sleep=lambda _: None, owner="cesar"
    )
    assert attempts(db) == [None]

    embedder.error = None
    chooser = FakeChooser(error=RuntimeError("llm down"))
    match_fallback(db, embedder, chooser, now=NOW, sleep=lambda _: None, owner="cesar")
    assert attempts(db) == [None]


def test_a_miss_is_retried_after_seven_days_only(db):
    embedder = standard(db)
    match_fallback(
        db,
        embedder,
        FakeChooser((None, 0.0)),
        now=NOW,
        sleep=lambda _: None,
        owner="cesar",
    )
    chooser = FakeChooser(pick("111", 0.95))

    match_fallback(
        db,
        embedder,
        chooser,
        now=NOW + timedelta(days=6),
        sleep=lambda _: None,
        owner="cesar",
    )
    assert chooser.calls == []

    match_fallback(
        db,
        embedder,
        chooser,
        now=NOW + timedelta(days=7),
        sleep=lambda _: None,
        owner="cesar",
    )
    assert matches(db) == [(1, "111", "llm", "111")]


def test_lines_not_yet_tried_by_code_or_already_matched_are_untouched(db):
    embedder = standard(db, attempted=None)
    chooser = FakeChooser(pick("111", 0.95))
    match_fallback(db, embedder, chooser, now=NOW, sleep=lambda _: None, owner="cesar")
    assert chooser.calls == []


def test_limit_caps_lines_per_run_and_siblings_reach_the_chooser(db):
    lines = ("LECHE DOS PINOS 1L", "PAN BIMBO", "HUEVOS")
    setup(db, lines=lines)
    add_product(db, "111", "Leche Dos Pinos 1 L", axis(1))
    embedder = TableEmbedder({text: axis(1) for text in lines})
    chooser = FakeChooser((None, 0.0))

    match_fallback(
        db, embedder, chooser, now=NOW, limit=2, sleep=lambda _: None, owner="cesar"
    )

    assert len(chooser.calls) == 2
    assert attempts(db) == [NOW, NOW, None]
    assert chooser.calls[0][1] == ["PAN BIMBO", "HUEVOS"]


def test_lines_with_no_lookup_key_become_eligible_after_the_code_pass(db):
    embedder = standard(db, attempted=None)
    match_products(db, {}, now=NOW)

    match_fallback(
        db,
        embedder,
        FakeChooser(pick("111", 0.95)),
        now=NOW,
        sleep=lambda _: None,
        owner="cesar",
    )

    assert matches(db) == [(1, "111", "llm", "111")]


def chooser_answering(content, requests=None):
    def handler(request):
        if requests is not None:
            requests.append(request)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]}
        )

    return LLMChooser(
        "https://openrouter.example/api/v1",
        "secret-key",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def test_llm_chooser_posts_json_mode_at_temperature_zero_and_parses():
    requests = []
    chooser = chooser_answering(
        '{"catalog_product_id": 7, "confidence": 0.9}', requests
    )

    assert chooser.choose({"description": "LECHE"}, [], [{"id": 7}]) == (7, 0.9)
    (request,) = requests
    body = json.loads(request.content)
    assert str(request.url) == "https://openrouter.example/api/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer secret-key"
    assert body["model"] == "qwen/qwen3.8-27b"
    assert body["temperature"] == 0
    assert body["response_format"] == {"type": "json_object"}
    assert "LECHE" in body["messages"][1]["content"]


def test_llm_chooser_treats_unusable_answers_as_no_match():
    for content in ["not json", "{}", '{"catalog_product_id": "7", "confidence": 1}']:
        assert chooser_answering(content).choose({}, [], []) == (None, 0.0)
    answer = chooser_answering('{"catalog_product_id": null, "confidence": 0.2}')
    assert answer.choose({}, [], []) == (None, 0.2)


def worker(db, embedder, chooser):
    return Worker(
        db,
        owner="cesar",
        catalogs={},
        now=lambda: NOW,
        embedder=embedder,
        chooser=chooser,
        sleep=lambda _: None,
    )


def test_the_match_job_runs_the_fallback_after_code_matching(db):
    embedder = standard(db, attempted=None)

    worker(db, embedder, FakeChooser(pick("111", 0.95))).run_match()

    assert matches(db) == [(1, "111", "llm", "111")]


def test_a_fallback_failure_never_kills_the_match_job(db):
    embedder = standard(db)

    worker(db, embedder, FakeChooser(error=RuntimeError("llm down"))).run_match()

    assert matches(db) == []
    assert attempts(db) == [None]


def test_config_and_worker_wire_the_matcher_model_and_limit(tmp_path):
    (tmp_path / "or.key").write_text("k\n", encoding="utf-8")
    (tmp_path / "config.toml").write_text(
        'owner = "dueno"\n[llm]\nkey_file = "or.key"\nmatcher_model = "m/x"\n'
        "[matcher]\nfallback_limit = 7\n",
        encoding="utf-8",
    )

    built = Worker.from_config("postgresql://unused", load_config(tmp_path))

    assert built.chooser.model == "m/x"
    assert built.fallback_limit == 7


def test_config_defaults_and_rejects_a_bad_limit(tmp_path):
    (tmp_path / "config.toml").write_text('owner = "dueno"\n', encoding="utf-8")
    config = load_config(tmp_path)
    assert config.embeddings.matcher_model == "qwen/qwen3.8-27b"
    assert config.fallback_limit == 50
    assert Worker.from_config("postgresql://unused", config).chooser is None

    (tmp_path / "config.toml").write_text(
        'owner = "dueno"\n[matcher]\nfallback_limit = 0\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="fallback_limit"):
        load_config(tmp_path)


def status_error(code):
    request = httpx.Request("POST", "https://llm.test/chat/completions")
    return httpx.HTTPStatusError(
        "error", request=request, response=httpx.Response(code, request=request)
    )


TWO_LINES = ("LECHE DOS PINOS 1L", "LECHE DOS PINOS 1 LITRO")


def two_line_embedder(db):
    embedder = standard(db, lines=TWO_LINES)
    embedder.vectors[TWO_LINES[1]] = axis(1, 2, 0.3)
    return embedder


def test_a_rejected_request_stamps_the_line_so_it_leaves_the_queue(db):
    embedder = two_line_embedder(db)
    chooser = FakeChooser(error=status_error(400))

    match_fallback(db, embedder, chooser, now=NOW, sleep=lambda _: None, owner="cesar")

    assert len(chooser.calls) == 2
    assert attempts(db) == [NOW, NOW]


@pytest.mark.parametrize(
    "error",
    [status_error(500), status_error(429), httpx.ConnectError("down")],
    ids=["5xx", "429", "transport"],
)
def test_an_outage_stops_the_batch_after_one_call_and_stamps_nothing(db, error):
    embedder = two_line_embedder(db)
    chooser = FakeChooser(error=error)

    match_fallback(db, embedder, chooser, now=NOW, sleep=lambda _: None, owner="cesar")

    assert len(chooser.calls) == 1
    assert attempts(db) == [None, None]


def test_a_wrong_vector_count_is_treated_as_an_outage(db):
    embedder = two_line_embedder(db)
    embedder.embed = lambda texts: [axis(1)]
    chooser = FakeChooser(pick("111", 0.95))

    assert (
        match_fallback(
            db, embedder, chooser, now=NOW, sleep=lambda _: None, owner="cesar"
        )
        == 0
    )
    assert chooser.calls == []
    assert attempts(db) == [None, None]


def test_only_the_workers_owner_lines_are_considered(db):
    embedder = standard(db)
    chooser = FakeChooser(pick("111", 0.95))

    match_fallback(db, embedder, chooser, now=NOW, sleep=lambda _: None, owner="ana")

    assert chooser.calls == []
    assert attempts(db) == [None]


def test_the_match_job_embeds_new_products_before_the_fallback(db):
    setup(db)
    with psycopg.connect(db) as conn:
        conn.execute(
            """INSERT INTO catalog_product (store_id, code, name, latest_price,
                   fetched_at) VALUES ('walmart', '111', 'Leche Dos Pinos 1 L', 950, %s)""",
            (NOW,),
        )
    embedder = TableEmbedder(
        {"LECHE DOS PINOS 1L": axis(1, 2, 0.3), "Leche Dos Pinos 1 L": axis(1)}
    )

    worker(db, embedder, FakeChooser(pick("111", 0.95))).run_match()

    assert matches(db) == [(1, "111", "llm", "111")]


def test_a_missing_key_file_warns_that_the_fallback_matcher_is_off(tmp_path, caplog):
    import logging

    (tmp_path / "config.toml").write_text('owner = "dueno"\n', encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        Worker.from_config("postgresql://unused", load_config(tmp_path))

    assert "LLM fallback matcher is disabled" in caplog.text
    assert "semantic search" not in caplog.text
