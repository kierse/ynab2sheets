"""Resolve an exact YNAB payee name to its stable YNAB ID."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ynab2sheets.config import AppConfig
from ynab2sheets.ynab import YnabApiError, YnabClient, load_access_token

Writer = Callable[[str], None]
ClientFactory = Callable[[str], YnabClient]


class PayeeIdError(ValueError):
    """A safe-to-display payee lookup or creation error."""


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register arguments for resolving an exact YNAB payee name."""
    parser.description = (
        "Resolve an exact active YNAB payee name and print its stable payee ID "
        "to standard output."
    )
    parser.add_argument(
        "--create",
        action="store_true",
        help="Create a missing payee, then print its new ID.",
    )
    parser.add_argument("name", help="Exact active YNAB payee name to resolve.")


def run(
    args: argparse.Namespace,
    writer: Writer = print,
    error_writer: Writer | None = None,
    client_factory: ClientFactory = YnabClient,
) -> int:
    """Print a payee ID, optionally creating a missing payee first."""
    write_error = error_writer or _write_error
    name = args.name
    try:
        _validate_payee_name(name)
        settings: AppConfig = args.settings
        client = client_factory(load_access_token(settings.ynab_access_token_path))
        payee_id = resolve_payee_id(
            client.fetch_payees(settings.ynab_budget_id), name
        )
        if payee_id is None:
            if not args.create:
                raise PayeeIdError(
                    f"No active non-transfer payee named {name!r} exists. "
                    "Rerun with --create to create it."
                )
            payee_id = _created_payee_id(
                client.create_payee(settings.ynab_budget_id, name), name
            )
    except (PayeeIdError, YnabApiError) as error:
        write_error(str(error))
        return 1
    writer(payee_id)
    return 0


def resolve_payee_id(payees: Sequence[Mapping[str, Any]], name: str) -> str | None:
    """Find the one active, non-transfer payee with an exact name."""
    matching_ids: list[str] = []
    for payee in payees:
        if payee.get("deleted") is True or payee.get("transfer_account_id") is not None:
            continue
        if payee.get("name") != name:
            continue
        payee_id = payee.get("id")
        if not isinstance(payee_id, str) or not payee_id:
            raise PayeeIdError(f"YNAB returned an invalid ID for payee {name!r}.")
        matching_ids.append(payee_id)
    if len(matching_ids) > 1:
        raise PayeeIdError(
            f"YNAB has multiple active non-transfer payees named {name!r}."
        )
    return matching_ids[0] if matching_ids else None


def _validate_payee_name(name: Any) -> None:
    """Reject blank or accidentally whitespace-padded payee names."""
    if not isinstance(name, str) or not name:
        raise PayeeIdError("Payee name must not be empty.")
    if name != name.strip():
        raise PayeeIdError("Payee name must not have leading or trailing whitespace.")


def _created_payee_id(payee: Mapping[str, Any], expected_name: str) -> str:
    """Validate the newly created payee before returning its ID."""
    if payee.get("name") != expected_name:
        raise PayeeIdError("YNAB created a payee with an unexpected name.")
    payee_id = payee.get("id")
    if not isinstance(payee_id, str) or not payee_id:
        raise PayeeIdError("YNAB created a payee without a valid ID.")
    return payee_id


def _write_error(message: str) -> None:
    """Keep error text out of stdout so command substitution remains safe."""
    print(message, file=sys.stderr)
