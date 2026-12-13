"""Confirm-first Telegram UX for Chat write tools (ADR-0001, issue #39)."""

import json
from pathlib import Path

import anyio
import httpx
import psycopg
from test_bot import make_bot, recording_telegram, update
from test_mcp import client

from cartiq.mailbox import FakeMailbox, Message
from cartiq.pipeline import ingest

CLAVE = "00000000000000000000000000000000000000000000000001"


def ignoring_llm(requests, line_number=2):
    """Calls ignore_invoice_line once, then answers with text."""

    def llm(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "ignore_invoice_line",
                            "arguments": json.dumps(
                                {"invoice_clave": CLAVE, "line_number": line_number}
                            ),
                        },
                    }
                ],
            }
        else:
            message = {"role": "assistant", "content": "Confirma con el botón."}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    return llm


def callback(data, user=42, chat_type="private"):
    return {
        "callback_query": {
            "id": f"cb-{data}",
            "from": {"id": user},
            "data": data,
            "message": {"message_id": 7, "chat": {"id": 42, "type": chat_type}},
        }
    }


def ignored(db):
    with psycopg.connect(db) as conn:
        return conn.execute(
            "SELECT count(*) FROM line_override WHERE ignored"
        ).fetchone()[0]


def logged(db):
    with psycopg.connect(db) as conn:
        return conn.execute("SELECT count(*) FROM change_log").fetchone()[0]


def proposal(calls):
    [payload] = [p for m, p in calls if m == "sendMessage" and "reply_markup" in p]
    buttons = payload["reply_markup"]["inline_keyboard"][0]
    return {b["text"]: b["callback_data"] for b in buttons}


def test_write_waits_for_confirmation_and_double_tap_lands_once(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("walmart", xml)]), owner="test-owner")
    requests = []
    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(
                session, ignoring_llm(requests), recording_telegram(calls), db
            )
            await bot.handle_update(update("ignora la fruta"))
            assert ignored(db) == 0
            tool_reply = json.loads(requests[1]["messages"][-1]["content"])
            assert tool_reply["status"] == "awaiting_confirmation"
            buttons = proposal(calls)
            confirm = buttons["✅ Confirmar"]
            await bot.handle_update(callback(confirm, user=99))
            assert ignored(db) == 0
            await bot.handle_update(callback(confirm))
            await bot.handle_update(callback(confirm))

    anyio.run(run)
    assert ignored(db) == 1
    assert logged(db) == 1
    answers = [p["text"] for m, p in calls if m == "answerCallbackQuery"]
    assert answers == ["Hecho ✅", "Ya procesado."]
    assert any(m == "editMessageReplyMarkup" for m, _ in calls)
    assert "ignore_invoice_line" in requests[0]["messages"][0]["content"]


def test_cancel_discards_the_write(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("walmart", xml)]), owner="test-owner")
    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, ignoring_llm([]), recording_telegram(calls), db)
            await bot.handle_update(update("ignora la fruta"))
            buttons = proposal(calls)
            await bot.handle_update(callback(buttons["❌ Cancelar"]))
            await bot.handle_update(callback(buttons["✅ Confirmar"]))

    anyio.run(run)
    assert ignored(db) == 0
    answers = [p["text"] for m, p in calls if m == "answerCallbackQuery"]
    assert answers == ["Cancelado.", "Ya procesado."]


def test_failed_write_releases_token_for_retry(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("walmart", xml)]), owner="test-owner")
    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, ignoring_llm([]), recording_telegram(calls), db)
            await bot.handle_update(update("ignora la fruta"))
            confirm = proposal(calls)["✅ Confirmar"]
            real = bot.mcp
            bot.mcp = None  # the write call fails
            await bot.handle_update(callback(confirm))
            bot.mcp = real
            await bot.handle_update(callback(confirm))

    anyio.run(run)
    assert ignored(db) == 1
    answers = [p["text"] for m, p in calls if m == "answerCallbackQuery"]
    assert answers == ["No pude aplicar el cambio; intenta de nuevo.", "Hecho ✅"]


def test_poll_requests_callback_queries(db):
    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, ignoring_llm([]), recording_telegram(calls), db)
            bot.telegram_http = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda r: (
                        calls.append(json.loads(r.content))
                        or httpx.Response(200, json={"ok": True, "result": []})
                    )
                )
            )
            await bot.poll_once(None)

    anyio.run(run)
    assert "callback_query" in calls[0]["allowed_updates"]


def seed_invoice(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("walmart", xml)]), owner="test-owner")


