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
from ynab2sheets.rename_receipts import (
    get_google_services,
    list_files_in_folder_tree,
    parse_drive_file_id,
)
from ynab2sheets.sync import (
    AUDIT_HEADERS,
    AUDIT_SHEET_NAME,
    IGNORED_RECEIPT_STATUS,
    NO_RECEIPT_STATUS,
    RECEIPT_ASSOCIATIONS_SHEET_NAME,
    ReceiptAssociation,
    ignored_receipt_association_source_ids,
    read_receipt_associations_sheet,
)
from ynab2sheets.ynab import YnabClient, load_access_token

Writer = Callable[[str], None]
ServiceFactory = Callable[[Path, Path], tuple[Any, Any]]
AuditReader = Callable[[Any, str, str], tuple["AuditEntry", ...]]
ReceiptAssociationReader = Callable[[Any, str, str], Sequence[ReceiptAssociation]]
DriveFileLister = Callable[[Any, str], Mapping[str, str]]
YnabTransactionReader = Callable[[AppConfig], Sequence[Mapping[str, Any]]]


@dataclass(frozen=True)
class AuditEntry:
    """The Audit fields needed to match one YNAB transaction entry to a receipt."""

    source_id: str
    parent_transaction_id: str
    transaction_date: date
    payee: str
    amount: Decimal
    is_split: bool
    parent_payee: str
    parent_amount: Decimal | None


@dataclass(frozen=True)
class AuditTransaction:
    """One source-row or whole-split candidate for receipt matching."""

    parent_transaction_id: str
    source_ids: tuple[str, ...]
    transaction_date: date
    payee: str
    normalized_payee: str
    amount: Decimal
    is_parent_candidate: bool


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
    """One mutually unambiguous receipt-to-Audit-candidate match."""

    receipt: ReceiptFile
    transaction: AuditTransaction
    date_difference_days: int


@dataclass(frozen=True)
class OverriddenReceiptMatch:
    """One automatic match that a source's manual resolution suppresses."""

    source_id: str
    match: ReceiptMatch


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
    manually_associated_source_ids: tuple[str, ...]
    manually_associated_receipt_file_ids: tuple[str, ...]
    ignored_receipt_association_source_ids: tuple[str, ...]
    unknown_receipt_association_source_ids: tuple[str, ...]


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
    receipt_association_reader: ReceiptAssociationReader | None = None,
    drive_file_lister: DriveFileLister = list_files_in_folder_tree,
    ynab_transaction_reader: YnabTransactionReader | None = None,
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
    read_receipt_associations = (
        receipt_association_reader or read_receipt_associations_sheet
    )
    receipt_associations = read_receipt_associations(
        sheets_service,
        settings.spreadsheet_id,
        RECEIPT_ASSOCIATIONS_SHEET_NAME,
    )
    ignored_source_ids = ignored_receipt_association_source_ids(receipt_associations)
    active_receipt_associations = tuple(
        association
        for association in receipt_associations
        if association.receipt_status != IGNORED_RECEIPT_STATUS
    )
    matchable_audit_entries = tuple(
        entry for entry in audit_entries if entry.source_id not in ignored_source_ids
    )
    whole_split_ineligible_parent_ids = frozenset()
    if any(
        entry.is_split and entry.transaction_date.year == args.year
        for entry in matchable_audit_entries
    ):
        read_ynab_transactions = (
            ynab_transaction_reader or read_ynab_transactions_for_match_receipts
        )
        whole_split_ineligible_parent_ids = (
            find_ineligible_whole_split_parent_ids(
                matchable_audit_entries,
                read_ynab_transactions(settings),
            )
        )
    manually_associated_source_ids, manually_associated_file_ids = (
        resolved_manual_association_ids(
            active_receipt_associations,
            tuple(entry.source_id for entry in matchable_audit_entries),
        )
    )
    all_receipt_filenames = drive_file_lister(drive_service, receipt_folder_id)
    receipt_filenames = without_manually_associated_files(
        all_receipt_filenames, manually_associated_file_ids
    )
    transactions, invalid_transactions = build_receipt_candidates(
        matchable_audit_entries,
        args.year,
        manually_associated_source_ids,
        whole_split_ineligible_parent_ids,
    )
    receipts, invalid_receipts = parse_receipt_files(receipt_filenames)
    all_receipts, _ = parse_receipt_files(all_receipt_filenames)
    overridden_matches = find_overridden_receipt_matches(
        all_receipts,
        matchable_audit_entries,
        args.year,
        settings.receipt_match_date_window_days,
        active_receipt_associations,
        whole_split_ineligible_parent_ids,
    )
    report = match_receipts(
        receipts,
        transactions,
        settings.receipt_match_date_window_days,
        invalid_receipts,
        invalid_transactions,
        unknown_receipt_association_source_ids(
            tuple(
                association.source_id for association in active_receipt_associations
            ),
            matchable_audit_entries,
        ),
        manually_associated_source_ids,
        manually_associated_file_ids,
        ignored_source_ids,
    )
    write_report(writer, args.year, report)
    for match in overridden_matches:
        writer("WARNING: " + format_overridden_receipt_match_warning(match))
    return 0


