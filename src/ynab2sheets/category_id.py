"""Resolve an exact YNAB category name to its stable YNAB ID."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping

from ynab2sheets.config import AppConfig
from ynab2sheets.ynab import CategoryInfo, YnabApiError, YnabClient, load_access_token

Writer = Callable[[str], None]
ClientFactory = Callable[[str], YnabClient]


class CategoryIdError(ValueError):
    """A safe-to-display category lookup error."""


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register arguments for resolving an exact YNAB category name."""
    parser.description = (
        "Resolve an exact YNAB category name and print its stable category ID "
        "to standard output."
    )
    parser.add_argument(
        "--group",
        help="Exact category group name, required only when the category name is ambiguous.",
    )
    parser.add_argument("name", help="Exact YNAB category name to resolve.")


def run(
    args: argparse.Namespace,
    writer: Writer = print,
    error_writer: Writer | None = None,
    client_factory: ClientFactory = YnabClient,
) -> int:
    """Print the stable ID for one exact YNAB category."""
    write_error = error_writer or _write_error
    try:
        _validate_text(args.name, "Category name")
        if args.group is not None:
            _validate_text(args.group, "Category group name")
        settings: AppConfig = args.settings
        client = client_factory(load_access_token(settings.ynab_access_token_path))
        category_id = resolve_category_id(
            client.fetch_categories(settings.ynab_budget_id), args.name, args.group
        )
        if category_id is None:
            group_description = f" in group {args.group!r}" if args.group else ""
            raise CategoryIdError(
                f"No YNAB category named {args.name!r}{group_description} exists."
            )
    except (CategoryIdError, YnabApiError) as error:
        write_error(str(error))
        return 1
    writer(category_id)
    return 0


def resolve_category_id(
    categories: Mapping[str, CategoryInfo], name: str, group: str | None = None
) -> str | None:
    """Find one exact category name, optionally constrained to an exact group."""
    matches = [
        category
        for category in categories.values()
        if category.category_name == name
        and (group is None or category.group_name == group)
    ]
    if len(matches) > 1:
        if group is None:
            groups = ", ".join(sorted({category.group_name for category in matches}))
            raise CategoryIdError(
                f"YNAB has multiple categories named {name!r} in: {groups}. "
                "Rerun with --group to choose one."
            )
        raise CategoryIdError(
            f"YNAB has multiple categories named {name!r} in group {group!r}."
        )
    return matches[0].category_id if matches else None


def _validate_text(value: object, label: str) -> None:
    """Reject blank or accidentally whitespace-padded command inputs."""
    if not isinstance(value, str) or not value:
        raise CategoryIdError(f"{label} must not be empty.")
    if value != value.strip():
        raise CategoryIdError(
            f"{label} must not have leading or trailing whitespace."
        )


def _write_error(message: str) -> None:
    """Keep error text out of stdout so command substitution remains safe."""
    print(message, file=sys.stderr)
