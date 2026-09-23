import argparse
from pathlib import Path

import pytest

from ynab2sheets.upload import add_arguments, run


def test_add_arguments_accepts_one_or_more_local_files() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    args = parser.parse_args(
        [
            "--intake-folder-id",
            "intake-folder-id",
            "--credentials",
            "client.json",
            "--token",
            "token.json",
            "first.pdf",
            "second.jpg",
        ]
    )

    assert args.files == [Path("first.pdf"), Path("second.jpg")]
    assert args.apply is False


def test_add_arguments_requires_at_least_one_local_file() -> None:
    parser = argparse.ArgumentParser()
    add_arguments(parser)

    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "--intake-folder-id",
                "intake-folder-id",
                "--credentials",
                "client.json",
                "--token",
                "token.json",
            ]
        )


def test_run_previews_uploads_without_uploading(tmp_path: Path) -> None:
    local_file = tmp_path / "2026-01-13 - Home Depot - nails.pdf"
    local_file.touch()
    args = argparse.Namespace(
        files=[local_file],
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
        credentials=Path("client.json"),
        token=Path("token.json"),
        intake_folder_id="intake-folder-id",
    )
    answers = iter(["2026-01-13", "Home Depot", "10", "nails.pdf", "y", "y"])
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
