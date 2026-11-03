"""Rename Google Drive receipts referenced by a Ledger workbook.

The command is intentionally a dry run unless --apply is supplied.
"""

from __future__ import annotations

import argparse
import logging
import random
import re
import socket
import time
from collections import defaultdict, deque
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from ynab2sheets.config import AppConfig, ConfigError

if TYPE_CHECKING:
    from googleapiclient.discovery import Resource

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
GOOGLE_SCOPES = [DRIVE_SCOPE, SHEETS_SCOPE]
MAX_DRIVE_REQUEST_ATTEMPTS = 4
MAX_RETRY_DELAY_SECONDS = 8
MAX_DRIVE_BATCH_REQUESTS = 100
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
DRIVE_FILE_ID_PATTERN = re.compile(r"/d/([A-Za-z0-9_-]+)")
COLUMN_NAME_PATTERN = re.compile(r"^[A-Za-z]+$")
SLASH_DATE_PATTERN = re.compile(r"^(\d{4})/(\d{2})/(\d{2})$")
FILENAME_DATE_TEXT_PATTERN = r"\d{4}(?:-\d{2}-\d{2}|/\d{2}/\d{2})"
INVALID_FILENAME_CHARACTERS = re.compile(r'[\\/:*?"<>|]+')
WHITESPACE = re.compile(r"\s+")
LEADING_FILENAME_DATE_PATTERN = re.compile(
    rf"^(?P<date>{FILENAME_DATE_TEXT_PATTERN})(?=\s*[—–-]\s*|\s+)"
)
LEADING_DATE_PATTERN = re.compile(
    rf"^{FILENAME_DATE_TEXT_PATTERN}(?:\s*[—–-]\s*|\s+)",
)
GENERATED_PREFIX_PATTERN = re.compile(
    rf"^{FILENAME_DATE_TEXT_PATTERN}\s*[—–-]\s*.+?\s*[—–-]\s*"
    r"\d+(?:\.\d{2})?\s*[—–-]\s*",
)
PREFIX_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}")
SPREADSHEET_NAMESPACE = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
RELATIONSHIPS_NAMESPACE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
)
NAMESPACES = {"main": SPREADSHEET_NAMESPACE}
LOGGER = logging.getLogger(__name__)
RequestExecutor = Callable[[Callable[[], Any], str], Any]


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
class LedgerColumns:
    """The input columns used to build a receipt rename from one ledger row."""

    date: str
    payee: str
    amount: str
    receipt_link: str

    @property
    def last_column(self) -> str:
        """Return the rightmost required input column."""
        return max(
            (self.date, self.payee, self.amount, self.receipt_link),
            key=_column_number,
        )


DEFAULT_LEDGER_COLUMNS = LedgerColumns("A", "C", "H", "K")


@dataclass(frozen=True)
class RenamePlan:
    """One Drive file and the name it should receive."""

    drive_file_id: str
    row_numbers: tuple[int, ...]
    proposed_prefix: str
    amount: float


@dataclass(frozen=True)
class RenameResult:
    """The outcome of a receipt rename run."""

    changed: int
    failed: int


@dataclass(frozen=True)
class RenameUpdate:
    """One Drive file rename or move update prepared for a batch request."""

    position: int
    total: int
    file_id: str
    row_numbers: str
    new_name: str
    add_parent_id: str | None = None
    remove_parent_id: str | None = None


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


def make_receipt_prefix(transaction_date: date, payee: str, amount: float) -> str:
    """Return the machine-managed portion of a receipt filename."""
    return " - ".join(
        (
            transaction_date.isoformat(),
            clean_filename_part(payee, "Unknown payee"),
            format_amount(amount),
        )
    )


def leading_filename_date(filename: str) -> date | None:
    """Return a valid date at the start of a receipt filename, if present."""
    match = LEADING_FILENAME_DATE_PATTERN.match(filename)
    if match is None:
        return None
    try:
        return parse_ledger_date(match["date"])
    except ValueError:
        return None


def description_from_existing_filename(filename: str) -> str:
    """Keep the existing human description while removing an old generated prefix."""
    description = GENERATED_PREFIX_PATTERN.sub("", filename)
    description = LEADING_DATE_PATTERN.sub("", description)
    return clean_filename_part(description, "receipt")


def make_renamed_filename(prefix: str, existing_filename: str) -> str:
    """Combine a new prefix with the existing date and human description."""
    existing_date = leading_filename_date(existing_filename)
    if existing_date is not None:
        prefix = PREFIX_DATE_PATTERN.sub(existing_date.isoformat(), prefix, count=1)
    description = description_from_existing_filename(existing_filename)
    return f"{prefix} - {description}"


