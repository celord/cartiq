import json
import subprocess
import sys
from pathlib import Path

import anyio
import httpx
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

    def telegram_api(request):
        telegram.append(
            (request.url.path.rsplit("/", 1)[-1], json.loads(request.content))
        )
        return httpx.Response(200, json={"ok": True, "result": True})

    async def run():
        async with (
            client(db) as session,
            httpx.AsyncClient(transport=httpx.MockTransport(llm)) as llm_http,
            httpx.AsyncClient(transport=httpx.MockTransport(telegram_api)) as tg_http,
        ):
            bot = Bot(
                session,
                llm_http,
                tg_http,
                telegram_token="fake",
                openrouter_key="fake",
                allowed_user_ids={42},
            )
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
        async with (
            client(db) as session,
            httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as http,
        ):
            bot = Bot(
                session,
                http,
                http,
                telegram_token="fake",
                openrouter_key="fake",
                allowed_user_ids={42},
            )
            await bot.handle_update(update(user=99))
            await bot.handle_update(update(chat_type="group"))
            await bot.handle_update(update(text="/start"))
            await bot.handle_update(update(text="/nuevo"))
            await bot.handle_update(update(text="/estado"))
            await bot.handle_update(
                {"message": {"chat": {"id": 42, "type": "private"}, "text": "hi"}}
            )

    anyio.run(run)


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
        async with (
            client(db) as session,
            httpx.AsyncClient(transport=httpx.MockTransport(llm)) as llm_http,
            httpx.AsyncClient(transport=httpx.MockTransport(telegram_api)) as tg_http,
        ):
            await Bot(
                session,
                llm_http,
                tg_http,
                telegram_token="fake",
                openrouter_key="fake",
                allowed_user_ids={42},
            ).handle_update(update())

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
        async with (
            client(db) as session,
            httpx.AsyncClient(transport=httpx.MockTransport(llm)) as llm_http,
            httpx.AsyncClient(transport=httpx.MockTransport(telegram_api)) as tg_http,
        ):
            await Bot(
                session,
                llm_http,
                tg_http,
                telegram_token="fake",
                openrouter_key="fake",
                allowed_user_ids={42},
            ).handle_update(update())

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
        async with (
            client(db) as session,
            httpx.AsyncClient(transport=httpx.MockTransport(llm)) as llm_http,
            httpx.AsyncClient(transport=httpx.MockTransport(telegram_api)) as tg_http,
        ):
            bot = Bot(
                session,
                llm_http,
                tg_http,
                telegram_token="fake",
                openrouter_key="fake",
                allowed_user_ids={42},
            )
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
        '[mcp]\nbearer_token_file = "mcp-token"\n[telegram]\nallowed_user_ids = [42]\n'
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
        async with (
            client(db) as session,
            httpx.AsyncClient(transport=httpx.MockTransport(llm)) as llm_http,
            httpx.AsyncClient(transport=httpx.MockTransport(telegram_api)) as tg_http,
        ):
            await Bot(
                session,
                llm_http,
                tg_http,
                telegram_token="fake",
                openrouter_key="fake",
                allowed_user_ids={42},
            ).handle_update(update())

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
        async with (
            client(db) as session,
            httpx.AsyncClient(transport=httpx.MockTransport(llm)) as llm_http,
            httpx.AsyncClient(transport=httpx.MockTransport(telegram_api)) as tg_http,
        ):
            await Bot(
                session,
                llm_http,
                tg_http,
                telegram_token="fake",
                openrouter_key="fake",
                allowed_user_ids={42},
            ).handle_update(update())

    anyio.run(run)
    replies = [entry["text"] for entry in sent if "text" in entry]
    assert len(replies) == 2
    assert all(len(text.encode("utf-16-le")) // 2 <= 4096 for text in replies)
    assert "".join(replies) == "🛒" * 3000
