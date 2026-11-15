"""Read rental transactions from YNAB and rebuild a raw Google Sheets Audit tab."""

from __future__ import annotations

import argparse
import logging
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from typing import Any

from ynab2sheets.config import AppConfig
from ynab2sheets.rename_receipts import (
    get_google_services,
    list_files_in_folder_tree,
)
from ynab2sheets.ynab import (
    AccountInfo,
    CategoryInfo,
    YnabApiError,
    YnabClient,
    load_access_token,
    required_text,
)

CLEARED_STATUSES = frozenset({"cleared", "reconciled"})
ACCOUNT_TRANSACTION_TYPES = {
    "checking": "Debit",
    "savings": "Debit",
    "cash": "Debit",
    "creditCard": "Credit",
}
BUILT_IN_READY_TO_ASSIGN_CATEGORY_NAMES = frozenset(
    {"inflow: ready to assign", "income: ready to assign"}
)
LOGGER = logging.getLogger(__name__)
Writer = Callable[[str], None]
ClientFactory = Callable[[str], "YnabClient"]
GoogleServicesFactory = Callable[[Path, Path], tuple[Any, Any]]
AuditSheetWriter = Callable[[Any, str, str, Sequence["AuditRow"]], None]
AnnotationReader = Callable[[Any, str, str], Mapping[str, "Annotation"]]
TenancyReader = Callable[[Any, str, str], Sequence["Tenancy"]]
TenanciesSheetInitializer = Callable[[Any, str, str], bool]
ManualEntriesReader = Callable[[Any, str, str], Sequence["AccountantRow"]]
ManualEntriesSheetInitializer = Callable[[Any, str, str], bool]
ReceiptAssociationsSheetInitializer = Callable[[Any, str, str], bool]
ReceiptAssociationReader = Callable[[Any, str, str], Sequence["ReceiptAssociation"]]
SquashedParentIdReader = Callable[[Any, str, str], frozenset[str]]
SquashedSheetInitializer = Callable[[Any, str, str], bool]
DriveFileLister = Callable[[Any, str], Mapping[str, str]]
SheetValuesWriter = Callable[[Any, str, str, Sequence[Sequence["CellValue"]]], None]
CellValue = str | float | bool
AUDIT_SHEET_NAME = "Audit"
ANNOTATIONS_SHEET_NAME = "Annotations"
ACCOUNTANT_VIEW_SHEET_NAME = "Accountant View"
TENANCIES_SHEET_NAME = "Tenancies"
MANUAL_ENTRIES_SHEET_NAME = "Manual Entries"
RECEIPT_ASSOCIATIONS_SHEET_NAME = "Receipt Associations"
SQUASHED_SHEET_NAME = "Squashed"
ACCOUNTANT_VIEW_STATUS_INCLUDED = "Included"
ACCOUNTANT_VIEW_STATUS_NEEDS_TENANCY = "Needs tenancy mapping"
ACCOUNTANT_VIEW_STATUS_IGNORED = "Ignored"
AUDIT_HEADERS = (
    "YNAB Source ID",
    "YNAB Parent Transaction ID",
    "YNAB Parent Payee",
    "YNAB Parent Amount",
    "Date",
    "Unit",
    "Payee",
    "Transaction Type",
    "Account",
    "Account Type",
    "Type 1",
    "Type 2",
    "Amount",
    "Memo",
    "Category Group",
    "Category",
    "Cleared",
    "Flag",
    "Is Split",
    "Squash Split",
    "Receipt URLs",
    "Accountant View Status",
)
ANNOTATIONS_HEADERS = ("YNAB Transaction ID", "Tag", "Status")
LEGACY_ANNOTATIONS_HEADERS = ("YNAB Parent Transaction ID", "Tag", "Status")
ACCOUNTANT_VIEW_HEADERS = (
    "Date",
    "Unit",
    "Payee",
    "Type 1",
    "Type 2",
    "Tag",
    "Amount",
    "Receipt URLs",
    "Receipt Status",
    "Comments",
)
MANUAL_ENTRIES_HEADERS = (
    "Date",
    "Unit",
    "Payee",
    "Type 1",
    "Type 2",
    "Tag",
    "Amount",
    "Receipt URLs",
    "Comments",
)
TENANCIES_HEADERS = ("Payee", "Unit", "Start Date", "End Date")
NO_RECEIPT_STATUS = "No receipt"
IGNORED_RECEIPT_STATUS = "Ignored"
LINKED_RECEIPT_STATUS = "Linked"
MISSING_RECEIPT_STATUS = "Missing"
RECEIPT_ASSOCIATION_STATUSES = frozenset(
    {NO_RECEIPT_STATUS, IGNORED_RECEIPT_STATUS}
)
RECEIPT_ASSOCIATIONS_HEADERS = (
    "YNAB Source ID",
    "Receipt URL",
    "Receipt Status",
)
SQUASHED_HEADERS = ("YNAB Parent Transaction ID",)


@dataclass(frozen=True)
class Tenancy:
    """A human-maintained, effective-dated tenant-to-unit assignment."""

    payee: str
    unit: str
    start_date: date
    end_date: date | None


@dataclass(frozen=True)
class AuditRow:
    """One eligible YNAB transaction or subtransaction for a future Audit tab."""

    source_id: str
    parent_transaction_id: str
    parent_payee: str
    parent_amount: Decimal | None
    transaction_date: date
    unit: str
    payee: str
    transaction_type: str
    type_1: str
    type_2: str
    amount: Decimal
    memo: str
    account_name: str
    account_type: str
    category_group_name: str
    category_name: str
    cleared: str
    flag_color: str | None
    is_split: bool
    squash_split: bool
    receipt_urls: tuple[str, ...]
    accountant_view_status: str


@dataclass(frozen=True)
class Annotation:
    """A sheet-owned tag associated with a YNAB parent or source transaction."""

    transaction_id: str
    tag: str
    status: str


@dataclass(frozen=True)
class ReceiptAssociation:
    """One human-maintained receipt link or no-receipt resolution."""

    source_id: str
    receipt_url: str
    receipt_status: str = ""

    @property
    def is_ignored(self) -> bool:
        """Whether this source transaction must be omitted from Accountant View."""
        return self.receipt_status == IGNORED_RECEIPT_STATUS


@dataclass(frozen=True)
class ReceiptMatchingSummary:
    """Receipt reconciliation counts gathered while preparing one sync."""

    automatic_matches: int
    automatic_split_matches: int
    automatically_linked_source_rows: int
    manual_associations_applied: int
    ambiguous_receipts: int
    unmatched_receipts: int
    unmatched_audit_rows: int
    unusable_receipt_filenames: int
    unusable_audit_rows: int
    validation_issues: tuple[str, ...]


@dataclass(frozen=True)
class ReceiptLinkPreparation:
    """Audit rows with receipt URLs and the matching summary that produced them."""

    audit_rows: tuple[AuditRow, ...]
    summary: ReceiptMatchingSummary


@dataclass(frozen=True)
class ReceiptAssociationExclusionPreparation:
    """Audit rows after applying human-maintained ignored-source decisions."""

    audit_rows: tuple[AuditRow, ...]
    ignored_source_ids: frozenset[str]
    validation_issues: tuple[str, ...]


@dataclass(frozen=True)
class AccountantRow:
    """One rebuilt row in the clean Accountant View."""

    transaction_date: date
    unit: str
    payee: str
    type_1: str
    type_2: str
    tag: str
    amount: Decimal
    receipt_urls: tuple[str, ...]
    memo: str
    receipt_status: str = ""


@dataclass(frozen=True)
class ConfiguredExclusion:
    """A transaction entry omitted by one configured permanent ignore rule."""

    parent_transaction_id: str
    source_id: str
    reason: str
    rule: str


@dataclass(frozen=True)
class SyncReport:
    """Counts and validation problems from a YNAB sync preflight."""

    transactions_retrieved: int
    audit_rows: int
    skipped_deleted: int
    skipped_unapproved: int
    skipped_uncleared: int
    ignored_receipt_associations: int
    skipped_transfers: int
    skipped_non_rental: int
    skipped_uncategorized: int
    unmatched_tenant_inflows: int
    skipped_configured_category_group_prefix: int
    skipped_configured_ready_to_assign_payee_id: int
    manual_entries: int
    accountant_rows: int
    skipped_invalid_squashes: int
    receipt_matching: ReceiptMatchingSummary
    configured_exclusions: tuple[ConfiguredExclusion, ...]
    validation_issues: tuple[str, ...]


