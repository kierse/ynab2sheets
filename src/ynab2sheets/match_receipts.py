"""Report receipt files that unambiguously match transactions in the Audit tab."""

from __future__ import annotations

import argparse
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ynab2sheets.config import AppConfig
from ynab2sheets.intake import parse_receipt_filename
from ynab2sheets.rename_receipts import get_google_services, list_files_in_folder_tree
from ynab2sheets.sync import AUDIT_HEADERS, AUDIT_SHEET_NAME

Writer = Callable[[str], None]
ServiceFactory = Callable[[Path, Path], tuple[Any, Any]]
AuditReader = Callable[[Any, str, str], tuple["AuditEntry", ...]]
DriveFileLister = Callable[[Any, str], Mapping[str, str]]


@dataclass(frozen=True)
class AuditEntry:
    """The Audit fields needed to match one YNAB transaction entry to a receipt."""

    source_id: str
    parent_transaction_id: str
    transaction_date: date
    payee: str
    amount: Decimal


@dataclass(frozen=True)
class AuditTransaction:
    """One outgoing YNAB parent transaction, aggregated across its split rows."""

    parent_transaction_id: str
    transaction_date: date
    payee: str
    normalized_payee: str
    amount: Decimal


@dataclass(frozen=True)
class ReceiptFile:
    """One receipt whose standardized filename provides matching metadata."""

    file_id: str
    filename: str
    receipt_date: date
    payee: str
    normalized_payee: str
    amount: Decimal


@dataclass(frozen=True)
class ReceiptMatch:
    """One mutually unambiguous receipt-to-YNAB-parent match."""

    receipt: ReceiptFile
    transaction: AuditTransaction
    date_difference_days: int


@dataclass(frozen=True)
class ReceiptAmbiguity:
    """One receipt with one or more possible YNAB parent transactions."""

    receipt: ReceiptFile
    transactions: tuple[AuditTransaction, ...]


