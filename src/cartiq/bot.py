"""Telegram Q&A, using an OpenAI-compatible LLM and an MCP client."""

import asyncio
import html
import json
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from cartiq.config import BotSettings

logger = logging.getLogger(__name__)
ERROR_MESSAGE = "No pude consultar tus compras ahora, intenta de nuevo."


def telegram_html(text: str) -> str:
    """Convert common Markdown emphasis to Telegram's supported HTML."""
    pattern = re.compile(r"\*\*([^*\n]+)\*\*|(?<!\*)\*([^*\n]+)\*(?!\*)|`([^`\n]+)`")
    parts = []
    position = 0
    for match in pattern.finditer(text):
        parts.append(html.escape(text[position : match.start()]))
        tag = ("b", "i", "code")[match.lastindex - 1]
        parts.append(f"<{tag}>{html.escape(match.group(match.lastindex))}</{tag}>")
        position = match.end()
    parts.append(html.escape(text[position:]))
    return "".join(parts)


def split_html(text: str, limit: int = 4096) -> list[str]:
    """Split escaped Telegram HTML without splitting tags/entities or leaving tags open."""
    tokens = re.findall(r"<[^>]+>|&(?:#\d+|#x[0-9a-fA-F]+|\w+);|[^<&]", text)
    chunks = []
    current = ""
    size = 0
    stack: list[str] = []
    for token in tokens:
        opening = re.fullmatch(r"<(b|i|code)>", token)
        closing = re.fullmatch(r"</(b|i|code)>", token)
        next_stack = stack.copy()
        if opening:
            next_stack.append(opening.group(1))
        elif closing:
            next_stack.pop()
        suffix = "".join(f"</{tag}>" for tag in reversed(next_stack))
        token_size = len(token.encode("utf-16-le")) // 2
        if size + token_size + len(suffix) > limit:
            chunks.append(current + "".join(f"</{tag}>" for tag in reversed(stack)))
            current = "".join(f"<{tag}>" for tag in stack)
            size = len(current)
        current += token
        size += token_size
        stack = next_stack
    if current:
        chunks.append(current + "".join(f"</{tag}>" for tag in reversed(stack)))
    return chunks


