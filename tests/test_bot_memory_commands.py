import json
from pathlib import Path

import anyio
import httpx
import psycopg
from test_bot import (
    echo_llm,
    make_bot,
    recording_telegram,
    seed_turns,
    sent_texts,
    update,
)
from test_matching import FakeWalmartCatalog
from test_mcp import client

from cartiq.catalog import CatalogProduct, walmart_ean13
from cartiq.config import load_bot_config
from cartiq.mailbox import FakeMailbox, Message
from cartiq.pipeline import ingest, match_products


def test_commands_help_and_clear_only_current_chat(db):
    seed_turns(db, 42, ["anterior", "respuesta"])
    seed_turns(db, 7, ["otro chat"])
    requests, calls = [], []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, echo_llm(requests), recording_telegram(calls), db)
            await bot.handle_update(update(text="/start"))
            await bot.handle_update(update(text="/nuevo"))
            await bot.handle_update(update(text="¿Y ahora?"))

    anyio.run(run)
    replies = sent_texts(calls)
    assert "/nuevo" in replies[0] and "/estado" in replies[0]
    assert "¿" in replies[0]
    assert "nueva" in replies[1].lower()
    assert [m["role"] for m in requests[0]["messages"]] == ["system", "user"]
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT content FROM chat_turn WHERE chat_id = 7"
        ).fetchall() == [("otro chat",)]


def test_status_reports_latest_run_counts_and_cabys_health(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("walmart", xml)]), owner="test-owner")
    with psycopg.connect(db) as conn:
        conn.execute(
            "INSERT INTO ingestion_run (started_at, finished_at, processed_count, error_count) VALUES ('2099-11-29 12:00Z', '2099-11-29 12:01Z', 23, 4)"
        )
        conn.execute(
            "INSERT INTO cabys_health (id, ok, problem, source_url, checked_at) VALUES (1, false, 'fuente no disponible', 'https://example.test', now())"
        )
        count = conn.execute("SELECT count(*) FROM invoice_line").fetchone()[0]
    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, echo_llm([]), recording_telegram(calls), db)
            await bot.handle_update(update(text="/estado"))

    anyio.run(run)
    reply = sent_texts(calls)[0]
    assert "2099-11-29" in reply and "23" in reply and "4" in reply
    assert "Facturas: 1" in reply
    assert f"sin match: {count}" in reply
    assert "fuente no disponible" in reply


def test_status_without_runs_or_cabys_health(db):
    calls = []

    async def run():
        async with client(db) as session:
            await make_bot(
                session, echo_llm([]), recording_telegram(calls), db
            ).handle_update(update(text="/estado"))

    anyio.run(run)
    reply = sent_texts(calls)[0]
    assert "sin ejecuciones" in reply.lower()
    assert "Facturas: 0" in reply and "sin match: 0" in reply
    assert "sin comprobar" in reply.lower()


