"""Command-line entry point for ynab2sheets."""

from __future__ import annotations

import argparse
import logging
from collections.abc import Callable
from pathlib import Path

from ynab2sheets.config import DEFAULT_CONFIG_PATH, ConfigError, load_config
from ynab2sheets import intake, rename_receipts, upload

CommandHandler = Callable[[argparse.Namespace], int]


def sync_not_implemented(_: argparse.Namespace) -> int:
    """Explain that the sync command has not been designed yet."""
    print(
        "The sync command is not implemented yet. "
        "It will be designed before any YNAB or Google Sheets changes are made."
    )
    return 2


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level parser and register all available operations."""
    parser = argparse.ArgumentParser(
        prog="ynab2sheets",
        description="Tools for maintaining a YNAB-backed rental ledger.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show progress information without revealing credentials or tokens.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="TOML configuration file (default: ~/.ynab2sheets/config.toml).",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    rename_parser = subcommands.add_parser(
        "rename", help="Preview or rename Drive receipts referenced by a ledger."
    )
    rename_receipts.add_arguments(rename_parser)
    rename_parser.set_defaults(handler=rename_receipts.run)

    intake_parser = subcommands.add_parser(
        "intake", help="Prepare receipt filenames in a Drive intake folder."
    )
    intake.add_arguments(intake_parser)
    intake_parser.set_defaults(handler=intake.run)

    upload_parser = subcommands.add_parser(
        "upload", help="Prepare and upload local receipts to a Drive intake folder."
    )
    upload.add_arguments(upload_parser)
    upload_parser.set_defaults(handler=upload.run)

    sync_parser = subcommands.add_parser(
        "sync", help="Sync YNAB data to a Google Sheet (not implemented yet)."
    )
    sync_parser.set_defaults(handler=sync_not_implemented)

    return parser


def main(arguments: list[str] | None = None) -> None:
    """Run one ynab2sheets subcommand."""
    args = build_parser().parse_args(arguments)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
    )
    handler: CommandHandler = args.handler
    if args.command == "sync":
        raise SystemExit(handler(args))
    try:
        args.settings = load_config(args.config)
        raise SystemExit(handler(args))
    except ConfigError as error:
        parser.error(str(error))