def excel_serial_to_date(value: str) -> date:
    """Convert an Excel serial date (1900 date system) to a calendar date."""
    return date(1899, 12, 30) + timedelta(days=float(value))


def parse_ledger_date(value: str) -> date:
    """Parse a ledger date stored as an Excel serial or supported text format."""
    text = value.strip()
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    if slash_date := SLASH_DATE_PATTERN.fullmatch(text):
        try:
            return date(*(int(part) for part in slash_date.groups()))
        except ValueError:
            pass
    try:
        return excel_serial_to_date(text)
    except ValueError as error:
        raise ValueError(
            f"Invalid ledger date {value!r}; use an Excel serial, YYYY-MM-DD, "
            "or YYYY/MM/DD."
        ) from error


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
        texts = cell.findall(".//main:t", NAMESPACES)
        return "".join(text.text or "" for text in texts)
    value = cell.find("main:v", NAMESPACES)
    if value is None or value.text is None:
        return ""
    if cell_type == "s":
        return shared_strings[int(value.text)]
    return value.text


def ledger_rows_for_year(
    rows: Iterable[dict[str, str]],
    year: int,
    columns: LedgerColumns = DEFAULT_LEDGER_COLUMNS,
) -> list[LedgerRow]:
    """Select Ledger rows in a year with a valid Google Drive receipt link."""
    selected: list[LedgerRow] = []
    for row in rows:
        if row.get("_row_number") in {"1", "2"}:
            continue
        drive_file_id = parse_drive_file_id(row.get(columns.receipt_link, ""))
        date_value = row.get(columns.date, "")
        if not drive_file_id or not date_value:
            continue
        transaction_date = parse_ledger_date(date_value)
        if transaction_date.year != year:
            continue
        selected.append(
            LedgerRow(
                row_number=int(row["_row_number"]),
                transaction_date=transaction_date,
                payee=row.get(columns.payee, ""),
                amount=float(row.get(columns.amount, "0") or 0),
                memo=row.get("J", ""),
                drive_file_id=drive_file_id,
            )
        )
    return selected


def read_google_sheet(
    service: Resource,
    spreadsheet_id: str,
    sheet_name: str,
    last_column: str = DEFAULT_LEDGER_COLUMNS.receipt_link,
) -> list[dict[str, str]]:
    """Read required Google Sheets columns without changing the ledger."""
    response = (
        service.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            ranges=[f"'{sheet_name}'!A:{last_column}"],
            includeGridData=True,
            fields=(
                "sheets(data(startRow,startColumn,"
                "rowData(values(formattedValue,effectiveValue,hyperlink))))"
            ),
        )
        .execute()
    )
    sheets = response.get("sheets", [])
    if not sheets:
        raise ValueError(f"Spreadsheet has no sheet named {sheet_name!r}.")

    rows: list[dict[str, str]] = []
    for grid_data in sheets[0].get("data", []):
        start_row = grid_data.get("startRow", 0)
        start_column = grid_data.get("startColumn", 0)
        for index, row_data in enumerate(grid_data.get("rowData", [])):
            values = row_data.get("values", [])
            if not values:
                continue
            row = {"_row_number": str(start_row + index + 1)}
            for column_index, cell in enumerate(values, start=start_column):
                column = _column_name(column_index)
                row[column] = _google_cell_value(cell)
            rows.append(row)
    return rows


def _column_name(index: int) -> str:
    """Convert a zero-based column index into an A1 column name."""
    name = ""
    while True:
        index, remainder = divmod(index, 26)
        name = chr(ord("A") + remainder) + name
        if index == 0:
            return name
        index -= 1


def _column_number(column_name: str) -> int:
    """Convert an A1 column name into a one-based numeric index."""
    number = 0
    for character in column_name:
        number = number * 26 + ord(character) - ord("A") + 1
    return number


def column_name(value: str) -> str:
    """Normalize one command-line A1 column name or raise an argparse error."""
    normalized = value.strip().upper()
    if not COLUMN_NAME_PATTERN.fullmatch(normalized):
        raise argparse.ArgumentTypeError(
            "column names must use A1 letters, such as A or AA"
        )
    return normalized


