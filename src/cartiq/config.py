"""Configuration: non-secret settings plus paths to secret files.

Config lives outside the repository, under ``~/.config/cartiq/`` by default
(``$CARTIQ_CONFIG_DIR`` or ``--config-dir`` override the directory). It holds
a ``config.toml`` with the owner identity, one Gmail label per Store, the
CABYS source URL, and the paths of the Gmail credentials and token files.
The ``[gmail]`` section is optional: commands that never read Gmail (match,
load-cabys, check-cabys, and the worker's non-ingest jobs) run without it.
Nothing in this module reads the secret files themselves.
"""

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from cartiq.cabys import DEFAULT_SOURCE_URL
from cartiq.embeddings import DEFAULT_MODEL as DEFAULT_EMBEDDING_MODEL
from cartiq.fallback import DEFAULT_LIMIT as DEFAULT_FALLBACK_LIMIT
from cartiq.fallback import DEFAULT_MATCHER_MODEL

CONFIG_DIR_ENV = "CARTIQ_CONFIG_DIR"
DEFAULT_SCOPES = ("https://www.googleapis.com/auth/gmail.modify",)
DEFAULT_LLM_BASE_URL = "https://openrouter.ai/api/v1"


@dataclass(frozen=True)
class GmailSettings:
    credentials_file: Path
    token_file: Path
    scopes: tuple[str, ...] = DEFAULT_SCOPES


@dataclass(frozen=True)
class EmbeddingSettings:
    """The ``[llm]`` endpoint and key file, reused for embeddings."""

    base_url: str
    key_file: Path
    model: str = DEFAULT_EMBEDDING_MODEL
    matcher_model: str = DEFAULT_MATCHER_MODEL


@dataclass(frozen=True)
class Config:
    owner: str
    store_labels: tuple[str, ...]
    gmail: GmailSettings | None
    cabys_source_url: str = DEFAULT_SOURCE_URL
    embeddings: EmbeddingSettings | None = None
    fallback_limit: int = DEFAULT_FALLBACK_LIMIT


@dataclass(frozen=True)
class MCPSettings:
    owner: str
    bearer_token_file: Path
    embeddings: EmbeddingSettings | None = None


@dataclass(frozen=True)
class BotSettings:
    owner: str
    allowed_user_ids: frozenset[int]
    telegram_token_file: Path
    openrouter_key_file: Path
    mcp_token_file: Path
    mcp_url: str
    base_url: str
    model: str
    fallback_model: str
    max_tokens: int


def config_dir(override: str | Path | None = None) -> Path:
    """Resolve the config directory: explicit override, then env, then XDG."""
    if override:
        return Path(os.fspath(override)).expanduser()
    from_env = os.environ.get(CONFIG_DIR_ENV)
    if from_env:
        return Path(from_env).expanduser()
    return Path.home() / ".config" / "cartiq"


def load_config(directory: str | Path) -> Config:
    """Parse ``config.toml`` in *directory*, or raise with a clear message."""
    directory = Path(os.fspath(directory)).expanduser()
    path = directory / "config.toml"
    if not path.is_file():
        raise FileNotFoundError(
            f"Config file not found: {path} (see the README for Gmail setup)"
        )
    with path.open("rb") as handle:
        raw = tomllib.load(handle)

    try:
        owner = str(raw["owner"]).strip()
        labels = raw.get("store_labels", [])
        if not isinstance(labels, list):
            raise TypeError("'store_labels' must be a list")
        store_labels = [str(label).strip() for label in labels]
    except KeyError as error:
        raise ValueError(f"{path}: missing required key {error}") from error
    except TypeError as error:
        raise ValueError(f"{path}: {error}") from error
    if not owner:
        raise ValueError(f"{path}: 'owner' must not be empty")
    gmail = _parse_gmail(raw, directory, path)
    if (gmail is not None and not store_labels) or not all(store_labels):
        raise ValueError(
            f"{path}: 'store_labels' must be a non-empty list of Gmail label names"
        )
    return Config(
        owner=owner,
        store_labels=tuple(store_labels),
        gmail=gmail,
        cabys_source_url=_parse_cabys_source_url(raw, path),
        embeddings=_parse_embeddings(raw, directory, path),
        fallback_limit=_parse_fallback_limit(raw, path),
    )


def _parse_embeddings(
    raw: dict, directory: Path, path: Path, *, worker: bool = True
) -> EmbeddingSettings:
    """Embedding settings from ``[llm]``: base_url, key_file, embedding_model.

    The worker also reads ``matcher_model``; the MCP service (*worker* False)
    ignores it, so a worker-only field can never stop the MCP service.
    """
    try:
        llm = dict(raw.get("llm", {}))
    except (TypeError, ValueError) as error:
        raise ValueError(f"{path}: 'llm' must be a table: {error}") from error
    values = (
        llm.get("base_url", DEFAULT_LLM_BASE_URL),
        llm.get("key_file", "openrouter.key"),
        llm.get("embedding_model", DEFAULT_EMBEDDING_MODEL),
        llm.get("matcher_model", DEFAULT_MATCHER_MODEL)
        if worker
        else DEFAULT_MATCHER_MODEL,
    )
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError(
            f"{path}: llm.base_url, llm.key_file, llm.embedding_model and"
            " llm.matcher_model must be non-empty strings"
        )
    base_url, key_file, model, matcher_model = (value.strip() for value in values)
    return EmbeddingSettings(
        base_url, _resolve(directory, key_file), model, matcher_model
    )


