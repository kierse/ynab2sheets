"""Interactively standardize receipt filenames in a Google Drive intake folder."""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ynab2sheets.rename_receipts import (
    FOLDER_MIME_TYPE,
    RenameUpdate,
    RenameResult,
    RequestExecutor,
    apply_rename_batches,
    execute_with_retry,
    get_google_services,
)

if TYPE_CHECKING:
    from googleapiclient.discovery import Resource

InputReader = Callable[[str], str]
Writer = Callable[[str], None]
ServiceFactory = Callable[[Path, Path], tuple[Any, Any]]
FileLister = Callable[[Any, str], list["IntakeItem"]]
Uploader = Callable[[Any, "IntakePlan", str], None]
RenameBatchApplier = Callable[
    [Any, list[RenameUpdate], RequestExecutor], RenameResult
]
DATE_PREFIX_PATTERN = re.compile(
    r"^(?P<date>\d{4}[-/]\d{1,2}[-/]\d{1,2})"
    r"(?:\s*[—–-]\s*|\s+)(?P<remainder>.*)$"
)
FILENAME_SEPARATOR_PATTERN = re.compile(r"\s+[—–-]\s+")


@dataclass(frozen=True)
class ReceiptParts:
    """The required fields of a standardized receipt filename."""

    receipt_date: str
    payee: str
    cost: str
    description: str


@dataclass(frozen=True)
class IntakeItem:
    """A remote receipt or a local file awaiting upload."""

    file_id: str | None
    filename: str
    local_path: Path | None = None


@dataclass(frozen=True)
class IntakePlan:
    """One confirmed rename or upload produced by the intake wizard."""

    item: IntakeItem
    new_name: str


class IntakeAborted(Exception):
    """Raised when a user chooses to stop the wizard."""


def normalize_date(value: str) -> str:
    """Validate a receipt date and normalize it to ISO format."""
    parsed = date.fromisoformat(value.replace("/", "-"))
    return parsed.isoformat()


def normalize_cost(value: str) -> str:
    """Validate a non-negative receipt cost and normalize it to two decimals."""
    cleaned = value.strip().replace("$", "").replace(",", "")
    amount = Decimal(cleaned)
    if amount < 0:
        raise ValueError("Cost cannot be negative.")
    return f"{amount:.2f}"


def parse_receipt_filename(filename: str) -> ReceiptParts:
    """Extract conservative filename defaults from a receipt filename."""
    match = DATE_PREFIX_PATTERN.match(filename)
    if not match:
        return ReceiptParts("", "", "", filename)

    try:
        receipt_date = normalize_date(match["date"])
    except ValueError:
        return ReceiptParts("", "", "", filename)

    segments = [segment.strip() for segment in FILENAME_SEPARATOR_PATTERN.split(match["remainder"])]
    payee = segments[0] if segments else ""
    remainder = segments[1:]
    cost = ""
    if remainder:
        try:
            cost = normalize_cost(remainder[0])
            remainder = remainder[1:]
        except (InvalidOperation, ValueError):
            pass
    return ReceiptParts(receipt_date, payee, cost, " - ".join(remainder))


def format_receipt_filename(parts: ReceiptParts) -> str:
    """Create the standard filename after all required fields are validated."""
    return " - ".join(
        (parts.receipt_date, parts.payee, parts.cost, parts.description)
    )


def _prompt_required(
    label: str,
    default: str,
    normalize: Callable[[str], str],
    input_reader: InputReader,
    writer: Writer,
) -> str | None:
    while True:
        value = input_reader(f"{label} [{default}]: ").strip()
        if value.lower() == "s":
            return None
        if value.lower() == "q":
            raise IntakeAborted
        candidate = value or default
        if not candidate:
            writer(f"{label} is required. Enter s to skip or q to stop.")
            continue
        try:
            return normalize(candidate)
        except (InvalidOperation, ValueError):
            writer(f"{label} is invalid. Enter s to skip or q to stop.")


