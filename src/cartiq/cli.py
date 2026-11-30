import argparse
import os
from pathlib import Path

from cartiq.catalog import PriceSmartCatalog, WalmartCatalog
from cartiq.mailbox import FakeMailbox, Message
from cartiq.migrations import migrate
from cartiq.pipeline import ingest, match_products


def main() -> None:
    parser = argparse.ArgumentParser(prog="cartiq")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser(
        "ingest", help="ingest one XML using the in-memory mailbox"
    )
    command.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    command.add_argument("--owner", required=True)
    command.add_argument("--xml", type=Path, required=True)
    command.add_argument("--message-id", required=True)
    match = commands.add_parser("match", help="match unmatched invoice lines")
    match.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    args = parser.parse_args()

    migrate(args.database_url)
    if args.command == "ingest":
        mailbox = FakeMailbox([Message(args.message_id, args.xml.read_bytes())])
        ingest(args.database_url, mailbox, owner=args.owner)
    elif args.command == "match":
        match_products(
            args.database_url,
            {"vtex": WalmartCatalog(), "bloomreach": PriceSmartCatalog()},
        )