@dataclass(frozen=True)
class SyncPreparation:
    """The Audit rows and report resulting from one YNAB read."""

    audit_rows: tuple[AuditRow, ...]
    report: SyncReport
    known_source_ids: frozenset[str]
    whole_split_ineligible_parent_ids: frozenset[str]


def _parse_unit(group_name: str, prefix: str) -> str | None:
    if not group_name.startswith(prefix):
        return None
    suffix = group_name.removeprefix(prefix)
    if suffix == "Main":
        return "Main"
    if suffix.startswith("Unit "):
        try:
            unit = int(suffix.removeprefix("Unit "))
        except ValueError:
            return ""
        if 1 <= unit <= 4:
            return str(unit)
    return ""


def _parse_category(category_name: str) -> tuple[str, str] | None:
    parts = [part.strip() for part in category_name.split(">")]
    if not parts[0] or (len(parts) > 1 and not parts[1]):
        return None
    return parts[0], parts[1] if len(parts) > 1 else ""


def _milliunits_to_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        return Decimal(str(value)) / Decimal(1000)
    except (InvalidOperation, ValueError):
        return None


def _parse_date(transaction: Mapping[str, Any]) -> date | None:
    value = transaction.get("date")
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _flag(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _matching_category_group_prefix(
    category_group_name: str, settings: AppConfig
) -> str | None:
    """Return the configured exclusion prefix matching a category group."""
    return next(
        (
            prefix
            for prefix in settings.ynab_ignore_category_group_prefixes
            if category_group_name.startswith(prefix)
        ),
        None,
    )


def _is_ready_to_assign(transaction: Mapping[str, Any], settings: AppConfig) -> bool:
    """Return whether a transaction is categorized as Ready to Assign income."""
    category_name = _text(transaction.get("category_name")).casefold()
    category_id = transaction.get("category_id")
    return (
        category_name in BUILT_IN_READY_TO_ASSIGN_CATEGORY_NAMES
        or (
            isinstance(category_id, str)
            and category_id in settings.ynab_ready_to_assign_category_ids
        )
    )


def _configured_ready_to_assign_payee_id_is_ignored(
    transaction: Mapping[str, Any], settings: AppConfig
) -> str | None:
    """Return an ignored payee ID only for a Ready to Assign transaction."""
    if not _is_ready_to_assign(transaction, settings):
        return None
    payee_id = transaction.get("payee_id")
    if (
        isinstance(payee_id, str)
        and payee_id in settings.ynab_ignore_ready_to_assign_payee_ids
    ):
        return payee_id
    return None


def _prepare_tenancy_income_row(
    transaction: Mapping[str, Any],
    transaction_id: str,
    transaction_date: date,
    cleared: str,
    accounts: Mapping[str, AccountInfo],
    tenancies: Sequence[Tenancy],
    settings: AppConfig,
    is_ignored: bool = False,
) -> tuple[AuditRow | None, str | None]:
    """Create an Audit row for a Ready to Assign transaction."""
    category_name = _text(transaction.get("category_name"))
    if not _is_ready_to_assign(transaction, settings):
        return None, None

    amount = _milliunits_to_decimal(transaction.get("amount"))
    if amount is None:
        return None, f"{transaction_id}: invalid Ready to Assign inflow amount"
    if amount <= 0 and not is_ignored:
        amount_text = f"${abs(amount):,.2f}"
        if amount < 0:
            amount_text = f"-{amount_text}"
        issue = (
            f"{transaction_id}: Ready to Assign inflow on "
            f"{transaction_date.isoformat()} is {amount_text}; it must be positive"
        )
        return None, issue

    account, transaction_type, account_issue = _classify_account(
        transaction_id, transaction, accounts
    )
    if account_issue is not None:
        return None, account_issue
    assert account is not None
    assert transaction_type is not None
    if transaction_type != "Debit":
        return None, None

    payee = _text(transaction.get("payee_name"))
    if not payee:
        return None, f"{transaction_id}: Ready to Assign inflow has no payee"
    tenancy = resolve_tenancy(payee, transaction_date, tenancies)
    unmatched_tenancy_issue = (
        (
            f"{transaction_id}: no tenancy for payee {payee!r} on "
            f"{transaction_date.isoformat()}"
        )
        if tenancy is None and not is_ignored
        else None
    )
    return (
        AuditRow(
            source_id=transaction_id,
            parent_transaction_id=transaction_id,
            parent_payee="",
            parent_amount=None,
            transaction_date=transaction_date,
            unit=tenancy.unit if tenancy is not None else "",
            payee=payee,
            transaction_type=transaction_type,
            type_1="Income",
            type_2="",
            amount=amount,
            memo=_text(transaction.get("memo")),
            account_name=account.account_name,
            account_type=account.account_type,
            category_group_name="",
            category_name=category_name,
            cleared=cleared,
            flag_color=_flag(transaction.get("flag_color")),
            is_split=False,
            squash_split=False,
            receipt_urls=(),
            accountant_view_status=(
                ACCOUNTANT_VIEW_STATUS_IGNORED
                if is_ignored
                else (
                    ACCOUNTANT_VIEW_STATUS_NEEDS_TENANCY
                    if tenancy is None
                    else ACCOUNTANT_VIEW_STATUS_INCLUDED
                )
            ),
        ),
        unmatched_tenancy_issue,
    )


def prepare_audit_rows(
    transactions: list[Mapping[str, Any]],
    categories: Mapping[str, CategoryInfo],
    accounts: Mapping[str, AccountInfo],
    tenancies: Sequence[Tenancy],
    settings: AppConfig,
    ignored_source_ids: Sequence[str] = (),
    squash_parent_ids: Sequence[str] = (),
) -> SyncPreparation:
    """Filter and normalize YNAB data into future Audit rows without writing it."""
    rows: list[AuditRow] = []
    issues: list[str] = []
    configured_exclusions: list[ConfiguredExclusion] = []
    known_source_ids: set[str] = set()
    split_child_source_ids_by_parent: dict[str, frozenset[str]] = {}
    ignored_source_id_set = frozenset(ignored_source_ids)
    squash_parent_id_set = frozenset(squash_parent_ids)
    skipped = {
        "deleted": 0,
        "unapproved": 0,
        "uncleared": 0,
        "transfers": 0,
        "non_rental": 0,
        "uncategorized": 0,
        "unmatched_tenant_inflows": 0,
        "configured_category_group_prefix": 0,
        "configured_ready_to_assign_payee_id": 0,
    }

    for transaction in transactions:
        if transaction.get("deleted") is True:
            skipped["deleted"] += 1
            continue
        if transaction.get("approved") is not True:
            skipped["unapproved"] += 1
            continue
        cleared = transaction.get("cleared")
        if cleared not in CLEARED_STATUSES:
            skipped["uncleared"] += 1
            continue
        if transaction.get("transfer_account_id") is not None:
            skipped["transfers"] += 1
            continue

        transaction_id = required_text(transaction, "id", "transaction")
        transaction_date = _parse_date(transaction)
        if transaction_date is None:
            issues.append(f"{transaction_id}: invalid transaction date")
            continue
        subtransactions = transaction.get("subtransactions") or []
        if not isinstance(subtransactions, list) or not all(
            isinstance(item, dict) for item in subtransactions
        ):
            raise YnabApiError(
                f"YNAB transaction {transaction_id} did not contain valid "
                "subtransactions."
        )
        is_split = bool(subtransactions)
        entries = subtransactions or [transaction]
        source_ids = frozenset(
            required_text(entry, "id", "transaction entry")
            for entry in entries
            if entry.get("deleted") is not True
        )
        known_source_ids.update(source_ids)
        if is_split:
            split_child_source_ids_by_parent[transaction_id] = source_ids
        squash_split = is_split and transaction_id in squash_parent_id_set
        parent_payee = _text(transaction.get("payee_name")) if is_split else ""
        parent_amount = (
            _milliunits_to_decimal(transaction.get("amount")) if is_split else None
        )
        if is_split and parent_amount is None:
            issues.append(f"{transaction_id}: invalid parent transaction amount")
        if not is_split:
            ignored_payee_id = _configured_ready_to_assign_payee_id_is_ignored(
                transaction, settings
            )
            if ignored_payee_id is not None:
                skipped["configured_ready_to_assign_payee_id"] += 1
                configured_exclusions.append(
                    ConfiguredExclusion(
                        transaction_id,
                        transaction_id,
                        "Ready to Assign payee ID",
                        ignored_payee_id,
                    )
                )
                continue
            income_row, income_issue = _prepare_tenancy_income_row(
                transaction,
                transaction_id,
                transaction_date,
                cleared,
                accounts,
                tenancies,
                settings,
                transaction_id in ignored_source_id_set,
            )
            if income_row is not None:
                rows.append(income_row)
            if income_issue is not None:
                skipped["unmatched_tenant_inflows"] += 1
                issues.append(income_issue)
            if income_row is not None or income_issue is not None:
                continue
        account: AccountInfo | None = None
        transaction_type: str | None = None
        account_checked = False
        account_issue: str | None = None

        for entry in entries:
            if entry.get("deleted") is True:
                skipped["deleted"] += 1
                continue
            if entry.get("transfer_account_id") is not None:
                skipped["transfers"] += 1
                continue
            source_id = required_text(entry, "id", "transaction entry")
            category_id = entry.get("category_id")
            if not isinstance(category_id, str) or not category_id:
                skipped["uncategorized"] += 1
                continue
            category = categories.get(category_id)
            if category is None:
                issues.append(f"{transaction_id}: unknown category ID {category_id}")
                continue
            ignored_category_group_prefix = _matching_category_group_prefix(
                category.group_name, settings
            )
            if ignored_category_group_prefix is not None:
                skipped["configured_category_group_prefix"] += 1
                configured_exclusions.append(
                    ConfiguredExclusion(
                        transaction_id,
                        source_id,
                        "category group prefix",
                        ignored_category_group_prefix,
                    )
                )
                continue
            unit = _parse_unit(
                category.group_name, settings.ynab_category_group_prefix
            )
            if unit is None:
                skipped["non_rental"] += 1
                continue
            if not unit:
                issues.append(
                    f"{transaction_id}: invalid rental group {category.group_name!r}"
                )
                continue
            category_types = _parse_category(category.category_name)
            if category_types is None:
                issues.append(
                    f"{transaction_id}: invalid category {category.category_name!r}"
                )
                continue
            if not account_checked:
                account_checked = True
                account, transaction_type, account_issue = _classify_account(
                    transaction_id, transaction, accounts
                )
                if account_issue is not None:
                    issues.append(account_issue)
            if account_issue is not None:
                continue
            assert account is not None
            assert transaction_type is not None
            amount = _milliunits_to_decimal(entry.get("amount"))
            if amount is None:
                issues.append(f"{transaction_id}: invalid amount")
                continue
            payee = _text(entry.get("payee_name")) or _text(
                transaction.get("payee_name")
            )
            memo = _text(entry.get("memo"))
            if entry.get("memo") is None:
                memo = _text(transaction.get("memo"))
            type_1, type_2 = category_types
            flag_color = _flag(transaction.get("flag_color"))
            rows.append(
                AuditRow(
                    source_id=source_id,
                    parent_transaction_id=transaction_id,
                    parent_payee=parent_payee,
                    parent_amount=parent_amount,
                    transaction_date=transaction_date,
                    unit=unit,
                    payee=payee,
                    transaction_type=transaction_type,
                    type_1=type_1,
                    type_2=type_2,
                    amount=amount,
                    memo=memo,
                    account_name=account.account_name,
                    account_type=account.account_type,
                    category_group_name=category.group_name,
                    category_name=category.category_name,
                    cleared=cleared,
                    flag_color=flag_color,
                    is_split=is_split,
                    squash_split=squash_split,
                    receipt_urls=(),
                    accountant_view_status=(
                        ACCOUNTANT_VIEW_STATUS_IGNORED
                        if source_id in ignored_source_id_set
                        else ACCOUNTANT_VIEW_STATUS_INCLUDED
                    ),
                )
            )

    report = SyncReport(
        transactions_retrieved=len(transactions),
        audit_rows=len(rows),
        skipped_deleted=skipped["deleted"],
        skipped_unapproved=skipped["unapproved"],
        skipped_uncleared=skipped["uncleared"],
        ignored_receipt_associations=0,
        skipped_transfers=skipped["transfers"],
        skipped_non_rental=skipped["non_rental"],
        skipped_uncategorized=skipped["uncategorized"],
        unmatched_tenant_inflows=skipped["unmatched_tenant_inflows"],
        skipped_configured_category_group_prefix=skipped[
            "configured_category_group_prefix"
        ],
        skipped_configured_ready_to_assign_payee_id=skipped[
            "configured_ready_to_assign_payee_id"
        ],
        manual_entries=0,
        accountant_rows=0,
        skipped_invalid_squashes=0,
        receipt_matching=ReceiptMatchingSummary(
            automatic_matches=0,
            automatic_split_matches=0,
            automatically_linked_source_rows=0,
            manual_associations_applied=0,
            ambiguous_receipts=0,
            unmatched_receipts=0,
            unmatched_audit_rows=0,
            unusable_receipt_filenames=0,
            unusable_audit_rows=0,
            validation_issues=(),
        ),
        configured_exclusions=tuple(configured_exclusions),
        validation_issues=tuple(issues),
    )
    audit_source_ids_by_parent: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        if row.is_split:
            audit_source_ids_by_parent[row.parent_transaction_id].add(row.source_id)
    whole_split_ineligible_parent_ids = frozenset(
        parent_id
        for parent_id, source_ids in split_child_source_ids_by_parent.items()
        if (
            audit_source_ids_by_parent[parent_id] != source_ids
            or source_ids.intersection(ignored_source_id_set)
        )
    )
    return SyncPreparation(
        audit_rows=tuple(rows),
        report=report,
        known_source_ids=frozenset(known_source_ids),
        whole_split_ineligible_parent_ids=whole_split_ineligible_parent_ids,
    )


def apply_receipt_association_exclusions(
    audit_rows: Sequence[AuditRow],
    associations: Sequence[ReceiptAssociation],
    known_source_ids: Sequence[str] = (),
) -> ReceiptAssociationExclusionPreparation:
    """Mark ignored source rows while rejecting partial squashed splits."""
    ignored_source_ids = ignored_receipt_association_source_ids(associations)
    all_known_source_ids = {row.source_id for row in audit_rows}
    all_known_source_ids.update(known_source_ids)
    known_ignored_source_ids = ignored_source_ids.intersection(all_known_source_ids)
    squashed_rows = tuple(
        row
        for row in audit_rows
        if row.source_id in known_ignored_source_ids and row.squash_split
    )
    if squashed_rows:
        details = ", ".join(
            f"{row.source_id} (parent {row.parent_transaction_id})"
            for row in sorted(squashed_rows, key=lambda row: row.source_id)
        )
        raise ValueError(
            "Receipt Associations cannot mark a source ID Ignored in a squashed "
            f"split: {details}. Remove Ignored or the parent ID in "
            f"{SQUASHED_SHEET_NAME!r}."
        )
    unknown_source_ids = sorted(ignored_source_ids.difference(all_known_source_ids))
    return ReceiptAssociationExclusionPreparation(
        audit_rows=tuple(
            replace(row, accountant_view_status=ACCOUNTANT_VIEW_STATUS_IGNORED)
            if row.source_id in known_ignored_source_ids
            else row
            for row in audit_rows
        ),
        ignored_source_ids=known_ignored_source_ids,
        validation_issues=tuple(
            "Receipt Associations has unknown YNAB source ID "
            f"{source_id!r}"
            for source_id in unknown_source_ids
        ),
    )


def ignored_receipt_association_source_ids(
    associations: Sequence[ReceiptAssociation],
) -> frozenset[str]:
    """Return source IDs a human has excluded from Accountant View."""
    return frozenset(
        association.source_id for association in associations if association.is_ignored
    )


def no_receipt_association_source_ids(
    associations: Sequence[ReceiptAssociation],
) -> frozenset[str]:
    """Return source IDs explicitly resolved as needing no receipt."""
    return frozenset(
        association.source_id
        for association in associations
        if association.receipt_status == NO_RECEIPT_STATUS
    )


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register options for previewing or rebuilding the Audit tab."""
    parser.description = (
        "Read cleared rental transactions from YNAB and prepare the Audit and "
        "Accountant View tabs in the configured spreadsheet. It previews the "
        "result by default and rebuilds sync-owned tabs only with --apply."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Rebuild sync-owned tabs and initialize missing human-owned tabs.",
    )


def run(
    args: argparse.Namespace,
    writer: Writer = print,
    client_factory: ClientFactory = YnabClient,
    google_services_factory: GoogleServicesFactory = get_google_services,
    audit_sheet_writer: AuditSheetWriter | None = None,
    annotations_reader: AnnotationReader | None = None,
    tenancy_reader: TenancyReader | None = None,
    tenancies_sheet_initializer: TenanciesSheetInitializer | None = None,
    manual_entries_reader: ManualEntriesReader | None = None,
    manual_entries_sheet_initializer: ManualEntriesSheetInitializer | None = None,
    receipt_associations_sheet_initializer: ReceiptAssociationsSheetInitializer
    | None = None,
    receipt_association_reader: ReceiptAssociationReader | None = None,
    squashed_parent_id_reader: SquashedParentIdReader | None = None,
    squashed_sheet_initializer: SquashedSheetInitializer | None = None,
    drive_file_lister: DriveFileLister = list_files_in_folder_tree,
    sheet_values_writer: SheetValuesWriter | None = None,
) -> int:
    """Preview or rebuild sync tabs, including Manual Entries in Accountant View."""
    settings: AppConfig = args.settings
    apply = getattr(args, "apply", False)
    client = client_factory(load_access_token(settings.ynab_access_token_path))
    categories = client.fetch_categories(settings.ynab_budget_id)
    accounts = client.fetch_accounts(settings.ynab_budget_id)
    transactions = client.fetch_transactions(settings.ynab_budget_id)
    drive_service, sheets_service = google_services_factory(
        settings.credentials_path, settings.token_path
    )
    uses_default_sheet_reader = any(
        (
            tenancy_reader is None,
            manual_entries_reader is None,
            receipt_association_reader is None,
            squashed_parent_id_reader is None,
            annotations_reader is None,
        )
    )
    uses_default_sheet_writer = apply and any(
        (
            tenancies_sheet_initializer is None,
            manual_entries_sheet_initializer is None,
            receipt_associations_sheet_initializer is None,
            squashed_sheet_initializer is None,
            audit_sheet_writer is None,
            sheet_values_writer is None,
        )
    )
    sheet_names = (
        _sheet_names(sheets_service, settings.spreadsheet_id)
        if uses_default_sheet_reader or uses_default_sheet_writer
        else None
    )
    read_tenancies = tenancy_reader or partial(
        read_tenancies_sheet, sheet_names=sheet_names
    )
    read_manual_entries = manual_entries_reader or partial(
        read_manual_entries_sheet, sheet_names=sheet_names
    )
    read_receipt_associations = receipt_association_reader or partial(
        read_receipt_associations_sheet, sheet_names=sheet_names
    )
    read_squashed_parent_ids = squashed_parent_id_reader or partial(
        read_squashed_parent_ids_sheet, sheet_names=sheet_names
    )
    tenancies = read_tenancies(
        sheets_service, settings.spreadsheet_id, TENANCIES_SHEET_NAME
    )
    manual_entries = read_manual_entries(
        sheets_service, settings.spreadsheet_id, MANUAL_ENTRIES_SHEET_NAME
    )
    receipt_associations = read_receipt_associations(
        sheets_service, settings.spreadsheet_id, RECEIPT_ASSOCIATIONS_SHEET_NAME
    )
    squash_parent_ids = read_squashed_parent_ids(
        sheets_service, settings.spreadsheet_id, SQUASHED_SHEET_NAME
    )
    preparation = prepare_audit_rows(
        transactions,
        categories,
        accounts,
        tenancies,
        settings,
        ignored_receipt_association_source_ids(receipt_associations),
        squash_parent_ids=squash_parent_ids,
    )
    association_exclusion_preparation = apply_receipt_association_exclusions(
        preparation.audit_rows,
        receipt_associations,
        preparation.known_source_ids,
    )
    receipt_link_preparation = apply_receipt_urls(
        association_exclusion_preparation.audit_rows,
        tuple(
            association
            for association in receipt_associations
            if not association.is_ignored
        ),
        settings,
        drive_service,
        drive_file_lister,
        preparation.whole_split_ineligible_parent_ids,
    )
    audit_rows = receipt_link_preparation.audit_rows
    read_annotations = annotations_reader or partial(
        read_annotations_sheet, sheet_names=sheet_names
    )
    existing_annotations = read_annotations(
        sheets_service, settings.spreadsheet_id, ANNOTATIONS_SHEET_NAME
    )
    annotations = build_annotations(audit_rows, existing_annotations)
    active_tags = {
        annotation.transaction_id: annotation.tag
        for annotation in annotations
        if annotation.status == "active"
    }
    preview_accountant_rows, squash_issues = prepare_accountant_rows(
        audit_rows,
        active_tags,
        no_receipt_association_source_ids(receipt_associations),
    )
    accountant_rows = merge_accountant_rows(preview_accountant_rows, manual_entries)
    report = replace(
        preparation.report,
        audit_rows=len(audit_rows),
        ignored_receipt_associations=len(
            association_exclusion_preparation.ignored_source_ids
        ),
        manual_entries=len(manual_entries),
        accountant_rows=len(accountant_rows),
        skipped_invalid_squashes=len(squash_issues),
        receipt_matching=receipt_link_preparation.summary,
        validation_issues=(
            preparation.report.validation_issues
            + association_exclusion_preparation.validation_issues
            + receipt_link_preparation.summary.validation_issues
            + squash_issues
        ),
    )
    for exclusion in report.configured_exclusions:
        LOGGER.info(
            "Skipped YNAB parent transaction %s (source %s): %s matched %r",
            exclusion.parent_transaction_id,
            exclusion.source_id,
            exclusion.reason,
            exclusion.rule,
        )
    _write_report(report, writer)
    if not apply:
        writer(
            f"Would rebuild {AUDIT_SHEET_NAME!r} with {report.audit_rows} Audit rows, "
            f"initialize {TENANCIES_SHEET_NAME!r}, {MANUAL_ENTRIES_SHEET_NAME!r}, "
            f"{RECEIPT_ASSOCIATIONS_SHEET_NAME!r}, and "
            f"{SQUASHED_SHEET_NAME!r} if missing, refresh "
            f"{ANNOTATIONS_SHEET_NAME!r}, and rebuild "
            f"{ACCOUNTANT_VIEW_SHEET_NAME!r} with {report.accountant_rows} rows "
            f"using {len(tenancies)} Tenancies rows and {len(manual_entries)} "
            "Manual Entries rows. "
            "Add --apply to write them."
        )
        return 0
    initialize_tenancies = tenancies_sheet_initializer or partial(
        initialize_tenancies_sheet, sheet_names=sheet_names
    )
    initialize_manual_entries = manual_entries_sheet_initializer or partial(
        initialize_manual_entries_sheet, sheet_names=sheet_names
    )
    initialize_receipt_associations = receipt_associations_sheet_initializer or partial(
        initialize_receipt_associations_sheet, sheet_names=sheet_names
    )
    initialize_squashed = squashed_sheet_initializer or partial(
        initialize_squashed_sheet, sheet_names=sheet_names
    )
    write_audit_sheet = audit_sheet_writer or partial(
        rebuild_audit_sheet, sheet_names=sheet_names
    )
    write_sheet_values = sheet_values_writer or partial(
        rebuild_sheet_values, sheet_names=sheet_names
    )
    tenancies_created = initialize_tenancies(
        sheets_service, settings.spreadsheet_id, TENANCIES_SHEET_NAME
    )
    manual_entries_created = initialize_manual_entries(
        sheets_service, settings.spreadsheet_id, MANUAL_ENTRIES_SHEET_NAME
    )
    receipt_associations_created = initialize_receipt_associations(
        sheets_service, settings.spreadsheet_id, RECEIPT_ASSOCIATIONS_SHEET_NAME
    )
    squashed_created = initialize_squashed(
        sheets_service, settings.spreadsheet_id, SQUASHED_SHEET_NAME
    )
    write_audit_sheet(
        sheets_service, settings.spreadsheet_id, AUDIT_SHEET_NAME, audit_rows
    )
    write_sheet_values(
        sheets_service,
        settings.spreadsheet_id,
        ANNOTATIONS_SHEET_NAME,
        annotation_sheet_values(annotations),
    )
    write_sheet_values(
        sheets_service,
        settings.spreadsheet_id,
        ACCOUNTANT_VIEW_SHEET_NAME,
        accountant_view_values(accountant_rows),
    )
    writer(
        f"Rebuilt {AUDIT_SHEET_NAME!r} with {report.audit_rows} Audit rows, "
        f"{ANNOTATIONS_SHEET_NAME!r} with {len(annotations)} rows, and "
        f"{ACCOUNTANT_VIEW_SHEET_NAME!r} with {len(accountant_rows)} rows."
    )
    if tenancies_created:
        writer(
            f"Created empty {TENANCIES_SHEET_NAME!r} tab. Add tenancy rows and "
            "run sync again to include tenant inflows."
        )
    if manual_entries_created:
        writer(
            f"Created empty {MANUAL_ENTRIES_SHEET_NAME!r} tab. Add non-YNAB "
            "entries there and run sync again to include them in Accountant View."
        )
    if receipt_associations_created:
        writer(
            f"Created empty {RECEIPT_ASSOCIATIONS_SHEET_NAME!r} tab. Add one row "
            "per YNAB source transaction with a receipt URL or Receipt Status."
        )
    if squashed_created:
        writer(
            f"Created empty {SQUASHED_SHEET_NAME!r} tab. Add the parent "
            "transaction IDs that should be squashed, then run sync again."
        )
    return 0


def _write_report(report: SyncReport, writer: Writer) -> None:
    writer("YNAB sync preflight")
    writer(f"Transactions retrieved: {report.transactions_retrieved}")
    writer(f"Eligible Audit rows: {report.audit_rows}")
    writer(f"Skipped deleted: {report.skipped_deleted}")
    writer(f"Skipped unapproved: {report.skipped_unapproved}")
    writer(f"Skipped uncleared: {report.skipped_uncleared}")
    writer(
        "Ignored Receipt Associations: "
        f"{report.ignored_receipt_associations}"
    )
    writer(f"Skipped transfers: {report.skipped_transfers}")
    writer(f"Skipped non-rental categories: {report.skipped_non_rental}")
    writer(f"Skipped uncategorized: {report.skipped_uncategorized}")
    writer(
        "Unmatched tenant inflows (Audit only): "
        f"{report.unmatched_tenant_inflows}"
    )
    writer(
        "Skipped configured category-group prefixes: "
        f"{report.skipped_configured_category_group_prefix}"
    )
    writer(
        "Skipped configured Ready-to-Assign payee IDs: "
        f"{report.skipped_configured_ready_to_assign_payee_id}"
    )
    writer(f"Manual Entries rows: {report.manual_entries}")
    writer(f"Accountant View rows: {report.accountant_rows}")
    writer(f"Skipped invalid squashes: {report.skipped_invalid_squashes}")
    receipt_matching = report.receipt_matching
    writer("Receipt matching:")
    writer(
        "Automatic receipt matches: "
        f"{receipt_matching.automatic_matches} "
        f"({receipt_matching.automatic_split_matches} split; "
        f"{receipt_matching.automatically_linked_source_rows} source rows linked)"
    )
    writer(
        "Manual receipt associations applied: "
        f"{receipt_matching.manual_associations_applied}"
    )
    writer(f"Ambiguous receipt files: {receipt_matching.ambiguous_receipts}")
    writer(f"Unmatched receipt files: {receipt_matching.unmatched_receipts}")
    writer(f"Unmatched Audit source rows: {receipt_matching.unmatched_audit_rows}")
    writer(
        "Unusable receipt filenames: "
        f"{receipt_matching.unusable_receipt_filenames}"
    )
    writer(
        "Unusable Audit rows for receipt matching: "
        f"{receipt_matching.unusable_audit_rows}"
    )
    if report.validation_issues:
        writer("Validation issues:")
        for issue in report.validation_issues:
            writer(f"- {issue}")


def _classify_account(
    transaction_id: str,
    transaction: Mapping[str, Any],
    accounts: Mapping[str, AccountInfo],
) -> tuple[AccountInfo | None, str | None, str | None]:
    """Return an Audit account classification or a clear validation issue."""
    account_id = transaction.get("account_id")
    if not isinstance(account_id, str) or not account_id:
        return None, None, f"{transaction_id}: missing account ID"
    account = accounts.get(account_id)
    if account is None:
        return None, None, f"{transaction_id}: unknown account ID {account_id}"
    transaction_type = ACCOUNT_TRANSACTION_TYPES.get(account.account_type)
    if transaction_type is None:
        return (
            None,
            None,
            f"{transaction_id}: unsupported account type {account.account_type!r}",
        )
    return account, transaction_type, None


def audit_sheet_values(rows: Sequence[AuditRow]) -> list[list[str | float | bool]]:
    """Return newest-first Google Sheets values for the rebuildable Audit tab."""
    values: list[list[str | float | bool]] = [list(AUDIT_HEADERS)]
    for row in sorted(rows, key=lambda audit_row: audit_row.transaction_date, reverse=True):
        values.append(
            [
                row.source_id,
                row.parent_transaction_id,
                row.parent_payee,
                float(row.parent_amount) if row.parent_amount is not None else "",
                row.transaction_date.isoformat(),
                row.unit,
                row.payee,
                row.transaction_type,
                row.account_name,
                row.account_type,
                row.type_1,
                row.type_2,
                float(row.amount),
                row.memo,
                row.category_group_name,
                row.category_name,
                row.cleared,
                row.flag_color or "",
                row.is_split,
                row.squash_split,
                "\n".join(row.receipt_urls),
                row.accountant_view_status,
            ]
        )
    return values


def apply_receipt_urls(
    audit_rows: Sequence[AuditRow],
    associations: Sequence[ReceiptAssociation],
    settings: AppConfig,
    drive_service: Any,
    drive_file_lister: DriveFileLister = list_files_in_folder_tree,
    whole_split_ineligible_parent_ids: Sequence[str] = (),
) -> ReceiptLinkPreparation:
    """Merge manual and unambiguous automatic receipt URLs into Audit rows."""
    from ynab2sheets.match_receipts import (
        AuditEntry,
        build_receipt_candidates,
        find_overridden_receipt_matches,
        format_overridden_receipt_match_warning,
        match_receipts,
        parse_receipt_files,
        receipt_file_url,
        resolved_manual_association_ids,
        without_manually_associated_files,
    )

    matchable_audit_rows = tuple(
        row
        for row in audit_rows
        if row.accountant_view_status != ACCOUNTANT_VIEW_STATUS_IGNORED
    )
    known_source_ids = {row.source_id for row in matchable_audit_rows}
    manually_associated_source_ids, manually_associated_file_ids = (
        resolved_manual_association_ids(
            associations,
            tuple(known_source_ids),
        )
    )
    receipt_urls_by_source: dict[str, set[str]] = defaultdict(set)
    issues: list[str] = []
    manual_resolutions: set[tuple[str, str]] = set()
    automatic_source_ids: set[str] = set()
    automatic_matches = 0
    automatic_split_matches = 0
    ambiguous_receipts = 0
    unmatched_receipts = 0
    unmatched_audit_rows = 0
    unusable_receipt_filenames = 0
    unusable_audit_rows = 0
    for association in associations:
        if association.source_id not in known_source_ids:
            issues.append(
                "Receipt Associations has unknown YNAB source ID "
                f"{association.source_id!r}"
            )
            continue
        if association.receipt_url:
            manual_resolutions.add((association.source_id, association.receipt_url))
            receipt_urls_by_source[association.source_id].add(association.receipt_url)
        elif association.receipt_status == NO_RECEIPT_STATUS:
            manual_resolutions.add((association.source_id, NO_RECEIPT_STATUS))

    audit_entries = tuple(
        AuditEntry(
            source_id=row.source_id,
            parent_transaction_id=row.parent_transaction_id,
            transaction_date=row.transaction_date,
            payee=row.payee,
            amount=row.amount,
            is_split=row.is_split,
            parent_payee=row.parent_payee,
            parent_amount=row.parent_amount,
        )
        for row in matchable_audit_rows
    )
    for year_text, folder_id in settings.receipt_folder_ids.items():
        year = int(year_text)
        candidates, _ = build_receipt_candidates(
            audit_entries,
            year,
            manually_associated_source_ids,
            whole_split_ineligible_parent_ids,
        )
        if not candidates and not associations:
            continue
        all_filenames = drive_file_lister(drive_service, folder_id)
        filenames = without_manually_associated_files(
            all_filenames, manually_associated_file_ids
        )
        receipts, _ = parse_receipt_files(filenames)
        all_receipts, _ = parse_receipt_files(all_filenames)
        for match in find_overridden_receipt_matches(
            all_receipts,
            audit_entries,
            year,
            settings.receipt_match_date_window_days,
            associations,
            whole_split_ineligible_parent_ids,
        ):
            LOGGER.warning(
                "%s",
                format_overridden_receipt_match_warning(match),
            )
        if not candidates:
            continue
        report = match_receipts(
            receipts,
            candidates,
            settings.receipt_match_date_window_days,
            manually_associated_source_ids=manually_associated_source_ids,
            manually_associated_receipt_file_ids=manually_associated_file_ids,
        )
        automatic_matches += len(report.matches)
        automatic_split_matches += sum(
            match.transaction.is_parent_candidate for match in report.matches
        )
        ambiguous_receipts += len(report.ambiguous_receipts)
        unmatched_receipts += len(report.unmatched_receipts)
        unmatched_audit_rows += len(report.unmatched_transactions)
        unusable_receipt_filenames += len(report.invalid_receipts)
        unusable_audit_rows += len(report.invalid_transactions)
        for match in report.matches:
            receipt_url = receipt_file_url(match.receipt.file_id)
            for source_id in match.transaction.source_ids:
                receipt_urls_by_source[source_id].add(receipt_url)
                automatic_source_ids.add(source_id)

    return ReceiptLinkPreparation(
        audit_rows=tuple(
            replace(
                row,
                receipt_urls=tuple(sorted(receipt_urls_by_source[row.source_id])),
            )
            for row in audit_rows
        ),
        summary=ReceiptMatchingSummary(
            automatic_matches=automatic_matches,
            automatic_split_matches=automatic_split_matches,
            automatically_linked_source_rows=len(automatic_source_ids),
            manual_associations_applied=len(manual_resolutions),
            ambiguous_receipts=ambiguous_receipts,
            unmatched_receipts=unmatched_receipts,
            unmatched_audit_rows=unmatched_audit_rows,
            unusable_receipt_filenames=unusable_receipt_filenames,
            unusable_audit_rows=unusable_audit_rows,
            validation_issues=tuple(sorted(set(issues))),
        ),
    )


def build_annotations(
    audit_rows: Sequence[AuditRow],
    existing_annotations: Mapping[str, Annotation],
) -> tuple[Annotation, ...]:
    """Retain tags for current IDs and preserve tagged, removed IDs as orphaned."""
    active_transaction_ids = frozenset(
        transaction_id
        for row in audit_rows
        for transaction_id in (row.parent_transaction_id, row.source_id)
    )
    active_annotations: list[Annotation] = []
    orphaned_annotations: list[Annotation] = []
    for annotation in existing_annotations.values():
        if not annotation.tag.strip():
            continue
        if annotation.transaction_id in active_transaction_ids:
            active_annotations.append(
                Annotation(
                    transaction_id=annotation.transaction_id,
                    tag=annotation.tag,
                    status="active",
                )
            )
            continue
        orphaned_annotations.append(
            Annotation(
                transaction_id=annotation.transaction_id,
                tag=annotation.tag,
                status="orphaned",
            )
        )
    return tuple(active_annotations + orphaned_annotations)


def prepare_accountant_rows(
    audit_rows: Sequence[AuditRow],
    tags: Mapping[str, str],
    no_receipt_source_ids: Sequence[str] = (),
) -> tuple[tuple[AccountantRow, ...], tuple[str, ...]]:
    """Build clean rows and reject marked splits with incompatible data."""
    included_audit_rows = tuple(
        row
        for row in audit_rows
        if row.accountant_view_status == ACCOUNTANT_VIEW_STATUS_INCLUDED
    )
    squashed_rows: dict[str, list[AuditRow]] = {}
    no_receipt_source_id_set = frozenset(no_receipt_source_ids)
    for row in included_audit_rows:
        if row.squash_split:
            squashed_rows.setdefault(row.parent_transaction_id, []).append(row)

    accountant_rows: list[AccountantRow] = []
    issues: list[str] = []
    processed_squashes: set[str] = set()
    for row in included_audit_rows:
        if not row.squash_split:
            accountant_rows.append(
                _accountant_row(
                    row,
                    _resolved_tag(row, tags),
                    receipt_status=_receipt_status(
                        row, no_receipt_source_id_set
                    ),
                )
            )
            continue
        if row.parent_transaction_id in processed_squashes:
            continue
        processed_squashes.add(row.parent_transaction_id)
        rows_to_squash = squashed_rows[row.parent_transaction_id]
        receipt_url_sets = {item.receipt_urls for item in rows_to_squash}
        if len(receipt_url_sets) != 1:
            issues.append(
                f"{row.parent_transaction_id}: cannot squash split with "
                "different receipt URLs"
            )
            continue
        receipt_statuses = {
            _receipt_status(item, no_receipt_source_id_set)
            for item in rows_to_squash
        }
        if len(receipt_statuses) != 1:
            issues.append(
                f"{row.parent_transaction_id}: cannot squash split with "
                "different receipt statuses"
            )
            continue
        category_types = {(item.type_1, item.type_2) for item in rows_to_squash}
        if len(category_types) != 1:
            categories = ", ".join(
                repr(_category_label(type_1, type_2))
                for type_1, type_2 in sorted(category_types)
            )
            issues.append(
                f"{row.parent_transaction_id}: cannot squash split with "
                f"multiple categories: {categories}"
            )
            continue
        split_tags = {_resolved_tag(item, tags) for item in rows_to_squash}
        if len(split_tags) != 1:
            rendered_tags = ", ".join(repr(tag) for tag in sorted(split_tags))
            issues.append(
                f"{row.parent_transaction_id}: cannot squash split with "
                f"multiple tags: {rendered_tags}"
            )
            continue
        accountant_rows.append(
            _accountant_row(
                row,
                split_tags.pop(),
                unit="Main",
                amount=sum((item.amount for item in rows_to_squash), Decimal(0)),
                receipt_status=receipt_statuses.pop(),
            )
        )
    return (
        tuple(
            sorted(
                accountant_rows,
                key=lambda accountant_row: accountant_row.transaction_date,
                reverse=True,
            )
        ),
        tuple(issues),
    )


def merge_accountant_rows(
    ynab_rows: Sequence[AccountantRow], manual_entries: Sequence[AccountantRow]
) -> tuple[AccountantRow, ...]:
    """Combine YNAB-derived and human-maintained rows in view date order."""
    return tuple(
        sorted(
            (*ynab_rows, *manual_entries),
            key=lambda accountant_row: accountant_row.transaction_date,
            reverse=True,
        )
    )


def annotation_sheet_values(rows: Sequence[Annotation]) -> list[list[str]]:
    """Return Google Sheets cell values for the preserved Annotations tab."""
    return [list(ANNOTATIONS_HEADERS)] + [
        [row.transaction_id, row.tag, row.status] for row in rows
    ]


def accountant_view_values(rows: Sequence[AccountantRow]) -> list[list[CellValue]]:
    """Return Google Sheets cell values for the clean Accountant View."""
    values: list[list[CellValue]] = [list(ACCOUNTANT_VIEW_HEADERS)]
    for row in rows:
        values.append(
            [
                row.transaction_date.isoformat(),
                row.unit,
                row.payee,
                row.type_1,
                row.type_2,
                row.tag,
                float(row.amount),
                "\n".join(row.receipt_urls),
                row.receipt_status,
                row.memo,
            ]
        )
    return values


def _accountant_row(
    audit_row: AuditRow,
    tag: str,
    *,
    unit: str | None = None,
    amount: Decimal | None = None,
    receipt_status: str = "",
) -> AccountantRow:
    """Project one raw Audit row into the clean Accountant View shape."""
    return AccountantRow(
        transaction_date=audit_row.transaction_date,
        unit=unit or audit_row.unit,
        payee=audit_row.payee,
        type_1=audit_row.type_1,
        type_2=audit_row.type_2,
        tag=tag,
        amount=audit_row.amount if amount is None else amount,
        receipt_urls=audit_row.receipt_urls,
        memo=audit_row.memo,
        receipt_status=receipt_status,
    )


def _receipt_status(
    audit_row: AuditRow, no_receipt_source_ids: frozenset[str]
) -> str:
    """Return the Accountant View receipt state for one YNAB-derived row."""
    if audit_row.receipt_urls:
        return LINKED_RECEIPT_STATUS
    if audit_row.source_id in no_receipt_source_ids:
        return NO_RECEIPT_STATUS
    if audit_row.amount < 0:
        return MISSING_RECEIPT_STATUS
    return ""


def _resolved_tag(audit_row: AuditRow, tags: Mapping[str, str]) -> str:
    """Return a source tag when present, otherwise inherit the parent tag."""
    return tags.get(audit_row.source_id, tags.get(audit_row.parent_transaction_id, ""))


def _category_label(type_1: str, type_2: str) -> str:
    """Render an Accountant category in the same notation used in YNAB."""
    return type_1 if not type_2 else f"{type_1} > {type_2}"


def _row_text(row: list[Any], column_index: int) -> str:
    """Return a Sheets row cell as text, using an empty string when absent."""
    if column_index >= len(row):
        return ""
    value = row[column_index]
    return value if isinstance(value, str) else ""


def _row_value(row: list[Any], column_index: int) -> Any:
    """Return one Sheets cell value, using an empty string when absent."""
    return row[column_index] if column_index < len(row) else ""


def rebuild_audit_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    rows: Sequence[AuditRow],
    *,
    sheet_names: set[str] | None = None,
) -> None:
    """Create, clear, and replace the tool-owned Audit tab's values."""
    rebuild_sheet_values(
        service,
        spreadsheet_id,
        sheet_name,
        audit_sheet_values(rows),
        sheet_names=sheet_names,
    )


def read_annotations_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    *,
    sheet_names: set[str] | None = None,
) -> Mapping[str, Annotation]:
    """Read manual tags from an existing Annotations tab, if it exists."""
    if sheet_name not in _known_sheet_names(service, spreadsheet_id, sheet_names):
        return {}
    response = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_name}'!A:C",
        majorDimension="ROWS",
    ).execute()
    values = response.get("values", [])
    if not values:
        return {}
    if values[0] not in (
        list(ANNOTATIONS_HEADERS),
        list(LEGACY_ANNOTATIONS_HEADERS),
    ):
        raise ValueError(
            f"{sheet_name!r} must begin with these headers: "
            f"{', '.join(ANNOTATIONS_HEADERS)}."
        )
    annotations: dict[str, Annotation] = {}
    for row_number, row in enumerate(values[1:], start=2):
        if not isinstance(row, list):
            raise TypeError(f"{sheet_name!r} row {row_number} is not valid.")
        transaction_id = _row_text(row, 0)
        if not transaction_id:
            continue
        if transaction_id in annotations:
            raise ValueError(
                f"{sheet_name!r} has duplicate YNAB transaction ID "
                f"{transaction_id!r}."
            )
        annotations[transaction_id] = Annotation(
            transaction_id=transaction_id,
            tag=_row_text(row, 1),
            status=_row_text(row, 2),
        )
    return annotations


