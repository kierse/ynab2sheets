import argparse
from datetime import date
from pathlib import Path

import pytest

from ynab2sheets.config import AppConfig
from ynab2sheets.intake import (
    IntakeItem,
    IntakePlan,
    ReceiptFolder,
    ReceiptFolderTree,
    ReceiptParts,
    add_arguments,
    collect_intake_plans,
    list_receipt_folder_tree,
    list_selected_destination_items,
    parse_receipt_filename,
    run,
    select_receipt_destinations,
    validate_destination_plans,
)
from ynab2sheets.rename_receipts import RenameResult

TEST_CONFIG = AppConfig(
    credentials_path=Path("client.json"),
    token_path=Path("token.json"),
    spreadsheet_id="spreadsheet-id",
    intake_folder_id="intake-folder-id",
    receipt_folder_ids={"2026": "receipts-folder-id"},
    ynab_access_token_path=Path("ynab-token.txt"),
    ynab_budget_id="budget-id",
    ynab_category_group_prefix="🏠 10 Irene > ",
    ynab_squash_split_flag="blue",
)


def receipt_folder_tree() -> ReceiptFolderTree:
    """Build a selectable receipt tree used by the intake tests."""
    root = ReceiptFolder("receipts-folder-id", "2026")
    unit_01 = ReceiptFolder("unit-01-folder-id", "2026 / Unit 01")
    return ReceiptFolderTree(folders=(root, unit_01))


def test_add_arguments_parses_all_options() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(
        [
            "--year",
            "2026",
            "--apply",
        ]
    )

    assert args.apply is True
    assert args.year == 2026


def test_add_arguments_uses_config_for_shared_options() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(["--year", "2026"])

    assert args.apply is False


def test_add_arguments_requires_a_receipt_year() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    with pytest.raises(SystemExit):
        parser.parse_args([])


def test_parse_receipt_filename_uses_partial_defaults() -> None:
    parts = parse_receipt_filename("2026/01/13 - Home Depot - bought some nails.pdf")

    assert parts == ReceiptParts(
        receipt_date="2026-01-13",
        payee="Home Depot",
        cost="",
        description="bought some nails.pdf",
    )


def test_collect_intake_plans_requires_a_cost() -> None:
    answers = iter(["", "", "", "$12.5", ""])
    messages: list[str] = []
    item = IntakeItem(None, "2026-01-13 - Home Depot - bought some nails.pdf")

    plans = collect_intake_plans(
        [item], input_reader=lambda _: next(answers), writer=messages.append
    )

    assert plans == [
        IntakePlan(
            item=item,
            new_name="2026-01-13 - Home Depot - 12.50 - bought some nails.pdf",
        )
    ]
    assert "Cost is required. Enter s to skip or q to stop." in messages


def test_collect_intake_plans_defaults_a_missing_date_to_today() -> None:
    answers = iter(["", "Home Depot", "12.50", "nails.pdf"])
    item = IntakeItem(None, "receipt.pdf")

    plans = collect_intake_plans(
        [item],
        input_reader=lambda _: next(answers),
        writer=lambda _: None,
        date_provider=lambda: date(2026, 9, 22),
    )

    assert plans[0].new_name == "2026-09-22 - Home Depot - 12.50 - nails.pdf"


def test_collect_intake_plans_leaves_standard_remote_files_unchanged() -> None:
    messages: list[str] = []

    plans = collect_intake_plans(
        [IntakeItem("file-id", "2026-01-13 - Home Depot - 12.50 - nails.pdf")],
        input_reader=lambda _: pytest.fail("A standard file should not prompt."),
        writer=messages.append,
    )

    assert plans == []
    assert messages == ["UNCHANGED: 2026-01-13 - Home Depot - 12.50 - nails.pdf"]


def test_validate_destination_plans_rejects_a_destination_collision() -> None:
    existing_item = IntakeItem("other-file", "already-named.pdf")
    plan = IntakePlan(
        IntakeItem("file-id", "old-name.pdf"),
        "already-named.pdf",
        ReceiptFolder("receipts-folder-id", "2026"),
    )

    with pytest.raises(ValueError, match="already has the name"):
        validate_destination_plans(
            [plan],
            {"receipts-folder-id": (existing_item,)},
        )


def test_validate_destination_plans_allows_same_name_in_different_folders() -> None:
    first = IntakePlan(
        IntakeItem("first-file", "first.pdf"),
        "receipt.pdf",
        ReceiptFolder("main-folder", "2026 / Main"),
    )
    second = IntakePlan(
        IntakeItem("second-file", "second.pdf"),
        "receipt.pdf",
        ReceiptFolder("unit-01-folder", "2026 / Unit 01"),
    )

    validate_destination_plans(
        [first, second],
        {"main-folder": (), "unit-01-folder": ()},
    )


def test_list_selected_destination_items_only_lists_selected_folders() -> None:
    plan = IntakePlan(
        IntakeItem("file-id", "receipt.pdf"),
        "receipt.pdf",
        ReceiptFolder("unit-01-folder", "2026 / Unit 01"),
    )
    listed_folder_ids: list[str] = []

    items = list_selected_destination_items(
        object(),
        [plan],
        lambda _service, folder_id: listed_folder_ids.append(folder_id) or [],
    )

    assert listed_folder_ids == ["unit-01-folder"]
    assert items == {"unit-01-folder": ()}


