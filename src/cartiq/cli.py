import argparse
import logging
import os
from pathlib import Path

from cartiq.cabys import DEFAULT_SOURCE_URL, CabysSourceError, check_cabys, load_cabys
from cartiq.catalog import WalmartCatalog
from cartiq.http import UrllibHttpSource
from cartiq.mailbox import FakeMailbox, Message
from cartiq.migrations import migrate
from cartiq.pipeline import ingest, match_products


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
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
    load = commands.add_parser("load-cabys", help="download and load the CABYS catalog")
    load.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    load.add_argument(
        "--source-url",
        default=os.environ.get("CABYS_SOURCE_URL", DEFAULT_SOURCE_URL),
        help="CABYS catalog xlsx URL (default: the BCCR 'Cabys 2025' file)",
    )
    check = commands.add_parser(
        "check-cabys", help="reload the CABYS catalog only if the source file changed"
    )
    check.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        required="DATABASE_URL" not in os.environ,
    )
    check.add_argument(
        "--source-url",
        default=os.environ.get("CABYS_SOURCE_URL", DEFAULT_SOURCE_URL),
        help="CABYS catalog xlsx URL (default: the BCCR 'Cabys 2025' file)",
    )
    args = parser.parse_args()

    migrate(args.database_url)
    if args.command == "ingest":
        mailbox = FakeMailbox([Message(args.message_id, args.xml.read_bytes())])
        ingest(args.database_url, mailbox, owner=args.owner)
    elif args.command == "match":
        match_products(args.database_url, {"vtex": WalmartCatalog()})
    elif args.command == "load-cabys":
        try:
            result = load_cabys(args.database_url, UrllibHttpSource(), args.source_url)
        except CabysSourceError as error:
            raise SystemExit(f"load-cabys failed: {error}") from error
        print(
            f"Loaded {result.codes} CABYS codes ({result.added} added, "
            f"{result.changed} changed, {result.retired} retired); "
            f"version {result.sha256[:12]}."
        )
    elif args.command == "check-cabys":
        result = check_cabys(args.database_url, UrllibHttpSource(), args.source_url)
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