def read_squashed_parent_ids_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    *,
    sheet_names: set[str] | None = None,
) -> frozenset[str]:
    """Read human-maintained split parent IDs, if the tab exists."""
    if sheet_name not in _known_sheet_names(service, spreadsheet_id, sheet_names):
        return frozenset()
    response = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_name}'!A:A",
        majorDimension="ROWS",
    ).execute()
    values = response.get("values", [])
    if not values:
        return frozenset()
    if values[0] != list(SQUASHED_HEADERS):
        raise ValueError(
            f"{sheet_name!r} must begin with these headers: "
            f"{', '.join(SQUASHED_HEADERS)}."
        )
    parent_transaction_ids: set[str] = set()
    for row_number, row in enumerate(values[1:], start=2):
        if not isinstance(row, list):
            raise TypeError(f"{sheet_name!r} row {row_number} is not valid.")
        parent_transaction_id = _row_text(row, 0)
        if not parent_transaction_id:
            continue
        if parent_transaction_id in parent_transaction_ids:
            raise ValueError(
                f"{sheet_name!r} has duplicate YNAB parent transaction ID "
                f"{parent_transaction_id!r}."
            )
        parent_transaction_ids.add(parent_transaction_id)
    return frozenset(parent_transaction_ids)


def read_tenancies_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    *,
    sheet_names: set[str] | None = None,
) -> tuple[Tenancy, ...]:
    """Read and validate human-maintained effective-dated tenancy records."""
    if sheet_name not in _known_sheet_names(service, spreadsheet_id, sheet_names):
        return ()
    response = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_name}'!A:D",
        majorDimension="ROWS",
    ).execute()
    values = response.get("values", [])
    if not values:
        return ()
    if values[0] != list(TENANCIES_HEADERS):
        raise ValueError(
            f"{sheet_name!r} must begin with these headers: "
            f"{', '.join(TENANCIES_HEADERS)}."
        )

    tenancies: list[Tenancy] = []
    for row_number, row in enumerate(values[1:], start=2):
        if not isinstance(row, list):
            raise TypeError(f"{sheet_name!r} row {row_number} is not valid.")
        if not any(_row_text(row, index) for index in range(4)):
            continue
        payee = _row_text(row, 0)
        unit = _normalize_tenancy_unit(row, row_number, sheet_name)
        start_date = _parse_iso_date(_row_text(row, 2), sheet_name, row_number)
        end_date_text = _row_text(row, 3)
        end_date = (
            _parse_iso_date(end_date_text, sheet_name, row_number)
            if end_date_text
            else None
        )
        if not payee:
            raise ValueError(f"{sheet_name!r} row {row_number} has no payee.")
        if end_date is not None and end_date < start_date:
            raise ValueError(
                f"{sheet_name!r} row {row_number} ends before it starts."
            )
        tenancies.append(Tenancy(payee, unit, start_date, end_date))

    _validate_tenancy_ranges(tenancies, sheet_name)
    return tuple(tenancies)


