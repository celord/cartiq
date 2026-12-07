import json
import subprocess
import sys
from pathlib import Path

import anyio
import httpx
import psycopg
from test_mcp import client

from cartiq.bot import Bot
from cartiq.mailbox import FakeMailbox, Message
from cartiq.pipeline import ingest


def update(text="¿Cuándo compré arroz?", user=42, chat_type="private"):
    return {
        "message": {
            "chat": {"id": 42, "type": chat_type},
            "from": {"id": user},
            "text": text,
        }
    }


def make_bot(session, llm_handler, telegram_handler, db, **overrides):
    kwargs = {
        "database_url": db,
        "owner": "test-owner",
        "telegram_token": "fake",
        "openrouter_key": "fake",
        "allowed_user_ids": {42},
        **overrides,
    }
    return Bot(
        session,
        httpx.AsyncClient(transport=httpx.MockTransport(llm_handler)),
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)),
        **kwargs,
    )


def echo_llm(requests, prefix="Respuesta"):
    """LLM handler answering immediately; records request bodies."""

    def llm(request):
        body = json.loads(request.content)
        requests.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": f"{prefix} {len(requests)}",
                        }
                    }
                ]
            },
        )

    return llm


def recording_telegram(calls):
    """Telegram handler recording (method, payload) pairs."""

    def telegram_api(request):
        payload = json.loads(request.content)
        calls.append((request.url.path.rsplit("/", 1)[-1], payload))
        return httpx.Response(200, json={"ok": True, "result": True})

    return telegram_api


def sent_texts(calls):
    return [payload["text"] for method, payload in calls if method == "sendMessage"]


def seed_turns(db, chat_id, contents, age="2 hours"):
    # `age` is a test-controlled literal; it cannot be a bound parameter.
    with psycopg.connect(db) as conn:
        for index, content in enumerate(contents):
            role = "user" if index % 2 == 0 else "assistant"
            conn.execute(
                f"""INSERT INTO chat_turn (chat_id, role, content, created_at)
                    VALUES (%s, %s, %s, now() - interval '{age}')""",
                (chat_id, role, content),
            )


def test_bot_answers_through_real_mcp(db):
    xml = (Path(__file__).parent / "fixtures/walmart-factura.xml").read_bytes()
    ingest(db, FakeMailbox([Message("walmart", xml)]), owner="test-owner")
    requests = []
    telegram = []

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
                            "name": "search_purchases",
                            "arguments": '{"query":"arroz"}',
                        },
                    }
                ],
            }
        else:
            purchases = json.loads(body["messages"][-1]["content"])["purchases"]
            assert purchases[0]["amount_paid"] == "226.27900"
            message = {
                "role": "assistant",
                "content": "**Arroz**: ₡226.279 el 16 de noviembre.",
            }
        return httpx.Response(200, json={"choices": [{"message": message}]})

    async def run():
        async with client(db) as session:
            bot = make_bot(session, llm, recording_telegram(telegram), db)
            await bot.handle_update(update())

    anyio.run(run)
    assert [name for name, _ in telegram] == ["sendChatAction", "sendMessage"]
    assert telegram[-1][1]["text"] == "<b>Arroz</b>: ₡226.279 el 16 de noviembre."
    assert telegram[-1][1]["parse_mode"] == "HTML"
    assert all(
        r["max_tokens"] == 1024 and r["model"] == "qwen/qwen3.8-27b" for r in requests
    )
    assert requests[0]["tools"][0]["function"]["name"] == "search_purchases"


def test_unauthorized_and_nonprivate_updates_are_silent(db):
    def forbidden(request):
        raise AssertionError("no external calls expected")

    async def run():
        async with client(db) as session:
            bot = make_bot(session, forbidden, forbidden, db)
            await bot.handle_update(update(user=99))
            await bot.handle_update(update(chat_type="group"))
            await bot.handle_update(update(text="/start", user=99))
            await bot.handle_update(update(text="/nuevo", user=99))
            await bot.handle_update(update(text="/estado", user=99))
            await bot.handle_update(update(text="/unknown"))
            await bot.handle_update(
                {"message": {"chat": {"id": 42, "type": "private"}, "text": "hi"}}
            )

    anyio.run(run)
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM chat_turn").fetchone() == (0,)