def read_ynab_transactions_for_match_receipts(
    settings: AppConfig,
) -> Sequence[Mapping[str, Any]]:
    """Fetch the YNAB split structure needed for whole-split eligibility."""
    client = YnabClient(load_access_token(settings.ynab_access_token_path))
    return client.fetch_transactions(settings.ynab_budget_id)


def find_ineligible_whole_split_parent_ids(
    audit_entries: Sequence[AuditEntry],
    ynab_transactions: Sequence[Mapping[str, Any]],
) -> frozenset[str]:
    """Find Audit splits missing one or more current YNAB child transactions."""
    audit_source_ids_by_parent: dict[str, set[str]] = defaultdict(set)
    for entry in audit_entries:
        if entry.is_split:
            audit_source_ids_by_parent[entry.parent_transaction_id].add(entry.source_id)

    ynab_source_ids_by_parent: dict[str, frozenset[str]] = {}
    for transaction in ynab_transactions:
        parent_id = transaction.get("id")
        if parent_id not in audit_source_ids_by_parent:
            continue
        subtransactions = transaction.get("subtransactions")
        if not isinstance(subtransactions, list) or not all(
            isinstance(entry, Mapping) for entry in subtransactions
        ):
            continue
        source_ids = frozenset(
            source_id
            for entry in subtransactions
            if entry.get("deleted") is not True
            and isinstance((source_id := entry.get("id")), str)
            and source_id
        )
        if len(source_ids) == sum(
            entry.get("deleted") is not True for entry in subtransactions
        ):
            ynab_source_ids_by_parent[parent_id] = source_ids

    return frozenset(
        parent_id
        for parent_id, audit_source_ids in audit_source_ids_by_parent.items()
        if ynab_source_ids_by_parent.get(parent_id) != audit_source_ids
    )