def read_manual_entries_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    *,
    sheet_names: set[str] | None = None,
) -> tuple[AccountantRow, ...]:
    """Read human-maintained rows that supplement the Accountant View."""
    if sheet_name not in _known_sheet_names(service, spreadsheet_id, sheet_names):
        return ()
    response = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_name}'!A:I",
        majorDimension="ROWS",
        valueRenderOption="UNFORMATTED_VALUE",
        dateTimeRenderOption="FORMATTED_STRING",
    ).execute()
    values = response.get("values", [])
    if not values:
        return ()
    if values[0] != list(MANUAL_ENTRIES_HEADERS):
        raise ValueError(
            f"{sheet_name!r} must begin with these headers: "
            f"{', '.join(MANUAL_ENTRIES_HEADERS)}."
        )

    entries: list[AccountantRow] = []
    for row_number, row in enumerate(values[1:], start=2):
        if not isinstance(row, list):
            raise TypeError(f"{sheet_name!r} row {row_number} is not valid.")
        if all(_row_value(row, index) in ("", None) for index in range(9)):
            continue
        entries.append(
            AccountantRow(
                transaction_date=_parse_iso_date(
                    _row_text(row, 0), sheet_name, row_number
                ),
                unit=_normalize_unit(_row_value(row, 1), sheet_name, row_number),
                payee=_required_manual_entry_text(row, 2, "Payee", sheet_name, row_number),
                type_1=_required_manual_entry_text(
                    row, 3, "Type 1", sheet_name, row_number
                ),
                type_2=_row_text(row, 4),
                tag=_row_text(row, 5),
                amount=_parse_manual_entry_amount(
                    _row_value(row, 6), sheet_name, row_number
                ),
                receipt_urls=tuple(
                    receipt_url.strip()
                    for receipt_url in _row_text(row, 7).splitlines()
                    if receipt_url.strip()
                ),
                memo=_row_text(row, 8),
            )
        )
    return tuple(entries)