def test_long_markdown_reply_is_valid_html_and_split(db):
    sent = []

    def llm(request):
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "**" + "x" * 5000 + " & arroz**",
                        }
                    }
                ]
            },
        )

    def telegram_api(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    async def run():
        async with client(db) as session:
            await make_bot(session, llm, telegram_api, db).handle_update(update())

    anyio.run(run)
    replies = [entry["text"] for entry in sent if "text" in entry]
    assert len(replies) == 2
    assert all(
        len(text) <= 4096 and text.startswith("<b>") and text.endswith("</b>")
        for text in replies
    )
    assert (
        "".join(text.removeprefix("<b>").removesuffix("</b>") for text in replies)
        == "x" * 5000 + " &amp; arroz"
    )


def test_five_tool_rounds_and_a_final_answer(db):
    requests = []
    sent = []

    def llm(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) <= 5:
            message = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": f"call-{len(requests)}",
                        "type": "function",
                        "function": {"name": "search_purchases", "arguments": "{}"},
                    }
                ],
            }
        else:
            message = {"role": "assistant", "content": "No hay compras."}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    def telegram_api(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    async def run():
        async with client(db) as session:
            await make_bot(session, llm, telegram_api, db).handle_update(update())

    anyio.run(run)
    assert len(requests) == 6
    assert requests[-1]["tool_choice"] == "none"
    assert sent[-1]["text"] == "No hay compras."


def test_long_poll_acknowledges_updates_and_answers_only_allowed(db):
    calls = []

    def llm(request):
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "Hola"}}]},
        )

    def telegram_api(request):
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content)
        calls.append((method, payload))
        if method == "getUpdates":
            items = (
                [{"update_id": 10, **update(user=99)}, {"update_id": 11, **update()}]
                if len([c for c in calls if c[0] == "getUpdates"]) == 1
                else []
            )
            return httpx.Response(200, json={"ok": True, "result": items})
        return httpx.Response(200, json={"ok": True, "result": True})

    async def run():
        async with client(db) as session:
            bot = make_bot(session, llm, telegram_api, db)
            offset = await bot.poll_once(None)
            assert offset == 12
            assert await bot.poll_once(offset) == 12

    anyio.run(run)
    polls = [payload for method, payload in calls if method == "getUpdates"]
    assert polls[0]["timeout"] > 0
    assert polls[1]["offset"] == 12
    assert [
        payload["text"] for method, payload in calls if method == "sendMessage"
    ] == ["Hola"]


def test_bot_cli_rejects_empty_secret_without_disclosing_other_secrets(tmp_path):
    (tmp_path / "config.toml").write_text(
        'owner = "test-owner"\n[mcp]\nbearer_token_file = "mcp-token"\n[telegram]\nallowed_user_ids = [42]\n'
    )
    (tmp_path / "mcp-token").write_text("mcp-test-secret")
    (tmp_path / "telegram-token").write_text("telegram-test-secret")
    (tmp_path / "openrouter.key").write_text("\n")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from cartiq.cli import main; main()",
            "bot",
            "--database-url",
            "postgresql://cartiq@127.0.0.1:1/unused",
            "--config-dir",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode != 0
    assert "empty" in result.stderr.lower()
    assert "telegram-test-secret" not in result.stderr
    assert "mcp-test-secret" not in result.stderr