def test_proposal_text_is_the_preview_and_stored_arguments_have_no_preview(db):
    seed_invoice(db)
    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, ignoring_llm([]), recording_telegram(calls), db)
            await bot.handle_update(update("ignora la fruta"))

    anyio.run(run)
    [payload] = [p for m, p in calls if m == "sendMessage" and "reply_markup" in p]
    assert payload["text"] == (
        "¿Confirmas?\nLínea 2 «FRUTA FICTICIA»: contada en los totales → 🚫 ignorada"
    )
    assert "ignore_invoice_line(" not in payload["text"]
    assert ignored(db) == 0
    assert logged(db) == 0
    with psycopg.connect(db) as conn:
        [(arguments,)] = conn.execute("SELECT arguments FROM pending_write").fetchall()
    assert arguments == {"invoice_clave": CLAVE, "line_number": 2}


def test_preview_failure_sends_no_keyboard_and_stores_nothing(db):
    seed_invoice(db)
    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, ignoring_llm([], 99), recording_telegram(calls), db)
            await bot.handle_update(update("ignora la línea 99"))

    anyio.run(run)
    sent = [p for m, p in calls if m == "sendMessage"]
    assert not any("reply_markup" in p for p in sent)
    assert "No pude preparar" in sent[-1]["text"]
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM pending_write").fetchone()[0] == 0


def test_revisar_runs_the_cleanup_prompt_through_the_llm_loop(db):
    seed_invoice(db)
    requests = []
    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(
                session, ignoring_llm(requests), recording_telegram(calls), db
            )
            await bot.handle_update(update("/revisar"))

    anyio.run(run)
    assert "find_cleanup_candidates" in requests[0]["messages"][-1]["content"]
    assert "find_cleanup_candidates" in requests[0]["messages"][0]["content"]
    assert any(
        "find_cleanup_candidates" == t["function"]["name"] for t in requests[0]["tools"]
    )
    assert proposal(calls)  # a write proposed from /revisar gets its keyboard


def test_help_lists_revisar():
    from cartiq.bot import HELP_MESSAGE

    assert "/revisar" in HELP_MESSAGE


def test_llm_supplied_preview_flag_never_reaches_the_confirmed_write(db):
    seed_invoice(db)
    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(
                session, ignoring_llm_with_preview(), recording_telegram(calls), db
            )
            await bot.handle_update(update("ignora la fruta"))
            await bot.handle_update(callback(proposal(calls)["✅ Confirmar"]))

    def ignoring_llm_with_preview():
        base = ignoring_llm([])

        def llm(request):
            response = base(request)
            payload = response.json()
            for tool_call in payload["choices"][0]["message"].get("tool_calls") or []:
                arguments = json.loads(tool_call["function"]["arguments"])
                tool_call["function"]["arguments"] = json.dumps(
                    {**arguments, "preview": True}
                )
            return httpx.Response(200, json=payload)

        return llm

    anyio.run(run)
    assert ignored(db) == 1
    assert logged(db) == 1
    with psycopg.connect(db) as conn:
        [(arguments,)] = conn.execute("SELECT arguments FROM pending_write").fetchall()
    assert "preview" not in arguments


def test_confirming_a_no_op_says_it_was_already_so(db):
    seed_invoice(db)
    calls = []

    async def run():
        async with client(db) as session:
            await session.call_tool(
                "ignore_invoice_line", {"invoice_clave": CLAVE, "line_number": 2}
            )
            bot = make_bot(session, ignoring_llm([]), recording_telegram(calls), db)
            await bot.handle_update(update("ignora la fruta"))
            await bot.handle_update(callback(proposal(calls)["✅ Confirmar"]))

    anyio.run(run)
    answers = [p["text"] for m, p in calls if m == "answerCallbackQuery"]
    assert answers == ["Ya estaba así."]
    assert logged(db) == 1  # only the setup write


def test_ofertas_runs_the_price_drops_prompt_and_help_lists_it(db):
    from cartiq.bot import HELP_MESSAGE

    seed_invoice(db)
    requests = []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, ignoring_llm(requests), recording_telegram([]), db)
            await bot.handle_update(update("/ofertas"))

    anyio.run(run)
    assert "price_drops" in requests[0]["messages"][-1]["content"]
    assert "price_drops" in requests[0]["messages"][0]["content"]
    assert any("price_drops" == t["function"]["name"] for t in requests[0]["tools"])
    assert "/ofertas" in HELP_MESSAGE


def test_lista_runs_the_shopping_suggestions_prompt_and_help_lists_it(db):
    from cartiq.bot import HELP_MESSAGE

    seed_invoice(db)
    requests = []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, ignoring_llm(requests), recording_telegram([]), db)
            await bot.handle_update(update("/lista"))

    anyio.run(run)
    assert "shopping_suggestions" in requests[0]["messages"][-1]["content"]
    assert "shopping_suggestions" in requests[0]["messages"][0]["content"]
    assert any(
        t["function"]["name"] == "shopping_suggestions" for t in requests[0]["tools"]
    )
    assert "/lista" in HELP_MESSAGE