def _google_cell_value(cell: dict[str, Any]) -> str:
    """Extract a useful string value, preferring a cell's hyperlink."""
    if cell.get("hyperlink"):
        return cell["hyperlink"]
    effective_value = cell.get("effectiveValue", {})
    if "stringValue" in effective_value:
        return effective_value["stringValue"]
    if "numberValue" in effective_value:
        return str(effective_value["numberValue"])
    if "boolValue" in effective_value:
        return str(effective_value["boolValue"])
    return cell.get("formattedValue", "")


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
                "Drive file "
                f"{file_id} is linked by incompatible Ledger rows: {numbers}."
            )
        total_amount = sum(row.amount for row in linked_rows)
        plans.append(
            RenamePlan(
                drive_file_id=file_id,
                row_numbers=tuple(row.row_number for row in linked_rows),
                proposed_prefix=make_receipt_prefix(
                    first.transaction_date, first.payee, total_amount
                ),
                amount=total_amount,
            )
        )
    return sorted(plans, key=lambda plan: (plan.proposed_prefix, plan.drive_file_id))


def get_google_services(
    credentials_path: Path, token_path: Path
) -> tuple[Resource, Resource]:
    """Authorize a local app to use Google Drive and Google Sheets."""
    try:
        from google.auth.exceptions import RefreshError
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
        LOGGER.info("Loading saved Google authorization from %s.", token_path)
        credentials = load_saved_google_credentials(
            token_path, Credentials.from_authorized_user_file, GOOGLE_SCOPES
        )
    if credentials:
        credentials = refresh_google_credentials(
            credentials, Request(), RefreshError
        )
    if not credentials or not credentials.valid:
        LOGGER.info("Opening a browser for Google authorization.")
        flow = InstalledAppFlow.from_client_secrets_file(
            credentials_path, GOOGLE_SCOPES
        )
        credentials = flow.run_local_server(port=0)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(credentials.to_json(), encoding="utf-8")
    LOGGER.info("Saved Google authorization to %s.", token_path)
    return (
        build("drive", "v3", credentials=credentials),
        build("sheets", "v4", credentials=credentials),
    )


def load_saved_google_credentials(
    token_path: Path,
    credentials_loader: Callable[[Path], Any],
    required_scopes: Collection[str],
) -> Any | None:
    """Load a saved token only when its recorded scopes meet current needs."""
    try:
        credentials = credentials_loader(token_path)
    except (OSError, ValueError) as error:
        raise RuntimeError(
            f"The token file {token_path} is not valid JSON. "
            "Delete that token file and rerun the command to authorize again."
        ) from error
    if credentials.has_scopes(required_scopes):
        return credentials
    LOGGER.info("Saved authorization lacks required scopes; reauthorization needed.")
    return None


def refresh_google_credentials(
    credentials: Any,
    request: Any,
    refresh_error_type: type[Exception],
) -> Any | None:
    """Refresh saved authorization or return ``None`` to request authorization."""
    if not credentials.expired or not credentials.refresh_token:
        return credentials
    LOGGER.info("Refreshing expired Google authorization.")
    try:
        credentials.refresh(request)
    except refresh_error_type:
        LOGGER.info(
            "Saved authorization could not be refreshed; reauthorization needed."
        )
        return None
    return credentials


def is_transient_drive_error(error: Exception) -> bool:
    """Return whether a Drive request error is appropriate to retry."""
    if isinstance(error, (TimeoutError, socket.timeout, ConnectionError)):
        return True

    response = getattr(error, "resp", None)
    status = getattr(response, "status", None)
    if status in {408, 429, 500, 502, 503, 504}:
        return True
    if status != 403:
        return False

    content = getattr(error, "content", b"")
    if isinstance(content, str):
        content = content.encode()
    return b"rateLimitExceeded" in content or b"userRateLimitExceeded" in content


def execute_with_retry(
    operation: Callable[[], Any],
    description: str,
    *,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[], float] = random.random,
) -> Any:
    """Execute a transient Drive request with bounded exponential backoff."""
    for attempt in range(MAX_DRIVE_REQUEST_ATTEMPTS):
        try:
            return operation()
        except Exception as error:
            is_last_attempt = attempt == MAX_DRIVE_REQUEST_ATTEMPTS - 1
            if is_last_attempt or not is_transient_drive_error(error):
                raise

            delay = min(2**attempt + jitter(), MAX_RETRY_DELAY_SECONDS)
            LOGGER.warning(
                "%s failed (%s). Retrying in %.1f seconds (%d/%d).",
                description,
                type(error).__name__,
                delay,
                attempt + 1,
                MAX_DRIVE_REQUEST_ATTEMPTS - 1,
            )
            sleep(delay)
    raise AssertionError("Retry loop ended unexpectedly.")


