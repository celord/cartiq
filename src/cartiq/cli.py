import argparse
import logging
import os
from pathlib import Path

from cartiq.cabys import DEFAULT_SOURCE_URL, CabysSourceError, check_cabys, load_cabys
from cartiq.catalog import PriceSmartCatalog, WalmartCatalog
from cartiq.config import (
    config_dir,
    load_bot_config,
    load_cabys_source_url,
    load_config,
    load_mcp_config,
)
from cartiq.embeddings import (
    EmbeddingError,
    OpenRouterEmbeddings,
    embed_catalog_products,
)
from cartiq.gmail import GmailMailbox, build_gmail_service
from cartiq.grouping import group_catalog_products
from cartiq.http import UrllibHttpSource
from cartiq.mailbox import FakeMailbox, Message
from cartiq.migrations import migrate
from cartiq.pipeline import ingest, match_products
from cartiq.worker import run_worker

CONFIG_DIR_HELP = (
    "directory holding config.toml and the Gmail secret files "
    "(default: $CARTIQ_CONFIG_DIR or ~/.config/cartiq)"
)
SOURCE_URL_HELP = (
    "CABYS catalog xlsx URL (default: $CABYS_SOURCE_URL, then "
    "'cabys.source_url' in config.toml, then the BCCR 'Cabys 2025' file)"
)


