"""Interactively standardize receipt filenames in a Google Drive intake folder."""

from __future__ import annotations

import argparse
import re
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ynab2sheets.config import AppConfig, ConfigError
from ynab2sheets.rename_receipts import (
    FOLDER_MIME_TYPE,
    RenameUpdate,
    RequestExecutor,
    apply_rename_batches,
    execute_with_retry,
    get_google_services,
)

if TYPE_CHECKING:
    from googleapiclient.discovery import Resource

InputReader = Callable[[str], str]
Writer = Callable[[str], None]
DateProvider = Callable[[], date]
ServiceFactory = Callable[[Path, Path], tuple[Any, Any]]
FileLister = Callable[[Any, str], list["IntakeItem"]]
ReceiptFolderTreeLister = Callable[[Any, str, str], "ReceiptFolderTree"]
RenameBatchApplier = Callable[[Any, list[RenameUpdate], RequestExecutor], Any]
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
    """A receipt in Drive or a local receipt prepared for upload."""

    file_id: str | None
    filename: str
    local_path: Path | None = None
    parent_folder_id: str | None = None


@dataclass(frozen=True)
class ReceiptFolder:
    """One selectable folder within a receipt year's Drive tree."""

    folder_id: str
    path: str


@dataclass(frozen=True)
class ReceiptFolderTree:
    """Selectable folders within one receipt year's Drive tree."""

    folders: tuple[ReceiptFolder, ...]