def read_receipt_associations_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    *,
    sheet_names: set[str] | None = None,
) -> tuple[ReceiptAssociation, ...]:
    """Read human-maintained receipt links, or no links when the tab is absent."""
    if sheet_name not in _known_sheet_names(service, spreadsheet_id, sheet_names):
        return ()
    response = (
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=spreadsheet_id,
            range=f"'{sheet_name}'!A:C",
            majorDimension="ROWS",
        )
        .execute()
    )
    values = response.get("values", [])
    if not values:
        return ()
    if values[0] != list(RECEIPT_ASSOCIATIONS_HEADERS):
        raise ValueError(
            f"{sheet_name!r} must begin with these headers: "
            f"{', '.join(RECEIPT_ASSOCIATIONS_HEADERS)}."
        )
    associations: list[ReceiptAssociation] = []
    for row_number, row in enumerate(values[1:], start=2):
        if not isinstance(row, list):
            raise TypeError(f"{sheet_name!r} row {row_number} is not valid.")
        if not any(_row_text(row, index) for index in range(3)):
            continue
        source_id = _row_text(row, 0)
        if not source_id:
            raise ValueError(
                f"{sheet_name!r} row {row_number} has receipt data but no "
                "YNAB source ID."
            )
        receipt_url = _row_text(row, 1)
        receipt_status = _row_text(row, 2)
        if receipt_status and receipt_status not in RECEIPT_ASSOCIATION_STATUSES:
            raise ValueError(
                f"{sheet_name!r} row {row_number} has unsupported Receipt Status "
                f"{receipt_status!r}; use one of: "
                f"{', '.join(sorted(RECEIPT_ASSOCIATION_STATUSES))}."
            )
        if receipt_url and receipt_status:
            raise ValueError(
                f"{sheet_name!r} row {row_number} cannot have both a Receipt URL "
                "and Receipt Status."
            )
        if not receipt_url and not receipt_status:
            raise ValueError(
                f"{sheet_name!r} row {row_number} needs a Receipt URL or Receipt "
                "Status."
            )
        associations.append(
            ReceiptAssociation(
                source_id=source_id,
                receipt_url=receipt_url,
                receipt_status=receipt_status,
            )
        )
    resolution_types_by_source: dict[str, set[str]] = defaultdict(set)
    for association in associations:
        resolution_type = "Receipt URL" if association.receipt_url else association.receipt_status
        resolution_types_by_source[association.source_id].add(resolution_type)
    conflicting_source_ids = {
        source_id
        for source_id, resolution_types in resolution_types_by_source.items()
        if len(resolution_types) > 1
    }
    if conflicting_source_ids:
        raise ValueError(
            f"{sheet_name!r} has conflicting receipt resolutions for YNAB source "
            "ID(s): "
            f"{', '.join(sorted(conflicting_source_ids))}."
        )
    return tuple(associations)