def _normalize_text(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("A value is required.")
    return value


def collect_intake_plans(
    items: list[IntakeItem],
    input_reader: InputReader = input,
    writer: Writer = print,
) -> list[IntakePlan]:
    """Run the receipt naming wizard and return confirmed file plans."""
    plans: list[IntakePlan] = []
    for item in sorted(items, key=lambda candidate: candidate.filename.lower()):
        defaults = parse_receipt_filename(item.filename)
        if all(
            (
                defaults.receipt_date,
                defaults.payee,
                defaults.cost,
                defaults.description,
            )
        ):
            standardized_name = format_receipt_filename(defaults)
            if standardized_name == item.filename and item.file_id is not None:
                writer(f"UNCHANGED: {item.filename}")
                continue
        writer(f"\nReceipt: {item.filename}")
        receipt_date = _prompt_required(
            "Date", defaults.receipt_date, normalize_date, input_reader, writer
        )
        if receipt_date is None:
            writer("SKIPPED")
            continue
        payee = _prompt_required(
            "Payee", defaults.payee, _normalize_text, input_reader, writer
        )
        if payee is None:
            writer("SKIPPED")
            continue
        cost = _prompt_required(
            "Cost", defaults.cost, normalize_cost, input_reader, writer
        )
        if cost is None:
            writer("SKIPPED")
            continue
        description = _prompt_required(
            "Description", defaults.description, _normalize_text, input_reader, writer
        )
        if description is None:
            writer("SKIPPED")
            continue
        parts = ReceiptParts(receipt_date, payee, cost, description)
        plans.append(IntakePlan(item, format_receipt_filename(parts)))
    return plans


def list_intake_files(service: Resource, folder_id: str) -> list[IntakeItem]:
    """List direct non-folder children of a Drive receipt intake folder."""
    items: list[IntakeItem] = []
    page_token: str | None = None
    while True:
        response = execute_with_retry(
            lambda: service.files()
            .list(
                q=f"'{folder_id}' in parents and trashed = false",
                fields="nextPageToken,files(id,name,mimeType)",
                pageSize=1000,
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute(),
            f"Listing Drive intake folder {folder_id}",
        )
        for file_data in response.get("files", []):
            if file_data["mimeType"] != FOLDER_MIME_TYPE:
                items.append(IntakeItem(file_data["id"], file_data["name"]))
        page_token = response.get("nextPageToken")
        if page_token is None:
            return items


def validate_intake_plans(
    plans: list[IntakePlan], existing_items: list[IntakeItem]
) -> None:
    """Reject duplicate destination names before making any Drive changes."""
    planned_by_name: dict[str, IntakePlan] = {}
    existing_by_name = {
        item.filename: item.file_id for item in existing_items if item.file_id is not None
    }
    planned_ids = {plan.item.file_id for plan in plans if plan.item.file_id is not None}
    for plan in plans:
        if plan.new_name in planned_by_name:
            raise ValueError(f"Multiple receipts would be named {plan.new_name!r}.")
        existing_id = existing_by_name.get(plan.new_name)
        if existing_id and existing_id != plan.item.file_id and existing_id not in planned_ids:
            raise ValueError(f"A receipt already has the name {plan.new_name!r}.")
        planned_by_name[plan.new_name] = plan


def upload_intake_file(service: Resource, plan: IntakePlan, folder_id: str) -> None:
    """Upload a local file with its confirmed standard receipt filename."""
    if plan.item.local_path is None:
        return
    try:
        from googleapiclient.http import MediaFileUpload
    except ImportError as error:
        raise RuntimeError(
            "Google API dependencies are missing. Run `python -m pip install -e .`."
        ) from error
    media = MediaFileUpload(str(plan.item.local_path), resumable=True)
    service.files().create(
        body={"name": plan.new_name, "parents": [folder_id]},
        media_body=media,
        fields="id,name",
    ).execute()


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the ``intake`` command's arguments with the main CLI."""
    parser.add_argument(
        "--intake-folder-id", required=True, help="Drive folder ID for receipt intake."
    )
    parser.add_argument("--file", type=Path, help="Optional local receipt to upload.")
    parser.add_argument(
        "--credentials", type=Path, required=True, help="OAuth client JSON."
    )
    parser.add_argument(
        "--token", type=Path, required=True, help="Local OAuth token path."
    )
    parser.add_argument(
        "--apply", action="store_true", help="Upload and rename after confirmation."
    )


def run(
    args: argparse.Namespace,
    input_reader: InputReader = input,
    writer: Writer = print,
    service_factory: ServiceFactory = get_google_services,
    file_lister: FileLister = list_intake_files,
    uploader: Uploader = upload_intake_file,
    rename_batch_applier: RenameBatchApplier = apply_rename_batches,
) -> int:
    """Run the interactive intake workflow."""
    if args.file and not args.file.is_file():
        raise ValueError(f"Local file does not exist: {args.file}")

    drive_service, _ = service_factory(args.credentials, args.token)
    existing_items = file_lister(drive_service, args.intake_folder_id)
    items = list(existing_items)
    if args.file:
        items.append(IntakeItem(None, args.file.name, args.file))

    try:
        plans = collect_intake_plans(items, input_reader, writer)
    except IntakeAborted:
        writer("Intake cancelled; no Drive changes were made.")
        return 0
    validate_intake_plans(plans, existing_items)

    remote_plans = [plan for plan in plans if plan.item.file_id is not None]
    upload_plans = [plan for plan in plans if plan.item.local_path is not None]
    if not plans:
        writer("No receipts require intake.")
        return 0
    if not args.apply:
        for plan in plans:
            action = "UPLOAD" if plan.item.local_path else "RENAME"
            writer(f"WOULD {action}: {plan.item.filename} -> {plan.new_name}")
        return 0

    confirmation = input_reader(
        f"Apply {len(upload_plans)} upload(s) and {len(remote_plans)} rename(s)? [y/N]: "
    )
    if confirmation.lower() != "y":
        writer("Intake cancelled; no Drive changes were made.")
        return 0
    for plan in upload_plans:
        uploader(drive_service, plan, args.intake_folder_id)
        writer(f"UPLOADED: {plan.new_name}")

    updates = [
        RenameUpdate(
            position=index,
            total=len(remote_plans),
            file_id=plan.item.file_id,
            row_numbers="intake",
            new_name=plan.new_name,
        )
        for index, plan in enumerate(remote_plans, start=1)
    ]
    result = rename_batch_applier(drive_service, updates, execute_with_retry)
    writer(f"Renamed {result.changed} file(s).")
    if result.failed:
        writer(f"{result.failed} file(s) failed; rerun the command to resume.")
        return 1
    return 0
