"""Upload locally stored receipts to a Google Drive intake folder."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ynab2sheets.config import AppConfig, ConfigError
from ynab2sheets.intake import (
    InputReader,
    IntakeAborted,
    IntakeItem,
    IntakePlan,
    ReceiptFolder,
    ReceiptFolderTree,
    ReceiptFolderTreeLister,
    ServiceFactory,
    Writer,
    collect_intake_plans,
    list_intake_files,
    list_receipt_folder_tree,
    list_selected_destination_items,
    normalize_date,
    select_receipt_destinations,
    validate_destination_plans,
)
from ynab2sheets.rename_receipts import get_google_services

FileLister = Callable[[Any, str], list[IntakeItem]]
Uploader = Callable[[Any, IntakePlan, str], None]
TrashMover = Callable[[Path], None]


def upload_receipt_file(service: Any, plan: IntakePlan, folder_id: str) -> None:
    """Upload one locally stored receipt with its confirmed filename."""
    if plan.item.local_path is None:
        raise ValueError("An upload plan must include a local file path.")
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


def move_to_trash(path: Path) -> None:
    """Move a local source file to the operating system's Trash."""
    try:
        from send2trash import send2trash
    except ImportError as error:
        raise RuntimeError(
            "The send2trash dependency is missing. Run `python -m pip install -e .`."
        ) from error
    send2trash(str(path))


def nonempty_text(value: str) -> str:
    """Normalize a command-line text value and reject blank input."""
    normalized = value.strip()
    if not normalized:
        raise argparse.ArgumentTypeError("Value cannot be blank.")
    return normalized


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the ``upload`` command's arguments with the main CLI."""
    parser.description = (
        "Interactively standardize local receipt filenames, then upload them to "
        "a selected folder in one receipt year. It previews uploads by default "
        "and uploads files only after --apply and confirmation."
    )
    parser.add_argument(
        "--year", type=int, required=True, help="Receipt year to file into."
    )
    parser.add_argument(
        "--apply", action="store_true", help="Upload files after confirmation."
    )
    parser.add_argument(
        "--date",
        dest="receipt_date",
        type=normalize_date,
        help="Default receipt date for every file (YYYY-MM-DD or YYYY/MM/DD).",
    )
    parser.add_argument(
        "--payee",
        type=nonempty_text,
        help="Default payee for every file.",
    )
    parser.add_argument("files", type=Path, nargs="+", help="Local receipt files.")


def run(
    args: argparse.Namespace,
    input_reader: InputReader = input,
    writer: Writer = print,
    service_factory: ServiceFactory = get_google_services,
    file_lister: FileLister = list_intake_files,
    folder_tree_lister: ReceiptFolderTreeLister = list_receipt_folder_tree,
    uploader: Uploader = upload_receipt_file,
    trash_mover: TrashMover = move_to_trash,
) -> int:
    """Prepare local receipts, upload confirmed files, and offer to trash sources."""
    missing_files = [path for path in args.files if not path.is_file()]
    if missing_files:
        missing_file_names = ", ".join(str(path) for path in missing_files)
        raise ValueError(f"Local file does not exist: {missing_file_names}")

    settings: AppConfig = args.settings
    receipt_folder_id = settings.receipt_folder_id(args.year)
    if receipt_folder_id is None:
        raise ConfigError(
            f'Receipt folder ID is required; add receipts.year_folders."{args.year}" '
            "to the config file."
        )
    drive_service, _ = service_factory(settings.credentials_path, settings.token_path)
    receipt_folder_tree: ReceiptFolderTree = folder_tree_lister(
        drive_service, receipt_folder_id, str(args.year)
    )
    intake_folder = ReceiptFolder(settings.intake_folder_id, "Intake")
    items = [IntakeItem(None, path.name, path) for path in args.files]
    try:
        plans = collect_intake_plans(
            items,
            input_reader,
            writer,
            receipt_date_default=args.receipt_date,
            payee_default=args.payee,
        )
        plans = select_receipt_destinations(
            plans,
            receipt_folder_tree.folders,
            input_reader,
            writer,
            default_folder=intake_folder,
        )
    except IntakeAborted:
        writer("Upload cancelled; no Drive changes were made.")
        return 0
    existing_items_by_folder_id = list_selected_destination_items(
        drive_service,
        plans,
        file_lister,
    )
    validate_destination_plans(plans, existing_items_by_folder_id)

    if not plans:
        writer("No receipts were selected for upload.")
        return 0
    if not args.apply:
        for plan in plans:
            assert plan.destination is not None
            writer(
                f"WOULD UPLOAD: {plan.item.filename} -> "
                f"{plan.destination.path} / {plan.new_name}"
            )
        return 0

    confirmation = input_reader(f"Upload {len(plans)} file(s) to Drive? [Y/n]: ")
    if confirmation.lower() not in {"", "y"}:
        writer("Upload cancelled; no Drive changes were made.")
        return 0

    failed = 0
    for plan in plans:
        assert plan.destination is not None
        try:
            uploader(drive_service, plan, plan.destination.folder_id)
        except Exception as error:  # noqa: BLE001 - continue processing other receipts.
            failed += 1
            writer(
                f"FAILED UPLOAD: {plan.item.filename} "
                f"({type(error).__name__}: {error})"
            )
            continue
        writer(f"UPLOADED: {plan.destination.path} / {plan.new_name}")
        move_source = input_reader("Move local source to Trash? [Y/n]: ")
        if move_source.lower() not in {"", "y"}:
            continue
        try:
            local_path = plan.item.local_path
            if local_path is None:
                raise RuntimeError("Upload plan has no local file path.")
            trash_mover(local_path)
        except Exception as error:  # noqa: BLE001 - upload already succeeded; report cleanup failure.
            failed += 1
            writer(
                f"FAILED TO TRASH: {plan.item.filename} "
                f"({type(error).__name__}: {error})"
            )
        else:
            writer(f"MOVED TO TRASH: {plan.item.filename}")

    if failed:
        writer(f"{failed} file operation(s) failed; rerun for remaining files.")
        return 1
    writer(f"Uploaded {len(plans)} file(s).")
    return 0