def _normalize_tenancy_unit(row: list[Any], row_number: int, sheet_name: str) -> str:
    """Return one canonical tenancy unit from a forgiving Sheets cell value."""
    return _normalize_unit(_row_value(row, 1), sheet_name, row_number)


def _normalize_unit(value: Any, sheet_name: str, row_number: int) -> str:
    """Return one canonical Accountant View unit from a Sheets cell value."""
    if isinstance(value, bool):
        value = ""
    if isinstance(value, int):
        value = str(value)
    elif isinstance(value, float) and value.is_integer():
        value = str(int(value))
    if not isinstance(value, str):
        value = ""
    normalized = value.strip()
    if normalized.casefold() == "main":
        return "Main"
    try:
        unit = int(normalized)
    except ValueError:
        unit = 0
    if 1 <= unit <= 4:
        return str(unit)
    raise ValueError(
        f"{sheet_name!r} row {row_number} has invalid unit {value!r}. "
        "Use Main or a number from 1 to 4."
    )


def _required_manual_entry_text(
    row: list[Any],
    column_index: int,
    column_name: str,
    sheet_name: str,
    row_number: int,
) -> str:
    """Return one required Manual Entries text cell."""
    value = _row_text(row, column_index).strip()
    if value:
        return value
    raise ValueError(
        f"{sheet_name!r} row {row_number} has no {column_name}."
    )