def _parse_fallback_limit(raw: dict, path: Path) -> int:
    """``[matcher] fallback_limit``: Invoice Lines per fallback run."""
    matcher = raw.get("matcher", {})
    limit = (
        matcher.get("fallback_limit", DEFAULT_FALLBACK_LIMIT)
        if isinstance(matcher, dict)
        else None
    )
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"{path}: matcher.fallback_limit must be a positive integer")
    return limit


def load_cabys_source_url(directory: str | Path) -> str:
    """Read CABYS settings independently of Gmail and owner settings."""
    path = Path(directory).expanduser() / "config.toml"
    with path.open("rb") as handle:
        return _parse_cabys_source_url(tomllib.load(handle), path)


def _parse_gmail(raw: dict, directory: Path, path: Path) -> GmailSettings | None:
    """Parse the optional ``[gmail]`` section; None when it is absent."""
    section = raw.get("gmail")
    if section is None:
        return None
    try:
        gmail = dict(section)
        credentials_file = str(gmail["credentials_file"])
        token_file = str(gmail["token_file"])
        scopes = tuple(str(scope) for scope in gmail.get("scopes", DEFAULT_SCOPES))
    except KeyError as error:
        raise ValueError(f"{path}: [gmail]: missing required key {error}") from error
    except (TypeError, ValueError) as error:
        raise ValueError(f"{path}: [gmail]: {error}") from error
    return GmailSettings(
        credentials_file=_resolve(directory, credentials_file),
        token_file=_resolve(directory, token_file),
        scopes=scopes or DEFAULT_SCOPES,
    )


def _parse_cabys_source_url(raw: dict, path: Path) -> str:
    try:
        section = dict(raw.get("cabys", {}))
    except (TypeError, ValueError) as error:
        raise ValueError(f"{path}: 'cabys' must be a table: {error}") from error
    url = str(section.get("source_url", DEFAULT_SOURCE_URL)).strip()
    if not url:
        raise ValueError(f"{path}: 'cabys.source_url' must not be empty")
    return url


def _resolve(directory: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else directory / path


def load_mcp_config(directory: str | Path) -> MCPSettings:
    """Load only the settings needed by the MCP service, without Gmail secrets."""
    directory = Path(directory).expanduser()
    path = directory / "config.toml"
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    try:
        owner = raw["owner"]
        token_file = raw["mcp"]["bearer_token_file"]
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner must be a non-empty string")
        if not isinstance(token_file, str) or not token_file.strip():
            raise ValueError("mcp.bearer_token_file must be a non-empty path")
    except (KeyError, TypeError) as error:
        raise ValueError(f"{path}: missing or invalid MCP setting: {error}") from error
    return MCPSettings(
        owner=owner.strip(),
        bearer_token_file=_resolve(directory, token_file),
        embeddings=_parse_embeddings(raw, directory, path, worker=False),
    )


def load_bot_config(directory: str | Path) -> BotSettings:
    directory = Path(directory).expanduser()
    with (directory / "config.toml").open("rb") as handle:
        raw = tomllib.load(handle)
    try:
        telegram = raw["telegram"]
        mcp = raw["mcp"]
        owner = raw["owner"]
        llm = raw.get("llm", {})
        allowed = telegram["allowed_user_ids"]
        if (
            not isinstance(allowed, list)
            or not allowed
            or any(type(i) is not int or i <= 0 for i in allowed)
        ):
            raise ValueError(
                "telegram.allowed_user_ids must be a non-empty list of positive integers"
            )
        token = telegram.get("token_file", "telegram-token")
        key = llm.get("key_file", "openrouter.key")
        mcp_token = mcp["bearer_token_file"]
        url = os.environ.get(
            "CARTIQ_MCP_URL", mcp.get("url", "http://127.0.0.1:8000/mcp")
        )
        base_url = llm.get("base_url", DEFAULT_LLM_BASE_URL)
        model = llm.get("model", "qwen/qwen3.8-27b")
        fallback_model = llm.get("fallback_model", "qwen/qwen3.8-max")
        max_tokens = llm.get("max_tokens", 1024)
        if any(
            not isinstance(value, str) or not value.strip()
            for value in (
                owner,
                token,
                key,
                mcp_token,
                url,
                base_url,
                model,
                fallback_model,
            )
        ):
            raise ValueError("bot paths, URLs and model must be non-empty strings")
        if type(max_tokens) is not int or max_tokens <= 0:
            raise ValueError("llm.max_tokens must be a positive integer")
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"missing or invalid bot setting: {error}") from error
    return BotSettings(
        owner.strip(),
        frozenset(allowed),
        _resolve(directory, token),
        _resolve(directory, key),
        _resolve(directory, mcp_token),
        url,
        base_url,
        model,
        fallback_model,
        max_tokens,
    )
