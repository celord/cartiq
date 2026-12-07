import pytest

from cartiq.cabys import DEFAULT_SOURCE_URL
from cartiq.config import config_dir, load_config, load_mcp_config

CONFIG_TOML = """\
owner = "dueno"
store_labels = ["facturas/walmart", "facturas/pricesmart"]

[gmail]
credentials_file = "credentials.json"
token_file = "token.json"
"""


def write_config(tmp_path, body=CONFIG_TOML):
    (tmp_path / "config.toml").write_text(body, encoding="utf-8")
    return tmp_path


def test_loads_owner_store_labels_and_gmail_secret_paths(tmp_path):
    write_config(tmp_path)

    config = load_config(tmp_path)

    assert config.owner == "dueno"
    assert config.store_labels == ("facturas/walmart", "facturas/pricesmart")
    # Relative secret paths resolve against the config directory.
    assert config.gmail.credentials_file == tmp_path / "credentials.json"
    assert config.gmail.token_file == tmp_path / "token.json"
    assert config.gmail.scopes == ("https://www.googleapis.com/auth/gmail.modify",)
    # The CABYS source URL falls back to the current BCCR file.
    assert config.cabys_source_url == DEFAULT_SOURCE_URL


def test_gmail_section_is_optional_for_commands_that_do_not_read_gmail(tmp_path):
    write_config(tmp_path, 'owner = "dueno"\nstore_labels = ["facturas/walmart"]\n')

    config = load_config(tmp_path)

    assert config.gmail is None
    assert config.owner == "dueno"


def test_reads_the_cabys_source_url(tmp_path):
    write_config(
        tmp_path,
        CONFIG_TOML + '\n[cabys]\nsource_url = "https://bccr.example.invalid/c.xlsx"\n',
    )

    config = load_config(tmp_path)

    assert config.cabys_source_url == "https://bccr.example.invalid/c.xlsx"


def test_keeps_absolute_secret_paths_and_custom_scopes(tmp_path):
    write_config(
        tmp_path,
        """\
owner = "dueno"
store_labels = ["facturas/walmart"]

[gmail]
credentials_file = "/etc/cartiq/credentials.json"
token_file = "/etc/cartiq/token.json"
scopes = ["https://www.googleapis.com/auth/gmail.readonly"]
""",
    )

    config = load_config(tmp_path)

    from pathlib import Path

    assert config.gmail.credentials_file == Path("/etc/cartiq/credentials.json")
    assert config.gmail.token_file == Path("/etc/cartiq/token.json")
    assert config.gmail.scopes == ("https://www.googleapis.com/auth/gmail.readonly",)


def test_missing_config_file_raises_with_a_pointer(tmp_path):
    with pytest.raises(FileNotFoundError, match="config.toml"):
        load_config(tmp_path)


@pytest.mark.parametrize(
    "body",
    [
        'store_labels = ["a"]\n[gmail]\ncredentials_file = "c"\ntoken_file = "t"\n',
        'owner = "dueno"\n[gmail]\ncredentials_file = "c"\ntoken_file = "t"\n',
        'owner = "dueno"\nstore_labels = []\n[gmail]\ncredentials_file = "c"\ntoken_file = "t"\n',
        'owner = "dueno"\nstore_labels = ["a"]\n[gmail]\ntoken_file = "t"\n',
        'owner = "dueno"\nstore_labels = ["a"]\n[cabys]\nsource_url = ""\n',
        'owner = "dueno"\nstore_labels = ["a"]\ncabys = "not-a-table"\n',
    ],
    ids=[
        "no-owner",
        "no-store-labels",
        "empty-store-labels",
        "no-credentials",
        "empty-cabys-source-url",
        "cabys-not-a-table",
    ],
)
def test_incomplete_config_raises_value_error(tmp_path, body):
    write_config(tmp_path, body)

    with pytest.raises(ValueError):
        load_config(tmp_path)


def test_config_dir_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("CARTIQ_CONFIG_DIR", str(tmp_path / "from-env"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    assert config_dir(str(tmp_path / "explicit")) == tmp_path / "explicit"

    monkeypatch.delenv("CARTIQ_CONFIG_DIR")
    assert config_dir() == tmp_path / "home" / ".config" / "cartiq"

    monkeypatch.setenv("CARTIQ_CONFIG_DIR", str(tmp_path / "from-env"))
    assert config_dir() == tmp_path / "from-env"


def test_mcp_config_reads_the_llm_key_file_for_semantic_search(tmp_path):
    (tmp_path / "config.toml").write_text(
        'owner = "me"\n[mcp]\nbearer_token_file = "mcp-token"\n'
        '[llm]\nkey_file = "secrets/openrouter.key"\n'
    )
    settings = load_mcp_config(tmp_path)
    assert settings.embeddings.key_file == tmp_path / "secrets/openrouter.key"
    assert settings.embeddings.model == "qwen/qwen3-embedding-8b"


def test_mcp_config_ignores_worker_only_llm_fields(tmp_path):
    (tmp_path / "config.toml").write_text(
        'owner = "me"\n[mcp]\nbearer_token_file = "mcp-token"\n'
        "[llm]\nmatcher_model = 5\n"
    )
    assert load_mcp_config(tmp_path).embeddings.key_file == tmp_path / "openrouter.key"