def test_select_receipt_destinations_rejects_zero() -> None:
    plan = IntakePlan(IntakeItem("file-id", "receipt.pdf"), "receipt.pdf")
    answers = iter(["0", "2"])
    messages: list[str] = []

    plans = select_receipt_destinations(
        [plan],
        receipt_folder_tree().folders,
        input_reader=lambda _: next(answers),
        writer=messages.append,
    )

    assert plans[0].destination == ReceiptFolder(
        "unit-01-folder-id", "2026 / Unit 01"
    )
    assert "Enter a destination number from 1 to 2, s to skip, or q to stop." in messages


def test_list_receipt_folder_tree_lists_nested_folders() -> None:
    class FakeRequest:
        def __init__(self, response: dict[str, object]) -> None:
            self.response = response

        def execute(self) -> dict[str, object]:
            return self.response

    class FakeFiles:
        def __init__(self) -> None:
            self.responses = {
                "year-folder": {
                    "files": [
                        {
                            "id": "unit-folder",
                            "name": "Unit 01",
                        },
                    ]
                },
                "unit-folder": {
                    "files": [
                        {
                            "id": "nested-folder",
                            "name": "Renovation",
                        },
                    ]
                },
                "nested-folder": {"files": []},
            }

        def list(self, *, q: str, **_kwargs: object) -> FakeRequest:
            folder_id = q.split("'")[1]
            return FakeRequest(self.responses[folder_id])

    class FakeService:
        def __init__(self) -> None:
            self.file_resource = FakeFiles()

        def files(self) -> FakeFiles:
            return self.file_resource

    tree = list_receipt_folder_tree(FakeService(), "year-folder", "2026")

    assert tree.folders == (
        ReceiptFolder("year-folder", "2026"),
        ReceiptFolder("unit-folder", "2026 / Unit 01"),
        ReceiptFolder("nested-folder", "2026 / Unit 01 / Renovation"),
    )


def test_run_previews_a_drive_file_without_renaming() -> None:
    args = argparse.Namespace(
        apply=False,
        year=2026,
        settings=TEST_CONFIG,
    )
    answers = iter(["", "", "10", "", "1"])
    messages: list[str] = []

    result = run(
        args,
        input_reader=lambda _: next(answers),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        file_lister=lambda _service, _folder_id: [
            IntakeItem("file-id", "2026-01-13 - Home Depot - nails.pdf")
        ],
        folder_tree_lister=lambda _service, _folder_id, _root_path: receipt_folder_tree(),
        rename_batch_applier=lambda _service, _updates, _executor: pytest.fail(
            "No rename in preview."
        ),
    )

    assert result == 0
    assert messages[-1] == (
        "WOULD MOVE AND RENAME: 2026-01-13 - Home Depot - nails.pdf -> "
        "2026 / 2026-01-13 - Home Depot - 10.00 - nails.pdf"
    )


def test_run_applies_drive_renames_with_injected_dependencies() -> None:
    args = argparse.Namespace(
        apply=True,
        year=2026,
        settings=TEST_CONFIG,
    )
    answers = iter(
        ["2026-01-13", "Home Depot", "10", "nails.pdf", "1", ""]
    )
    messages: list[str] = []
    updates = []

    result = run(
        args,
        input_reader=lambda _: next(answers),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        file_lister=lambda _service, _folder_id: [IntakeItem("file-id", "receipt.pdf")],
        folder_tree_lister=lambda _service, _folder_id, _root_path: receipt_folder_tree(),
        rename_batch_applier=lambda _service, batch_updates, _executor: _rename_result(
            updates, batch_updates
        ),
    )

    assert result == 0
    assert updates[0].new_name == "2026-01-13 - Home Depot - 10.00 - nails.pdf"
    assert updates[0].add_parent_id == "receipts-folder-id"
    assert updates[0].remove_parent_id == "intake-folder-id"
    assert messages[-1] == "Updated 1 file(s)."


def test_run_moves_an_already_standard_file_without_renaming() -> None:
    args = argparse.Namespace(apply=False, year=2026, settings=TEST_CONFIG)
    messages: list[str] = []

    result = run(
        args,
        input_reader=lambda _: "1",
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        file_lister=lambda _service, _folder_id: [
            IntakeItem("file-id", "2026-01-13 - Home Depot - 10.00 - nails.pdf")
        ],
        folder_tree_lister=lambda _service, _folder_id, _root_path: receipt_folder_tree(),
    )

    assert result == 0
    assert messages[-1] == (
        "WOULD MOVE: 2026-01-13 - Home Depot - 10.00 - nails.pdf -> "
        "2026 / 2026-01-13 - Home Depot - 10.00 - nails.pdf"
    )


def _rename_result(updates: list, batch_updates: list) -> RenameResult:
    updates.extend(batch_updates)
    return RenameResult(changed=len(batch_updates), failed=0)
