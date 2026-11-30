import argparse
import os
from pathlib import Path

from cartiq.catalog import PriceSmartCatalog, WalmartCatalog
from cartiq.config import config_dir, load_config
from cartiq.gmail import GmailMailbox, build_gmail_service
from cartiq.mailbox import FakeMailbox, Message
from cartiq.migrations import migrate
from cartiq.pipeline import ingest, match_products


def main() -> None:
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
        help="directory holding config.toml and the Gmail secret files "
        "(default: $CARTIQ_CONFIG_DIR or ~/.config/cartiq)",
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
    args = parser.parse_args()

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
