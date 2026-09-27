"""Preview or set one existing YNAB payee on selected transactions."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ynab2sheets.config import AppConfig
from ynab2sheets.ynab import YnabApiError, YnabClient, load_access_token

Writer = Callable[[str], None]
ClientFactory = Callable[[str], YnabClient]


class SetPayeeError(ValueError):
    """A safe-to-display payee update validation error."""


@dataclass(frozen=True)
class PayeeChange:
    """One validated parent transaction whose payee will change."""

    transaction_id: str
    current_payee_name: str
    is_split: bool
    selected_child_ids: tuple[str, ...]


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register arguments for a preview-first bulk payee update."""
    parser.description = (
        "Preview or set an existing YNAB payee on transactions. For a split, "
        "only its parent payee is changed. Input IDs come from Audit Source ID."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the validated payee changes to YNAB.",
    )
    parser.add_argument("payee_id", help="Existing active YNAB payee ID to apply.")
    parser.add_argument(
        "source_ids",
        nargs="+",
        metavar="SOURCE_ID",
        help="One or more IDs from Audit's YNAB Source ID column.",
    )


def run(
    args: argparse.Namespace,
    writer: Writer = print,
    error_writer: Writer | None = None,
    client_factory: ClientFactory = YnabClient,
) -> int:
    """Preview or apply a validated batch of YNAB payee changes."""
    write_error = error_writer or _write_error
    try:
        payee_id = _validated_identifier(args.payee_id, "Payee ID")
        source_ids = _validated_source_ids(args.source_ids)
        settings: AppConfig = args.settings
        client = client_factory(load_access_token(settings.ynab_access_token_path))
        target_payee_name = _active_payee_name(
            client.fetch_payees(settings.ynab_budget_id), payee_id
        )
        changes = _planned_changes(
            client.fetch_transactions(settings.ynab_budget_id),
            source_ids,
            payee_id,
        )
        if not changes:
            writer(
                f"No changes needed: every selected transaction already uses "
                f"{target_payee_name!r}."
            )
            return 0
        if not args.apply:
            _write_changes(changes, target_payee_name, "WOULD SET PAYEE", writer)
            writer(
                f"Preview only. Add --apply to update {len(changes)} "
                "transaction(s) in YNAB."
            )
            return 0
        updated_ids = client.update_transactions_payee(
            settings.ynab_budget_id,
            payee_id,
            tuple(change.transaction_id for change in changes),
        )
        _validate_updated_ids(updated_ids, changes)
    except (SetPayeeError, YnabApiError) as error:
        write_error(str(error))
        return 1
    _write_changes(changes, target_payee_name, "UPDATED PAYEE", writer)
    writer(f"Updated payee on {len(changes)} transaction(s) in YNAB.")
    return 0


def _validated_identifier(value: Any, label: str) -> str:
    """Reject blank or whitespace-padded external IDs."""
    if not isinstance(value, str) or not value:
        raise SetPayeeError(f"{label} must not be empty.")
    if value != value.strip():
        raise SetPayeeError(f"{label} must not have leading or trailing whitespace.")
    return value


def _validated_source_ids(values: Sequence[Any]) -> tuple[str, ...]:
    """Return distinct Audit source IDs, preserving the user's input order."""
    source_ids = tuple(
        _validated_identifier(value, "Source ID") for value in values
    )
    if len(set(source_ids)) != len(source_ids):
        raise SetPayeeError("Source IDs must not contain duplicates.")
    return source_ids


def _active_payee_name(payees: Sequence[Mapping[str, Any]], payee_id: str) -> str:
    """Return an active non-transfer payee name for a stable YNAB payee ID."""
    matches = [payee for payee in payees if payee.get("id") == payee_id]
    if len(matches) > 1:
        raise SetPayeeError(f"YNAB returned multiple payees with ID {payee_id!r}.")
    if not matches or matches[0].get("deleted") is True:
        raise SetPayeeError(
            f"No active non-transfer payee with ID {payee_id!r} exists."
        )
    payee = matches[0]
    if payee.get("transfer_account_id") is not None:
        raise SetPayeeError(
            f"Payee ID {payee_id!r} belongs to a transfer payee and cannot be used."
        )
    name = payee.get("name")
    if not isinstance(name, str) or not name:
        raise SetPayeeError(f"YNAB payee {payee_id!r} does not have a valid name.")
    return name