def _parse_manual_entry_amount(value: Any, sheet_name: str, row_number: int) -> Decimal:
    """Parse one required finite Manual Entries amount."""
    if isinstance(value, bool):
        value = ""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise ValueError(
            f"{sheet_name!r} row {row_number} has invalid Amount {value!r}."
        ) from error
    if not amount.is_finite():
        raise ValueError(
            f"{sheet_name!r} row {row_number} has invalid Amount {value!r}."
        )
    return amount


def _parse_iso_date(value: str, sheet_name: str, row_number: int) -> date:
    """Parse one required ISO 8601 date from a human-owned tab."""
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(
            f"{sheet_name!r} row {row_number} has invalid ISO date {value!r}."
        ) from error


def _validate_tenancy_ranges(
    tenancies: Sequence[Tenancy], sheet_name: str
) -> None:
    """Reject overlapping effective dates for a payee before any sync writes."""
    by_payee: dict[str, list[Tenancy]] = {}
    for tenancy in tenancies:
        by_payee.setdefault(tenancy.payee, []).append(tenancy)
    for payee, payee_tenancies in by_payee.items():
        has_previous_tenancy = False
        previous_end: date | None = None
        for tenancy in sorted(payee_tenancies, key=lambda item: item.start_date):
            if has_previous_tenancy and (
                previous_end is None or tenancy.start_date <= previous_end
            ):
                raise ValueError(
                    f"{sheet_name!r} has overlapping tenancies for payee {payee!r}."
                )
            previous_end = tenancy.end_date
            has_previous_tenancy = True


