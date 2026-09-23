import argparse
from pathlib import Path

import pytest

from ynab2sheets.intake import (
    IntakeItem,
    IntakePlan,
    ReceiptParts,
    add_arguments,
    collect_intake_plans,
    parse_receipt_filename,
    run,
    validate_intake_plans,
)
from ynab2sheets.rename_receipts import RenameResult


def test_add_arguments_parses_all_options() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(
        [
            "--intake-folder-id",
            "intake-folder-id",
            "--file",
            "receipt.pdf",
            "--credentials",
            "client.json",
            "--token",
            "token.json",
            "--apply",
        ]
    )

    assert args.intake_folder_id == "intake-folder-id"
    assert args.file == Path("receipt.pdf")
    assert args.credentials == Path("client.json")
    assert args.token == Path("token.json")
    assert args.apply is True


@pytest.mark.parametrize(
    "missing_option",
    ["--intake-folder-id", "--credentials", "--token"],
)
def test_add_arguments_requires_every_required_option(missing_option: str) -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)
    options = {
        "--intake-folder-id": "intake-folder-id",
        "--credentials": "client.json",
        "--token": "token.json",
    }
    arguments = [
        item
        for option, value in options.items()
        if option != missing_option
        for item in (option, value)
    ]

    with pytest.raises(SystemExit):
        parser.parse_args(arguments)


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


def test_collect_intake_plans_leaves_standard_remote_files_unchanged() -> None:
    messages: list[str] = []

    plans = collect_intake_plans(
        [IntakeItem("file-id", "2026-01-13 - Home Depot - 12.50 - nails.pdf")],
        input_reader=lambda _: pytest.fail("A standard file should not prompt."),
        writer=messages.append,
    )

    assert plans == []
    assert messages == ["UNCHANGED: 2026-01-13 - Home Depot - 12.50 - nails.pdf"]


def test_validate_intake_plans_rejects_destination_collision() -> None:
    existing_item = IntakeItem("other-file", "already-named.pdf")
    plan = IntakePlan(
        IntakeItem("file-id", "old-name.pdf"),
        "already-named.pdf",
    )

    with pytest.raises(ValueError, match="already has the name"):
        validate_intake_plans([plan], [existing_item])


def test_run_previews_a_local_file_without_uploading(tmp_path: Path) -> None:
    local_file = tmp_path / "2026-01-13 - Home Depot - nails.pdf"
    local_file.touch()
    args = argparse.Namespace(
        file=local_file,
        apply=False,
        credentials=Path("client.json"),
        token=Path("token.json"),
        intake_folder_id="intake-folder-id",
    )
    answers = iter(["", "", "10", ""])
    messages: list[str] = []

    result = run(
        args,
        input_reader=lambda _: next(answers),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        file_lister=lambda _service, _folder_id: [],
        uploader=lambda _service, _plan, _folder_id: pytest.fail("No upload in preview."),
        rename_batch_applier=lambda _service, _updates, _executor: pytest.fail(
            "No rename in preview."
        ),
    )

    assert result == 0
    assert messages[-1] == (
        "WOULD UPLOAD: 2026-01-13 - Home Depot - nails.pdf -> "
        "2026-01-13 - Home Depot - 10.00 - nails.pdf"
    )


def test_run_applies_upload_and_uses_injected_dependencies(tmp_path: Path) -> None:
    local_file = tmp_path / "receipt.pdf"
    local_file.touch()
    args = argparse.Namespace(
        file=local_file,
        apply=True,
        credentials=Path("client.json"),
        token=Path("token.json"),
        intake_folder_id="intake-folder-id",
    )
    answers = iter(["2026-01-13", "Home Depot", "10", "nails.pdf", "y"])
    messages: list[str] = []
    uploads: list[str] = []

    result = run(
        args,
        input_reader=lambda _: next(answers),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        file_lister=lambda _service, _folder_id: [],
        uploader=lambda _service, plan, _folder_id: uploads.append(plan.new_name),
        rename_batch_applier=lambda _service, updates, _executor: RenameResult(
            changed=len(updates), failed=0
        ),
    )

    assert result == 0
    assert uploads == ["2026-01-13 - Home Depot - 10.00 - nails.pdf"]
    assert messages[-2:] == [
        "UPLOADED: 2026-01-13 - Home Depot - 10.00 - nails.pdf",
        "Renamed 0 file(s).",
    ]
