"""Read rental transactions from YNAB and rebuild a raw Google Sheets Audit tab."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ynab2sheets.config import AppConfig
from ynab2sheets.rename_receipts import get_google_services

API_BASE_URL = "https://api.ynab.com/v1"
CLEARED_STATUSES = frozenset({"cleared", "reconciled"})
ACCOUNT_TRANSACTION_TYPES = {
    "checking": "Debit",
    "savings": "Debit",
    "cash": "Debit",
    "creditCard": "Credit",
}
JsonResponse = Mapping[str, Any]
JsonGetter = Callable[[str, Mapping[str, str]], JsonResponse]
Writer = Callable[[str], None]
ClientFactory = Callable[[str], "YnabClient"]
GoogleServicesFactory = Callable[[Path, Path], tuple[Any, Any]]
AuditSheetWriter = Callable[[Any, str, str, Sequence["AuditRow"]], None]
AUDIT_SHEET_NAME = "Audit"
AUDIT_HEADERS = (
    "YNAB Source ID",
    "YNAB Parent Transaction ID",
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
)


class YnabApiError(RuntimeError):
    """A response or connectivity problem while reading YNAB data."""


@dataclass(frozen=True)
class CategoryInfo:
    """Category metadata needed to classify a YNAB transaction."""

    category_id: str
    group_name: str
    category_name: str


@dataclass(frozen=True)
class AccountInfo:
    """Account metadata used to label a future Audit row."""

    account_id: str
    account_name: str
    account_type: str


@dataclass(frozen=True)
class AuditRow:
    """One eligible YNAB transaction or subtransaction for a future Audit tab."""

    source_id: str
    parent_transaction_id: str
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


@dataclass(frozen=True)
class SyncReport:
    """Counts and validation problems from a read-only YNAB sync preflight."""

    transactions_retrieved: int
    audit_rows: int
    skipped_deleted: int
    skipped_unapproved: int
    skipped_uncleared: int
    skipped_ignored: int
    skipped_transfers: int
    skipped_non_rental: int
    skipped_uncategorized: int
    validation_issues: tuple[str, ...]


@dataclass(frozen=True)
class SyncPreparation:
    """The future Audit rows and report resulting from one YNAB read."""

    audit_rows: tuple[AuditRow, ...]
    report: SyncReport


def load_access_token(path: Path) -> str:
    """Read a non-empty YNAB personal access token from a local file."""
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as error:
        raise YnabApiError(f"YNAB access token file not found: {path}") from error
    if not token:
        raise YnabApiError(f"YNAB access token file is empty: {path}")
    return token


def _default_json_get(url: str, headers: Mapping[str, str]) -> JsonResponse:
    request = Request(url, headers=dict(headers), method="GET")
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except HTTPError as error:
        raise YnabApiError(f"YNAB API returned HTTP {error.code}.") from error
    except URLError as error:
        raise YnabApiError(f"Could not reach the YNAB API: {error.reason}") from error
    except json.JSONDecodeError as error:
        raise YnabApiError("YNAB API returned invalid JSON.") from error
    if not isinstance(payload, dict):
        raise YnabApiError("YNAB API returned an unexpected response.")
    return payload


class YnabClient:
    """Small read-only client for YNAB's v1 API."""

    def __init__(self, access_token: str, json_get: JsonGetter = _default_json_get):
        self._headers = {"Authorization": f"Bearer {access_token}"}
        self._json_get = json_get

    def fetch_categories(self, plan_id: str) -> dict[str, CategoryInfo]:
        """Return every category keyed by ID, including archived categories."""
        data = self._get_data(f"plans/{plan_id}/categories")
        groups = _mapping_list(data, "category_groups", "categories response")
        categories: dict[str, CategoryInfo] = {}
        for group in groups:
            group_name = _required_text(group, "name", "category group")
            for category in _mapping_list(group, "categories", "category group"):
                category_id = _required_text(category, "id", "category")
                categories[category_id] = CategoryInfo(
                    category_id=category_id,
                    group_name=group_name,
                    category_name=_required_text(category, "name", "category"),
                )
        return categories

    def fetch_accounts(self, plan_id: str) -> dict[str, AccountInfo]:
        """Return every account keyed by ID."""
        data = self._get_data(f"plans/{plan_id}/accounts")
        accounts: dict[str, AccountInfo] = {}
        for account in _mapping_list(data, "accounts", "accounts response"):
            account_id = _required_text(account, "id", "account")
            accounts[account_id] = AccountInfo(
                account_id=account_id,
                account_name=_required_text(account, "name", "account"),
                account_type=_required_text(account, "type", "account"),
            )
        return accounts

    def fetch_transactions(self, plan_id: str) -> list[Mapping[str, Any]]:
        """Return all non-pending transactions for the configured YNAB plan."""
        data = self._get_data(f"plans/{plan_id}/transactions")
        return _mapping_list(data, "transactions", "transactions response")

    def _get_data(self, path: str) -> Mapping[str, Any]:
        payload = self._json_get(f"{API_BASE_URL}/{path}", self._headers)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise YnabApiError("YNAB API response did not contain a data object.")
        return data


def _mapping_list(
    value: Mapping[str, Any], key: str, context: str
) -> list[Mapping[str, Any]]:
    items = value.get(key)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise YnabApiError(f"YNAB {context} did not contain a valid {key} list.")
    return items


def _required_text(value: Mapping[str, Any], key: str, context: str) -> str:
    text = value.get(key)
    if not isinstance(text, str) or not text:
        raise YnabApiError(f"YNAB {context} did not contain a valid {key}.")
    return text


