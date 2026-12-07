"""Telegram Q&A, using an OpenAI-compatible LLM and an MCP client.

Conversation memory (``chat_turn``) lives in Postgres; questions are
answered through the LLM tool loop against the MCP server.
"""

import asyncio
import html
import json
import logging
import re
from datetime import datetime

import httpx
import psycopg
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from cartiq.config import BotSettings
from cartiq.timezone import COSTA_RICA

TOOL_MARKUP = re.compile(r"<tool_call>|<function=")
logger = logging.getLogger(__name__)
ERROR_MESSAGE = "No pude consultar tus compras ahora, intenta de nuevo."
HELP_MESSAGE = (
    "Pregúntame sobre tus compras. Por ejemplo:\n"
    "• ¿Cuándo compré arroz?\n• ¿Cuánto gasté este mes?\n"
    "/nuevo inicia una conversación nueva. /estado muestra el estado del sistema."
)

# Turns older than this are dropped from memory and pruned from the table.
TURN_CUTOFF = "now() - interval '24 hours'"
MEMORY_TURNS = 10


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


class ChatMemory:
    """The last ~10 turns per chat, kept in Postgres for 24 hours."""

    def __init__(self, database_url: str):
        self.database_url = database_url

    def history(self, chat_id: int) -> list[dict[str, str]]:
        """Recent turns for one chat, oldest first, as LLM messages."""
        with psycopg.connect(self.database_url) as conn:
            rows = conn.execute(
                f"""SELECT role, content FROM chat_turn
                    WHERE chat_id = %s AND created_at > {TURN_CUTOFF}
                    ORDER BY id DESC LIMIT %s""",
                (chat_id, MEMORY_TURNS),
            ).fetchall()
        return [{"role": role, "content": content} for role, content in reversed(rows)]

    def append_exchange(self, chat_id: int, question: str, answer: str) -> None:
        """Atomically remember an exchange and prune expired and excess turns."""
        with psycopg.connect(self.database_url) as conn:
            conn.execute(
                """INSERT INTO chat_turn (chat_id, role, content, created_at)
                   VALUES (%s, 'user', %s, now()), (%s, 'assistant', %s, now())""",
                (chat_id, question, chat_id, answer),
            )
            conn.execute(
                f"""DELETE FROM chat_turn WHERE chat_id = %s AND
                    (created_at <= {TURN_CUTOFF} OR id NOT IN
                     (SELECT id FROM chat_turn WHERE chat_id = %s
                      AND created_at > {TURN_CUTOFF} ORDER BY id DESC LIMIT %s))""",
                (chat_id, chat_id, MEMORY_TURNS),
            )

    def clear(self, chat_id: int) -> None:
        with psycopg.connect(self.database_url) as conn:
            conn.execute("DELETE FROM chat_turn WHERE chat_id = %s", (chat_id,))