def test_llm_cannot_execute_more_than_five_tool_rounds(db):
    requests = []
    sent = []

    def llm(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": str(len(requests)),
                                    "type": "function",
                                    "function": {
                                        "name": "search_purchases",
                                        "arguments": "{}",
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
        )

    def telegram_api(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    async def run():
        async with client(db) as session:
            await make_bot(session, llm, telegram_api, db).handle_update(update())

    anyio.run(run)
    assert len(requests) == 6
    assert sent[-1]["text"] == "No pude consultar tus compras ahora, intenta de nuevo."


def test_reply_with_many_emoji_respects_telegram_limit(db):
    sent = []

    def llm(request):
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "🛒" * 3000}}]}
        )

    def telegram_api(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    async def run():
        async with client(db) as session:
            await make_bot(session, llm, telegram_api, db).handle_update(update())

    anyio.run(run)
    replies = [entry["text"] for entry in sent if "text" in entry]
    assert len(replies) == 2
    assert all(len(text.encode("utf-16-le")) // 2 <= 4096 for text in replies)
    assert "".join(replies) == "🛒" * 3000


def test_memory_sends_previous_turns_and_persists_the_exchange(db):
    requests = []
    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, echo_llm(requests), recording_telegram(calls), db)
            await bot.handle_update(update(text="¿Cuándo compré arroz?"))
            await bot.handle_update(update(text="¿Y frijoles?"))

    anyio.run(run)
    assert [message["role"] for message in requests[1]["messages"]] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert requests[1]["messages"][1:] == [
        {"role": "user", "content": "¿Cuándo compré arroz?"},
        {"role": "assistant", "content": "Respuesta 1"},
        {"role": "user", "content": "¿Y frijoles?"},
    ]
    assert sent_texts(calls) == ["Respuesta 1", "Respuesta 2"]
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT role, content FROM chat_turn WHERE chat_id = 42 ORDER BY id"
        ).fetchall() == [
            ("user", "¿Cuándo compré arroz?"),
            ("assistant", "Respuesta 1"),
            ("user", "¿Y frijoles?"),
            ("assistant", "Respuesta 2"),
        ]


def test_memory_is_limited_to_ten_turns_within_24_hours(db):
    seed_turns(db, 42, [f"reciente {index}" for index in range(12)])
    seed_turns(db, 42, ["antiquísima"], age="25 hours")
    requests = []
    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, echo_llm(requests), recording_telegram(calls), db)
            await bot.handle_update(update(text="¿Qué compré?"))

    anyio.run(run)
    history = requests[0]["messages"][1:-1]
    assert [message["content"] for message in history] == [
        f"reciente {index}" for index in range(2, 12)
    ]
    assert requests[0]["messages"][-1]["content"] == "¿Qué compré?"
    with psycopg.connect(db) as conn:
        # Old turns and excess history are pruned; the exchange is remembered.
        assert conn.execute(
            "SELECT count(*) FROM chat_turn WHERE chat_id = 42"
        ).fetchone() == (10,)
        assert conn.execute(
            "SELECT count(*) FROM chat_turn WHERE content = 'antiquísima'"
        ).fetchone() == (0,)


def test_memory_is_kept_per_chat(db):
    seed_turns(db, 7, ["compra secreta", "respuesta secreta"])
    requests = []
    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, echo_llm(requests), recording_telegram(calls), db)
            await bot.handle_update(update(text="¿Qué compré?"))

    anyio.run(run)
    assert [message["role"] for message in requests[0]["messages"]] == [
        "system",
        "user",
    ]
    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT count(*) FROM chat_turn WHERE chat_id = 7"
        ).fetchone() == (2,)


MARKUP = (
    "<tool_call>\n<function=search_purchases>\n<parameter=query>\nleche\n"
    "</parameter>\n</function>\n</tool_call>\n<tool_call>"
)


def test_tool_call_markup_as_text_is_retried_never_sent(db):
    """The model sometimes writes its tool call as Qwen XML in `content`."""
    models = []

    def llm(request):
        body = json.loads(request.content)
        models.append(body["model"])
        content = MARKUP if len(models) < 3 else "Gastaste ₡1.000 en lácteos."
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": content}}]},
        )

    calls = []

    async def run():
        async with client(db) as session:
            bot = make_bot(session, llm, recording_telegram(calls), db)
            await bot.handle_update(update("¿cuánto gasté en lácteos?"))

    anyio.run(run)
    texts = sent_texts(calls)
    assert texts == ["Gastaste ₡1.000 en lácteos."]
    assert all("<tool_call>" not in text for text in texts)
    # Two tries on the main model, then the fallback model answers.
    assert len(models) == 3 and models[2] != models[0]


def test_system_prompt_points_category_questions_at_semantic_search(db):
    requests = []

    async def run():
        async with client(db) as session:
            await make_bot(
                session, echo_llm(requests), recording_telegram([]), db
            ).handle_update(update())

    anyio.run(run)
    assert "semantic_search" in requests[0]["messages"][0]["content"]