def resolve_source_url(args, parser) -> str:
    """CABYS URL precedence: --source-url, then env, then config, then default."""
    if args.source_url:
        return args.source_url
    from_env = os.environ.get("CABYS_SOURCE_URL")
    if from_env:
        return from_env
    try:
        return load_cabys_source_url(config_dir(args.config_dir))
    except FileNotFoundError:
        return DEFAULT_SOURCE_URL
    except ValueError as error:
        parser.error(str(error))


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    parser = argparse.ArgumentParser(prog="cartiq")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser(
        "ingest",
        help="ingest Invoices from Gmail, or one local XML for development",
    )
    command.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    command.add_argument(
        "--owner",
        help="Invoice owner (default: 'owner' in the config file)",
    )
    command.add_argument(
        "--config-dir",
        help=CONFIG_DIR_HELP,
    )
    command.add_argument(
        "--xml",
        type=Path,
        help="development mode: ingest this XML file instead of reading Gmail",
    )
    command.add_argument(
        "--message-id",
        help="development mode: fake Gmail message id for --xml",
    )
    match = commands.add_parser("match", help="match unmatched invoice lines")
    match.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    embed = commands.add_parser(
        "embed", help="embed Catalog Products that have no embedding yet"
    )
    embed.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    embed.add_argument("--config-dir", help=CONFIG_DIR_HELP)
    group = commands.add_parser(
        "group", help="group Catalog Products across Stores into Canonical Products"
    )
    group.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    load = commands.add_parser("load-cabys", help="download and load the CABYS catalog")
    load.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    load.add_argument("--config-dir", help=CONFIG_DIR_HELP)
    load.add_argument("--source-url", default=None, help=SOURCE_URL_HELP)
    check = commands.add_parser(
        "check-cabys", help="reload the CABYS catalog only if the source file changed"
    )
    check.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    check.add_argument("--config-dir", help=CONFIG_DIR_HELP)
    check.add_argument("--source-url", default=None, help=SOURCE_URL_HELP)
    worker = commands.add_parser(
        "worker",
        help="run the scheduler: ingest and match every 30 min, weekly retry, "
        "monthly CABYS check",
    )
    worker.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    worker.add_argument("--config-dir", help=CONFIG_DIR_HELP)
    mcp = commands.add_parser("mcp", help="serve the read-only MCP endpoint")
    mcp.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    mcp.add_argument("--config-dir", help="directory holding config.toml and MCP token")
    mcp.add_argument("--host", default="127.0.0.1")
    mcp.add_argument("--port", type=int, default=8000)
    bot = commands.add_parser("bot", help="run the Telegram long-polling bot")
    bot.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    bot.add_argument(
        "--config-dir", help="directory holding config.toml and secret files"
    )
    args = parser.parse_args()

    if args.command == "bot":
        import asyncio

        from cartiq.bot import run_bot

        try:
            settings = load_bot_config(config_dir(args.config_dir))
            secrets = [
                path.read_text(encoding="utf-8").strip()
                for path in (
                    settings.telegram_token_file,
                    settings.openrouter_key_file,
                    settings.mcp_token_file,
                )
            ]
            if not all(secrets):
                raise ValueError("bot secret files must not be empty")
        except (OSError, ValueError) as error:
            parser.error(str(error))
        # httpx logs URLs at INFO, including the Telegram bot token.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        asyncio.run(run_bot(settings, args.database_url, *secrets))
        return

    if args.command == "mcp":
        import uvicorn

        from cartiq.embeddings import embedding_client
        from cartiq.mcp import create_app

        try:
            settings = load_mcp_config(config_dir(args.config_dir))
            token = settings.bearer_token_file.read_text(encoding="utf-8").strip()
            embedder = embedding_client(
                settings.embeddings,
                "the MCP semantic_search tool is disabled; add it to enable it",
            )
            app = create_app(
                args.database_url,
                owner=settings.owner,
                bearer_token=token,
                embedder=embedder,
            )
        except (OSError, ValueError) as error:
            parser.error(str(error))
        uvicorn.run(app, host=args.host, port=args.port)
        return

    migrate(args.database_url)
    if args.command == "ingest":
        if args.xml is not None or args.message_id is not None:
            if args.xml is None or args.message_id is None:
                parser.error("--xml and --message-id are used together")
            if args.owner is None:
                parser.error("--owner is required with --xml")
            mailbox = FakeMailbox([Message(args.message_id, args.xml.read_bytes())])
            owner = args.owner
        else:
            try:
                config = load_config(config_dir(args.config_dir))
            except (FileNotFoundError, ValueError) as error:
                parser.error(str(error))
            if config.gmail is None:
                parser.error(
                    f"{config_dir(args.config_dir) / 'config.toml'}: no [gmail]"
                    " section; add the Gmail settings to ingest from Gmail"
                    " (see the README)"
                )
            owner = args.owner or config.owner
            mailbox = GmailMailbox(
                build_gmail_service(config.gmail), store_labels=config.store_labels
            )
        ingest(args.database_url, mailbox, owner=owner)
    elif args.command == "match":
        match_products(
            args.database_url,
            {"vtex": WalmartCatalog(), "bloomreach": PriceSmartCatalog()},
        )
    elif args.command == "embed":
        try:
            settings = load_config(config_dir(args.config_dir)).embeddings
            key = settings.key_file.read_text(encoding="utf-8").strip()
        except (OSError, ValueError) as error:
            parser.error(str(error))
        client = OpenRouterEmbeddings(settings.base_url, key, model=settings.model)
        try:
            count = embed_catalog_products(args.database_url, client)
        except EmbeddingError as error:
            raise SystemExit(f"embed failed: {error}") from error
        print(f"Embedded {count} Catalog Products.")
    elif args.command == "group":
        count = group_catalog_products(args.database_url)
        print(f"Grouped {count} Catalog Products into Canonical Products.")
    elif args.command == "load-cabys":
        source_url = resolve_source_url(args, parser)
        try:
            result = load_cabys(args.database_url, UrllibHttpSource(), source_url)
        except CabysSourceError as error:
            raise SystemExit(f"load-cabys failed: {error}") from error
        print(
            f"Loaded {result.codes} CABYS codes ({result.added} added, "
            f"{result.changed} changed, {result.retired} retired); "
            f"version {result.sha256[:12]}."
        )
    elif args.command == "check-cabys":
        source_url = resolve_source_url(args, parser)
        result = check_cabys(args.database_url, UrllibHttpSource(), source_url)
        if result.problem is not None:
            raise SystemExit(f"check-cabys failed: {result.problem}")
        if result.load is None:
            print("CABYS catalog unchanged.")
        else:
            print(
                f"CABYS catalog reloaded: {result.load.codes} codes "
                f"({result.load.added} added, {result.load.changed} changed, "
                f"{result.load.retired} retired)."
            )
    elif args.command == "worker":
        try:
            config = load_config(config_dir(args.config_dir))
        except (FileNotFoundError, ValueError) as error:
            parser.error(str(error))
        run_worker(args.database_url, config)