def _parse_unit(group_name: str, prefix: str) -> str | None:
    if not group_name.startswith(prefix):
        return None
    suffix = group_name.removeprefix(prefix)
    if suffix == "Main":
        return "Main"
    if suffix in {"Unit 01", "Unit 02", "Unit 03", "Unit 04"}:
        return suffix[-2:]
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


def prepare_audit_rows(
    transactions: list[Mapping[str, Any]],
    categories: Mapping[str, CategoryInfo],
    accounts: Mapping[str, AccountInfo],
    settings: AppConfig,
) -> SyncPreparation:
    """Filter and normalize YNAB data into future Audit rows without writing it."""
    rows: list[AuditRow] = []
    issues: list[str] = []
    skipped = {
        "deleted": 0,
        "unapproved": 0,
        "uncleared": 0,
        "ignored": 0,
        "transfers": 0,
        "non_rental": 0,
        "uncategorized": 0,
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
        if transaction.get("flag_color") == settings.ynab_ignore_flag:
            skipped["ignored"] += 1
            continue
        if transaction.get("transfer_account_id") is not None:
            skipped["transfers"] += 1
            continue

        transaction_id = _required_text(transaction, "id", "transaction")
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
            category_id = entry.get("category_id")
            if not isinstance(category_id, str) or not category_id:
                skipped["uncategorized"] += 1
                continue
            category = categories.get(category_id)
            if category is None:
                issues.append(f"{transaction_id}: unknown category ID {category_id}")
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
            source_id = _required_text(entry, "id", "transaction entry")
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
                    squash_split=(
                        is_split and flag_color == settings.ynab_squash_split_flag
                    ),
                )
            )

    report = SyncReport(
        transactions_retrieved=len(transactions),
        audit_rows=len(rows),
        skipped_deleted=skipped["deleted"],
        skipped_unapproved=skipped["unapproved"],
        skipped_uncleared=skipped["uncleared"],
        skipped_ignored=skipped["ignored"],
        skipped_transfers=skipped["transfers"],
        skipped_non_rental=skipped["non_rental"],
        skipped_uncategorized=skipped["uncategorized"],
        validation_issues=tuple(issues),
    )
    return SyncPreparation(audit_rows=tuple(rows), report=report)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register options for previewing or rebuilding the Audit tab."""
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Rebuild the Audit tab in Google Sheets after the YNAB preflight.",
    )


def run(
    args: argparse.Namespace,
    writer: Writer = print,
    client_factory: ClientFactory = YnabClient,
    google_services_factory: GoogleServicesFactory = get_google_services,
    audit_sheet_writer: AuditSheetWriter | None = None,
) -> int:
    """Preview or rebuild the raw Audit tab from the configured YNAB plan."""
    settings: AppConfig = args.settings
    client = client_factory(load_access_token(settings.ynab_access_token_path))
    categories = client.fetch_categories(settings.ynab_budget_id)
    accounts = client.fetch_accounts(settings.ynab_budget_id)
    transactions = client.fetch_transactions(settings.ynab_budget_id)
    preparation = prepare_audit_rows(transactions, categories, accounts, settings)
    _write_report(preparation.report, writer)
    if not getattr(args, "apply", False):
        writer(
            f"Would rebuild {AUDIT_SHEET_NAME!r} with "
            f"{preparation.report.audit_rows} Audit rows. Add --apply to write it."
        )
        return 0
    _, sheets_service = google_services_factory(
        settings.credentials_path, settings.token_path
    )
    write_audit_sheet = audit_sheet_writer or rebuild_audit_sheet
    write_audit_sheet(
        sheets_service,
        settings.spreadsheet_id,
        AUDIT_SHEET_NAME,
        preparation.audit_rows,
    )
    writer(
        f"Rebuilt {AUDIT_SHEET_NAME!r} with "
        f"{preparation.report.audit_rows} Audit rows."
    )
    return 0


def _write_report(report: SyncReport, writer: Writer) -> None:
    writer("YNAB sync preflight")
    writer(f"Transactions retrieved: {report.transactions_retrieved}")
    writer(f"Eligible Audit rows: {report.audit_rows}")
    writer(f"Skipped deleted: {report.skipped_deleted}")
    writer(f"Skipped unapproved: {report.skipped_unapproved}")
    writer(f"Skipped uncleared: {report.skipped_uncleared}")
    writer(f"Skipped ignored flag: {report.skipped_ignored}")
    writer(f"Skipped transfers: {report.skipped_transfers}")
    writer(f"Skipped non-rental categories: {report.skipped_non_rental}")
    writer(f"Skipped uncategorized: {report.skipped_uncategorized}")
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
    """Return Google Sheets cell values for the raw, rebuildable Audit tab."""
    values: list[list[str | float | bool]] = [list(AUDIT_HEADERS)]
    for row in rows:
        values.append(
            [
                row.source_id,
                row.parent_transaction_id,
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
            ]
        )
    return values


def rebuild_audit_sheet(
    service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    rows: Sequence[AuditRow],
) -> None:
    """Create, clear, and replace the tool-owned Audit tab's values."""
    _ensure_audit_sheet(service, spreadsheet_id, sheet_name)
    service.spreadsheets().values().clear(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_name}'",
        body={},
    ).execute()
    service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_name}'!A1",
        valueInputOption="RAW",
        body={"majorDimension": "ROWS", "values": audit_sheet_values(rows)},
    ).execute()


def _ensure_audit_sheet(service: Any, spreadsheet_id: str, sheet_name: str) -> None:
    """Create the Audit tab when the configured spreadsheet does not have it."""
    response = service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        fields="sheets(properties(title))",
    ).execute()
    sheets = response.get("sheets", [])
    if any(
        sheet.get("properties", {}).get("title") == sheet_name for sheet in sheets
    ):
        return
    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": sheet_name}}}]},
    ).execute()