@dataclass(frozen=True)
class ReceiptMatchReport:
    """A read-only receipt matching result, including items needing review."""

    matches: tuple[ReceiptMatch, ...]
    ambiguous_receipts: tuple[ReceiptAmbiguity, ...]
    unmatched_receipts: tuple[ReceiptFile, ...]
    unmatched_transactions: tuple[AuditTransaction, ...]
    invalid_receipts: tuple[str, ...]
    invalid_transactions: tuple[str, ...]


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register arguments for the read-only receipt matching report."""
    parser.description = (
        "Read the current Audit tab and report receipt matches in one configured "
        "year folder. This command never changes Google Drive or Google Sheets."
    )
    parser.add_argument(
        "--year",
        required=True,
        type=int,
        help="Receipt-folder and Audit transaction year to reconcile.",
    )


def run(
    args: argparse.Namespace,
    writer: Writer = print,
    service_factory: ServiceFactory = get_google_services,
    audit_reader: AuditReader | None = None,
    drive_file_lister: DriveFileLister = list_files_in_folder_tree,
) -> int:
    """Print a read-only match report for one receipt year."""
    settings: AppConfig = args.settings
    receipt_folder_id = settings.receipt_folder_id(args.year)
    if receipt_folder_id is None:
        raise ValueError(
            f'Receipt folder ID is required; add receipts.year_folders."{args.year}" '
            "to the configuration file."
        )
    drive_service, sheets_service = service_factory(
        settings.credentials_path, settings.token_path
    )
    read_audit = audit_reader or read_audit_entries
    audit_entries = read_audit(
        sheets_service, settings.spreadsheet_id, AUDIT_SHEET_NAME
    )
    receipt_filenames = drive_file_lister(drive_service, receipt_folder_id)
    transactions, invalid_transactions = aggregate_audit_transactions(
        audit_entries, args.year
    )
    receipts, invalid_receipts = parse_receipt_files(receipt_filenames)
    report = match_receipts(
        receipts,
        transactions,
        settings.receipt_match_date_window_days,
        invalid_receipts,
        invalid_transactions,
    )
    write_report(writer, args.year, report)
    return 0


def read_audit_entries(
    service: Any, spreadsheet_id: str, sheet_name: str
) -> tuple[AuditEntry, ...]:
    """Read the columns required for receipt matching from a current Audit tab."""
    response = (
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=spreadsheet_id,
            range=f"'{sheet_name}'!A:S",
            majorDimension="ROWS",
            valueRenderOption="UNFORMATTED_VALUE",
        )
        .execute()
    )
    values = response.get("values", [])
    if not values:
        raise ValueError(
            "Audit is empty. Run 'ynab2sheets sync --apply' before matching receipts."
        )
    if values[0] != list(AUDIT_HEADERS):
        raise ValueError(
            f"{sheet_name!r} must begin with these headers: "
            f"{', '.join(AUDIT_HEADERS)}. Run 'ynab2sheets sync --apply' first."
        )

    indexes = {header: index for index, header in enumerate(AUDIT_HEADERS)}
    entries: list[AuditEntry] = []
    for row_number, row in enumerate(values[1:], start=2):
        if not isinstance(row, list):
            raise TypeError(f"{sheet_name!r} row {row_number} is not valid.")
        if not any(_row_text(row, index) for index in range(len(AUDIT_HEADERS))):
            continue
        source_id = _required_row_text(row, indexes["YNAB Source ID"], row_number)
        parent_id = _required_row_text(
            row, indexes["YNAB Parent Transaction ID"], row_number
        )
        transaction_date = _parse_audit_date(
            _required_row_text(row, indexes["Date"], row_number), row_number
        )
        amount = _parse_audit_amount(
            _required_row_text(row, indexes["Amount"], row_number), row_number
        )
        entries.append(
            AuditEntry(
                source_id=source_id,
                parent_transaction_id=parent_id,
                transaction_date=transaction_date,
                payee=_row_text(row, indexes["Payee"]),
                amount=amount,
            )
        )
    return tuple(entries)


def aggregate_audit_transactions(
    entries: Sequence[AuditEntry], year: int
) -> tuple[tuple[AuditTransaction, ...], tuple[str, ...]]:
    """Combine outgoing Audit rows into one candidate per YNAB parent transaction."""
    by_parent: dict[str, list[AuditEntry]] = defaultdict(list)
    for entry in entries:
        if entry.transaction_date.year == year:
            by_parent[entry.parent_transaction_id].append(entry)

    transactions: list[AuditTransaction] = []
    invalid: list[str] = []
    for parent_id, parent_entries in by_parent.items():
        total_amount = sum((entry.amount for entry in parent_entries), Decimal(0))
        if total_amount >= 0:
            continue
        dates = {entry.transaction_date for entry in parent_entries}
        if len(dates) != 1:
            invalid.append(f"{parent_id}: Audit rows have multiple transaction dates")
            continue
        payees = {
            _normalize_payee(entry.payee)
            for entry in parent_entries
            if _normalize_payee(entry.payee)
        }
        if len(payees) != 1:
            invalid.append(
                f"{parent_id}: Audit rows do not have one usable payee for matching"
            )
            continue
        first_payee = next(
            entry.payee for entry in parent_entries if _normalize_payee(entry.payee)
        )
        transactions.append(
            AuditTransaction(
                parent_transaction_id=parent_id,
                transaction_date=dates.pop(),
                payee=first_payee,
                normalized_payee=payees.pop(),
                amount=abs(total_amount),
            )
        )
    return (
        tuple(
            sorted(
                transactions,
                key=lambda item: (item.transaction_date, item.parent_transaction_id),
            )
        ),
        tuple(sorted(invalid)),
    )


def parse_receipt_files(
    filenames: Mapping[str, str],
) -> tuple[tuple[ReceiptFile, ...], tuple[str, ...]]:
    """Extract matchable date, payee, and amount metadata from receipt filenames."""
    receipts: list[ReceiptFile] = []
    invalid: list[str] = []
    for file_id, filename in filenames.items():
        parts = parse_receipt_filename(filename)
        normalized_payee = _normalize_payee(parts.payee)
        if not parts.receipt_date or not normalized_payee or not parts.cost:
            invalid.append(
                f"{filename!r}: filename needs a date, payee, and cost to match"
            )
            continue
        try:
            receipt_date = date.fromisoformat(parts.receipt_date)
            amount = Decimal(parts.cost)
        except (InvalidOperation, ValueError):
            invalid.append(f"{filename!r}: filename has invalid matching metadata")
            continue
        receipts.append(
            ReceiptFile(
                file_id=file_id,
                filename=filename,
                receipt_date=receipt_date,
                payee=parts.payee,
                normalized_payee=normalized_payee,
                amount=amount,
            )
        )
    return (
        tuple(sorted(receipts, key=lambda item: (item.receipt_date, item.filename))),
        tuple(sorted(invalid)),
    )


def match_receipts(
    receipts: Sequence[ReceiptFile],
    transactions: Sequence[AuditTransaction],
    date_window_days: int,
    invalid_receipts: Sequence[str] = (),
    invalid_transactions: Sequence[str] = (),
) -> ReceiptMatchReport:
    """Find only receipt and transaction pairs that are mutually unambiguous."""
    if date_window_days < 0:
        raise ValueError("Receipt match date window must not be negative.")
    transaction_matches: dict[str, list[AuditTransaction]] = {}
    receipt_matches: dict[str, list[ReceiptFile]] = defaultdict(list)
    for receipt in receipts:
        candidates = [
            transaction
            for transaction in transactions
            if transaction.amount == receipt.amount
            and transaction.normalized_payee == receipt.normalized_payee
            and abs((transaction.transaction_date - receipt.receipt_date).days)
            <= date_window_days
        ]
        transaction_matches[receipt.file_id] = candidates
        for transaction in candidates:
            receipt_matches[transaction.parent_transaction_id].append(receipt)

    matches: list[ReceiptMatch] = []
    ambiguous: list[ReceiptAmbiguity] = []
    unmatched_receipts: list[ReceiptFile] = []
    for receipt in receipts:
        candidates = transaction_matches[receipt.file_id]
        if not candidates:
            unmatched_receipts.append(receipt)
            continue
        if (
            len(candidates) == 1
            and len(receipt_matches[candidates[0].parent_transaction_id]) == 1
        ):
            transaction = candidates[0]
            matches.append(
                ReceiptMatch(
                    receipt=receipt,
                    transaction=transaction,
                    date_difference_days=abs(
                        (transaction.transaction_date - receipt.receipt_date).days
                    ),
                )
            )
            continue
        ambiguous.append(
            ReceiptAmbiguity(
                receipt=receipt,
                transactions=tuple(
                    sorted(candidates, key=lambda item: item.parent_transaction_id)
                ),
            )
        )

    unmatched_transactions = tuple(
        transaction
        for transaction in transactions
        if not receipt_matches[transaction.parent_transaction_id]
    )
    return ReceiptMatchReport(
        matches=tuple(sorted(matches, key=lambda item: item.receipt.filename)),
        ambiguous_receipts=tuple(
            sorted(ambiguous, key=lambda item: item.receipt.filename)
        ),
        unmatched_receipts=tuple(unmatched_receipts),
        unmatched_transactions=unmatched_transactions,
        invalid_receipts=tuple(invalid_receipts),
        invalid_transactions=tuple(invalid_transactions),
    )


def write_report(writer: Writer, year: int, report: ReceiptMatchReport) -> None:
    """Write a complete, deterministic read-only receipt matching report."""
    writer(f"Receipt matching report for {year}:")
    writer(f"Matched: {len(report.matches)}")
    writer(f"Ambiguous receipts: {len(report.ambiguous_receipts)}")
    writer(f"Unmatched receipts: {len(report.unmatched_receipts)}")
    writer(f"Unmatched Audit transactions: {len(report.unmatched_transactions)}")
    writer(f"Unusable receipt filenames: {len(report.invalid_receipts)}")
    writer(f"Unusable Audit transactions: {len(report.invalid_transactions)}")

    for match in report.matches:
        writer(
            f"MATCH: {match.receipt.filename} -> "
            f"{match.transaction.parent_transaction_id} "
            f"({_format_amount(match.transaction.amount)}, "
            f"{match.date_difference_days} day(s) apart)"
        )
    for receipt in report.unmatched_receipts:
        writer(f"UNMATCHED RECEIPT: {receipt.filename}")
    for ambiguity in report.ambiguous_receipts:
        candidate_ids = ", ".join(
            transaction.parent_transaction_id for transaction in ambiguity.transactions
        )
        writer(
            f"AMBIGUOUS RECEIPT: {ambiguity.receipt.filename} -> "
            f"possible YNAB parents: {candidate_ids}"
        )
    for transaction in report.unmatched_transactions:
        writer(
            f"UNMATCHED TRANSACTION: {transaction.parent_transaction_id} "
            f"{transaction.transaction_date.isoformat()} - {transaction.payee} - "
            f"{_format_amount(transaction.amount)}"
        )
    for reason in report.invalid_receipts:
        writer(f"UNUSABLE RECEIPT: {reason}")
    for reason in report.invalid_transactions:
        writer(f"UNUSABLE TRANSACTION: {reason}")


def _row_text(row: Sequence[Any], index: int) -> str:
    """Return one Sheet cell as text, accepting numeric values for testability."""
    if index >= len(row) or isinstance(row[index], bool):
        return ""
    value = row[index]
    return value if isinstance(value, str) else str(value)


def _required_row_text(row: Sequence[Any], index: int, row_number: int) -> str:
    """Return a non-empty required Audit cell with a row-specific error."""
    value = _row_text(row, index)
    if not value:
        raise ValueError(f"{AUDIT_SHEET_NAME!r} row {row_number} is missing a value.")
    return value


def _parse_audit_date(value: str, row_number: int) -> date:
    """Parse an ISO transaction date from the current Audit schema."""
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(
            f"{AUDIT_SHEET_NAME!r} row {row_number} has invalid date {value!r}."
        ) from error


def _parse_audit_amount(value: str, row_number: int) -> Decimal:
    """Parse a signed numeric amount from the current Audit schema."""
    try:
        return Decimal(value)
    except InvalidOperation as error:
        raise ValueError(
            f"{AUDIT_SHEET_NAME!r} row {row_number} has invalid amount {value!r}."
        ) from error


def _normalize_payee(value: str) -> str:
    """Normalize superficial payee punctuation, casing, and accents for matching."""
    normalized = unicodedata.normalize("NFKD", value).casefold()
    return "".join(character for character in normalized if character.isalnum())


def _format_amount(amount: Decimal) -> str:
    """Format a positive receipt comparison amount for a human report."""
    return f"${amount:,.2f}"