class Bot:
    def __init__(
        self,
        mcp: ClientSession,
        llm_http: httpx.AsyncClient,
        telegram_http: httpx.AsyncClient,
        *,
        telegram_token: str,
        openrouter_key: str,
        allowed_user_ids: set[int],
        base_url: str = "https://openrouter.ai/api/v1",
        model: str = "qwen/qwen3.8-27b",
        max_tokens: int = 1024,
    ):
        self.mcp = mcp
        self.llm_http = llm_http
        self.telegram_http = telegram_http
        self.telegram_url = f"https://api.telegram.org/bot{telegram_token}"
        self.openrouter_key = openrouter_key
        self.allowed_user_ids = allowed_user_ids
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.max_tokens = max_tokens

    async def telegram(self, method: str, payload: dict):
        response = await self.telegram_http.post(
            f"{self.telegram_url}/{method}", json=payload
        )
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise RuntimeError("Telegram API request failed")
        return data["result"]

    async def answer(self, text: str) -> str:
        tools = await self.mcp.list_tools()
        definitions = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description or "",
                    "parameters": tool.inputSchema,
                },
            }
            for tool in tools.tools
        ]
        today = datetime.now(ZoneInfo("America/Costa_Rica")).date()
        messages = [
            {
                "role": "system",
                "content": f"Hoy es {today}. Responde brevemente en el idioma del usuario, usando ₡ para montos y listas con viñetas en lugar de tablas. Consulta las herramientas para responder sobre compras; usa palabras clave en español.",
            },
            {"role": "user", "content": text},
        ]
        for round_number in range(6):
            body = {
                "model": self.model,
                "max_tokens": self.max_tokens,
                "messages": messages,
                "tools": definitions,
            }
            if round_number == 5:
                body["tool_choice"] = "none"
            response = await self.llm_http.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.openrouter_key}"},
                json=body,
            )
            response.raise_for_status()
            message = response.json()["choices"][0]["message"]
            calls = message.get("tool_calls") or []
            if not calls:
                content = message.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise ValueError("empty LLM response")
                return content
            if round_number == 5:
                raise ValueError("LLM exceeded tool round limit")
            messages.append(
                {
                    "role": "assistant",
                    "content": message.get("content"),
                    "tool_calls": calls,
                }
            )
            for call in calls:
                function = call["function"]
                result = await self.mcp.call_tool(
                    function["name"], json.loads(function["arguments"])
                )
                content = result.structuredContent
                if content is None:
                    content = "\n".join(
                        item.text for item in result.content if item.type == "text"
                    )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": json.dumps(content, ensure_ascii=False)
                        if not isinstance(content, str)
                        else content,
                    }
                )
        raise ValueError("LLM exceeded tool round limit")

    async def handle_update(self, update: dict) -> None:
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        text = message.get("text")
        if (
            chat.get("type") != "private"
            or sender.get("id") not in self.allowed_user_ids
            or not isinstance(text, str)
            or not text.strip()
        ):
            return
        if text.lstrip().startswith("/"):
            return
        chat_id = chat["id"]
        try:
            await self.telegram(
                "sendChatAction", {"chat_id": chat_id, "action": "typing"}
            )

            async def keep_typing():
                while True:
                    await asyncio.sleep(4)
                    try:
                        await self.telegram(
                            "sendChatAction", {"chat_id": chat_id, "action": "typing"}
                        )
                    except Exception as error:  # noqa: BLE001 - indicator must not stop the answer
                        logger.warning(
                            "Typing indicator failed (%s)", type(error).__name__
                        )

            task = asyncio.create_task(keep_typing())
            try:
                answer = await self.answer(text)
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        except Exception as error:  # noqa: BLE001 - external API failures must get a reply
            # HTTP exception text can contain secret-bearing Telegram URLs.
            logger.error("Bot request failed (%s)", type(error).__name__)
            answer = ERROR_MESSAGE
        for chunk in split_html(telegram_html(answer)):
            await self.telegram(
                "sendMessage", {"chat_id": chat_id, "text": chunk, "parse_mode": "HTML"}
            )

    async def poll_once(self, offset: int | None) -> int | None:
        payload = {"timeout": 30, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        updates = await self.telegram("getUpdates", payload)
        for update in updates:
            try:
                await self.handle_update(update)
            except Exception as error:  # noqa: BLE001 - one bad update must not stop polling
                logger.error("Telegram update failed (%s)", type(error).__name__)
            offset = update["update_id"] + 1
        return offset

    async def run(self) -> None:
        offset = None
        while True:
            try:
                offset = await self.poll_once(offset)
            except Exception as error:  # noqa: BLE001 - keep the polling service alive
                logger.error("Telegram polling failed (%s)", type(error).__name__)
                await asyncio.sleep(5)


async def run_bot(
    settings: BotSettings, telegram_token: str, openrouter_key: str, mcp_token: str
) -> None:
    async with (
        httpx.AsyncClient(timeout=40) as telegram_http,
        httpx.AsyncClient(timeout=120) as llm_http,
        httpx.AsyncClient(
            headers={"Authorization": f"Bearer {mcp_token}"}, timeout=30
        ) as mcp_http,
        streamable_http_client(settings.mcp_url, http_client=mcp_http) as (
            read,
            write,
            _,
        ),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        bot = Bot(
            session,
            llm_http,
            telegram_http,
            telegram_token=telegram_token,
            openrouter_key=openrouter_key,
            allowed_user_ids=set(settings.allowed_user_ids),
            base_url=settings.base_url,
            model=settings.model,
            max_tokens=settings.max_tokens,
        )
        await bot.run()
