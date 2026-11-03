"""Command-line entry point for ynab2sheets."""

from __future__ import annotations

import argparse
import logging
from collections.abc import Callable
from pathlib import Path

from ynab2sheets import (
    category_id,
    intake,
    match_receipts,
    payee_id,
    rename_receipts,
    set_payee,
    sync,
    upload,
)
from ynab2sheets.config import DEFAULT_CONFIG_PATH, ConfigError, load_config

CommandHandler = Callable[[argparse.Namespace], int]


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
        "intake", help="Rename and file receipts from a Drive intake folder."
    )
    intake.add_arguments(intake_parser)
    intake_parser.set_defaults(handler=intake.run)

    upload_parser = subcommands.add_parser(
        "upload", help="Prepare and upload local receipts to a selected Drive folder."
    )
    upload.add_arguments(upload_parser)
    upload_parser.set_defaults(handler=upload.run)

    sync_parser = subcommands.add_parser(
        "sync", help="Preview or rebuild the raw YNAB Audit tab."
    )
    sync.add_arguments(sync_parser)
    sync_parser.set_defaults(handler=sync.run)

    match_receipts_parser = subcommands.add_parser(
        "match-receipts",
        help="Report receipt files that unambiguously match Audit transactions.",
    )
    match_receipts.add_arguments(match_receipts_parser)
    match_receipts_parser.set_defaults(handler=match_receipts.run)

    payee_id_parser = subcommands.add_parser(
        "payee-id",
        help="Resolve an exact payee name and print its stable YNAB payee ID.",
    )
    payee_id.add_arguments(payee_id_parser)
    payee_id_parser.set_defaults(handler=payee_id.run)

    category_id_parser = subcommands.add_parser(
        "category-id",
        help="Resolve an exact category name and print its stable YNAB category ID.",
    )
    category_id.add_arguments(category_id_parser)
    category_id_parser.set_defaults(handler=category_id.run)

    set_payee_parser = subcommands.add_parser(
        "set-payee",
        help="Preview or set an existing payee on selected YNAB transactions.",
    )
    set_payee.add_arguments(set_payee_parser)
    set_payee_parser.set_defaults(handler=set_payee.run)

    return parser


def main(arguments: list[str] | None = None) -> None:
    """Run one ynab2sheets subcommand."""
    parser = build_parser()
    args = parser.parse_args(arguments)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
    )
    handler: CommandHandler = args.handler
    try:
        args.settings = load_config(args.config)
        raise SystemExit(handler(args))
    except ConfigError as error:
        parser.error(str(error))