def resolve_tenancy(
    payee: str, transaction_date: date, tenancies: Sequence[Tenancy]
) -> Tenancy | None:
    """Return the one effective-dated tenancy matching a transaction."""
    for tenancy in tenancies:
        if tenancy.payee != payee or transaction_date < tenancy.start_date:
            continue
        if tenancy.end_date is None or transaction_date <= tenancy.end_date:
            return tenancy
    return None


def initialize_tenancies_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    *,
    sheet_names: set[str] | None = None,
) -> bool:
    """Create a blank human-owned Tenancies tab only when it is missing."""
    return _initialize_human_sheet(
        service,
        spreadsheet_id,
        sheet_name,
        TENANCIES_HEADERS,
        sheet_names=sheet_names,
    )


def initialize_manual_entries_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    *,
    sheet_names: set[str] | None = None,
) -> bool:
    """Create a blank human-owned Manual Entries tab when it is missing."""
    return _initialize_human_sheet(
        service,
        spreadsheet_id,
        sheet_name,
        MANUAL_ENTRIES_HEADERS,
        sheet_names=sheet_names,
    )


def initialize_receipt_associations_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    *,
    sheet_names: set[str] | None = None,
) -> bool:
    """Create a blank human-owned receipt-association tab when it is missing."""
    return _initialize_human_sheet(
        service,
        spreadsheet_id,
        sheet_name,
        RECEIPT_ASSOCIATIONS_HEADERS,
        sheet_names=sheet_names,
    )


def initialize_squashed_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    *,
    sheet_names: set[str] | None = None,
) -> bool:
    """Create a blank human-owned Squashed tab when it is missing."""
    return _initialize_human_sheet(
        service,
        spreadsheet_id,
        sheet_name,
        SQUASHED_HEADERS,
        sheet_names=sheet_names,
    )


def _initialize_human_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    headers: Sequence[str],
    *,
    sheet_names: set[str] | None = None,
) -> bool:
    """Create one human-owned tab and its headers without touching an existing tab."""
    known_sheet_names = _known_sheet_names(service, spreadsheet_id, sheet_names)
    if sheet_name in known_sheet_names:
        return False
    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": sheet_name}}}]},
    ).execute()
    service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_name}'!A1",
        valueInputOption="RAW",
        body={"majorDimension": "ROWS", "values": [list(headers)]},
    ).execute()
    known_sheet_names.add(sheet_name)
    return True


def rebuild_sheet_values(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    values: Sequence[Sequence[CellValue]],
    *,
    sheet_names: set[str] | None = None,
) -> None:
    """Create, clear, and replace a tool-owned tab's values."""
    _ensure_sheet(
        service,
        spreadsheet_id,
        sheet_name,
        sheet_names=sheet_names,
    )
    service.spreadsheets().values().clear(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_name}'",
        body={},
    ).execute()
    service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_name}'!A1",
        valueInputOption="RAW",
        body={"majorDimension": "ROWS", "values": values},
    ).execute()


def _sheet_names(service: Any, spreadsheet_id: str) -> set[str]:
    """Return the titles of all tabs in the configured spreadsheet."""
    response = service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        fields="sheets(properties(title))",
    ).execute()
    return {
        title
        for sheet in response.get("sheets", [])
        if isinstance((title := sheet.get("properties", {}).get("title")), str)
    }


def _known_sheet_names(
    service: Any,
    spreadsheet_id: str,
    sheet_names: set[str] | None,
) -> set[str]:
    """Return a supplied sheet catalog or load one for a standalone operation."""
    return sheet_names if sheet_names is not None else _sheet_names(service, spreadsheet_id)


def _ensure_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    *,
    sheet_names: set[str] | None = None,
) -> None:
    """Create a tool-owned tab when the configured spreadsheet lacks it."""
    known_sheet_names = _known_sheet_names(service, spreadsheet_id, sheet_names)
    if sheet_name in known_sheet_names:
        return
    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": sheet_name}}}]},
    ).execute()
    known_sheet_names.add(sheet_name)
