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
    gmail: GmailSettings | None
    cabys_source_url: str = DEFAULT_SOURCE_URL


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
        gmail=_parse_gmail(raw, directory, path),
        cabys_source_url=_parse_cabys_source_url(raw, path),
    )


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
