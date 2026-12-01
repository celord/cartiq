"""Configuration: non-secret settings plus paths to secret files.

Config lives outside the repository, under ``~/.config/cartiq/`` by default
(``$CARTIQ_CONFIG_DIR`` or ``--config-dir`` override the directory). It holds
a ``config.toml`` with the owner identity, one Gmail label per Store, and the
paths of the Gmail credentials and token files. Nothing in this module reads
the secret files themselves.
"""

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG_DIR_ENV = "CARTIQ_CONFIG_DIR"
DEFAULT_SCOPES = ("https://www.googleapis.com/auth/gmail.modify",)


@dataclass(frozen=True)
class GmailSettings:
    credentials_file: Path
    token_file: Path
    scopes: tuple[str, ...] = DEFAULT_SCOPES


@dataclass(frozen=True)
class Config:
    owner: str
    store_labels: tuple[str, ...]
    gmail: GmailSettings


@dataclass(frozen=True)
class MCPSettings:
    owner: str
    bearer_token_file: Path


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
        store_labels = [str(label).strip() for label in raw["store_labels"]]
        gmail = dict(raw["gmail"])
        credentials_file = str(gmail["credentials_file"])
        token_file = str(gmail["token_file"])
        scopes = tuple(str(scope) for scope in gmail.get("scopes", DEFAULT_SCOPES))
    except KeyError as error:
        raise ValueError(f"{path}: missing required key {error}") from error
    except TypeError as error:
        raise ValueError(f"{path}: {error}") from error
    if not owner:
        raise ValueError(f"{path}: 'owner' must not be empty")
    if not store_labels or not all(store_labels):
        raise ValueError(
            f"{path}: 'store_labels' must be a non-empty list of Gmail label names"
        )
    return Config(
        owner=owner,
        store_labels=tuple(store_labels),
        gmail=GmailSettings(
            credentials_file=_resolve(directory, credentials_file),
            token_file=_resolve(directory, token_file),
            scopes=scopes or DEFAULT_SCOPES,
        ),
    )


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
        owner=owner.strip(), bearer_token_file=_resolve(directory, token_file)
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
        base_url = llm.get("base_url", "https://openrouter.ai/api/v1")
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
