"""Rename Google Drive receipts referenced by a Ledger workbook.

The command is intentionally a dry run unless --apply is supplied.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable
from urllib.parse import urlparse
from xml.etree import ElementTree as ET
from zipfile import ZipFile

if TYPE_CHECKING:
    from googleapiclient.discovery import Resource

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
DRIVE_FILE_ID_PATTERN = re.compile(r"/d/([A-Za-z0-9_-]+)")
INVALID_FILENAME_CHARACTERS = re.compile(r'[\\/:*?"<>|]+')
WHITESPACE = re.compile(r"\s+")
SPREADSHEET_NAMESPACE = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
RELATIONSHIPS_NAMESPACE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
)
PACKAGE_RELATIONSHIPS_NAMESPACE = (
    "http://schemas.openxmlformats.org/package/2006/relationships"
)
NAMESPACES = {"main": SPREADSHEET_NAMESPACE}


@dataclass(frozen=True)
class LedgerRow:
    """The fields used to name a receipt for one ledger row."""

    row_number: int
    transaction_date: date
    payee: str
    amount: float
    memo: str
    drive_file_id: str


@dataclass(frozen=True)
class RenamePlan:
    """One Drive file and the name it should receive."""

    drive_file_id: str
    row_numbers: tuple[int, ...]
    proposed_stem: str
    amount: float


def parse_drive_file_id(link: str) -> str | None:
    """Extract a Drive file ID from a normal Google Drive file URL."""
    match = DRIVE_FILE_ID_PATTERN.search(urlparse(link).path)
    return match.group(1) if match else None


def clean_filename_part(value: str, fallback: str) -> str:
    """Create a readable, filesystem-safe filename component."""
    value = INVALID_FILENAME_CHARACTERS.sub(" ", value)
    value = WHITESPACE.sub(" ", value).strip(" .-–—")
    return value[:80] or fallback


def format_amount(amount: float) -> str:
    """Format an absolute ledger amount for a receipt filename."""
    return f"{abs(amount):,.2f}".replace(",", "")


def make_receipt_stem(
    transaction_date: date, payee: str, amount: float, memo: str
) -> str:
    """Return the standardized stem, without a filename extension."""
    return " — ".join(
        (
            transaction_date.isoformat(),
            clean_filename_part(payee, "Unknown payee"),
            format_amount(amount),
            clean_filename_part(memo, "receipt"),
        )
    )


def excel_serial_to_date(value: str) -> date:
    """Convert an Excel serial date (1900 date system) to a calendar date."""
    return (datetime(1899, 12, 30) + timedelta(days=float(value))).date()


def read_xlsx_sheet(path: Path, sheet_name: str) -> list[dict[str, str]]:
    """Read stored values from an XLSX worksheet without modifying the workbook."""
    with ZipFile(path) as workbook:
        shared_strings = _read_shared_strings(workbook)
        sheet_path = _find_sheet_path(workbook, sheet_name)
        root = ET.fromstring(workbook.read(sheet_path))
        rows: list[dict[str, str]] = []
        for row in root.findall(".//main:sheetData/main:row", NAMESPACES):
            values: dict[str, str] = {}
            for cell in row.findall("main:c", NAMESPACES):
                reference = cell.attrib.get("r", "")
                column = re.match(r"[A-Z]+", reference)
                if column:
                    values[column.group()] = _cell_value(cell, shared_strings)
            if values:
                values["_row_number"] = row.attrib["r"]
                rows.append(values)
        return rows


def _read_shared_strings(workbook: ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in workbook.namelist():
        return []
    root = ET.fromstring(workbook.read("xl/sharedStrings.xml"))
    return [
        "".join(text.text or "" for text in item.findall(".//main:t", NAMESPACES))
        for item in root.findall("main:si", NAMESPACES)
    ]


def _find_sheet_path(workbook: ZipFile, sheet_name: str) -> str:
    root = ET.fromstring(workbook.read("xl/workbook.xml"))
    relationship_id = None
    for sheet in root.findall(".//main:sheet", NAMESPACES):
        if sheet.attrib["name"] == sheet_name:
            relationship_id = sheet.attrib[f"{{{RELATIONSHIPS_NAMESPACE}}}id"]
            break
    if relationship_id is None:
        raise ValueError(f"Workbook has no sheet named {sheet_name!r}.")
    relationships = ET.fromstring(workbook.read("xl/_rels/workbook.xml.rels"))
    for relationship in relationships:
        if relationship.attrib["Id"] == relationship_id:
            return "xl/" + relationship.attrib["Target"]
    raise ValueError(f"Cannot resolve worksheet {sheet_name!r}.")


def _cell_value(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = cell.attrib.get("t")
    if cell_type == "inlineStr":
        return "".join(text.text or "" for text in cell.findall(".//main:t", NAMESPACES))
    value = cell.find("main:v", NAMESPACES)
    if value is None or value.text is None:
        return ""
    if cell_type == "s":
        return shared_strings[int(value.text)]
    return value.text


def ledger_rows_for_year(rows: Iterable[dict[str, str]], year: int) -> list[LedgerRow]:
    """Select Ledger rows in a year with a valid Google Drive receipt link."""
    selected: list[LedgerRow] = []
    for row in rows:
        if row.get("_row_number") in {"1", "2"}:
            continue
        drive_file_id = parse_drive_file_id(row.get("K", ""))
        if not drive_file_id or not row.get("A"):
            continue
        transaction_date = excel_serial_to_date(row["A"])
        if transaction_date.year != year:
            continue
        selected.append(
            LedgerRow(
                row_number=int(row["_row_number"]),
                transaction_date=transaction_date,
                payee=row.get("C", ""),
                amount=float(row.get("H", "0") or 0),
                memo=row.get("J", ""),
                drive_file_id=drive_file_id,
            )
        )
    return selected


def create_rename_plans(rows: Iterable[LedgerRow]) -> list[RenamePlan]:
    """Group duplicate receipt links and make one unambiguous name per Drive file."""
    grouped: dict[str, list[LedgerRow]] = defaultdict(list)
    for row in rows:
        grouped[row.drive_file_id].append(row)

    plans: list[RenamePlan] = []
    for file_id, linked_rows in grouped.items():
        first = linked_rows[0]
        dates = {row.transaction_date for row in linked_rows}
        payees = {row.payee.strip() for row in linked_rows}
        if len(dates) != 1 or len(payees) != 1:
            numbers = ", ".join(str(row.row_number) for row in linked_rows)
            raise ValueError(
                f"Drive file {file_id} is linked by incompatible Ledger rows: {numbers}."
            )
        total_amount = sum(row.amount for row in linked_rows)
        memo = next((row.memo for row in linked_rows if row.memo.strip()), "receipt")
        plans.append(
            RenamePlan(
                drive_file_id=file_id,
                row_numbers=tuple(row.row_number for row in linked_rows),
                proposed_stem=make_receipt_stem(
                    first.transaction_date, first.payee, total_amount, memo
                ),
                amount=total_amount,
            )
        )
    return sorted(plans, key=lambda plan: (plan.proposed_stem, plan.drive_file_id))


def get_drive_service(credentials_path: Path, token_path: Path) -> Resource:
    """Authorize a local installed application to read and rename Drive files."""
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as error:
        raise RuntimeError(
            "Google API dependencies are missing. Run `python -m pip install -e .`."
        ) from error

    credentials: Any | None = None
    if token_path.exists():
        credentials = Credentials.from_authorized_user_file(token_path, [DRIVE_SCOPE])
    if credentials and credentials.expired and credentials.refresh_token:
        credentials.refresh(Request())
    if not credentials or not credentials.valid:
        flow = InstalledAppFlow.from_client_secrets_file(credentials_path, [DRIVE_SCOPE])
        credentials = flow.run_local_server(port=0)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(credentials.to_json(), encoding="utf-8")
    return build("drive", "v3", credentials=credentials)


def rename_receipts(service: Resource, plans: Iterable[RenamePlan], apply: bool) -> int:
    """Print planned renames; apply them only when explicitly requested."""
    changes = 0
    for plan in plans:
        file_data = (
            service.files()
            .get(fileId=plan.drive_file_id, fields="id,name,mimeType")
            .execute()
        )
        old_name = file_data["name"]
        suffix = Path(old_name).suffix
        new_name = plan.proposed_stem + suffix
        row_numbers = ", ".join(str(number) for number in plan.row_numbers)
        if old_name == new_name:
            print(f"UNCHANGED rows {row_numbers}: {old_name}")
            continue
        action = "RENAME" if apply else "WOULD RENAME"
        print(f"{action} rows {row_numbers}: {old_name} -> {new_name}")
        if apply:
            service.files().update(
                fileId=plan.drive_file_id, body={"name": new_name}, fields="id,name"
            ).execute()
        changes += 1
    return changes


def parse_args(arguments: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True, help="Path to the XLSX ledger.")
    parser.add_argument("--credentials", type=Path, required=True, help="OAuth client JSON.")
    parser.add_argument("--token", type=Path, required=True, help="Local OAuth token path.")
    parser.add_argument("--year", type=int, default=2026, help="Ledger year to process.")
    parser.add_argument("--sheet", default="Ledger", help="Worksheet name (default: Ledger).")
    parser.add_argument("--apply", action="store_true", help="Actually rename Drive files.")
    return parser.parse_args(arguments)


def main(arguments: list[str] | None = None) -> None:
    args = parse_args(arguments)
    rows = ledger_rows_for_year(read_xlsx_sheet(args.ledger, args.sheet), args.year)
    plans = create_rename_plans(rows)
    print(f"Found {len(plans)} receipt file(s) linked from {args.year} Ledger rows.")
    service = get_drive_service(args.credentials, args.token)
    changed = rename_receipts(service, plans, args.apply)
    verb = "Renamed" if args.apply else "Would rename"
    print(f"{verb} {changed} file(s).")


if __name__ == "__main__":
    main()