class Bot:
    def __init__(
        self,
        mcp: ClientSession,
        llm_http: httpx.AsyncClient,
        telegram_http: httpx.AsyncClient,
        *,
        database_url: str,
        owner: str,
        telegram_token: str,
        openrouter_key: str,
        allowed_user_ids: set[int],
        base_url: str = "https://openrouter.ai/api/v1",
        model: str = "qwen/qwen3.8-27b",
        fallback_model: str = "qwen/qwen3.8-max",
        max_tokens: int = 1024,
    ):
        self.mcp = mcp
        self.llm_http = llm_http
        self.telegram_http = telegram_http
        self.telegram_url = f"https://api.telegram.org/bot{telegram_token}"
        self.database_url = database_url
        self.owner = owner
        self.memory = ChatMemory(database_url)
        self.openrouter_key = openrouter_key
        self.allowed_user_ids = allowed_user_ids
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.fallback_model = fallback_model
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

    async def answer(self, chat_id: int, text: str) -> str:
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
        today = datetime.now(COSTA_RICA).date()
        messages = [
            {
                "role": "system",
                "content": f"Hoy es {today}. Responde brevemente en el idioma del usuario, usando ₡ para montos y listas con viñetas en lugar de tablas. Consulta las herramientas para responder sobre compras: usa semantic_search para categorías o descripciones (p. ej. lácteos, limpieza) y search_purchases con palabras clave en español para productos concretos.",
            },
            *self.memory.history(chat_id),
            {"role": "user", "content": text},
        ]
        active_model = self.model
        for round_number in range(6):
            body = {
                "model": self.model,
                "max_tokens": self.max_tokens,
                "messages": messages,
                "tools": definitions,
            }
            if round_number == 5:
                body["tool_choice"] = "none"
            message, active_model = await self.complete(body, active_model)
            calls = message.get("tool_calls") or []
            if not calls:
                content = message.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise ValueError("empty LLM response")
                self.memory.append_exchange(chat_id, text, content)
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

    async def complete(self, body: dict, active_model: str) -> tuple[dict, str]:
        models = [active_model, active_model]
        if active_model != self.fallback_model:
            models.append(self.fallback_model)
        for attempt, model in enumerate(models):
            try:
                response = await self.llm_http.post(
                    f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.openrouter_key}"},
                    json={**body, "model": model},
                )
                response.raise_for_status()
                message = response.json()["choices"][0]["message"]
                content = message.get("content")
                if not message.get("tool_calls") and (
                    not isinstance(content, str) or not content.strip()
                ):
                    raise ValueError("empty LLM response")
                if not message.get("tool_calls") and TOOL_MARKUP.search(content):
                    # The provider failed to parse a tool call the model wrote
                    # as text; retry rather than send the markup to the user.
                    raise ValueError("tool call returned as text")
                return message, model
            except Exception as error:
                status = (
                    error.response.status_code
                    if isinstance(error, httpx.HTTPStatusError)
                    else None
                )
                logger.warning(
                    "LLM attempt %s failed: %s, HTTP status %s",
                    attempt + 1,
                    type(error).__name__,
                    status,
                )
                if attempt == len(models) - 1:
                    raise
        raise AssertionError("unreachable")

    def status(self) -> str:
        with psycopg.connect(self.database_url) as conn:
            run = conn.execute(
                "SELECT started_at, finished_at, processed_count, error_count FROM ingestion_run ORDER BY started_at DESC, id DESC LIMIT 1"
            ).fetchone()
            invoices = conn.execute(
                "SELECT count(*) FROM invoice WHERE owner = %s", (self.owner,)
            ).fetchone()[0]
            unmatched = conn.execute(
                """SELECT count(*) FROM invoice_line l JOIN invoice i ON i.id = l.invoice_id
                   JOIN store s ON s.id = i.store_id
                   LEFT JOIN product_match m ON m.invoice_id = l.invoice_id AND m.line_number = l.line_number
                   WHERE i.owner = %s AND s.catalog_adapter IS NOT NULL AND m.invoice_id IS NULL""",
                (self.owner,),
            ).fetchone()[0]
            health = conn.execute(
                "SELECT ok, problem FROM cabys_health WHERE id = 1"
            ).fetchone()
        run_text = (
            f"{run[0].astimezone(COSTA_RICA):%Y-%m-%d %H:%M} (procesadas: {run[2]}, errores: {run[3]})"
            if run
            else "sin ejecuciones"
        )
        health_text = (
            "sin comprobar"
            if health is None
            else (
                "correcto" if health[0] else f"problema: {health[1] or 'desconocido'}"
            )
        )
        return f"Última ingesta: {run_text}\nFacturas: {invoices}\nLíneas sin match: {unmatched}\nCABYS: {health_text}"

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
        chat_id = chat["id"]
        try:
            if text.lstrip().startswith("/"):
                command = text.strip().split()[0].split("@")[0].lower()
                if command == "/start":
                    answer = HELP_MESSAGE
                elif command == "/nuevo":
                    self.memory.clear(chat_id)
                    answer = "Conversación nueva iniciada."
                elif command == "/estado":
                    answer = self.status()
                else:
                    return
                for chunk in split_html(telegram_html(answer)):
                    await self.telegram(
                        "sendMessage",
                        {"chat_id": chat_id, "text": chunk, "parse_mode": "HTML"},
                    )
                return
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
                answer = await self.answer(chat_id, text)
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
    settings: BotSettings,
    database_url: str,
    telegram_token: str,
    openrouter_key: str,
    mcp_token: str,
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
            database_url=database_url,
            owner=settings.owner,
            telegram_token=telegram_token,
            openrouter_key=openrouter_key,
            allowed_user_ids=set(settings.allowed_user_ids),
            base_url=settings.base_url,
            model=settings.model,
            fallback_model=settings.fallback_model,
            max_tokens=settings.max_tokens,
        )
        await bot.run()
