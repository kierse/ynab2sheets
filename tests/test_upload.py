import argparse
from pathlib import Path

import pytest

from ynab2sheets.config import AppConfig
from ynab2sheets.upload import add_arguments, run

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


def test_add_arguments_accepts_one_or_more_local_files() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(
        [
            "first.pdf",
            "second.jpg",
        ]
    )

    assert args.files == [Path("first.pdf"), Path("second.jpg")]
    assert args.apply is False
    assert args.receipt_date is None
    assert args.payee is None


def test_add_arguments_accepts_shared_date_and_payee_defaults() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(
        ["--date", "2026/01/13", "--payee", "Home Depot", "first.pdf"]
    )

    assert args.receipt_date == "2026-01-13"
    assert args.payee == "Home Depot"


def test_add_arguments_requires_at_least_one_local_file() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    with pytest.raises(SystemExit):
        parser.parse_args(
            [
            ]
        )


def test_run_previews_uploads_without_uploading(tmp_path: Path) -> None:
    local_file = tmp_path / "2026-01-13 - Home Depot - nails.pdf"
    local_file.touch()
    args = argparse.Namespace(
        files=[local_file],
        apply=False,
        receipt_date=None,
        payee=None,
        settings=TEST_CONFIG,
    )
    answers = iter(["", "", "10", ""])
    messages: list[str] = []

    result = run(
        args,
        input_reader=lambda _: next(answers),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        file_lister=lambda _service, _folder_id: [],
        uploader=lambda _service, _plan, _folder_id: pytest.fail(
            "No upload in preview."
        ),
        trash_mover=lambda _path: pytest.fail("No trash action in preview."),
    )

    assert result == 0
    assert messages[-1] == (
        "WOULD UPLOAD: 2026-01-13 - Home Depot - nails.pdf -> "
        "2026-01-13 - Home Depot - 10.00 - nails.pdf"
    )


def test_run_uploads_then_offers_to_trash_each_source(tmp_path: Path) -> None:
    local_file = tmp_path / "receipt.pdf"
    local_file.touch()
    args = argparse.Namespace(
        files=[local_file],
        apply=True,
        receipt_date=None,
        payee=None,
        settings=TEST_CONFIG,
    )
    answers = iter(["2026-01-13", "Home Depot", "10", "nails.pdf", "", ""])
    messages: list[str] = []
    uploads: list[str] = []
    trashed: list[Path] = []

    result = run(
        args,
        input_reader=lambda _: next(answers),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        file_lister=lambda _service, _folder_id: [],
        uploader=lambda _service, plan, _folder_id: uploads.append(plan.new_name),
        trash_mover=trashed.append,
    )

    assert result == 0
    assert uploads == ["2026-01-13 - Home Depot - 10.00 - nails.pdf"]
    assert trashed == [local_file]
    assert messages[-2:] == [
        "MOVED TO TRASH: receipt.pdf",
        "Uploaded 1 file(s).",
    ]


def test_run_uses_shared_date_and_payee_as_editable_defaults(tmp_path: Path) -> None:
    first_file = tmp_path / "first.pdf"
    second_file = tmp_path / "second.pdf"
    first_file.touch()
    second_file.touch()
    args = argparse.Namespace(
        files=[first_file, second_file],
        apply=False,
        receipt_date="2026-01-13",
        payee="Home Depot",
        settings=TEST_CONFIG,
    )
    answers = iter(["", "", "10", "nails.pdf", "", "", "20", "paint.pdf"])
    messages: list[str] = []

    result = run(
        args,
        input_reader=lambda _: next(answers),
        writer=messages.append,
        service_factory=lambda _credentials, _token: (object(), object()),
        file_lister=lambda _service, _folder_id: [],
    )

    assert result == 0
    assert messages[-2:] == [
        "WOULD UPLOAD: first.pdf -> 2026-01-13 - Home Depot - 10.00 - nails.pdf",
        "WOULD UPLOAD: second.pdf -> 2026-01-13 - Home Depot - 20.00 - paint.pdf",
    ]