@dataclass(frozen=True)
class IntakePlan:
    """One standardized receipt filename produced by the intake wizard."""

    item: IntakeItem
    new_name: str
    destination: ReceiptFolder | None = None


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

    segments = [
        segment.strip()
        for segment in FILENAME_SEPARATOR_PATTERN.split(match["remainder"])
    ]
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
    return (
        f"{parts.receipt_date} - {parts.payee} - {parts.cost} - "
        f"{parts.description}"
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
    date_provider: DateProvider = date.today,
    receipt_date_default: str | None = None,
    payee_default: str | None = None,
    include_unchanged_remote: bool = False,
) -> list[IntakePlan]:
    """Run the receipt naming wizard with optional shared defaults."""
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
                if not include_unchanged_remote:
                    continue
                plans.append(IntakePlan(item, standardized_name))
                continue
        writer(f"\nReceipt: {item.filename}")
        date_default = (
            receipt_date_default or defaults.receipt_date or date_provider().isoformat()
        )
        receipt_date = _prompt_required(
            "Date", date_default, normalize_date, input_reader, writer
        )
        if receipt_date is None:
            writer("SKIPPED")
            continue
        payee = _prompt_required(
            "Payee", payee_default or defaults.payee, _normalize_text, input_reader, writer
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
            lambda page_token=page_token: service.files()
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
                items.append(
                    IntakeItem(
                        file_data["id"],
                        file_data["name"],
                        parent_folder_id=folder_id,
                    )
                )
        page_token = response.get("nextPageToken")
        if page_token is None:
            return items


def list_receipt_folder_tree(
    service: Resource, folder_id: str, root_path: str
) -> ReceiptFolderTree:
    """Return every selectable folder in a receipt year without listing files."""
    pending_folders = deque([ReceiptFolder(folder_id, root_path)])
    folders: list[ReceiptFolder] = []
    visited_folder_ids: set[str] = set()

    while pending_folders:
        folder = pending_folders.popleft()
        if folder.folder_id in visited_folder_ids:
            continue
        visited_folder_ids.add(folder.folder_id)
        folders.append(folder)
        page_token: str | None = None
        while True:
            response = execute_with_retry(
                lambda folder=folder, page_token=page_token: service.files()
                .list(
                    q=(
                        f"'{folder.folder_id}' in parents and "
                        f"mimeType = '{FOLDER_MIME_TYPE}' and trashed = false"
                    ),
                    fields="nextPageToken,files(id,name)",
                    pageSize=1000,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute(),
                f"Listing contents of Drive receipt folder {folder.folder_id}",
            )
            for file_data in response.get("files", []):
                pending_folders.append(
                    ReceiptFolder(
                        file_data["id"], f"{folder.path} / {file_data['name']}"
                    )
                )
            page_token = response.get("nextPageToken")
            if page_token is None:
                break

    return ReceiptFolderTree(tuple(sorted(folders, key=lambda folder: folder.path.casefold())))


def select_receipt_destinations(
    plans: list[IntakePlan],
    folders: tuple[ReceiptFolder, ...],
    input_reader: InputReader = input,
    writer: Writer = print,
    default_folder: ReceiptFolder | None = None,
) -> list[IntakePlan]:
    """Prompt for one destination folder for every prepared receipt."""
    if not plans:
        return []
    if not folders:
        raise ValueError("The configured receipt year has no selectable folders.")

    writer("\nDestination folders:")
    for index, folder in enumerate(folders, start=1):
        writer(f"  {index}. {folder.path}")

    placed_plans: list[IntakePlan] = []
    for plan in plans:
        while True:
            default_text = (
                f"Enter for {default_folder.path}; " if default_folder else ""
            )
            value = input_reader(
                f"Destination for {plan.new_name} "
                f"[{default_text}1-{len(folders)}, s, q]: "
            ).strip()
            if value.lower() == "s":
                writer("SKIPPED")
                break
            if value.lower() == "q":
                raise IntakeAborted
            if not value and default_folder is not None:
                placed_plans.append(replace(plan, destination=default_folder))
                break
            try:
                selected_index = int(value)
            except ValueError:
                selected_index = 0
            if not 1 <= selected_index <= len(folders):
                writer(
                    f"Enter a destination number from 1 to {len(folders)}, "
                    "s to skip, or q to stop."
                )
                continue
            selected_folder = folders[selected_index - 1]
            placed_plans.append(replace(plan, destination=selected_folder))
            break
    return placed_plans


def validate_destination_plans(
    plans: list[IntakePlan],
    existing_items_by_folder_id: Mapping[str, tuple[IntakeItem, ...]],
) -> None:
    """Reject duplicate names within each selected Drive destination folder."""
    planned_by_destination_and_name: dict[tuple[str, str], IntakePlan] = {}
    planned_file_ids = {
        plan.item.file_id for plan in plans if plan.item.file_id is not None
    }
    for plan in plans:
        if plan.destination is None:
            raise ValueError("A receipt destination is required.")
        key = (plan.destination.folder_id, plan.new_name)
        if key in planned_by_destination_and_name:
            raise ValueError(
                f"Multiple receipts would be named {plan.new_name!r} in "
                f"{plan.destination.path!r}."
            )
        existing_item = next(
            (
                item
                for item in existing_items_by_folder_id.get(
                    plan.destination.folder_id, ()
                )
                if item.filename == plan.new_name
            ),
            None,
        )
        if (
            existing_item is not None
            and existing_item.file_id != plan.item.file_id
            and existing_item.file_id not in planned_file_ids
        ):
            raise ValueError(
                f"A receipt in {plan.destination.path!r} already has the name "
                f"{plan.new_name!r}."
            )
        planned_by_destination_and_name[key] = plan


def list_selected_destination_items(
    service: Any,
    plans: list[IntakePlan],
    file_lister: FileLister,
) -> dict[str, tuple[IntakeItem, ...]]:
    """List receipt files only in the Drive folders selected by the user."""
    folder_ids = {
        plan.destination.folder_id
        for plan in plans
        if plan.destination is not None
    }
    return {
        folder_id: tuple(file_lister(service, folder_id)) for folder_id in folder_ids
    }


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the ``intake`` command's arguments with the main CLI."""
    parser.description = (
        "Interactively standardize receipt filenames in the configured Google Drive "
        "intake folder, then move them to a selected folder in one receipt year. "
        "It previews changes by default and updates files only after --apply."
    )
    parser.add_argument(
        "--year", type=int, required=True, help="Receipt year to file into."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Rename and move files after confirmation.",
    )


def run(
    args: argparse.Namespace,
    input_reader: InputReader = input,
    writer: Writer = print,
    service_factory: ServiceFactory = get_google_services,
    file_lister: FileLister = list_intake_files,
    folder_tree_lister: ReceiptFolderTreeLister = list_receipt_folder_tree,
    rename_batch_applier: RenameBatchApplier = apply_rename_batches,
) -> int:
    """Rename and file receipts that are already in the Drive intake folder."""
    settings: AppConfig = args.settings
    receipt_folder_id = settings.receipt_folder_id(args.year)
    if receipt_folder_id is None:
        raise ConfigError(
            f'Receipt folder ID is required; add receipts.year_folders."{args.year}" '
            "to the config file."
        )
    drive_service, _ = service_factory(settings.credentials_path, settings.token_path)
    existing_items = file_lister(drive_service, settings.intake_folder_id)
    receipt_folder_tree = folder_tree_lister(
        drive_service, receipt_folder_id, str(args.year)
    )

    try:
        plans = collect_intake_plans(
            existing_items,
            input_reader,
            writer,
            include_unchanged_remote=True,
        )
        plans = select_receipt_destinations(
            plans,
            receipt_folder_tree.folders,
            input_reader,
            writer,
        )
    except IntakeAborted:
        writer("Intake cancelled; no Drive changes were made.")
        return 0
    existing_items_by_folder_id = list_selected_destination_items(
        drive_service,
        plans,
        file_lister,
    )
    validate_destination_plans(plans, existing_items_by_folder_id)

    if not plans:
        writer("No receipts require intake.")
        return 0
    if not args.apply:
        for plan in plans:
            assert plan.destination is not None
            action = (
                "WOULD MOVE"
                if plan.item.filename == plan.new_name
                else "WOULD MOVE AND RENAME"
            )
            writer(
                f"{action}: {plan.item.filename} -> "
                f"{plan.destination.path} / {plan.new_name}"
            )
        return 0

    confirmation = input_reader(
        f"Move and rename {len(plans)} file(s) in Drive? [Y/n]: "
    )
    if confirmation.lower() not in {"", "y"}:
        writer("Intake cancelled; no Drive changes were made.")
        return 0
    updates: list[RenameUpdate] = []
    for index, plan in enumerate(plans, start=1):
        if plan.item.file_id is None:
            raise ValueError("A Drive intake receipt must have a file ID.")
        if plan.destination is None:
            raise ValueError("A receipt destination is required.")
        updates.append(
            RenameUpdate(
                position=index,
                total=len(plans),
                file_id=plan.item.file_id,
                row_numbers="intake",
                new_name=plan.new_name,
                add_parent_id=plan.destination.folder_id,
                remove_parent_id=settings.intake_folder_id,
            )
        )
    result = rename_batch_applier(drive_service, updates, execute_with_retry)
    writer(f"Updated {result.changed} file(s).")
    if result.failed:
        writer(f"{result.failed} file(s) failed; rerun the command to resume.")
        return 1
    return 0