def test_status_counts_only_unmatched_lines_with_catalog_adapter_for_owner(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    clave = b"00000000000000000000000000000000000000000000000001"
    unknown = xml.replace(clave, f"{2:050d}".encode()).replace(
        b"3102007223", b"3102999999"
    )
    other = xml.replace(clave, f"{3:050d}".encode())
    ingest(
        db,
        FakeMailbox([Message("walmart", xml), Message("unknown", unknown)]),
        owner="test-owner",
    )
    ingest(db, FakeMailbox([Message("other", other)]), owner="other-owner")
    catalog = FakeWalmartCatalog()
    catalog.products[walmart_ean13("0123456789012")] = CatalogProduct(name="Arroz")
    match_products(db, {"vtex": catalog})
    calls = []

    async def run():
        async with client(db) as session:
            await make_bot(
                session, echo_llm([]), recording_telegram(calls), db
            ).handle_update(update(text="/estado"))

    anyio.run(run)
    reply = sent_texts(calls)[0]
    assert "Facturas: 2" in reply
    assert "sin match: 1" in reply


def test_empty_and_error_retry_then_configured_fallback(db):
    requests, calls = [], []

    def llm(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(
                200, json={"choices": [{"message": {"content": " "}}]}
            )
        if len(requests) == 2:
            return httpx.Response(503)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Respuesta alternativa"}}]}
        )

    async def run():
        async with client(db) as session:
            await make_bot(
                session,
                llm,
                recording_telegram(calls),
                db,
                fallback_model="fallback-test",
            ).handle_update(update())

    anyio.run(run)
    assert [r["model"] for r in requests] == [
        "qwen/qwen3.8-27b",
        "qwen/qwen3.8-27b",
        "fallback-test",
    ]
    assert all(r["max_tokens"] == 1024 for r in requests)
    assert sent_texts(calls) == ["Respuesta alternativa"]


def test_all_models_failing_return_spanish_error_and_no_memory(db, caplog):
    requests, calls = [], []

    def llm(request):
        requests.append(json.loads(request.content))
        return httpx.Response(503)

    async def run():
        async with client(db) as session:
            await make_bot(session, llm, recording_telegram(calls), db).handle_update(
                update()
            )

    anyio.run(run)
    assert [r["model"] for r in requests] == [
        "qwen/qwen3.8-27b",
        "qwen/qwen3.8-27b",
        "qwen/qwen3.8-max",
    ]
    assert sent_texts(calls) == [
        "No pude consultar tus compras ahora, intenta de nuevo."
    ]
    assert "503" in caplog.text
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM chat_turn").fetchone() == (0,)


def test_retry_succeeds_without_fallback_and_keeps_tool_context(db):
    requests, calls = [], []

    def llm(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            message = {
                "tool_calls": [
                    {
                        "id": "call1",
                        "type": "function",
                        "function": {"name": "search_purchases", "arguments": "{}"},
                    }
                ]
            }
            return httpx.Response(200, json={"choices": [{"message": message}]})
        if len(requests) == 2:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Listo"}}]}
        )

    async def run():
        async with client(db) as session:
            await make_bot(session, llm, recording_telegram(calls), db).handle_update(
                update()
            )

    anyio.run(run)
    assert len(requests) == 3
    assert all(r["model"] == "qwen/qwen3.8-27b" for r in requests)
    assert requests[1]["messages"] == requests[2]["messages"]
    assert requests[2]["messages"][-1]["role"] == "tool"
    assert sent_texts(calls) == ["Listo"]


def test_fallback_stays_selected_after_its_tool_call(db):
    requests, calls = [], []

    def llm(request):
        requests.append(json.loads(request.content))
        if len(requests) <= 2:
            return httpx.Response(503)
        if len(requests) == 3:
            message = {
                "tool_calls": [
                    {
                        "id": "call1",
                        "type": "function",
                        "function": {"name": "search_purchases", "arguments": "{}"},
                    }
                ]
            }
        else:
            message = {"content": "Listo"}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    async def run():
        async with client(db) as session:
            await make_bot(session, llm, recording_telegram(calls), db).handle_update(
                update()
            )

    anyio.run(run)
    assert [r["model"] for r in requests] == [
        "qwen/qwen3.8-27b",
        "qwen/qwen3.8-27b",
        "qwen/qwen3.8-max",
        "qwen/qwen3.8-max",
    ]
    assert sent_texts(calls) == ["Listo"]


def test_bot_config_accepts_fallback_and_rejects_empty(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        'owner = "test-owner"\n[mcp]\nbearer_token_file = "token"\n[telegram]\nallowed_user_ids = [42]\n[llm]\nfallback_model = "other/model"\n'
    )
    assert load_bot_config(tmp_path).fallback_model == "other/model"
    path.write_text(path.read_text().replace("other/model", ""))
    import pytest

    with pytest.raises(ValueError):
        load_bot_config(tmp_path)


def test_status_is_owner_scoped_and_healthy(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("walmart", xml)]), owner="other-owner")
    with psycopg.connect(db) as conn:
        conn.execute(
            "INSERT INTO cabys_health (id, ok, source_url, checked_at) VALUES (1, true, 'https://example.test', now())"
        )
    calls = []

    async def run():
        async with client(db) as session:
            await make_bot(
                session, echo_llm([]), recording_telegram(calls), db
            ).handle_update(update(text="/estado"))

    anyio.run(run)
    reply = sent_texts(calls)[0]
    assert "Facturas: 0" in reply and "sin match: 0" in reply
    assert "CABYS: correcto" in reply