def _planned_changes(
    transactions: Sequence[Mapping[str, Any]],
    source_ids: Sequence[str],
    target_payee_id: str,
) -> tuple[PayeeChange, ...]:
    """Validate Audit source IDs and return one needed update per parent."""
    transactions_by_id, split_parent_by_child_id = _transaction_indexes(transactions)
    selected_sources_by_parent_id: dict[str, list[str]] = {}
    for source_id in source_ids:
        parent_transaction_id = split_parent_by_child_id.get(source_id)
        if parent_transaction_id is None:
            transaction = transactions_by_id.get(source_id)
            if transaction is None:
                raise SetPayeeError(f"Source ID {source_id!r} was not found in YNAB.")
            if _subtransactions(transaction, source_id):
                raise SetPayeeError(
                    f"{source_id}: identifies a split parent; use one of its "
                    "Audit Source IDs instead."
                )
            parent_transaction_id = source_id
        if parent_transaction_id not in transactions_by_id:
            raise SetPayeeError(
                f"Source ID {source_id!r} was not found in YNAB."
            )
        selected_sources_by_parent_id.setdefault(parent_transaction_id, []).append(
            source_id
        )

    changes: list[PayeeChange] = []
    for parent_transaction_id, selected_source_ids in selected_sources_by_parent_id.items():
        transaction = transactions_by_id[parent_transaction_id]
        if transaction.get("deleted") is True:
            raise SetPayeeError(f"{parent_transaction_id}: transaction is deleted.")
        if transaction.get("transfer_account_id") is not None:
            raise SetPayeeError(f"{parent_transaction_id}: transfers are not supported.")
        subtransactions = _subtransactions(transaction, parent_transaction_id)
        if transaction.get("payee_id") == target_payee_id:
            continue
        payee_name = transaction.get("payee_name")
        changes.append(
            PayeeChange(
                transaction_id=parent_transaction_id,
                current_payee_name=payee_name if isinstance(payee_name, str) else "",
                is_split=bool(subtransactions),
                selected_child_ids=tuple(
                    source_id
                    for source_id in selected_source_ids
                    if source_id != parent_transaction_id
                ),
            )
        )
    return tuple(changes)


def _transaction_indexes(
    transactions: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Mapping[str, Any]], dict[str, str]]:
    """Index parent and split-child IDs, rejecting malformed YNAB data."""
    transactions_by_id: dict[str, Mapping[str, Any]] = {}
    split_parent_by_child_id: dict[str, str] = {}
    for transaction in transactions:
        transaction_id = _response_identifier(transaction.get("id"), "transaction")
        if transaction_id in transactions_by_id:
            raise SetPayeeError(
                f"YNAB returned multiple transactions with ID {transaction_id!r}."
            )
        transactions_by_id[transaction_id] = transaction
        for subtransaction in _subtransactions(transaction, transaction_id):
            subtransaction_id = _response_identifier(
                subtransaction.get("id"), "split subtransaction"
            )
            if subtransaction_id in split_parent_by_child_id:
                raise SetPayeeError(
                    "YNAB returned multiple split subtransactions with ID "
                    f"{subtransaction_id!r}."
                )
            split_parent_by_child_id[subtransaction_id] = transaction_id
    return transactions_by_id, split_parent_by_child_id


def _subtransactions(
    transaction: Mapping[str, Any], transaction_id: str
) -> Sequence[Mapping[str, Any]]:
    """Return a transaction's valid split rows, treating null as no split."""
    value = transaction.get("subtransactions") or []
    if not isinstance(value, list) or not all(isinstance(item, Mapping) for item in value):
        raise SetPayeeError(
            f"YNAB transaction {transaction_id!r} has invalid subtransactions."
        )
    return value


def _response_identifier(value: Any, context: str) -> str:
    """Validate an ID supplied by YNAB rather than by the command user."""
    if not isinstance(value, str) or not value:
        raise SetPayeeError(f"YNAB returned a {context} without a valid ID.")
    return value


def _validate_updated_ids(
    updated_ids: Sequence[str], changes: Sequence[PayeeChange]
) -> None:
    """Require YNAB's batch response to confirm every requested update."""
    expected_ids = {change.transaction_id for change in changes}
    if len(updated_ids) != len(expected_ids) or set(updated_ids) != expected_ids:
        raise SetPayeeError("YNAB did not confirm every requested payee update.")


def _write_changes(
    changes: Sequence[PayeeChange],
    target_payee_name: str,
    verb: str,
    writer: Writer,
) -> None:
    """Write one safe, reviewable line for every planned or applied update."""
    for change in changes:
        current_payee = change.current_payee_name or "(no payee)"
        subject = f"{verb} {change.transaction_id}"
        if change.is_split:
            split_verb = verb.removesuffix(" PAYEE")
            subject = f"{split_verb} PARENT PAYEE {change.transaction_id}"
            detail = "split; child payees unchanged"
            if change.selected_child_ids:
                source_label = (
                    "split row"
                    if len(change.selected_child_ids) == 1
                    else "split rows"
                )
                detail += f"; selected via {source_label} " + ", ".join(
                    change.selected_child_ids
                )
            subject = f"{subject} ({detail})"
        writer(
            f"{subject}: {current_payee!r} -> "
            f"{target_payee_name!r}"
        )


def _write_error(message: str) -> None:
    """Keep error text out of stdout for predictable command output."""
    print(message, file=sys.stderr)
