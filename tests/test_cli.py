"""CLI seam: `cartiq ingest` from Gmail config, and the single-XML dev mode."""

import sys
from pathlib import Path

import psycopg
import pytest
from fake_gmail import FakeEmail, make_service

from cartiq.cli import main

FIXTURE = Path(__file__).parent / "fixtures" / "walmart-factura.xml"

CONFIG_TOML = """\
owner = "dueno"
store_labels = ["facturas/walmart"]

[gmail]
credentials_file = "credentials.json"
token_file = "token.json"
"""


def write_config(tmp_path) -> Path:
    (tmp_path / "config.toml").write_text(CONFIG_TOML, encoding="utf-8")
    return tmp_path


def gmail_service():
    return make_service(
        [
            FakeEmail(
                "msg-cli",
                ["Label_walmart"],
                [("factura.xml", FIXTURE.read_bytes())],
            )
        ]
    )


def run_cli(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["cartiq", "ingest", *argv])
    main()


def test_cli_ingests_from_gmail_using_config_dir(db, tmp_path, monkeypatch):
    write_config(tmp_path)
    service = gmail_service()
    captured = {}

    def fake_build(settings):
        captured["settings"] = settings
        return service

    monkeypatch.setattr("cartiq.cli.build_gmail_service", fake_build)

    run_cli(monkeypatch, "--database-url", db, "--config-dir", str(tmp_path))

    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT owner, gmail_message_id, gmail_link FROM invoice"
        ).fetchall() == [
            ("dueno", "msg-cli", "https://mail.google.com/mail/u/0/#all/msg-cli")
        ]
    assert service.emails["msg-cli"].label_ids == ["Label_walmart", "Label_processed"]
    # Secret paths come from the config directory, resolved but never read.
    assert captured["settings"].credentials_file == tmp_path / "credentials.json"
    assert captured["settings"].token_file == tmp_path / "token.json"


def test_cli_reads_config_dir_from_the_environment(db, tmp_path, monkeypatch):
    write_config(tmp_path)
    service = gmail_service()
    monkeypatch.setattr("cartiq.cli.build_gmail_service", lambda settings: service)
    monkeypatch.setenv("CARTIQ_CONFIG_DIR", str(tmp_path))

    run_cli(monkeypatch, "--database-url", db)

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT owner FROM invoice").fetchall() == [("dueno",)]


def test_cli_owner_flag_overrides_the_config(db, tmp_path, monkeypatch):
    write_config(tmp_path)
    service = gmail_service()
    monkeypatch.setattr("cartiq.cli.build_gmail_service", lambda settings: service)

    run_cli(
        monkeypatch,
        "--database-url",
        db,
        "--config-dir",
        str(tmp_path),
        "--owner",
        "otro",
    )

    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT owner FROM invoice").fetchall() == [("otro",)]


def test_cli_dev_mode_still_ingests_a_single_xml(db, tmp_path, monkeypatch):
    xml_file = tmp_path / "invoice.xml"
    xml_file.write_bytes(FIXTURE.read_bytes())

    run_cli(
        monkeypatch,
        "--database-url",
        db,
        "--owner",
        "dueno",
        "--xml",
        str(xml_file),
        "--message-id",
        "dev-1",
    )

    with psycopg.connect(db) as conn:
        assert conn.execute(
            "SELECT owner, gmail_message_id FROM invoice"
        ).fetchall() == [("dueno", "dev-1")]


def test_cli_dev_mode_requires_owner_and_message_id(db, tmp_path, monkeypatch):
    xml_file = tmp_path / "invoice.xml"
    xml_file.write_bytes(FIXTURE.read_bytes())

    with pytest.raises(SystemExit):  # --message-id missing
        run_cli(
            monkeypatch,
            "--database-url",
            db,
            "--owner",
            "dueno",
            "--xml",
            str(xml_file),
        )
    with pytest.raises(SystemExit):  # --owner missing
        run_cli(
            monkeypatch,
            "--database-url",
            db,
            "--xml",
            str(xml_file),
            "--message-id",
            "dev-1",
        )
    with pytest.raises(SystemExit):  # --message-id without --xml
        run_cli(
            monkeypatch, "--database-url", db, "--owner", "dueno", "--message-id", "x"
        )


def test_cli_reports_a_missing_config_file(db, tmp_path, monkeypatch):
    with pytest.raises(SystemExit):
        run_cli(monkeypatch, "--database-url", db, "--config-dir", str(tmp_path))


def test_cli_ingest_reports_a_missing_gmail_section(db, tmp_path, monkeypatch, capsys):
    (tmp_path / "config.toml").write_text(
        'owner = "dueno"\nstore_labels = ["facturas/walmart"]\n', encoding="utf-8"
    )

    with pytest.raises(SystemExit):
        run_cli(monkeypatch, "--database-url", db, "--config-dir", str(tmp_path))

    assert "[gmail]" in capsys.readouterr().err