def list_files_in_folder_tree(service: Resource, folder_id: str) -> dict[str, str]:
    """Return file IDs and names from a Drive folder and all descendant folders."""
    pending_folders = deque([folder_id])
    files: dict[str, str] = {}

    while pending_folders:
        current_folder_id = pending_folders.popleft()
        page_token: str | None = None
        while True:
            response = execute_with_retry(
                lambda current_folder_id=current_folder_id, page_token=page_token: service.files()
                .list(
                    q=f"'{current_folder_id}' in parents and trashed = false",
                    fields="nextPageToken,files(id,name,mimeType)",
                    pageSize=1000,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute(),
                f"Listing contents of Drive folder {current_folder_id}",
            )
            for item in response.get("files", []):
                if item["mimeType"] == FOLDER_MIME_TYPE:
                    pending_folders.append(item["id"])
                else:
                    files[item["id"]] = item["name"]
            page_token = response.get("nextPageToken")
            if page_token is None:
                break

    return files


def _batches(items: list[RenameUpdate]) -> Iterable[list[RenameUpdate]]:
    """Yield Drive's maximum supported batch size."""
    for start in range(0, len(items), MAX_DRIVE_BATCH_REQUESTS):
        yield items[start : start + MAX_DRIVE_BATCH_REQUESTS]


def apply_rename_batches(
    service: Resource,
    updates: list[RenameUpdate],
    request_executor: RequestExecutor,
) -> RenameResult:
    """Apply rename metadata updates in Drive batches and report file failures."""
    changed = 0
    failures = 0

    for batch_number, update_batch in enumerate(_batches(updates), start=1):
        outcomes: dict[str, Exception | None] = {}

        def callback(
            request_id: str,
            response: Any,
            exception: Exception | None,
            outcomes: dict[str, Exception | None] = outcomes,
        ) -> None:
            del response
            outcomes[request_id] = exception

        batch = service.new_batch_http_request(callback=callback)
        request_ids: dict[str, RenameUpdate] = {}
        for index, update in enumerate(update_batch):
            request_id = str(index)
            request_ids[request_id] = update
            batch.add(
                _drive_file_update_request(service, update),
                request_id=request_id,
            )

        try:
            request_executor(
                batch.execute,
                f"Submitting Drive rename batch {batch_number}",
            )
        except Exception as error:  # noqa: BLE001 - report any batch failure per file.
            for update in update_batch:
                failures += 1
                print(
                    f"FAILED {update.position}/{update.total} rows "
                    f"{update.row_numbers}: could not submit rename batch "
                    f"({type(error).__name__}: {error})"
                )
            continue

        for request_id, update in request_ids.items():
            error = outcomes.get(request_id)
            if request_id not in outcomes:
                error = RuntimeError("Drive batch returned no result for this file")
            if error is None:
                changed += 1
                continue
            if is_transient_drive_error(error):
                try:
                    request_executor(
                        lambda update=update: _drive_file_update_request(
                            service, update
                        ).execute(),
                        f"Renaming receipt for Ledger rows {update.row_numbers}",
                    )
                    changed += 1
                    continue
                except Exception as retry_error:  # noqa: BLE001 - report the retry failure.
                    error = retry_error
            failures += 1
            print(
                f"FAILED {update.position}/{update.total} rows {update.row_numbers}: "
                f"could not rename receipt ({type(error).__name__}: {error})"
            )

    return RenameResult(changed=changed, failed=failures)


def _drive_file_update_request(service: Resource, update: RenameUpdate) -> Any:
    """Build one Drive request that renames a file and optionally moves it."""
    options: dict[str, Any] = {
        "fileId": update.file_id,
        "body": {"name": update.new_name},
        "fields": "id,name",
    }
    if update.add_parent_id is not None:
        options["addParents"] = update.add_parent_id
    if update.remove_parent_id is not None:
        options["removeParents"] = update.remove_parent_id
    return service.files().update(**options)


def rename_receipts(
    service: Resource,
    plans: Iterable[RenamePlan],
    apply: bool,
    existing_filenames: Mapping[str, str],
    request_executor: RequestExecutor = execute_with_retry,
) -> RenameResult:
    """Print planned renames; apply them only when explicitly requested."""
    plans = list(plans)
    changes = 0
    failures = 0
    pending_updates: list[RenameUpdate] = []
    for position, plan in enumerate(plans, start=1):
        row_numbers = ", ".join(str(number) for number in plan.row_numbers)
        old_name = existing_filenames.get(plan.drive_file_id)
        if old_name is None:
            failures += 1
            print(
                f"FAILED {position}/{len(plans)} rows {row_numbers}: "
                "receipt is outside the configured folder"
            )
            continue

        new_name = make_renamed_filename(plan.proposed_prefix, old_name)
        if old_name == new_name:
            print(f"UNCHANGED {position}/{len(plans)} rows {row_numbers}: {old_name}")
            continue
        action = "RENAME" if apply else "WOULD RENAME"
        print(
            f"{action} {position}/{len(plans)} rows {row_numbers}: "
            f"{old_name} -> {new_name}"
        )
        if apply:
            pending_updates.append(
                RenameUpdate(
                    position,
                    len(plans),
                    plan.drive_file_id,
                    row_numbers,
                    new_name,
                )
            )
        else:
            changes += 1

    if apply and pending_updates:
        batch_result = apply_rename_batches(
            service,
            pending_updates,
            request_executor,
        )
        changes += batch_result.changed
        failures += batch_result.failed
    return RenameResult(changed=changes, failed=failures)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the ``rename`` command's arguments with the main CLI."""
    parser.description = (
        "Preview or rename receipt files linked from a Google Sheets tab or an "
        "optional legacy XLSX worksheet. It updates only Google Drive filenames "
        "and makes no changes unless --apply is provided."
    )
    parser.add_argument(
        "--file", type=Path, help="Path to an XLSX workbook (legacy input)."
    )
    parser.add_argument(
        "--year", type=int, required=True, help="Ledger year to process."
    )
    parser.add_argument(
        "--sheet-name",
        required=True,
        help="Google Sheets tab or XLSX worksheet to read.",
    )
    parser.add_argument(
        "--date-column",
        type=column_name,
        default=DEFAULT_LEDGER_COLUMNS.date,
        help="Date column (default: A).",
    )
    parser.add_argument(
        "--payee-column",
        type=column_name,
        default=DEFAULT_LEDGER_COLUMNS.payee,
        help="Payee column (default: C).",
    )
    parser.add_argument(
        "--amount-column",
        type=column_name,
        default=DEFAULT_LEDGER_COLUMNS.amount,
        help="Amount column (default: H).",
    )
    parser.add_argument(
        "--receipt-link-column",
        type=column_name,
        default=DEFAULT_LEDGER_COLUMNS.receipt_link,
        help="Drive receipt-link column (default: K).",
    )
    parser.add_argument(
        "--apply", action="store_true", help="Actually rename Drive files."
    )


def run(args: argparse.Namespace) -> int:
    """Run the receipt renaming operation with already-parsed CLI arguments."""
    settings: AppConfig = args.settings
    columns = LedgerColumns(
        date=args.date_column,
        payee=args.payee_column,
        amount=args.amount_column,
        receipt_link=args.receipt_link_column,
    )
    receipts_folder_id = settings.receipt_folder_id(args.year)
    if receipts_folder_id is None:
        raise ConfigError(
            f'Receipt folder ID is required; add receipts.year_folders."{args.year}" '
            "to the config file."
        )
    LOGGER.info("Preparing a receipt rename preview for %s.", args.year)
    drive_service, sheets_service = get_google_services(
        settings.credentials_path, settings.token_path
    )
    if args.file is None:
        LOGGER.info("Reading ledger rows from Google Sheets tab %s.", args.sheet_name)
        source_rows = read_google_sheet(
            sheets_service,
            settings.spreadsheet_id,
            args.sheet_name,
            columns.last_column,
        )
    else:
        LOGGER.info("Reading ledger rows from XLSX tab %s.", args.sheet_name)
        source_rows = read_xlsx_sheet(args.file, args.sheet_name)
    rows = ledger_rows_for_year(source_rows, args.year, columns)
    plans = create_rename_plans(rows)
    LOGGER.info(
        "Found %d linked ledger rows and %d unique receipt files.",
        len(rows),
        len(plans),
    )
    print(f"Found {len(plans)} receipt file(s) linked from {args.year} Ledger rows.")
    LOGGER.info("Listing receipt files under the configured Drive folder.")
    existing_filenames = list_files_in_folder_tree(
        drive_service, receipts_folder_id
    )
    LOGGER.info(
        "Found %d files in the configured Drive folder.",
        len(existing_filenames),
    )
    result = rename_receipts(
        drive_service,
        plans,
        args.apply,
        existing_filenames=existing_filenames,
    )
    verb = "Renamed" if args.apply else "Would rename"
    print(f"{verb} {result.changed} file(s).")
    if result.failed:
        print(f"{result.failed} file(s) failed; rerun the same command to resume.")
        return 1
    return 0