def read_audit_entries(
    service: Any, spreadsheet_id: str, sheet_name: str
) -> tuple[AuditEntry, ...]:
    """Read the columns required for receipt matching from a current Audit tab."""
    response = (
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=spreadsheet_id,
            range=f"'{sheet_name}'!A:V",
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
        parent_amount_text = _row_text(row, indexes["YNAB Parent Amount"])
        entries.append(
            AuditEntry(
                source_id=source_id,
                parent_transaction_id=parent_id,
                transaction_date=transaction_date,
                payee=_row_text(row, indexes["Payee"]),
                amount=amount,
                is_split=_parse_audit_bool(row, indexes["Is Split"], row_number),
                parent_payee=_row_text(row, indexes["YNAB Parent Payee"]),
                parent_amount=(
                    _parse_audit_amount(parent_amount_text, row_number)
                    if parent_amount_text
                    else None
                ),
            )
        )
    return tuple(entries)


def unknown_receipt_association_source_ids(
    receipt_association_source_ids: Sequence[str], audit_entries: Sequence[AuditEntry]
) -> tuple[str, ...]:
    """Return manually recorded IDs that no longer occur in the current Audit tab."""
    audit_source_ids = {entry.source_id for entry in audit_entries}
    return tuple(
        sorted(set(receipt_association_source_ids).difference(audit_source_ids))
    )


def resolved_manual_association_ids(
    associations: Sequence[ReceiptAssociation],
    audit_source_ids: Sequence[str],
) -> tuple[frozenset[str], frozenset[str]]:
    """Return known source IDs and Drive file IDs resolved by human decisions."""
    known_source_ids = set(audit_source_ids)
    resolved_associations = tuple(
        association
        for association in associations
        if association.source_id in known_source_ids
        and (
            association.receipt_url.strip()
            or association.receipt_status == NO_RECEIPT_STATUS
        )
    )
    source_ids = frozenset(
        association.source_id for association in resolved_associations
    )
    file_ids = frozenset(
        file_id
        for association in resolved_associations
        if (file_id := parse_drive_file_id(association.receipt_url)) is not None
    )
    return source_ids, file_ids


def find_overridden_receipt_matches(
    receipts: Sequence[ReceiptFile],
    audit_entries: Sequence[AuditEntry],
    year: int,
    date_window_days: int,
    associations: Sequence[ReceiptAssociation],
    whole_split_ineligible_parent_ids: Sequence[str] = (),
) -> tuple[OverriddenReceiptMatch, ...]:
    """Return matches enabled by removing one source's manual resolution only."""
    audit_source_ids = tuple(entry.source_id for entry in audit_entries)
    source_ids = tuple(
        sorted(
            {
                association.source_id
                for association in associations
                if association.source_id in audit_source_ids
            }
        )
    )
    if not source_ids:
        return ()

    overridden_matches: list[OverriddenReceiptMatch] = []
    for source_id in source_ids:
        retained_associations = tuple(
            association
            for association in associations
            if association.source_id != source_id
        )
        manually_associated_source_ids, manually_associated_file_ids = (
            resolved_manual_association_ids(retained_associations, audit_source_ids)
        )
        candidates, _ = build_receipt_candidates(
            audit_entries,
            year,
            manually_associated_source_ids,
            whole_split_ineligible_parent_ids,
        )
        report = match_receipts(
            receipts,
            candidates,
            date_window_days,
            manually_associated_source_ids=manually_associated_source_ids,
            manually_associated_receipt_file_ids=manually_associated_file_ids,
        )
        overridden_matches.extend(
            OverriddenReceiptMatch(source_id, match)
            for match in report.matches
            if source_id in match.transaction.source_ids
        )
    return tuple(overridden_matches)


def format_overridden_receipt_match_warning(match: OverriddenReceiptMatch) -> str:
    """Describe one unique receipt match suppressed by Receipt Associations."""
    return (
        "Receipt Associations overrides an automatic receipt match for YNAB "
        f"source ID(s) {match.source_id}: {match.match.receipt.filename!r}."
    )


def without_manually_associated_files(
    filenames: Mapping[str, str], manually_associated_file_ids: Sequence[str]
) -> dict[str, str]:
    """Exclude Drive files that have an authoritative manual association."""
    return {
        file_id: filename
        for file_id, filename in filenames.items()
        if file_id not in manually_associated_file_ids
    }


def build_receipt_candidates(
    entries: Sequence[AuditEntry],
    year: int,
    manually_associated_source_ids: Sequence[str] = (),
    whole_split_ineligible_parent_ids: Sequence[str] = (),
) -> tuple[tuple[AuditTransaction, ...], tuple[str, ...]]:
    """Build child-row and whole-split receipt candidates for one calendar year."""
    associated_source_ids = frozenset(manually_associated_source_ids)
    ineligible_parent_ids = frozenset(whole_split_ineligible_parent_ids)
    by_parent: dict[str, list[AuditEntry]] = defaultdict(list)
    for entry in entries:
        if entry.transaction_date.year == year:
            by_parent[entry.parent_transaction_id].append(entry)

    transactions: list[AuditTransaction] = []
    invalid: list[str] = []
    for parent_id, parent_entries in by_parent.items():
        transactions.extend(
            _source_receipt_candidates(
                parent_entries,
                invalid,
                associated_source_ids,
            )
        )
        if parent_id not in ineligible_parent_ids:
            parent_candidate = _whole_split_receipt_candidate(
                parent_id,
                parent_entries,
                associated_source_ids,
            )
            if parent_candidate is not None:
                transactions.append(parent_candidate)
    return (
        tuple(
            sorted(
                transactions,
                key=lambda item: (
                    item.transaction_date,
                    item.parent_transaction_id,
                    item.is_parent_candidate,
                    item.source_ids,
                ),
            )
        ),
        tuple(sorted(invalid)),
    )


def _source_receipt_candidates(
    entries: Sequence[AuditEntry],
    invalid: list[str],
    manually_associated_source_ids: frozenset[str],
) -> list[AuditTransaction]:
    """Return one outgoing receipt candidate per raw Audit source row."""
    transactions: list[AuditTransaction] = []
    for entry in entries:
        if entry.source_id in manually_associated_source_ids:
            continue
        if entry.amount >= 0:
            continue
        normalized_payee = _normalize_payee(entry.payee)
        if not normalized_payee:
            invalid.append(
                f"{entry.source_id}: Audit row has no usable payee for matching"
            )
            continue
        transactions.append(
            AuditTransaction(
                parent_transaction_id=entry.parent_transaction_id,
                source_ids=(entry.source_id,),
                transaction_date=entry.transaction_date,
                payee=entry.payee,
                normalized_payee=normalized_payee,
                amount=abs(entry.amount),
                is_parent_candidate=False,
            )
        )
    return transactions


def _whole_split_receipt_candidate(
    parent_id: str,
    entries: Sequence[AuditEntry],
    manually_associated_source_ids: frozenset[str],
) -> AuditTransaction | None:
    """Return one parent-total candidate without replacing any child candidate."""
    split_entries = tuple(entry for entry in entries if entry.is_split)
    if not split_entries:
        return None

    source_ids = tuple(dict.fromkeys(entry.source_id for entry in split_entries))
    if set(source_ids).intersection(manually_associated_source_ids):
        return None
    dates = {entry.transaction_date for entry in split_entries}
    if len(dates) != 1:
        return None
    parent_payees = {
        _normalize_payee(entry.parent_payee)
        for entry in split_entries
        if _normalize_payee(entry.parent_payee)
    }
    if len(parent_payees) != 1:
        return None
    parent_amounts = {entry.parent_amount for entry in split_entries}
    if len(parent_amounts) != 1 or None in parent_amounts:
        return None
    parent_amount = parent_amounts.pop()
    assert parent_amount is not None
    if parent_amount >= 0:
        return None
    parent_payee = next(
        entry.parent_payee
        for entry in split_entries
        if _normalize_payee(entry.parent_payee)
    )
    return AuditTransaction(
        parent_transaction_id=parent_id,
        source_ids=source_ids,
        transaction_date=dates.pop(),
        payee=parent_payee,
        normalized_payee=parent_payees.pop(),
        amount=abs(parent_amount),
        is_parent_candidate=True,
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
    unknown_association_source_ids: Sequence[str] = (),
    manually_associated_source_ids: Sequence[str] = (),
    manually_associated_receipt_file_ids: Sequence[str] = (),
    ignored_receipt_association_source_ids: Sequence[str] = (),
) -> ReceiptMatchReport:
    """Find only receipt and transaction pairs that are mutually unambiguous."""
    if date_window_days < 0:
        raise ValueError("Receipt match date window must not be negative.")
    associated_source_ids = frozenset(manually_associated_source_ids)
    associated_file_ids = frozenset(manually_associated_receipt_file_ids)
    eligible_receipts = tuple(
        receipt for receipt in receipts if receipt.file_id not in associated_file_ids
    )
    eligible_transactions = tuple(
        transaction
        for transaction in transactions
        if not set(transaction.source_ids).intersection(associated_source_ids)
    )
    transaction_matches: dict[str, list[AuditTransaction]] = {}
    receipt_matches: dict[str, list[ReceiptFile]] = defaultdict(list)
    for receipt in eligible_receipts:
        candidates = [
            transaction
            for transaction in eligible_transactions
            if transaction.amount == receipt.amount
            and transaction.normalized_payee == receipt.normalized_payee
            and abs((transaction.transaction_date - receipt.receipt_date).days)
            <= date_window_days
        ]
        transaction_matches[receipt.file_id] = candidates
        for transaction in candidates:
            receipt_matches[_candidate_key(transaction)].append(receipt)

    matches: list[ReceiptMatch] = []
    ambiguous: list[ReceiptAmbiguity] = []
    unmatched_receipts: list[ReceiptFile] = []
    for receipt in eligible_receipts:
        candidates = transaction_matches[receipt.file_id]
        if not candidates:
            unmatched_receipts.append(receipt)
            continue
        if (
            len(candidates) == 1
            and len(receipt_matches[_candidate_key(candidates[0])]) == 1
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
                transactions=tuple(sorted(candidates, key=_candidate_key)),
            )
        )

    source_ids_with_candidate_receipts = {
        source_id
        for transaction in transactions
        if receipt_matches[_candidate_key(transaction)]
        for source_id in transaction.source_ids
    }
    unmatched_transactions = tuple(
        transaction
        for transaction in eligible_transactions
        if not transaction.is_parent_candidate
        and transaction.source_ids[0] not in source_ids_with_candidate_receipts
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
        manually_associated_source_ids=tuple(sorted(associated_source_ids)),
        manually_associated_receipt_file_ids=tuple(sorted(associated_file_ids)),
        ignored_receipt_association_source_ids=tuple(
            sorted(ignored_receipt_association_source_ids)
        ),
        unknown_receipt_association_source_ids=tuple(unknown_association_source_ids),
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
    writer(
        "Manual receipt resolutions: "
        f"{len(report.manually_associated_source_ids)} source rows; "
        f"{len(report.manually_associated_receipt_file_ids)} receipt files"
    )
    writer(
        "Ignored Receipt Association source IDs: "
        f"{len(report.ignored_receipt_association_source_ids)}"
    )
    writer(
        "Unknown Receipt Associations source IDs: "
        f"{len(report.unknown_receipt_association_source_ids)}"
    )

    for match in report.matches:
        label = "MATCH SPLIT" if match.transaction.is_parent_candidate else "MATCH"
        writer(
            f"{label}: {match.receipt.filename} -> "
            f"source ID(s) {_source_ids_text(match.transaction.source_ids)} "
            f"({_format_amount(match.transaction.amount)}, "
            f"{match.date_difference_days} day(s) apart)"
        )
    for receipt in report.unmatched_receipts:
        writer(f"UNMATCHED RECEIPT: {receipt.filename}")
    for ambiguity in report.ambiguous_receipts:
        candidate_ids = "; ".join(
            _source_ids_text(transaction.source_ids)
            for transaction in ambiguity.transactions
        )
        writer(
            f"AMBIGUOUS RECEIPT: {ambiguity.receipt.filename} -> "
            f"possible source ID(s): {candidate_ids}"
        )
    for transaction in report.unmatched_transactions:
        writer(
            f"UNMATCHED TRANSACTION: source ID(s) "
            f"{_source_ids_text(transaction.source_ids)} "
            f"{transaction.transaction_date.isoformat()} - {transaction.payee} - "
            f"{_format_amount(transaction.amount)}"
        )
    for reason in report.invalid_receipts:
        writer(f"UNUSABLE RECEIPT: {reason}")
    for reason in report.invalid_transactions:
        writer(f"UNUSABLE TRANSACTION: {reason}")
    for source_id in report.unknown_receipt_association_source_ids:
        writer(f"UNKNOWN RECEIPT ASSOCIATION SOURCE ID: {source_id}")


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


def _parse_audit_bool(row: Sequence[Any], index: int, row_number: int) -> bool:
    """Parse a raw boolean value written by the current Audit schema."""
    if index >= len(row):
        raise ValueError(f"{AUDIT_SHEET_NAME!r} row {row_number} is missing a value.")
    value = row[index]
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        value = str(value)
    if value.casefold() == "true":
        return True
    if value.casefold() == "false":
        return False
    raise ValueError(
        f"{AUDIT_SHEET_NAME!r} row {row_number} has invalid boolean {value!r}."
    )


def _normalize_payee(value: str) -> str:
    """Normalize superficial payee punctuation, casing, and accents for matching."""
    normalized = unicodedata.normalize("NFKD", value).casefold()
    return "".join(character for character in normalized if character.isalnum())


def _format_amount(amount: Decimal) -> str:
    """Format a positive receipt comparison amount for a human report."""
    return f"${amount:,.2f}"


def receipt_file_url(file_id: str) -> str:
    """Return the stable Drive file URL stored in the spreadsheet views."""
    return f"https://drive.google.com/file/d/{file_id}/view"


def _source_ids_text(source_ids: Sequence[str]) -> str:
    """Render one or more source IDs for a human-facing matching report."""
    return ", ".join(source_ids)


def _candidate_key(transaction: AuditTransaction) -> str:
    """Return a stable key distinguishing one child candidate from a parent one."""
    prefix = "parent" if transaction.is_parent_candidate else "source"
    identifier = transaction.parent_transaction_id
    if not transaction.is_parent_candidate:
        identifier = transaction.source_ids[0]
    return f"{prefix}:{identifier}"
